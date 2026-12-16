"""M8(b): /api/import must not park the event loop.

Regression test for the run_in_threadpool fix documented inline in
server.py's import_export(): ingest used to run directly on the event
loop thread inside the async endpoint, so EVERY other request —
extension lookups, even /api/health — froze until the
whole import finished. The ingest call now runs via
`await run_in_threadpool(_run_ingest)`, which hands the blocking work to
a worker thread and gives the event loop back to everything else while
it waits.

httpx happens to be present in this venv, but it isn't a declared
dependency (see requirements.txt) — a fresh clone + `pip install -r
requirements.txt` wouldn't have it, and no existing test in this suite
uses TestClient (every other test calls the route function directly).
Rather than have this one test silently depend on an undeclared package,
this drives import_export() on a real background event-loop thread and
probes it from the main test thread via `asyncio.run_coroutine_threadsafe`
+ `Future.result(timeout=...)` — a genuinely cross-thread, non-asyncio-
await measurement. This matters: an earlier version of this test measured
elapsed time using a plain `await asyncio.sleep(0.3)` on the SAME event
loop as the import, and that measurement passed even with the fix
reverted, because when the loop thread is blocked, the `sleep(0.3)` line
itself doesn't resume until the loop frees up again — so the timer window
silently shifted to start *after* the delay instead of during it, hiding
the exact regression it was meant to catch. `Future.result(timeout=1.0)`
from a separate thread has no such blind spot: if the loop thread is
wedged, the wait genuinely times out.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import sqlite3
import threading
import time
from contextlib import contextmanager

from social_climber import ingest as ingest_mod
from social_climber import server


@contextmanager
def _fake_db_conn():
    conn = sqlite3.connect(":memory:")
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def _background_event_loop():
    """A real asyncio event loop running on its own daemon thread, so the
    test's main thread can probe it from the outside — exactly the
    relationship the live uvicorn event loop has to a concurrent caller."""
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    try:
        yield loop
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=5)
        loop.close()


def test_health_responds_quickly_during_in_flight_import(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "db_conn", _fake_db_conn)
    monkeypatch.setattr(server.backup_mod, "pre_mutation_backup", lambda *a, **k: None)

    started = threading.Event()

    def _slow_import_path(conn, path, label=None):
        started.set()
        time.sleep(2.0)
        return ingest_mod.ImportRun(imports=[], skipped=[])

    monkeypatch.setattr(ingest_mod, "import_path", _slow_import_path)

    with _background_event_loop() as loop:
        # file=None/label=None passed explicitly: File(default=None) and
        # Form(default=None) are FastAPI marker objects, not plain None —
        # calling the handler directly (bypassing ASGI param resolution)
        # needs real values for every parameter.
        import_future = asyncio.run_coroutine_threadsafe(
            server.import_export(file=None, folder_path=str(tmp_path), label=None),
            loop,
        )
        assert started.wait(timeout=2.0), "import never reached the mocked ingest call"

        # asyncio.to_thread mirrors how FastAPI itself dispatches a sync
        # `def` route (like health()) to a worker thread so it never blocks
        # the loop either — scheduled onto the SAME loop the import is
        # running on, exactly like two concurrent requests would share
        # uvicorn's one event loop.
        t0 = time.monotonic()
        health_future = asyncio.run_coroutine_threadsafe(asyncio.to_thread(server.health), loop)
        try:
            health_result = health_future.result(timeout=1.0)
            took = time.monotonic() - t0
        except concurrent.futures.TimeoutError:
            took = time.monotonic() - t0
            health_result = None

        import_result = import_future.result(timeout=5.0)

    assert health_result is not None and took < 1.0, (
        f"/api/health did not respond within 1s while an import was in flight "
        f"(took >= {took:.2f}s) — the event loop was parked (run_in_threadpool regression)"
    )
    assert health_result["ok"] is True
    assert import_result == {"imports": [], "skipped": []}


def test_import_itself_still_completes_and_returns_the_run_summary(monkeypatch, tmp_path):
    """Sanity check alongside the timing assertion above: the threadpool
    hand-off doesn't silently drop the ingest result."""
    monkeypatch.setattr(server, "db_conn", _fake_db_conn)
    monkeypatch.setattr(server.backup_mod, "pre_mutation_backup", lambda *a, **k: None)

    def _fast_import_path(conn, path, label=None):
        return ingest_mod.ImportRun(imports=[], skipped=[])

    monkeypatch.setattr(ingest_mod, "import_path", _fast_import_path)

    result = asyncio.run(
        server.import_export(file=None, folder_path=str(tmp_path), label=None)
    )

    assert result == {"imports": [], "skipped": []}
