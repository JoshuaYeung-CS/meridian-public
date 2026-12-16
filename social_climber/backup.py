"""Pre-mutation SQLite backup helper.

Every endpoint that can mutate the historical record — /api/import,
/api/scan-drive, /api/reset-snapshots — calls `pre_mutation_backup()`
before doing its work. The backup is a full atomic copy of the DB
via SQLite's `backup()` API (which respects WAL and is safe even
while readers are active).

Two retention tiers:

  - `before-<op>-<ISO>.db` — kept as a rolling window of the last
    `ROLLING_KEEP` backups. Older ones auto-pruned on each new write.
  - `before-reset-snapshots-<ISO>.db` — the only operation that
    can wipe derived data wholesale. These are kept FOREVER (never
    pruned by this module) because that's the recovery path for the
    truly nuclear button.

Backups live under `data/backups/` so they're co-located with the DB
itself; the same disk-space concern that bounds the DB also bounds
the backups.

A background backup pins a read transaction before the import starts.
Only complete database copies appear in the backup list.
"""

from __future__ import annotations

import logging
import os
import tempfile
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

from .config import DB_PATH


log = logging.getLogger(__name__)

BACKUP_DIR = DB_PATH.parent / "backups"
# How many of each rolling-window category to keep. Reset-snapshots
# backups bypass this and are kept forever (different filename prefix).
ROLLING_KEEP = 20
# Filename prefix → "rolling window" if listed here (auto-pruned),
# otherwise treated as a forever-keep category. New mutation paths
# should pick the right prefix to inherit the right retention.
_ROLLING_PREFIXES = {"before-import", "before-scan"}


def pre_mutation_backup(
    op: str,
    *,
    verify_integrity: bool = False,
    background: bool = True,
) -> Path | None:
    """Snapshot the DB before a destructive operation. Returns the
    backup file path on success, or None if the DB doesn't exist
    (first-ever run) or — when `background=True` — the path that the
    backup is being written to (still returned synchronously; the
    actual write happens in a thread).

    `op` is the short slug used in the backup filename. Conventions:
      - "import"            → rolling window, background, no integrity
      - "scan"              → rolling window, background, no integrity
      - "reset-snapshots"   → forever-kept, SYNCHRONOUS, with integrity

    `verify_integrity=True` runs `PRAGMA integrity_check` before the
    backup. Expensive (~15s on a 760MB DB) so only used by paths that
    truly need it. When integrity check fails, the backup proceeds
    anyway but the filename gets an INTEGRITYWARN suffix so the
    issue is loud in the backups dir.

    Routine backups transfer an already pinned read transaction to
    a worker. A failure to start a backup is logged and returns None.
    """
    if not DB_PATH.exists():
        return None
    src = None
    try:
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        dest = BACKUP_DIR / f"before-{op}-{ts}.db"
        src = sqlite3.connect(DB_PATH.resolve().as_uri() + "?mode=ro",
                              uri=True, check_same_thread=False)
        src.execute("BEGIN")
        src.execute("SELECT count(*) FROM sqlite_master").fetchone()
        if background:
            threading.Thread(target=_do_backup, args=(op, dest, verify_integrity, src),
                             daemon=True, name=f"backup-{op}").start()
            return dest
    except Exception:
        if src is not None:
            src.close()
        log.exception("[backup] could not pin database before %s", op)
        return None
    return _do_backup(op, dest, verify_integrity, src)


def _do_backup(op: str, dest: Path, verify_integrity: bool, src: sqlite3.Connection) -> Path | None:
    """Take ownership of src, then publish only a completed copy."""
    final_dest = dest
    pending = None
    try:
        if verify_integrity and src.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            log.warning("[backup] integrity check failed before %s", op)
            final_dest = dest.with_name(dest.stem + "-INTEGRITYWARN.db")
        with tempfile.NamedTemporaryFile(dir=dest.parent, prefix=".pending-", delete=False) as f:
            pending = Path(f.name)
        dst = sqlite3.connect(pending)
        try:
            src.backup(dst)
        finally:
            dst.close()
        os.replace(pending, final_dest)
        pending = None
        log.info("[backup] wrote %s before %s", final_dest.name, op)
    except Exception:
        log.exception("[backup] failed before %s", op)
        return None
    finally:
        src.close()
        if pending is not None:
            try:
                pending.unlink(missing_ok=True)
            except OSError:
                log.warning("[backup] could not clear partial copy", exc_info=True)

    # Prune the rolling window for this op. Skip pruning for
    # forever-kept categories (anything whose prefix isn't in
    # _ROLLING_PREFIXES).
    op_prefix = f"before-{op}-"
    if op_prefix.rstrip("-") in _ROLLING_PREFIXES:
        try:
            siblings = sorted(
                BACKUP_DIR.glob(f"{op_prefix}*.db"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            for stale in siblings[ROLLING_KEEP:]:
                stale.unlink(missing_ok=True)
                log.info("[backup] pruned %s", stale.name)
        except OSError as e:
            log.warning("[backup] prune failed for %s: %s", op_prefix, e)

    return final_dest


def list_backups() -> list[dict]:
    """Return metadata for every backup file in BACKUP_DIR, newest
    first. Used by the /api/backups endpoint (if/when surfaced).
    Each entry: {name, path, size_bytes, mtime_iso, op}."""
    if not BACKUP_DIR.exists():
        return []
    out = []
    for p in sorted(BACKUP_DIR.glob("before-*.db"),
                    key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            st = p.stat()
            name = p.stem        # e.g. "before-import-20260526T223315Z"
            parts = name.split("-", 3)
            op = parts[1] if len(parts) > 1 else "unknown"
            ts_iso = (
                datetime.fromtimestamp(st.st_mtime, tz=timezone.utc)
                .isoformat()
            )
            out.append({
                "name": p.name,
                "path": str(p),
                "size_bytes": st.st_size,
                "mtime_iso": ts_iso,
                "op": op,
            })
        except OSError:
            continue
    return out
