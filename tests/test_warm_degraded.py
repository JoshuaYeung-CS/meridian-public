"""Surface SWR fail-forever.

A warm step whose compute crashes on every pass currently keeps the
stale-while-revalidate read path serving old data forever with no signal.
These tests exercise the per-key consecutive-failure counter, its
surfacing in `/api/health` (`warm_degraded`) and `/api/calibration-status`
(`degraded` — the exact flag the calibration banner renders its persistent
warning chip on), and that a subsequent clean pass clears the degraded
state and cancels the self-healing retry.

Mirrors test_warm_timing.py's stub rig: every warm-step compute and every
DB / disk touchpoint `_do_warm` hits is monkeypatched, so a full pass runs
in milliseconds and never opens the real data/ DB or writes the on-disk
cache file.
"""

from __future__ import annotations

import collections
import sqlite3
from contextlib import contextmanager

import pytest

from social_climber import server


@contextmanager
def _fake_db_conn():
    """In-memory stand-in for `db_conn()` so the DB-touching steps
    (lookup_globals, the post-warm WAL checkpoint) never open the real
    database during a test."""
    conn = sqlite3.connect(":memory:")
    try:
        yield conn
    finally:
        conn.close()


@pytest.fixture
def warm_env(monkeypatch):
    """Clean per-test warm state + fast stubs.

    `_cache_set` short-circuits when a cache entry already matches the
    current snapshot/tag version, so without a fresh `_cache` a stub from an
    earlier pass (or test) can mask this one — a "failing" compute would
    never actually run. The fail-counter, `_last_warm`, and the retry Timer
    are module-level singletons that must likewise be reset so tests don't
    leak into each other.
    """
    monkeypatch.setattr(server, "_cache", collections.OrderedDict())
    monkeypatch.setattr(server, "_warm_fail_counts", {})
    monkeypatch.setattr(server, "_last_warm", {"at": None, "steps": {}, "ok": False})
    monkeypatch.setattr(server, "db_conn", _fake_db_conn)
    monkeypatch.setattr(server, "_lookup_globals", lambda conn, force=False: None)
    monkeypatch.setattr(server, "_home_compute", lambda: {"fake": "home"})
    monkeypatch.setattr(server, "_lists_pure_compute_default", lambda: {"fake": "lists"})
    monkeypatch.setattr(server, "_activity_log_compute", lambda: {"fake": "activity_log"})
    monkeypatch.setattr(server, "_timeline_compute", lambda: {"fake": "timeline"})
    # Real _disk_cache_save() writes data/.server_cache.pkl.gz — never touch it.
    monkeypatch.setattr(server, "_disk_cache_save", lambda: None)
    # Keep _calibration_mark_completed() (its own DB read) from firing.
    monkeypatch.setattr(server, "_calibration_pending_id", 0)
    yield
    # A degraded pass arms a real 15-min self-healing Timer via
    # _sync_warm_retry(); cancel it so it can't fire a real warm after the
    # monkeypatches revert at test teardown.
    with server._warm_retry_lock:
        if server._warm_retry_timer is not None:
            server._warm_retry_timer.cancel()
            server._warm_retry_timer = None


def _always_raise(msg: str):
    def _boom():
        raise RuntimeError(msg)
    return _boom


def test_two_consecutive_failures_mark_degraded(warm_env, monkeypatch):
    monkeypatch.setattr(server, "_home_compute", _always_raise("simulated home failure"))

    # One failure is below the >=2 threshold — a lone blip is treated as
    # possibly-transient and NOT surfaced.
    server._do_warm("test")
    assert server._warm_fail_counts.get("home") == 1
    assert server.health()["warm_degraded"] == {}
    assert server.calibration_status()["degraded"] is False
    assert server._warm_retry_timer is None  # not degraded → no retry armed

    # Second consecutive failure crosses the threshold → degraded.
    server._do_warm("test")
    assert server._warm_fail_counts.get("home") == 2

    health = server.health()
    assert health["ok"] is True
    assert health["warm_degraded"] == {"home": 2}

    cal = server.calibration_status()
    # `degraded` is the exact flag app.js `_calRender` keys the persistent
    # warning chip on (`isDegraded = !!state.degraded`) — True here means
    # the banner would render the chip.
    assert cal["degraded"] is True

    # A degraded key arms the slow self-healing retry loop.
    assert server._warm_retry_timer is not None


def test_successful_pass_clears_degraded(warm_env, monkeypatch):
    monkeypatch.setattr(server, "_home_compute", _always_raise("simulated home failure"))

    server._do_warm("test")
    server._do_warm("test")
    assert server.calibration_status()["degraded"] is True
    assert server.health()["warm_degraded"] == {"home": 2}
    assert server._warm_retry_timer is not None

    # Compute recovers: the next clean pass resets the counter, clears the
    # degraded surfacing everywhere, and cancels the retry loop.
    monkeypatch.setattr(server, "_home_compute", lambda: {"fake": "home"})
    server._do_warm("test")

    assert "home" not in server._warm_fail_counts
    assert server.health()["warm_degraded"] == {}
    assert server.calibration_status()["degraded"] is False
    assert server._warm_retry_timer is None  # loop cancelled on recovery


def test_only_the_failing_key_is_reported(warm_env, monkeypatch):
    # A different step fails; the four healthy steps must never appear in
    # warm_degraded and their counters stay clear (independent per-key reset).
    monkeypatch.setattr(server, "_timeline_compute", _always_raise("simulated timeline failure"))

    server._do_warm("test")
    server._do_warm("test")

    assert server.health()["warm_degraded"] == {"timeline": 2}
    assert set(server._warm_fail_counts) == {"timeline"}
    assert server.calibration_status()["degraded"] is True
