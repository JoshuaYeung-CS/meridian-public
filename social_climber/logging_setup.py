"""Shared logging configuration for the operational log lines that used to
be bare `print(..., flush=True)` calls scattered through server.py,
watcher.py, and __main__.py.

The diagnosis pain this fixes: a long-running service run under a process
supervisor (e.g. launchd on macOS) typically has its two standard streams
split into two separate log files — one for stdout, one for stderr.
Operational print() calls with no timestamps make correlating "what was
happening around the time the server wedged" across those two split,
timestamp-less files a manual, error-prone reconciliation. `configure_
logging()` attaches one formatted handler to the "social_climber" logger;
every module logger created the normal way (`logging.getLogger(__name__)`)
is a child of it and inherits the handler via propagation, so every line
now carries a real `asctime` + `levelname` prefix using the same timestamp
format uvicorn's own access/default logs already use (see __main__.py's
`log_config`). The handler still targets stdout — the same stream every
migrated print() call already used by default — so which log file a given
line lands in under your process supervisor is unchanged; only the
formatting improved.

CRITICAL for anyone touching call sites that use this logger: the MESSAGE
TEXT passed to log.info/warning/error must stay exactly what the print()
call it replaced used to emit — other code and tests grep/assert on
message content (e.g. tests/test_warm_timing.py asserts on the "warmed
caches: ..." line). This module only adds a prefix via the formatter; it
never touches payloads, and neither should call sites.
"""

from __future__ import annotations

import logging
import signal
import sys
from typing import IO

# Same shape as __main__.py's uvicorn `log_config` ("%(asctime)s
# %(levelprefix)s %(message)s") without depending on uvicorn's
# colourized-formatter internals — plain stdlib logging.Formatter, with
# the level name padded for a similar column alignment.
LOG_FORMAT = "%(asctime)s %(levelname)-8s %(message)s"
DATE_FORMAT = "%Y-%m-%d %H:%M:%S"

_LOGGER_NAME = "social_climber"


class _StdoutProxy:
    """A `.write`/`.flush` shim that resolves `sys.stdout` at call time
    instead of at construction time.

    Why this indirection: `logging.StreamHandler(sys.stdout)` binds
    whatever object `sys.stdout` happens to be RIGHT NOW and keeps writing
    to that exact object forever. That's wrong for us because
    `configure_logging()` runs once, early (module import), and pytest's
    `capsys` fixture swaps `sys.stdout` to a fresh per-test buffer for
    each test function *after* that. A handler bound eagerly would keep
    writing to the stale pre-test object and `capsys.readouterr()` would
    see nothing — silently breaking tests/test_warm_timing.py's assertion
    on the "warmed caches" line. Deferring the `sys.stdout` lookup to
    every write keeps it pointed at whatever the current stream actually
    is, in tests and in production alike (in production it always
    resolves to the real stdout, so behaviour there is unchanged).
    """

    def write(self, message: str) -> None:
        sys.stdout.write(message)

    def flush(self) -> None:
        sys.stdout.flush()


def configure_logging(level: int = logging.INFO) -> logging.Logger:
    """Attach a timestamped stdout handler to the "social_climber"
    logger, once. Idempotent — server.py, watcher.py, and __main__.py all
    call this at import/boot time to guarantee it has run regardless of
    which of them happens to be imported first (tests import server.py
    directly without going through __main__.py, for instance); only the
    first call actually installs the handler, later calls just return the
    already-configured logger unchanged.
    """
    logger = logging.getLogger(_LOGGER_NAME)
    if logger.handlers:
        return logger
    handler = logging.StreamHandler(_StdoutProxy())
    handler.setFormatter(logging.Formatter(fmt=LOG_FORMAT, datefmt=DATE_FORMAT))
    logger.addHandler(handler)
    logger.setLevel(level)
    # No root handlers exist today, so this doesn't change anything
    # observable — it just guarantees we never double-print if something
    # else calls logging.basicConfig() later.
    logger.propagate = False
    return logger


def install_faulthandler(sig: signal.Signals = signal.SIGUSR1, file: IO[str] | None = None) -> None:
    """Register `sig` (default SIGUSR1) so `kill -USR1 <pid>` dumps every
    thread's Python stack trace to `file` (default stderr).

    This is the wedge-diagnosis tool for a server that has gone
    unresponsive: `py-spy` can do the same thing from outside the
    process, but needs to run as root to attach to another process on
    macOS. A signal the process handles itself needs no such privilege.
    `file` is overridable for tests that want to capture the dump instead
    of writing to the real stderr.
    """
    import faulthandler
    faulthandler.register(sig, file=file or sys.stderr, all_threads=True)
