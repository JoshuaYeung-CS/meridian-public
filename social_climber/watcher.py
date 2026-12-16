"""Polling folder watcher for auto-importing Instagram export zips.

Watches a folder (recursively) for `.zip` files matching IG export naming
patterns and runs `ingest.import_path` on anything new it finds. Designed
for the Google Drive desktop / iCloud Drive / Dropbox flow: Meta drops a
zip into your Drive, Drive syncs it down to your Mac, the watcher sees it,
and the snapshot lands in the database without you touching anything.

Polling rather than fsevents/inotify because the cloud-storage virtual
filesystems (Google Drive's stream files, iCloud Drive's data-saver mode)
don't always fire reliable filesystem events for newly-synced files —
they materialize as placeholders first, then the file content streams in
on first read. A 30-second poll is the safe, simple option and the cost
is trivial (a single `rglob`).

Activation: set IG_WATCH_FOLDER in the environment when starting the
server. Empty / unset = no watcher.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import threading
import time
from pathlib import Path

from . import audit as audit_mod
from . import logging_setup
from .config import DB_PATH
from .db import connect
from .ingest import import_path

log = logging.getLogger("social_climber.watcher")
logging_setup.configure_logging()

# Serializes scan_once() calls. Without this, two near-simultaneous button
# clicks (or a button click + the polling thread) could race the duplicate
# guard in ingest and produce double-imported snapshots. The unique
# content_hash index in db.py is the second line of defence.
_SCAN_LOCK = threading.Lock()

# Paths that errored or produced suspect output during the current process's
# lifetime. The watcher always re-attempts these on the next scan even when
# they path-match an existing snapshot — handles the "I just clicked scan
# again, why are the same errors back" complaint when Drive is mid-sync.
# Successful imports remove the path from this set.
_RECENT_ERROR_PATHS: set[str] = set()

# Files that returned EDEADLK (Drive Desktop sync lock). Tracked so the
# scan endpoint can report the count without us spamming audit_log every
# minute with the same error rows.
_DEFERRED_PATHS: set[str] = set()
# Per-path retry counter for EDEADLK defers. After
# _MAX_DEFERRED_RETRIES failed rescues (in-process EDEADLK + hydrate +
# tmp-copy subprocess all unable to read the source), we escalate the
# path to the skiplist so the watcher stops trying it every scan. Drive
# Desktop's File Provider can leave folders in a state where neither
# rglob nor `cp -R` ever succeed; rather than log "deferring" forever,
# treat that as permanent, surface it to the UI, and free the user from
# background CPU.
#
# The counter is PERSISTED to disk (_load/_save_stuck_counts) so a server
# restart mid-climb doesn't reset progress toward the cap — the original
# "two stuck dirs spam the log every cycle forever" bug was the count
# never surviving long enough (restarts + a spurious clear on partial
# reads) to actually reach the cap and quarantine. Default cap is lower
# than before (was 10) so a genuinely-stuck dir is quarantined promptly;
# override with IG_WATCH_MAX_STUCK_RETRIES.
_DEFERRED_RETRY_COUNTS: dict[str, int] = {}
_MAX_DEFERRED_RETRIES = int(os.environ.get("IG_WATCH_MAX_STUCK_RETRIES", "4"))
_stuck_counts_loaded = False

# Paths previously skipped because critical IG export files (followers /
# following) were missing — almost always a Drive placeholder that hadn't
# fully synced. Keyed by path → (mtime, size); subsequent scans skip the
# path while its fingerprint matches. When Drive finishes streaming, the
# size/mtime change → fingerprint stale → entry effectively cleared on
# the next can_skip() check → import retried.
_PARTIAL_SKIP_PATHS: dict[str, tuple[float, int]] = {}


def clear_seen_cache() -> None:
    """Reset the in-memory recent-error + deferred sets AND the persisted
    drive-stuck counters. Called after a snapshot reset so the next scan
    treats every file as fresh."""
    global _stuck_counts_loaded
    _RECENT_ERROR_PATHS.clear()
    _DEFERRED_PATHS.clear()
    _DEFERRED_RETRY_COUNTS.clear()
    _PARTIAL_SKIP_PATHS.clear()
    _stuck_counts_loaded = False
    try:
        _stuck_counts_path().unlink()
    except (FileNotFoundError, OSError):
        pass

# Filename patterns Meta uses for the artifacts we care about. Matched
# case-insensitively against the basename. Two flavors:
#   - .zip files (Meta's "Send to email" delivery, or a Drive download)
#   - bare folders named meta-YYYY-Mon-DD-HH-MM-SS or instagram-* (Meta's
#     "Send to Google Drive" delivery uploads extracted contents, not a
#     zip — they show up as ordinary folders in your Drive)
_ZIP_PATTERNS = [
    re.compile(r"^instagram-.*\.zip$", re.IGNORECASE),
    re.compile(r"^meta-.*\.zip$", re.IGNORECASE),
    re.compile(r"^drive-download-.*\.zip$", re.IGNORECASE),
]
_FOLDER_PATTERNS = [
    re.compile(r"^meta-\d{4}-[A-Za-z]{3}-\d{2}-\d{2}-\d{2}-\d{2}$", re.IGNORECASE),
    re.compile(r"^instagram-.*$", re.IGNORECASE),
]

# How often to scan the watch root when polling is enabled.
# Now that _scan only lists the root + known subfolders (no rglob), a poll
# is sub-second on Drive's virtual filesystem. 60s is a reasonable default
# that picks up new exports quickly without thrashing.
_POLL_INTERVAL_S = int(os.environ.get("IG_WATCH_INTERVAL_S", "60"))


def _looks_like_ig_zip(name: str) -> bool:
    return any(p.match(name) for p in _ZIP_PATTERNS)


def _looks_like_ig_folder(name: str) -> bool:
    return any(p.match(name) for p in _FOLDER_PATTERNS)


# Anchor for the watcher's small operational state files (skiplist,
# drive-stuck counters, watch-folder override, disabled flag). Anchored
# to the DB's directory (not a CWD-relative literal) so a boot from any
# working directory still finds the right files — tests point it at a
# scratch dir so they never read or write the real files.
_DATA_DIR = DB_PATH.parent

# Comment prefix stamped on skiplist entries we auto-quarantined because
# the export was stuck in Drive (as opposed to genuinely not an IG
# export). Lets count_stuck_exports() tell the two apart so the Home
# import card can show "N exports stuck in Drive — open Drive to hydrate".
_STUCK_SKIP_MARKER = "# drive-stuck:"


def _skiplist_path() -> Path:
    return _DATA_DIR / "import_skiplist.txt"


def _stuck_counts_path() -> Path:
    return _DATA_DIR / "watcher_drive_stuck.json"


def _append_to_skiplist(p: Path, comment: str = "auto-added (not an IG export)") -> None:
    """Append a path to import_skiplist.txt so subsequent scans silently
    skip it. Used when a file that matched the IG-export name pattern
    turns out not to actually be one (e.g., a Drive-folder download that
    contains other content), OR when an export is quarantined as stuck in
    Drive. `comment` is written on the line above the path — pass a
    _STUCK_SKIP_MARKER-prefixed comment for stuck quarantines so
    count_stuck_exports() can distinguish them. Idempotent — won't
    duplicate entries."""
    try:
        skip_path = _skiplist_path()
        skip_path.parent.mkdir(parents=True, exist_ok=True)
        resolved = str(p.resolve())
        existing = set()
        if skip_path.exists():
            for line in skip_path.read_text().splitlines():
                s = line.strip()
                if s and not s.startswith("#"):
                    try:
                        existing.add(str(Path(s).expanduser().resolve()))
                    except Exception:
                        existing.add(s)
        if resolved in existing:
            return
        with skip_path.open("a", encoding="utf-8") as f:
            f.write(f"# {comment}\n{resolved}\n")
    except OSError as e:
        log.warning("Couldn't append to skiplist: %s", e)


def _load_skiplist() -> set[str]:
    """Read data/import_skiplist.txt — one absolute path per line, # comments
    allowed. Paths in the skiplist are silently ignored by _scan() so the
    user can tag bad exports (truncated, partial, manually flagged) without
    deleting the underlying folder from Drive. Returns a set of resolved
    absolute path strings for fast lookup."""
    skip_path = _skiplist_path()
    if not skip_path.exists():
        return set()
    out: set[str] = set()
    try:
        for line in skip_path.read_text().splitlines():
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            try:
                out.add(str(Path(s).expanduser().resolve()))
            except Exception:
                out.add(s)
    except OSError as e:
        log.warning("Could not read skiplist %s: %s", skip_path, e)
    return out


# ---------- persisted drive-stuck retry counters ----------
#
# Per-dir count of consecutive scans a meta-dir's rescue has failed.
# Persisted to disk so it survives server restarts (see _MAX_DEFERRED_RETRIES
# note). Only touched via the helpers below so the in-memory dict and the
# on-disk file stay in sync.


def _load_stuck_counts() -> dict[str, int]:
    p = _stuck_counts_path()
    try:
        if p.exists():
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return {str(k): int(v) for k, v in data.items()}
    except (OSError, ValueError, TypeError):
        pass
    return {}


def _save_stuck_counts() -> None:
    p = _stuck_counts_path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_text(json.dumps(_DEFERRED_RETRY_COUNTS), encoding="utf-8")
        os.replace(tmp, p)
    except OSError as e:
        log.warning("Couldn't persist drive-stuck counts: %s", e)


def _ensure_stuck_loaded() -> None:
    """Lazily merge the on-disk stuck counters into the in-memory dict once
    per process, so a restart resumes the climb toward the quarantine cap
    instead of starting from zero."""
    global _stuck_counts_loaded
    if not _stuck_counts_loaded:
        for k, v in _load_stuck_counts().items():
            _DEFERRED_RETRY_COUNTS.setdefault(k, v)
        _stuck_counts_loaded = True


def _clear_stuck(key: str) -> None:
    """Drop a dir's stuck counter (and persist) once it's proven readable."""
    _ensure_stuck_loaded()
    if _DEFERRED_RETRY_COUNTS.pop(key, None) is not None:
        _save_stuck_counts()


def count_stuck_exports() -> int:
    """How many exports are currently quarantined as stuck-in-Drive:
    skiplist entries whose comment carries the _STUCK_SKIP_MARKER. The
    server can surface this on the Home import card ("N exports stuck in
    Drive — open Drive to hydrate") instead of the watcher log-spamming the
    same failures. Genuine not-an-IG-export skiplist entries are excluded."""
    sp = _skiplist_path()
    if not sp.exists():
        return 0
    try:
        lines = sp.read_text(encoding="utf-8").splitlines()
    except OSError:
        return 0
    count = 0
    prev_stuck = False
    for line in lines:
        s = line.strip()
        if s.startswith("#"):
            prev_stuck = s.startswith(_STUCK_SKIP_MARKER)
            continue
        if s and prev_stuck:
            count += 1
        prev_stuck = False
    return count


def _scan(root: Path) -> list[Path]:
    """Look for IG export artifacts at the root and a few likely subfolders.

    Two artifact shapes:
      - `.zip` files (the email-delivery flow)
      - bare `meta-YYYY-Mon-DD-HH-MM-SS/` directories (the Send-to-Drive
        flow uploads pre-extracted contents)

    Listing is non-recursive because the Drive virtual filesystem is slow
    to enumerate large trees (105s rglob benchmark on the user's actual
    Drive). We do peek into a handful of well-known subfolder names users
    sometimes organize their exports into."""
    out: list[Path] = []
    candidate_dirs = [root]
    for sub in ("Meta", "Instagram", "Meta Exports", "Instagram Exports", "instagram", "meta"):
        sd = root / sub
        if sd.is_dir():
            candidate_dirs.append(sd)
    for d in candidate_dirs:
        try:
            for p in d.iterdir():
                if p.is_file() and _looks_like_ig_zip(p.name):
                    out.append(p)
                elif p.is_dir() and _looks_like_ig_folder(p.name):
                    # import_path handles folders too — it just finds the
                    # `followers_and_following` subdir and ingests from there.
                    out.append(p)
        except (OSError, PermissionError) as e:
            log.warning("Scan of %s failed: %s", d, e)
    # Dedup in case the same path is reachable from multiple candidate dirs.
    seen_paths: set[str] = set()
    deduped: list[Path] = []
    skiplist = _load_skiplist()
    skipped_count = 0
    for p in out:
        s = str(p.resolve())
        if s in skiplist:
            skipped_count += 1
            continue
        if s not in seen_paths:
            seen_paths.add(s)
            deduped.append(p)
    if skipped_count:
        log.info("Skipped %d export(s) listed in import_skiplist.txt", skipped_count)
    # Sort by parsed export timestamp (from folder/zip name) so imports
    # happen in chronological order. Ensures snapshot IDs increase
    # alongside taken_at, which makes the timeline easier to reason
    # about visually. Filesystem iterdir() returns paths in arbitrary
    # order — for `meta-2026-May-X` and `meta-2026-Mar-X` it sorts
    # alphabetically, which puts March AFTER May. The cumulative
    # diff machinery already orders by taken_at independently, so this
    # is purely cosmetic for IDs — but a useful cleanliness fix when
    # browsing snapshot history. Files whose name doesn't parse get
    # sorted by mtime as a fallback (oldest first).
    deduped.sort(key=_export_sort_key)
    return deduped


_MONTH_ABBRV = {
    "Jan": 1, "Feb": 2, "Mar": 3, "Apr": 4, "May": 5, "Jun": 6,
    "Jul": 7, "Aug": 8, "Sep": 9, "Oct": 10, "Nov": 11, "Dec": 12,
}

def _export_sort_key(p: Path) -> tuple[int, str]:
    """Sort key for export folders/zips: chronological by taken-at
    parsed from the filename. `meta-2026-May-05-09-40-50` →
    (1, '2026-05-05T09:40:50'). Falls back to file mtime for names
    that don't match the convention. Tuple's first element groups
    parseable names AHEAD of fallback names within the sort, so
    well-named files dominate the order."""
    import re as _re
    m = _re.match(r"meta-(\d{4})-([A-Z][a-z]{2})-(\d{2})-(\d{2})-(\d{2})-(\d{2})", p.name)
    if m:
        year, month_abbr, day, hh, mm, ss = m.groups()
        mn = _MONTH_ABBRV.get(month_abbr, 0)
        return (0, f"{year}-{mn:02d}-{day}T{hh}:{mm}:{ss}")
    try:
        return (1, str(int(p.stat().st_mtime)))
    except OSError:
        return (1, p.name)


def _file_key(p: Path) -> tuple[str, int, int]:
    """Identity tuple we use to decide if a path is 'the same' as one we've
    already processed. (path, mtime, size) — survives Drive re-syncs that
    re-upload the same content under the same path. For folders we use the
    inode mtime, which Drive bumps when contents change."""
    st = p.stat()
    return (str(p), int(st.st_mtime), int(st.st_size))


def _is_drive_placeholder(p: Path) -> bool:
    """A Drive 'stream files' placeholder is a stub the desktop app shows
    before the actual content has streamed down. For zip files this manifests
    as a tiny file (<1KB). Folders don't have placeholder behavior at the
    folder level — their entries materialize as you list them — so we only
    apply the check to files."""
    if not p.is_file():
        return False
    try:
        return p.stat().st_size < 1024
    except OSError:
        return True


def _find_ff_dir_via_subprocess(p: Path, timeout_s: int = 30) -> Path | None:
    """Locate the followers_and_following dir using `/usr/bin/find` rather
    than Python's rglob. Drive Desktop's File Provider sometimes ghosts
    rglob results in the long-running server process — even on a
    freshly-copied /tmp tree the rglob can return empty when the
    canonical filesystem clearly contains the directory. find walks
    via standard syscalls and reliably locates it."""
    try:
        r = subprocess.run(
            ["/usr/bin/find", str(p), "-type", "d", "-name", "followers_and_following"],
            capture_output=True,
            timeout=timeout_s,
            text=True,
        )
        if r.returncode != 0:
            return None
        lines = [l.strip() for l in r.stdout.splitlines() if l.strip()]
        if not lines:
            return None
        # Prefer the deepest match (matches the May 2026+ nested layout
        # under instagram-USER-DATE/connections/) over any shallow
        # ghost the OS might surface.
        lines.sort(key=lambda s: s.count("/"), reverse=True)
        return Path(lines[0])
    except (subprocess.TimeoutExpired, OSError):
        return None


def _list_files_via_subprocess(p: Path, timeout_s: int = 30) -> list[str]:
    """List regular files under `p` via `/usr/bin/find` (avoids Python's
    iterdir/scandir, which EDEADLK on Drive placeholder folders in this
    long-running process). Returns absolute path strings; [] on failure."""
    try:
        r = subprocess.run(
            ["/usr/bin/find", str(p), "-type", "f"],
            capture_output=True,
            timeout=timeout_s,
            text=True,
        )
        if r.returncode != 0:
            return []
        return [l.strip() for l in r.stdout.splitlines() if l.strip()]
    except (subprocess.TimeoutExpired, OSError):
        return []


def _hydrate_via_read(
    meta_dir: Path,
    per_file_timeout_s: float = 4.0,
    max_files: int = 64,
    overall_budget_s: float = 45.0,
) -> dict:
    """Best-effort nudge to make Google Drive / the macOS File Provider
    hydrate the online-only placeholder files under `meta_dir` BEFORE we
    try to /bin/cp them. Drive hydrates a placeholder when its content is
    read, so we open each file and read a single byte.

    The 1-byte read runs in a child process (`/bin/dd … bs=1 count=1`)
    rather than in-process, for two reasons: (a) subprocess.run(timeout=…)
    gives a clean per-file timeout with no leaked blocked threads if a read
    hangs mid-fetch, and (b) a fresh process uses the syscall path that
    already reliably sidesteps the File-Provider state that EDEADLKs our
    long-running server (the same reason the /bin/cp and /bin/ls rescues
    use subprocesses — an in-process open() here would itself likely
    EDEADLK rather than hydrate). Hydration is a filesystem-level state
    change, so a byte read from any process benefits the parent's
    subsequent cp.

    Returns {"attempted": int, "read": int}. Never raises.

    NOTE: whether this actually un-sticks a placeholder on a given
    macOS/Drive build was not verified empirically (that would require
    reading live Drive placeholders, which hydrates them). It is a
    harmless best-effort that runs ahead of the existing cp fallback — if
    it doesn't help, the cp path behaves exactly as before.
    """
    files = _list_files_via_subprocess(meta_dir)
    attempted = read_ok = 0
    start = time.monotonic()
    for f in files[:max_files]:
        if time.monotonic() - start > overall_budget_s:
            break
        attempted += 1
        try:
            r = subprocess.run(
                ["/bin/dd", f"if={f}", "bs=1", "count=1"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=per_file_timeout_s,
                check=False,
            )
            if r.returncode == 0:
                read_ok += 1
        except (subprocess.TimeoutExpired, OSError):
            continue
    return {"attempted": attempted, "read": read_ok}


def _ingest_via_subprocess(meta_dir: Path, timeout_s: int = 180) -> dict | None:
    """Last-resort import path when the in-process attempt hit EDEADLK.

    Drive Desktop's File Provider repeatedly returns EDEADLK to this
    long-running FastAPI server process for both directory listing
    (rglob/iterdir) AND raw file reads (json.load) on freshly-synced
    folders, even though the same operations succeed from a fresh
    standalone Python process. We can't unstick that state from
    Python — but `/bin/cp -R` operates through different syscalls
    that aren't affected by whatever's poisoned in our process. So:
    copy the meta-folder to local /tmp via subprocess, then run the
    in-process import on the local copy (where there's no Drive
    File Provider involvement at all). Slower (a few-MB copy per
    stuck folder) but reliable.

    Returns the {imports:[…], skipped:[…]} dict on success or None.
    """
    import sys
    import json as _json
    import tempfile
    import shutil

    tmp_root = Path(tempfile.mkdtemp(prefix="ig_drive_rescue_"))
    try:
        # Force-hydrate the placeholder contents by reading a byte from
        # each file first — Drive hydrates on read, so this pulls content
        # local before /bin/cp tries to copy it (best-effort; if it
        # doesn't help, cp behaves exactly as before). See _hydrate_via_read.
        hydration = _hydrate_via_read(meta_dir)
        if hydration["attempted"]:
            log.info(
                f"[watcher] hydrate nudge for {meta_dir.name}: "
                f"read {hydration['read']}/{hydration['attempted']} file(s) "
                f"before cp"
            )
        local_copy = tmp_root / meta_dir.name
        try:
            r = subprocess.run(
                ["/bin/cp", "-R", str(meta_dir), str(local_copy)],
                capture_output=True,
                timeout=timeout_s,
                text=True,
            )
        except subprocess.TimeoutExpired:
            log.warning(f"[watcher] cp -R timed out for {meta_dir.name}")
            return None
        if r.returncode != 0:
            # Most common: kernel returns EDEADLK to /bin/cp's
            # fcopyfile too. That's the genuinely-stuck case — Drive
            # Desktop has the file open in some inconsistent state
            # this process can't get around. Will retry next scan.
            log.warning(f"[watcher] cp -R failed for {meta_dir.name}: rc={r.returncode} stderr={r.stderr[:200]}")
            return None
        if not local_copy.is_dir():
            return None
        # Locate followers_and_following in the local copy WITHOUT
        # using Python's rglob — that's the operation that ghosts in
        # this long-running server process, even when the directory
        # plainly exists on disk. /usr/bin/find walks via the standard
        # syscalls and finds the canonical path. We then pass that
        # ff_dir directly to _ingest_one, which only uses glob (works)
        # and named-file reads (work) — no rglob anywhere.
        ff = _find_ff_dir_via_subprocess(local_copy, timeout_s=30)
        if ff is None or not ff.is_dir():
            log.warning(f"[watcher] /tmp-copy: subprocess find didn't locate ff_dir under {local_copy}")
            return None
        from .ingest import _ingest_one, _label_from_export_dir, _label_from_ff_mtime, _label_from_path, SkippedImport
        from .db import connect
        from .config import DB_PATH
        label = (
            _label_from_export_dir(ff)
            or _label_from_ff_mtime(ff)
            or _label_from_path(meta_dir)
            or "snapshot"
        )
        conn = connect(DB_PATH)
        try:
            res = _ingest_one(conn, ff, label, str(meta_dir))
            if isinstance(res, SkippedImport):
                return {"imports": [], "skipped": [
                    {"reason": res.reason, "label": res.label, "message": res.message}
                ]}
            return {"imports": [
                {"snapshot_id": res.snapshot_id, "label": res.label, "counts": res.counts}
            ], "skipped": []}
        finally:
            conn.close()
    except OSError as e:
        log.warning(f"[watcher] /tmp-copy ingest failed for {meta_dir.name}: errno={e.errno} {e}")
        return None
    except ValueError as e:
        # import_path raises ValueError when rglob can't locate
        # followers_and_following inside the local copy (same Drive
        # Desktop ghosting can persist into the in-process rglob even
        # though /bin/cp got the bytes onto local disk). Catch and
        # return None so the caller defers rather than crashes.
        log.warning(f"[watcher] /tmp-copy import_path failed for {meta_dir.name}: {e}")
        return None
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)


# Skip reasons that PROVE ingest fully read the export (so the dir is not
# Drive-stuck): a real snapshot exists already (duplicate) or a historical
# gap was filled (backfilled). A missing_files / placeholder_partial skip
# does NOT qualify — those are the partial/placeholder signature and must
# keep the stuck counter climbing toward quarantine.
_RESOLVED_SKIP_REASONS = {"duplicate", "backfilled"}


def _resolved_not_stuck(run) -> bool:
    """True if `run` proves the meta-dir is readable (not Drive-stuck)."""
    if run.imports:
        return True
    return any(getattr(s, "reason", None) in _RESOLVED_SKIP_REASONS for s in run.skipped)


def _record_stuck_audit(conn, p: Path, attempts: int, *, audit=None) -> None:
    """Write one durable `drive_stuck` audit row (best-effort). Surfaced via
    /api/audit-log in the Home activity log and countable via
    count_stuck_exports(). Never raises."""
    audit = audit or audit_mod
    if conn is None:
        return
    try:
        audit.log(
            conn,
            "drive_stuck",
            target=str(p),
            ok=False,
            attempts=attempts,
            name=p.name,
            message="Export stuck in Drive — open Drive to hydrate",
        )
    except Exception:
        pass


def _handle_stuck_meta_dir(conn, p: Path, *, audit=None) -> dict:
    """Bookkeeping for a meta-dir whose Drive rescue failed this scan.
    Bumps the persisted per-dir stuck counter; once it reaches
    _MAX_DEFERRED_RETRIES the dir is quarantined — appended to the skiplist
    with a _STUCK_SKIP_MARKER comment AND recorded as a `drive_stuck` audit
    row so the Home import card can surface it ("N exports stuck in Drive —
    open Drive to hydrate") instead of the watcher log-spamming the same
    failure every scan. Returns the detail dict for the scan response.
    Never raises."""
    audit = audit or audit_mod
    _ensure_stuck_loaded()
    key = str(p)
    n = _DEFERRED_RETRY_COUNTS.get(key, 0) + 1
    _DEFERRED_RETRY_COUNTS[key] = n
    _save_stuck_counts()
    if n >= _MAX_DEFERRED_RETRIES:
        _append_to_skiplist(
            p,
            comment=(
                f"drive-stuck: still not hydrated after {n} scans — open "
                f"Drive to hydrate, then delete this line to retry"
            ),
        )
        _record_stuck_audit(conn, p, n, audit=audit)
        _DEFERRED_RETRY_COUNTS.pop(key, None)
        _save_stuck_counts()
        _DEFERRED_PATHS.discard(key)
        log.warning(
            f"[watcher] {p.name}: stuck in Drive after {n} scans — "
            f"quarantined to skiplist and surfaced to the Home card. Open "
            f"Drive to hydrate it, then delete its line in "
            f"data/import_skiplist.txt to retry."
        )
        return {
            "file": p.name,
            "outcome": "stuck_in_drive",
            "message": (
                f"Stuck in Drive sync after {n} attempts — open Drive to "
                f"hydrate this export. Auto-added to import_skiplist.txt so it "
                f"stops retrying; delete that line to retry once hydrated."
            ),
        }
    _DEFERRED_PATHS.add(key)
    return {
        "file": p.name,
        "outcome": "deferred",
        "message": (
            f"Drive hasn't hydrated this export yet (attempt "
            f"{n}/{_MAX_DEFERRED_RETRIES}). Will retry next scan."
        ),
    }


def _rescue_stuck_dir(conn, p: Path, *, rescue=None):
    """Run the last-resort rescue for a meta-dir that hit a Drive deadlock
    in-process, then translate the outcome. Returns (ImportRun, None) when
    the rescue produced a result, or (None, detail_dict) when it failed
    (detail carries the deferred/stuck_in_drive outcome from
    _handle_stuck_meta_dir). `rescue` is injectable so tests can drive the
    quarantine + audit bookkeeping with a fake that simulates repeated
    failure — no real Drive/DB access needed."""
    rescue = rescue or _ingest_via_subprocess
    child_result = rescue(p)
    if child_result is not None:
        # Translate the child's JSON status into synthetic ImportResult /
        # SkippedImport-shaped objects so the caller's per-row logic
        # (zero-followers warning, skip classification) applies unchanged.
        from .ingest import ImportResult as _IR, SkippedImport as _SI, ImportRun as _IRun
        imps = [
            _IR(snapshot_id=i["snapshot_id"], label=i["label"], counts=i.get("counts") or {}, missing_files=[])
            for i in child_result.get("imports", [])
        ]
        skps = [
            _SI(reason=s.get("reason", "skipped"), label=s.get("label", ""), message=s.get("message", ""))
            for s in child_result.get("skipped", [])
        ]
        return _IRun(imports=imps, skipped=skps), None
    return None, _handle_stuck_meta_dir(conn, p)


def _materialize_drive_folder(p: Path, timeout_s: int = 30) -> bool:
    """Force Google Drive Desktop to materialize a folder's contents by
    listing the tree via subprocess. The File Provider returns
    EDEADLK to Python's iterdir/scandir on freshly-synced placeholder
    folders, but the same listing via /bin/ls (different syscall path,
    different VFS context) reliably forces the placeholder to download.
    After this primer call returns, Python's iter primitives stop
    deadlocking. Used as a one-shot pre-warm before retrying an
    import that hit EDEADLK."""
    try:
        subprocess.run(
            ["/bin/ls", "-laR", str(p)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout_s,
            check=False,
        )
        return True
    except (subprocess.TimeoutExpired, OSError):
        return False


# Drive Desktop placeholder sentinel: an unmaterialized folder reports
# nlink=65535 (max u16) and a size of exactly 2097120 in its dirent
# stat. Python's iterdir/scandir on such a folder triggers EDEADLK
# while Drive's File Provider tries to download the contents. Detect
# the sentinel up-front so we can skip these folders without
# triggering the deadlock at all — they'll show up in a later scan
# once Drive has finished syncing.
_PLACEHOLDER_NLINK = 65535
_PLACEHOLDER_SIZE = 2097120


def _looks_like_drive_placeholder_dir(d: Path) -> bool:
    try:
        st = d.stat()
    except OSError:
        return False
    return st.st_nlink == _PLACEHOLDER_NLINK and st.st_size == _PLACEHOLDER_SIZE


def _has_unmaterialized_subdir(p: Path, max_depth: int = 3) -> bool:
    """Walk up to max_depth levels and return True if any subdirectory
    shows the Drive Desktop placeholder sentinel. Stops at the first
    hit. Bails on any OSError as 'unknown' (treat as not-placeholder
    so import gets attempted; the EDEADLK retry path catches actual
    deadlocks)."""
    if _looks_like_drive_placeholder_dir(p):
        return True
    if max_depth <= 0:
        return False
    try:
        children = list(p.iterdir())
    except OSError:
        # Listing the parent itself failed — let the import path's
        # error handling deal with it instead of silently skipping.
        return False
    for child in children:
        try:
            if not child.is_dir():
                continue
        except OSError:
            continue
        if _has_unmaterialized_subdir(child, max_depth - 1):
            return True
    return False


def _import_one(zip_path: Path) -> None:
    log.info("Auto-importing %s", zip_path.name)
    conn = None
    try:
        conn = connect(DB_PATH)
        run = import_path(conn, zip_path)
        for r in run.imports:
            log.info("  + #%d %s (F=%d G=%d)", r.snapshot_id, r.label,
                     r.counts.get("followers", 0), r.counts.get("following", 0))
        for s in run.skipped:
            log.info("  [%s] %s — %s", s.reason, s.label, s.message[:120])
    except Exception as e:
        log.error("Import failed for %s: %s", zip_path, e)
    finally:
        if conn is not None:
            conn.close()


def _load_fingerprints() -> dict[str, tuple[float | None, int | None]]:
    """Map of source_path → (mtime, size) captured at import time. Same
    semantic both the polling loop and the manual scan_once use to decide
    whether a path-matching file should be re-processed."""
    out: dict[str, tuple[float | None, int | None]] = {}
    conn = None
    try:
        conn = connect(DB_PATH)
        for r in conn.execute(
            "SELECT source_path, source_mtime, source_size FROM snapshots "
            "WHERE source_path IS NOT NULL AND source_path != ''"
        ).fetchall():
            out[str(r["source_path"])] = (r["source_mtime"], r["source_size"])
    except Exception as e:
        log.warning("Failed to read previously-imported fingerprints: %s", e)
    finally:
        if conn is not None:
            conn.close()
    return out


def _file_unchanged_since_import(p: Path, prev: tuple[float | None, int | None]) -> bool:
    """True iff the file at p still has the size + mtime we recorded when
    we imported it. Fingerprint mismatch (or stat failure) means re-process."""
    prev_mtime, prev_size = prev
    if prev_mtime is None and prev_size is None:
        # Legacy row with no fingerprint — trust path-only equality.
        return True
    try:
        st = p.stat()
    except OSError:
        return False
    if prev_size is not None and int(st.st_size) != int(prev_size):
        return False
    if prev_mtime is not None and abs(float(st.st_mtime) - float(prev_mtime)) > 1.0:
        return False
    return True


def _watcher_loop(root: Path) -> None:
    log.info("Watcher started on %s (polling every %ds)", root, _POLL_INTERVAL_S)

    while True:
        try:
            current = _scan(root)
            fingerprints = _load_fingerprints()
            for p in current:
                path_str = str(p)
                if path_str not in _RECENT_ERROR_PATHS:
                    prev = fingerprints.get(path_str)
                    if prev is not None and _file_unchanged_since_import(p, prev):
                        continue
                if _is_drive_placeholder(p):
                    log.debug("Skipping %s (Drive placeholder, content not synced yet)", p.name)
                    _RECENT_ERROR_PATHS.add(path_str)
                    continue
                _import_one(p)
                # _import_one logs internally; we don't have a clean status
                # back here, so leave _RECENT_ERROR_PATHS management to the
                # manual-scan path which has finer-grained outcomes.
        except Exception as e:
            log.error("Watcher iteration failed: %s", e)
        time.sleep(_POLL_INTERVAL_S)


_WATCH_FOLDER_OVERRIDE_FILE = _DATA_DIR / "watcher_folder_override.txt"


def _read_watch_folder_override() -> str:
    try:
        return _WATCH_FOLDER_OVERRIDE_FILE.read_text().strip()
    except (FileNotFoundError, OSError):
        return ""


def set_watch_folder_override(path: str) -> None:
    """Persist a runtime override for the watch folder. Empty string clears
    the override (falls back to IG_WATCH_FOLDER env var)."""
    _WATCH_FOLDER_OVERRIDE_FILE.parent.mkdir(parents=True, exist_ok=True)
    if not path.strip():
        try:
            _WATCH_FOLDER_OVERRIDE_FILE.unlink()
        except FileNotFoundError:
            pass
    else:
        _WATCH_FOLDER_OVERRIDE_FILE.write_text(path.strip())


def get_watch_folder() -> Path | None:
    """Resolve the watch folder. Precedence:
      1. Runtime override (data/watcher_folder_override.txt) — set via
         the home page's watch-folder field. Lets the user retarget at
         e.g. ~/Downloads without touching the launchd plist.
      2. IG_WATCH_FOLDER env var (the legacy plist-driven path).
    Returns None if neither resolves to an existing directory."""
    raw = _read_watch_folder_override() or os.environ.get("IG_WATCH_FOLDER", "").strip()
    if not raw:
        return None
    p = Path(raw).expanduser().resolve()
    if not p.exists() or not p.is_dir():
        return None
    return p


# Disable flag: when this file exists, the auto-import scan short-
# circuits and returns a quick no-op. The user toggles this via
# /api/watcher when Drive Desktop's File Provider is too unreliable
# (placeholder ghosts, EDEADLK on copies) and they prefer to drag-
# drop zips manually instead. Manual /api/import + the home page's
# "Pick zip file" button stay fully functional regardless of state.
_WATCHER_DISABLED_FILE = _DATA_DIR / "watcher_disabled"


def is_watcher_enabled() -> bool:
    return not _WATCHER_DISABLED_FILE.exists()


def set_watcher_enabled(enabled: bool) -> None:
    _WATCHER_DISABLED_FILE.parent.mkdir(parents=True, exist_ok=True)
    if enabled:
        try:
            _WATCHER_DISABLED_FILE.unlink()
        except FileNotFoundError:
            pass
    else:
        _WATCHER_DISABLED_FILE.touch()


def scan_once(force: bool = False) -> dict:
    """Run a single scan-and-import pass synchronously. Used by the manual
    'Scan Drive folder' button on the home page so the user can trigger an
    import on demand without paying for background polling. Serialized via
    _SCAN_LOCK so concurrent invocations can't race on the duplicate guard.

    `force=True` bypasses the path-fingerprint dedup so EVERY file gets
    re-extracted and re-evaluated by ingest's content-hash dedup. Slower
    but catches files that the fingerprint check incorrectly skipped
    (e.g. Drive returned cached bytes that didn't actually match the
    current on-disk file)."""
    if not is_watcher_enabled():
        # Auto-import disabled by user (manual drag-drop mode). Return
        # a quick no-op shape that mirrors the success response so
        # callers (extension's scheduled poll, the home page's Scan
        # button) don't trip on missing keys. Skip the audit log
        # write at the call site by setting `disabled: True` — keeps
        # the activity log clean instead of stamping a "scan" row
        # every minute that the polling extension fires.
        return {
            "ok": True,
            "disabled": True,
            "watch_folder": str(get_watch_folder()) if get_watch_folder() else None,
            "message": "Auto-import is off. Drag-drop zips into the home page or use /api/import.",
            "scanned": 0,
            "imported": 0,
            "skipped": 0,
            "already_seen": 0,
            "deferred": 0,
            # Stuck exports persist even while auto-import is off, so keep
            # surfacing the count for the Home import card.
            "stuck": count_stuck_exports(),
            "details": [],
        }
    if not _SCAN_LOCK.acquire(blocking=False):
        return {
            "ok": False,
            "watch_folder": str(get_watch_folder()) if get_watch_folder() else None,
            "message": "A scan is already running — wait for it to finish.",
            "scanned": 0,
            "imported": 0,
            "skipped": 0,
        }
    try:
        return _scan_once_locked(force=force)
    finally:
        _SCAN_LOCK.release()


def _scan_once_locked(force: bool = False) -> dict:
    root = get_watch_folder()
    if root is None:
        return {
            "ok": False,
            "watch_folder": None,
            "message": (
                "No watch folder configured. Set IG_WATCH_FOLDER to your Drive "
                "path (or the Meta-exports subfolder inside it) and restart."
            ),
            "scanned": 0,
            "imported": 0,
            "skipped": 0,
        }
    files = _scan(root)

    # Build the dedup map: path → (mtime, size) recorded at the import time
    # of any prior successful snapshot. We skip a file ONLY when the path
    # matches AND the current file's fingerprint matches the stored one.
    # If the file changed (most common cause: Drive finished syncing a
    # placeholder we already partial-imported), we re-process — which lets
    # ingest's content_hash dedup either spot a real duplicate or land
    # the corrected snapshot data.
    #
    # Legacy snapshots (imported before source_mtime/source_size existed)
    # have NULL fingerprints; for those we keep the old path-only behaviour
    # to avoid spuriously re-processing every file on first scan after the
    # column upgrade.
    fingerprints: dict[str, tuple[float | None, int | None]] = {}
    conn0 = None
    try:
        conn0 = connect(DB_PATH)
        for r in conn0.execute(
            "SELECT source_path, source_mtime, source_size FROM snapshots "
            "WHERE source_path IS NOT NULL AND source_path != ''"
        ).fetchall():
            fingerprints[str(r["source_path"])] = (r["source_mtime"], r["source_size"])
    finally:
        if conn0 is not None:
            conn0.close()

    def can_skip(p: Path) -> bool:
        # Force mode: never skip. Every file gets re-extracted and the
        # ingest content-hash dedup decides what's a real duplicate.
        if force:
            return False
        path_str = str(p)
        # Force-retry paths that errored earlier in this process's lifetime.
        if path_str in _RECENT_ERROR_PATHS:
            return False
        # Partial-import skip: if a previous scan saw this path with the
        # same mtime+size and skipped because critical files were missing,
        # don't retry until the file actually changes (Drive finishing
        # the sync grows the file → mtime+size change → entry stale →
        # retry runs naturally).
        partial = _PARTIAL_SKIP_PATHS.get(path_str)
        if partial is not None:
            try:
                st = p.stat()
                if (abs(float(st.st_mtime) - partial[0]) <= 1.0
                        and int(st.st_size) == partial[1]):
                    return True
            except OSError:
                # If we can't stat, treat as unchanged — be conservative
                # rather than burn cycles re-running ingest on a flaky path.
                return True
            # File grew or mtime changed → drop the stale entry so it can
            # be retried this scan.
            _PARTIAL_SKIP_PATHS.pop(path_str, None)
        prev = fingerprints.get(path_str)
        if prev is None:
            return False
        prev_mtime, prev_size = prev
        # Legacy row with no fingerprint recorded — fall back to path-only
        # skip so we don't re-import every file after upgrading.
        if prev_mtime is None and prev_size is None:
            return True
        try:
            st = p.stat()
        except OSError:
            return False
        # Size is the strong signal (Drive grows the file as it syncs).
        # mtime can lie on some networked filesystems, so we only trust it
        # when size hasn't changed.
        if prev_size is not None and int(st.st_size) != int(prev_size):
            return False
        if prev_mtime is not None and abs(float(st.st_mtime) - float(prev_mtime)) > 1.0:
            return False
        return True

    imported = skipped = already = 0
    details: list[dict] = []
    for p in files:
        if can_skip(p):
            already += 1
            continue
        if _is_drive_placeholder(p):
            details.append({"file": p.name, "outcome": "placeholder",
                            "message": "Drive hasn't synced this file's content yet"})
            _RECENT_ERROR_PATHS.add(str(p))
            continue
        # Pre-warm: if any subdir under p still shows the Drive
        # Desktop placeholder sentinel (nlink=65535 + size=2097120),
        # the File Provider hasn't finished streaming. We don't defer
        # outright — the sentinel can be present even when the inner
        # files are accessible — but we DO kick Drive with a /bin/ls
        # so by the time we get to the import attempt the placeholder
        # has had a head-start downloading. Cheap insurance against
        # the EDEADLK that would otherwise abort the import below.
        if p.is_dir() and _has_unmaterialized_subdir(p):
            _materialize_drive_folder(p, timeout_s=10)
        conn = None
        try:
            conn = connect(DB_PATH)
            run = None
            stuck_detail: dict | None = None
            # Errno 11 (EDEADLK) is a Drive Desktop / File Provider
            # contention quirk inside the long-running server process.
            # The same code from a FRESH Python process reads the folder
            # fine — verified by spawning standalone scripts that import
            # these exact paths cleanly while the server was simultaneously
            # hitting EDEADLK on them. The FastAPI/uvicorn worker has cached
            # scandir state poisoned by Drive's File Provider that no
            # in-process workaround could clear. The escape hatch:
            # _rescue_stuck_dir first nudges the placeholders to hydrate
            # (byte read) then re-imports from a /tmp copy via child
            # processes. Only invoked when the in-process attempt actually
            # deadlocked; if even the rescue can't read the folder it
            # returns a defer/quarantine detail instead of a result.
            try:
                run = import_path(conn, p)
            except OSError as e0:
                if getattr(e0, "errno", None) != 11 or not p.is_dir():
                    raise
                log.warning(f"[watcher] EDEADLK on {p.name} — hydrate + /tmp-copy rescue")
                run, stuck_detail = _rescue_stuck_dir(conn, p)
            except ValueError as e0:
                # rglob inside import_path can ghost on Drive Desktop
                # placeholders even after they've nominally materialized:
                # the followers_and_following dir exists on disk (subprocess
                # `find` locates it) but Python's rglob returns empty. Same
                # root cause as EDEADLK above; same rescue.
                msg = str(e0)
                if "followers_and_following" not in msg or not p.is_dir():
                    raise
                log.warning(f"[watcher] {p.name}: rglob ghosted ff_dir — hydrate + /tmp-copy rescue")
                run, stuck_detail = _rescue_stuck_dir(conn, p)
            if stuck_detail is not None:
                # Rescue couldn't get the data this scan → deferred (will
                # retry) or quarantined (surfaced + skiplisted). Record it
                # and move on; nothing more to do for this dir this cycle.
                details.append(stuck_detail)
                continue
            if run is None:
                # import_path returned nothing without raising (shouldn't
                # happen). Treat as a transient error and retry next scan.
                details.append({"file": p.name, "outcome": "error",
                                "message": "import returned no result"})
                _RECENT_ERROR_PATHS.add(str(p))
                continue
            had_real_import = False
            for r in run.imports:
                imported += 1
                had_real_import = True
                # Treat "all-zeroes" imports as suspicious — a 0-followers
                # 0-following snapshot is almost always a partial-sync that
                # parsed to empty JSONs. Force-retry next scan.
                counts = r.counts or {}
                if (counts.get("followers", 0) + counts.get("following", 0)) == 0:
                    _RECENT_ERROR_PATHS.add(str(p))
                    details.append({
                        "file": p.name,
                        "outcome": "imported",
                        "snapshot_id": r.snapshot_id,
                        "label": r.label,
                        "warning": "Imported with 0 followers + 0 following — likely partial sync; will retry next scan.",
                    })
                else:
                    details.append({"file": p.name, "outcome": "imported",
                                    "snapshot_id": r.snapshot_id, "label": r.label})
            for s in run.skipped:
                skipped += 1
                details.append({"file": p.name, "outcome": s.reason,
                                "label": s.label, "message": s.message[:200]})
                # Record the path's current mtime+size so we don't re-run
                # ingest on the same partial export every scan. If Drive
                # later grows the file, the fingerprint mismatches and
                # the next scan retries automatically.
                if s.reason == "missing_files":
                    try:
                        st = p.stat()
                        _PARTIAL_SKIP_PATHS[str(p)] = (float(st.st_mtime), int(st.st_size))
                    except OSError:
                        pass
            # Clear stuck/error state only when the dir is proven NOT stuck:
            # a real snapshot landed, or ingest fully read + classified the
            # export (duplicate/backfilled). A lone missing_files skip does
            # NOT clear it — that's a partial/placeholder read, and clearing
            # would let a genuinely-stuck dir dodge the quarantine counter
            # forever (the original "spam every cycle" bug).
            if had_real_import or _resolved_not_stuck(run):
                _RECENT_ERROR_PATHS.discard(str(p))
                _DEFERRED_PATHS.discard(str(p))
                _clear_stuck(str(p))
        except OSError as e:
            # EDEADLK is now handled inside the inner try (via
            # _rescue_stuck_dir, which defers/quarantines), so anything
            # reaching here is an unexpected OS error worth surfacing.
            details.append({"file": p.name, "outcome": "error", "message": str(e)})
            _RECENT_ERROR_PATHS.add(str(p))
        except Exception as e:
            msg = str(e)
            details.append({"file": p.name, "outcome": "error", "message": msg})
            # Permanent-skip files that aren't actually IG exports
            # (drive-download-*.zip from Drive sometimes match the
            # naming pattern but contain unrelated stuff). Add the
            # path to import_skiplist.txt so future scans don't
            # keep retrying — content-based exclusion via filename
            # alone isn't possible, so we let the first import
            # attempt classify it.
            if "Could not find an Instagram 'followers_and_following'" in msg:
                _append_to_skiplist(p)
                # Replace the error outcome with a clearer one for
                # the user to read in the UI.
                details[-1] = {
                    "file": p.name,
                    "outcome": "not_an_ig_export",
                    "message": "Zip didn't contain a followers_and_following folder. Auto-skiplisted so it won't retry.",
                }
            else:
                _RECENT_ERROR_PATHS.add(str(p))
        finally:
            if conn is not None:
                conn.close()
    deferred_count = sum(1 for d in details if d.get("outcome") == "deferred")
    return {
        "ok": True,
        "watch_folder": str(root),
        "scanned": len(files),
        "already_seen": already,  # quick path-based dedup hits, no work done
        "imported": imported,
        "skipped": skipped,
        "deferred": deferred_count,  # Drive-sync-locked files, will retry next scan
        # Exports quarantined as stuck-in-Drive (persisted; the Home import
        # card can show "N exports stuck in Drive — open Drive to hydrate").
        # Counts ones quarantined on earlier scans too, so the number is
        # stable across no-op scans, not just the scan that quarantined them.
        "stuck": count_stuck_exports(),
        "details": details,
    }


def start_watcher_thread() -> threading.Thread | None:
    """If IG_WATCH_FOLDER is set AND IG_WATCH_POLL is truthy, start a daemon
    thread that auto-imports new IG zips dropped there.

    Disabled by default — the manual 'Scan Drive folder' button is cheaper
    if your watch folder is the whole Drive root (slow to enumerate).
    Enable polling only when you've narrowed IG_WATCH_FOLDER to a subfolder
    where rglob is fast."""
    if not os.environ.get("IG_WATCH_POLL"):
        return None
    root = get_watch_folder()
    if root is None:
        log.info("IG_WATCH_POLL set but IG_WATCH_FOLDER is missing/invalid; not polling")
        return None
    t = threading.Thread(target=_watcher_loop, args=(root,), daemon=True, name="ig-watcher")
    t.start()
    return t
