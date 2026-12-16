"""M6: social_climber.logging_setup — the shared formatter/handler
configuration that replaced bare `print(..., flush=True)` operational
logging in server.py/watcher.py/__main__.py, plus the SIGUSR1
wedge-diagnostics registration.

Deliberately does not boot the server or touch uvicorn — everything here
calls the setup helpers directly, so this stays a fast, isolated unit
test.
"""

from __future__ import annotations

import faulthandler
import logging
import os
import signal
import time

from social_climber import logging_setup


def test_configure_logging_format_has_timestamp_and_level():
    """The formatter actually attached to the logger must carry both
    asctime (timestamp) and levelname (severity) — the two things the
    old bare print() calls never had, and the whole reason this module
    exists (see its module docstring)."""
    logger = logging_setup.configure_logging()
    assert logger.handlers, "configure_logging() must attach a handler"
    fmt = logger.handlers[0].formatter._fmt
    assert "asctime" in fmt
    assert "levelname" in fmt


def test_configure_logging_is_idempotent():
    """server.py, watcher.py, and __main__.py all call this at
    import/boot time so logging is guaranteed ready no matter which one
    runs first. That only works safely if repeat calls are no-ops —
    otherwise every module import would stack another handler and every
    log line would print N times."""
    logger1 = logging_setup.configure_logging()
    handler_count_before = len(logger1.handlers)
    logger2 = logging_setup.configure_logging()
    assert logger1 is logger2
    assert len(logger2.handlers) == handler_count_before


def test_faulthandler_registered_for_sigusr1(tmp_path):
    """Empirically proves the wedge-diagnostics mechanism: after calling
    the setup helper, sending the process a real SIGUSR1 must produce a
    thread-stack dump — exactly what `kill -USR1 <pid>` on a live server
    is meant to do for a hung process, without needing py-spy's
    root-on-macOS requirement."""
    dump_path = tmp_path / "faulthandler_dump.txt"
    with open(dump_path, "w") as f:
        logging_setup.install_faulthandler(file=f)
        try:
            os.kill(os.getpid(), signal.SIGUSR1)
            # Signal delivery to our own process is effectively immediate,
            # but give it a brief moment rather than assume zero latency.
            time.sleep(0.2)
        finally:
            faulthandler.unregister(signal.SIGUSR1)

    content = dump_path.read_text()
    assert "Current thread" in content
