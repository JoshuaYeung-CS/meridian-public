"""M8(c): the post-warm WAL checkpoint must actually execute.

Regression test for the fix noted in server.py's _do_warm(): under
constant polling + frequent reprewarms, SQLite's passive auto-checkpoint
never won a reader gap and the WAL grew to ~1.8 GB (nearly the size of the
DB itself), making every query slower over time. _do_warm() now
checkpoints the WAL (TRUNCATE, falling back to PASSIVE if busy) right
after its own heavy read pass finishes — the natural gap where no other
big reader is active.

Wraps db_conn()'s connection to record every SQL string passed to
.execute() so the test can assert a wal_checkpoint pragma actually ran,
rather than just that _do_warm() didn't raise.
"""

from __future__ import annotations

import collections
import sqlite3
from contextlib import contextmanager

from social_climber import server


class _RecordingConn:
    """Delegates to a real in-memory sqlite3 connection but records every
    SQL string passed to .execute() so the test can inspect what ran."""

    def __init__(self, real_conn, executed_sql):
        self._real = real_conn
        self._executed_sql = executed_sql

    def execute(self, sql, *args, **kwargs):
        self._executed_sql.append(sql)
        return self._real.execute(sql, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._real, name)


def test_post_warm_checkpoint_executes(monkeypatch):
    executed_sql: list[str] = []

    @contextmanager
    def _fake_db_conn():
        real = sqlite3.connect(":memory:")
        try:
            yield _RecordingConn(real, executed_sql)
        finally:
            real.close()

    # Same stubbing recipe as test_warm_timing.py's _patch_fast_stubs: every
    # heavy compute swapped for a near-instant stub so _do_warm() runs in
    # milliseconds and never touches the real DB or data/ disk-cache file.
    monkeypatch.setattr(server, "_cache", collections.OrderedDict())
    monkeypatch.setattr(server, "db_conn", _fake_db_conn)
    monkeypatch.setattr(server, "_lookup_globals", lambda conn, force=False: None)
    monkeypatch.setattr(server, "_home_compute", lambda: {"fake": "home"})
    monkeypatch.setattr(server, "_lists_pure_compute_default", lambda: {"fake": "lists"})
    monkeypatch.setattr(server, "_activity_log_compute", lambda: {"fake": "activity_log"})
    monkeypatch.setattr(server, "_timeline_compute", lambda: {"fake": "timeline"})
    monkeypatch.setattr(server, "_disk_cache_save", lambda: None)
    monkeypatch.setattr(server, "_calibration_pending_id", 0)

    server._do_warm("test")

    checkpoint_calls = [sql for sql in executed_sql if "wal_checkpoint" in sql]
    assert checkpoint_calls, f"expected a PRAGMA wal_checkpoint(...) call at the end of the warm; executed: {executed_sql}"
    # TRUNCATE is tried first (reclaims WAL space); PASSIVE only fires as a
    # fallback when TRUNCATE reports busy — assert the primary attempt at
    # minimum, matching _do_warm()'s own first call.
    assert any("TRUNCATE" in sql for sql in checkpoint_calls)
    assert any("busy_timeout" in sql for sql in executed_sql)


def test_post_warm_checkpoint_failure_does_not_crash_the_warm(monkeypatch, caplog):
    """A checkpoint failure (e.g. the DB is briefly locked) must be logged
    and swallowed, not propagate out of _do_warm() — a warm pass has
    already done its real job (refreshing the caches) by the time the
    checkpoint runs, so one flaky checkpoint shouldn't flip the whole pass
    to failed."""
    def _raising_db_conn():
        # Not a context manager at all: db_conn() itself blows up before
        # `with db_conn() as conn:` ever gets an object to enter, mirroring
        # a real connect() failure (e.g. the DB briefly locked).
        raise RuntimeError("simulated: DB busy")

    monkeypatch.setattr(server, "_cache", collections.OrderedDict())
    monkeypatch.setattr(server, "db_conn", _raising_db_conn)
    monkeypatch.setattr(server, "_lookup_globals", lambda conn, force=False: None)
    monkeypatch.setattr(server, "_home_compute", lambda: {"fake": "home"})
    monkeypatch.setattr(server, "_lists_pure_compute_default", lambda: {"fake": "lists"})
    monkeypatch.setattr(server, "_activity_log_compute", lambda: {"fake": "activity_log"})
    monkeypatch.setattr(server, "_timeline_compute", lambda: {"fake": "timeline"})
    monkeypatch.setattr(server, "_disk_cache_save", lambda: None)
    monkeypatch.setattr(server, "_calibration_pending_id", 0)

    server._do_warm("test")  # must not raise despite every db_conn() call failing

    last_warm = server._last_warm
    assert last_warm["at"]  # the pass still completed and recorded a summary
