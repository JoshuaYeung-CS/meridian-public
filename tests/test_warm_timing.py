"""T0: per-step warm timing + /api/health `last_warm`.

`_do_warm` (server.py) is the real per-step warm body. These tests
monkeypatch every step's compute to a fast stub and every DB touchpoint
to an in-memory connection, so a full warm pass runs in milliseconds and
never opens the real data/social_climber.db or writes the on-disk cache
file that normally lives under data/.
"""

from __future__ import annotations

import collections
import sqlite3
import time
from contextlib import contextmanager

from social_climber import server


@contextmanager
def _fake_db_conn():
    """Stands in for `deps.db_conn()`: an in-memory connection so the
    warm steps that touch the DB (lookup_globals, the post-warm WAL
    checkpoint) never open the real database during a test."""
    conn = sqlite3.connect(":memory:")
    try:
        yield conn
    finally:
        conn.close()


def _patch_fast_stubs(monkeypatch, *, home_sleep: float = 0.0, lists_compute=None):
    """Swap every warm-step compute for a near-instant stub, and every
    DB/disk touchpoint `_do_warm` hits along the way for something safe
    to call in a test process (in-memory DB; disk-cache save is a no-op
    since it otherwise writes into data/)."""
    # `_cache_set` short-circuits when a cache entry already matches the
    # current snapshot/tag version — without a fresh cache, a stub from an
    # earlier test (or an earlier warm pass) can mask this one (e.g. a
    # "failing" compute never actually runs because the old value is
    # still considered fresh). Each test gets a clean slate.
    monkeypatch.setattr(server, "_cache", collections.OrderedDict())
    monkeypatch.setattr(server, "db_conn", _fake_db_conn)
    monkeypatch.setattr(server, "_lookup_globals", lambda conn, force=False: None)

    def _home():
        if home_sleep:
            time.sleep(home_sleep)
        return {"fake": "home"}

    monkeypatch.setattr(server, "_home_compute", _home)
    monkeypatch.setattr(
        server, "_lists_pure_compute_default",
        lists_compute or (lambda: {"fake": "lists"}),
    )
    monkeypatch.setattr(server, "_activity_log_compute", lambda: {"fake": "activity_log"})
    monkeypatch.setattr(server, "_timeline_compute", lambda: {"fake": "timeline"})
    # Real _disk_cache_save() writes data/.server_cache.pkl.gz — never let
    # a test touch that path.
    monkeypatch.setattr(server, "_disk_cache_save", lambda: None)
    # Keep _calibration_mark_completed() (its own DB read) from firing.
    monkeypatch.setattr(server, "_calibration_pending_id", 0)


def test_last_warm_populated_after_warm_pass(monkeypatch, capsys):
    _patch_fast_stubs(monkeypatch, home_sleep=0.05)

    server._do_warm("test")

    last_warm = server._last_warm
    assert last_warm["ok"] is True
    assert last_warm["at"]  # non-empty ISO timestamp
    steps = last_warm["steps"]
    assert set(steps) == {
        "lookup_globals", "home", "lists", "activity_log", "timeline",
    }
    assert all(isinstance(v, (int, float)) and v >= 0 for v in steps.values())
    # home's stub sleeps 50ms — proves this is a real time.monotonic()
    # measurement rather than a hardcoded/zeroed placeholder.
    assert steps["home"] >= 0.04

    # The extended log line carries per-step seconds in "key=X.Xs" form.
    out = capsys.readouterr().out
    assert "warmed caches:" in out
    assert "home=" in out
    assert "lookup_globals=" in out

    # /api/health exposes the same frozen snapshot.
    health = server.health()
    assert health["ok"] is True
    assert health["last_warm"] == last_warm


def test_last_warm_ok_false_when_a_step_fails(monkeypatch):
    def _boom():
        raise RuntimeError("simulated lists failure")

    _patch_fast_stubs(monkeypatch, lists_compute=_boom)

    server._do_warm("test")

    last_warm = server._last_warm
    assert last_warm["ok"] is False
    # The failing step still gets a timed entry — useful for diagnosing a
    # step that is both failing AND slow.
    assert set(last_warm["steps"]) == {
        "lookup_globals", "home", "lists", "activity_log", "timeline",
    }

    health = server.health()
    assert health["last_warm"]["ok"] is False
