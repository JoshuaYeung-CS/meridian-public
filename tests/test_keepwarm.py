"""Keep-warm safety tick: pinned SWR keys must never be found missing.

A missing pinned entry cold-blocks the next request in _cache_set for
the full compute (tens of seconds to minutes on a large DB).
_keepwarm_tick() runs every ~10 minutes and recomputes JUST the missing
pinned keys using their own compute functions. The healthy path must
never fight the warm loop, the empty-DB terminal state, or the
degraded-key ownership of the slow warm retry.
"""

from __future__ import annotations

import collections

import pytest

from social_climber import server


@pytest.fixture
def keepwarm_env(monkeypatch, tmp_path):
    """Fresh cache with all four pinned keys present (the normal case),
    counting compute stubs and their
    per-compute call counters."""
    monkeypatch.setattr(server, "_cache", collections.OrderedDict())
    monkeypatch.setattr(server, "_warm_fail_counts", {})
    monkeypatch.setattr(server, "_snapshot_version", 0)
    monkeypatch.setattr(server, "_tag_version", 0)
    monkeypatch.setattr(server, "_latest_snapshot_id", lambda: 1)
    # Fresh live-progress dict so a stray "running" flag from another
    # test can't make every tick here a silent no-op.
    monkeypatch.setattr(server, "_warm_progress", {
        "running": False, "label": None, "step": None, "steps_done": [],
        "started_at": None, "step_started_at": None, "finished_at": None,
    })

    calls = {"home": 0, "lists": 0, "activity_log": 0, "timeline": 0}

    def mk(name):
        def _compute():
            calls[name] += 1
            return {"fake": name}
        return _compute

    monkeypatch.setattr(server, "_home_compute", mk("home"))
    monkeypatch.setattr(server, "_lists_pure_compute_default", mk("lists"))
    monkeypatch.setattr(server, "_activity_log_compute", mk("activity_log"))
    monkeypatch.setattr(server, "_timeline_compute", mk("timeline"))

    for k in server._SWR_KEYS:
        server._cache[k] = ((0, 0), {"fake": k})
    return calls


def test_tick_is_cheap_noop_when_all_keys_present(keepwarm_env, monkeypatch, capsys):
    def _no_db():
        raise AssertionError("tick must not touch the DB when nothing is missing")
    monkeypatch.setattr(server, "_latest_snapshot_id", _no_db)

    assert server._keepwarm_tick() == []
    assert all(n == 0 for n in keepwarm_env.values())
    assert "[keep-warm]" not in capsys.readouterr().out  # silent when idle


def test_tick_repairs_a_missing_pinned_key(keepwarm_env, capsys):
    server._cache.pop("activity_log")

    assert server._keepwarm_tick() == ["activity_log"]

    # Only the missing key was recomputed, at the current versions, so
    # the SWR read path serves it as fresh again.
    assert keepwarm_env == {"home": 0, "lists": 0, "activity_log": 1, "timeline": 0}
    assert server._cache["activity_log"] == ((0, 0), {"fake": "activity_log"})
    assert "[keep-warm] repaired: activity_log" in capsys.readouterr().out
    # Idempotent: the very next tick is a silent no-op again.
    assert server._keepwarm_tick() == []
    assert keepwarm_env["activity_log"] == 1


def test_tick_skips_empty_db_terminal_state(keepwarm_env, monkeypatch):
    """Fresh install / post-reset: no snapshots means the computes 404 by
    design — the tick must leave the keys absent instead of 404-looping
    every 10 minutes."""
    monkeypatch.setattr(server, "_latest_snapshot_id", lambda: None)
    server._cache.pop("lists_pure")
    server._cache.pop("home")

    assert server._keepwarm_tick() == []
    assert all(n == 0 for n in keepwarm_env.values())
    assert "lists_pure" not in server._cache


def test_tick_leaves_degraded_keys_to_the_warm_retry(keepwarm_env):
    """The slow 15-minute self-healing retry owns a consecutively-crashing
    compute; a 10-minute recompute here would just re-crash it more
    often. Note the name mapping: cache key lists_pure ↔ warm step
    'lists'."""
    server._cache.pop("lists_pure")
    with server._warm_fail_lock:
        server._warm_fail_counts["lists"] = server._WARM_DEGRADED_THRESHOLD

    assert server._keepwarm_tick() == []
    assert keepwarm_env["lists"] == 0
    assert "lists_pure" not in server._cache


def test_tick_skips_while_a_warm_is_in_flight(keepwarm_env):
    """This package runs `_do_warm` as a single function (no coalescing
    wrapper/lock), so the tick's in-flight signal is the live
    `_warm_progress["running"]` flag that `_warm_mark` maintains."""
    server._cache.pop("timeline")
    server._warm_mark(None, label="test-warm", begin=True)
    try:
        assert server._keepwarm_tick() == []
        assert keepwarm_env["timeline"] == 0
    finally:
        server._warm_mark(None, end=True)

    # Once the warm is done the next tick repairs normally.
    assert server._keepwarm_tick() == ["timeline"]
    assert keepwarm_env["timeline"] == 1
