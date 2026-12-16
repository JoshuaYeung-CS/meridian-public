"""FastAPI server. Tiny request handlers; all logic lives in the modules above."""

from __future__ import annotations

import logging
import shutil
import sqlite3
import tempfile
from pathlib import Path

from fastapi import Body, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

# Optional Brotli middleware. Falls back to gzip when not installed
# (so old deploys without `brotli-asgi` keep working). When present it
# advertises br + gzip to clients via Content-Encoding negotiation —
# clients pick whichever they support. Modern Safari/WKWebView do br,
# the Chrome extension fetches do gzip. Both still work.
try:
    from brotli_asgi import BrotliMiddleware
    _HAS_BROTLI = True
except ImportError:
    BrotliMiddleware = None  # type: ignore
    _HAS_BROTLI = False

from . import alerts as alerts_mod
from . import audit as audit_mod
from . import backup as backup_mod
from . import diffs as diffs_mod
from . import dt_util
from . import filtering as filtering_mod
from . import followup as followup_mod
from . import ingest as ingest_mod
from . import logging_setup
from . import queries as q
from . import routes_followup
from . import tags as tags_mod
from . import watcher as watcher_mod
from .config import DATA_DIR, DB_PATH, STATIC_DIR
from .deps import db_conn
from .parsers import normalize_account_input

log = logging.getLogger(__name__)
logging_setup.configure_logging()

app = FastAPI(title="Instagram Tracker", version="1.0.0")

# L2: process-start marker for /api/health's `uptime_seconds`. Monotonic,
# not wall-clock — immune to NTP/clock adjustments, consistent with every
# other duration measurement in this file (_calib_time.monotonic() etc.).
# Captured at module-import time, which is effectively process start for
# this single-process app (uvicorn imports server.py once at boot).
import time as _boot_clock
_PROCESS_START_MONOTONIC = _boot_clock.monotonic()

# CORS allowlist for the companion browser extension. The local UI lives at
# 127.0.0.1 and is same-origin (no CORS needed), but the extension's content
# scripts run on instagram.com / accountscenter.instagram.com etc., so they
# need explicit permission to call this server. Only extension-origin schemes
# and the local UI itself are allowed — no wildcard for the open web.
app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=r"^(chrome-extension|moz-extension|safari-web-extension)://.*$",
    allow_credentials=False,
    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type"],
)


# Slow-request log: any request over a second gets a timestamped line with
# its true duration. Uvicorn's access log records neither timestamps nor
# durations, which made "a lookup silently took 60s" invisible until a
# client timed out — this is the flight recorder for that class of bug.
@app.middleware("http")
async def _slow_request_logger(request, call_next):
    import time as _t
    t0 = _t.time()
    response = await call_next(request)
    took = _t.time() - t0
    if took >= 1.0:
        log.warning(f"[{_hms()}] SLOW {request.method} {request.url.path} took {took:.1f}s")
    return response
# Compression of large JSON payloads. /api/lists is the biggest at
# ~3.4 MB uncompressed; gzip cuts it to ~205 KB, Brotli to ~97 KB
# (2.1× better than gzip on our highly-repetitive list data).
# minimum_size=1000 means small responses pass through uncompressed
# (CPU not worth it).
#
# brotli-asgi has gzip_fallback=True built in — it inspects the
# client's Accept-Encoding and picks `br` if available, falls back to
# `gzip` otherwise. So we register just this one middleware instead of
# stacking GZip+Brotli, which previously raced (gzip ran innermost and
# always grabbed the response before brotli could see it).
if _HAS_BROTLI:
    # quality=4 is the brotli-asgi default — good speed/size tradeoff
    # for live responses. Higher qualities (6-11) save another few %
    # at significantly more CPU.
    app.add_middleware(BrotliMiddleware, minimum_size=1000, quality=4)
else:
    # No brotli installed (older deploy) — fall back to plain gzip.
    app.add_middleware(GZipMiddleware, minimum_size=1000)


# ── App lock gate ───────────────────────────────────────────────────────
# When a PIN has been set, every /api/* data call must carry a valid
# unlock session — EXCEPT the lock endpoints themselves and requests
# originating from localhost (the Mac). That single rule covers both the
# native app and the remote web UI, while keeping the laptop + terminal
# always trusted so you can never lock yourself out. See applock.py for the
# three safety nets (localhost bypass, auto-cooldown, laptop reset).
from . import applock as _applock  # noqa: E402

_LOCK_COOKIE = "applock"


def _request_is_localhost(request: Request) -> bool:
    host = request.client.host if request.client else None
    return host in ("127.0.0.1", "::1", "localhost")


@app.middleware("http")
async def _app_lock_gate(request: Request, call_next):
    path = request.url.path
    # Only the data surface is gated. HTML shells + static assets load
    # freely so the lock screen itself can render; all sensitive data
    # flows through /api/* and is gated below.
    if (
        request.method == "OPTIONS"
        or not path.startswith("/api/")
        or path.startswith("/api/lock")
        or not _applock.is_configured()
        or _request_is_localhost(request)
    ):
        return await call_next(request)
    token = request.cookies.get(_LOCK_COOKIE) or request.headers.get("x-app-lock")
    if _applock.valid_session(token):
        return await call_next(request)
    return JSONResponse(
        status_code=401,
        content={"error": "locked", "lock_required": True},
        headers={"Cache-Control": "no-store"},
    )


@app.get("/api/lock/status")
def lock_status(request: Request):
    """Public — one call tells the client everything it needs: whether a
    PIN is configured, whether it's in cooldown, whether THIS client is
    already unlocked, and whether it's the trusted laptop (localhost).
    Reveals nothing sensitive."""
    st = _applock.status()
    token = request.cookies.get(_LOCK_COOKIE) or request.headers.get("x-app-lock")
    is_local = _request_is_localhost(request)
    st["is_localhost"] = is_local
    # "unlocked" = this client may see data right now: gate off, or it's
    # the laptop, or it holds a live session.
    st["unlocked"] = (
        (not st["configured"]) or is_local or _applock.valid_session(token)
    )
    return st


@app.post("/api/lock/unlock")
def lock_unlock(request: Request, payload: dict = Body(...)):
    """Validate a PIN. On success sets an httponly session cookie (for the
    web UI) AND returns the token in the body (for the native app to store
    in its Keychain)."""
    pin = str(payload.get("pin", ""))
    result = _applock.verify_and_unlock(pin)
    if result.get("ok"):
        resp = JSONResponse({"ok": True, "token": result["token"]})
        # httponly + samesite so the cookie isn't readable by JS / sent
        # cross-site. max_age matches the server-side session TTL.
        resp.set_cookie(
            _LOCK_COOKIE, result["token"],
            max_age=_applock.SESSION_TTL_SECONDS,
            httponly=True, samesite="lax",
        )
        return resp
    # Failure — surface attempts-left / cooldown so the UI can explain.
    return JSONResponse(status_code=401, content=result)


@app.post("/api/lock/set-pin")
def lock_set_pin(request: Request, payload: dict = Body(...)):
    """Set or change the PIN. Allowed from localhost (set it up at the
    laptop) or from an already-unlocked session (change it from a trusted
    client). Changing the PIN logs every client out."""
    is_local = _request_is_localhost(request)
    token = request.cookies.get(_LOCK_COOKIE) or request.headers.get("x-app-lock")
    authorised = is_local or _applock.valid_session(token)
    if not authorised:
        raise HTTPException(status_code=403, detail="Set the PIN from the laptop.")
    new_pin = str(payload.get("pin", ""))
    try:
        _applock.set_pin(new_pin)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from None
    return {"ok": True, "configured": True}


@app.post("/api/lock/reset")
def lock_reset(request: Request):
    """Laptop recovery — clear the lockout/attempts WITHOUT removing the
    PIN. localhost only: works from the web UI when browsing
    http://localhost:8000 and from `curl -X POST localhost:8000/api/lock/reset`."""
    if not _request_is_localhost(request):
        raise HTTPException(status_code=403, detail="Reset from the laptop (localhost) only.")
    _applock.reset_lockout()
    return {"ok": True, **_applock.status()}


@app.post("/api/lock/disable")
def lock_disable(request: Request):
    """Remove the PIN entirely — turns the gate off. localhost only."""
    if not _request_is_localhost(request):
        raise HTTPException(status_code=403, detail="Disable from the laptop (localhost) only.")
    _applock.disable()
    return {"ok": True, "configured": False}


# Route modules. Registered here AFTER middleware setup but BEFORE the
# `app.mount("/static", ...)` static mount, so middleware applies to
# them and they don't get shadowed by the static prefix. Each route
# module owns a small, related slice of the API surface; cache state
# stays in this file (server.py) and route modules import the helpers
# rather than recreate them. See routes_*.py module docstrings.
app.include_router(routes_followup.router)


# In-process cache for the heavy read endpoints. Two version counters
# instead of one: `_snapshot_version` ticks on imports / snapshot deletes
# (anything that changes the underlying snapshot data); `_tag_version`
# ticks on tag toggles. Endpoints that don't read tags at all (timeline,
# activity-log) only depend on snapshot_version, so a tag click no longer
# invalidates them — saves ~hundreds of ms of cumulative-diff recompute
# per click.
_snapshot_version = 0
_tag_version = 0
# OrderedDict so we can implement LRU eviction for the unbounded
# `lookup:<username>` keys. Hot SWR keys (home, lists_pure, etc.) are
# pinned via _SWR_KEYS and never evicted. Without this cap a busy
# session of 1000 profile checks could grow _cache + Python's memory
# pool by hundreds of MB.
import collections as _collections
_cache: "_collections.OrderedDict[str, tuple[tuple[int, int], object]]" = _collections.OrderedDict()
_CACHE_MAX_NON_SWR = 200   # ceiling on lookup-style entries

# Each cached endpoint declares which version counters its result depends
# on. A "snapshot" dep means tag writes don't invalidate; "tag" means tag
# writes do. The cache key always stores the full (snap_v, tag_v) tuple
# but the comparison only checks the deps that matter.
_DEPS_SNAPSHOT_ONLY = ("snapshot",)
_DEPS_BOTH = ("snapshot", "tag")


def _bump_snapshot_version():
    global _snapshot_version
    _snapshot_version += 1
    # Stale-while-revalidate: do NOT clear the cache. Existing entries
    # become stale (version mismatched), but reads keep serving them
    # while the debounced reprewarm computes fresh values in the
    # background. Removes the user-visible 100s+ cold-cache wait that
    # used to happen on every snapshot bump.
    _calibration_mark_pending("snapshot")
    _schedule_reprewarm()


def _bump_tag_version():
    global _tag_version
    _tag_version += 1
    # Same SWR pattern: keep stale entries, refresh in background.
    # Tag-only bumps don't change the snapshot data, so they don't
    # trigger the "calibrating" banner — the user sees no skew between
    # what they see and what's true after a tag click.
    _schedule_reprewarm()


# Static map of cache-key → deps. Set when an endpoint registers itself.
_CACHE_DEPS: dict[str, tuple[str, ...]] = {}

# Per-key locks for cache-stampede protection. Without these, concurrent
# requests on a cold key all run compute() in parallel, each pegging a
# CPU and producing the same result. With them, the first request runs
# compute, the rest wait at the lock and pick up the cached value.
import threading as _threading
_cache_locks: dict[str, _threading.Lock] = {}
_cache_locks_meta_lock = _threading.Lock()

# L2: wall-clock-free "when was this entry last (re)computed" side table for
# /api/health's cache-entry-ages stat. Same lifecycle idiom as _cache_locks/
# _CACHE_DEPS above: written only by _cache_set() (the sole place a fresh
# compute lands in `_cache`), popped by _evict_non_swr_lru() on eviction.
# Deliberately NOT populated for entries restored by _disk_cache_load() —
# those carry a wall-clock `saved_at` from a possibly-earlier process, and
# comparing that against this process's time.monotonic() (whose epoch is
# arbitrary, not calendar-relative) would produce a meaningless number; such
# entries simply have no age until the next real _cache_set() recomputes
# them (imminent — the boot prewarm refreshes every SWR key). Also NOT
# cleaned up by _evict_lookup()'s surgical `_cache.pop(...)` — mirrors that
# function's existing behavior of leaving _cache_locks/_CACHE_DEPS alone too.
_cache_entry_written_at: dict[str, float] = {}


def _get_cache_lock(key: str) -> _threading.Lock:
    lock = _cache_locks.get(key)
    if lock is not None:
        return lock
    with _cache_locks_meta_lock:
        lock = _cache_locks.get(key)
        if lock is None:
            lock = _threading.Lock()
            _cache_locks[key] = lock
        return lock


# Keys that the prewarm/reprewarm thread refreshes on every bump.
# Only these are eligible for stale-while-revalidate reads — other
# keys (e.g. per-username lookup) would go stale forever if served
# without recompute, since nothing schedules a background refresh
# for them.
_SWR_KEYS = {"home", "lists_pure", "activity_log", "timeline"}


def _evict_non_swr_lru():
    """Drop oldest non-SWR entries from `_cache` until the non-SWR
    count is under `_CACHE_MAX_NON_SWR`. SWR keys are pinned — they're
    expensive to rebuild (30-45 s for lists_pure cold-compute) and the
    prewarm thread refreshes them in place, so evicting them would
    just trigger a wasted re-warm.

    Also drops the per-key Lock from `_cache_locks` to keep that dict
    bounded too — without this, _cache_locks would grow forever even
    after the cache entries themselves were evicted."""
    # Count non-SWR entries with a single pass.
    non_swr_count = sum(1 for k in _cache if k not in _SWR_KEYS)
    if non_swr_count <= _CACHE_MAX_NON_SWR:
        return
    # OrderedDict iteration is insertion order; pop oldest non-SWR
    # until we're under the limit.
    to_evict = non_swr_count - _CACHE_MAX_NON_SWR
    for key in list(_cache.keys()):
        if to_evict <= 0:
            break
        if key in _SWR_KEYS:
            continue
        _cache.pop(key, None)
        # Drop the lock too. Safe even if a thread is currently
        # holding it — that thread keeps its reference; the next
        # request for this key will mint a fresh Lock.
        _cache_locks.pop(key, None)
        _CACHE_DEPS.pop(key, None)
        _cache_entry_written_at.pop(key, None)
        to_evict -= 1


def _cache_set(key: str, compute, deps: tuple[str, ...] = _DEPS_BOTH):
    """Force-recompute and store. Used by the prewarm/reprewarm path to
    refresh stale entries. Stampede-protected: if another thread is
    already computing the same key, wait at the lock and pick up its
    fresh result without re-running compute."""
    _CACHE_DEPS[key] = deps
    lock = _get_cache_lock(key)
    with lock:
        # Inside the lock: if another thread already stored a fresh
        # entry while we were waiting, take it.
        entry = _cache.get(key)
        if entry is not None:
            cached_versions = entry[0]
            snap_match = "snapshot" not in deps or cached_versions[0] == _snapshot_version
            tag_match = "tag" not in deps or cached_versions[1] == _tag_version
            if snap_match and tag_match:
                # LRU touch — surface the still-fresh entry as recently used.
                _cache.move_to_end(key)
                return entry[1]
        result = compute()
        _cache[key] = ((_snapshot_version, _tag_version), result)
        _cache.move_to_end(key)
        import time as _cache_write_time
        _cache_entry_written_at[key] = _cache_write_time.monotonic()
        _evict_non_swr_lru()
        return result


def _cached(key: str, compute, deps: tuple[str, ...] = _DEPS_BOTH):
    """Read-side cache lookup. For keys in `_SWR_KEYS` (the heavy
    endpoints the prewarm thread refreshes on every bump), return any
    cached entry instantly — even if stale — and trust the background
    reprewarm to overwrite it shortly. For other keys, behave the
    classic way: version mismatch triggers a synchronous recompute,
    since nothing else will refresh them.

    Cold path (no entry at all) always blocks once for the compute,
    stampede-protected via per-key lock."""
    _CACHE_DEPS[key] = deps
    entry = _cache.get(key)
    if entry is not None:
        cached_versions = entry[0]
        snap_match = "snapshot" not in deps or cached_versions[0] == _snapshot_version
        tag_match = "tag" not in deps or cached_versions[1] == _tag_version
        if snap_match and tag_match:
            # LRU touch — promote this key so eviction targets older ones.
            _cache.move_to_end(key)
            return entry[1]
        # Stale: serve it if SWR-eligible, else fall through to recompute.
        if key in _SWR_KEYS:
            _cache.move_to_end(key)
            return entry[1]
    return _cache_set(key, compute, deps)


# ---------------------------------------------------------------------------
# Snapshot-version-keyed memo for expensive full-history derivations.
# ---------------------------------------------------------------------------
# The heavy compute fns (home, lists, lookup-globals) each independently
# recompute rename-chain detection — a full scan of following + followers +
# pending_follow_requests — so one warm cycle runs the identical pure
# derivation 4x. During a warm the compute fns run back-to-back at one
# _snapshot_version, so the first call populates this memo and the rest
# read it for free; on-demand requests between imports benefit too.
#
# Entries are keyed on _snapshot_version, so a new import transparently
# invalidates them (a version mismatch just recomputes — we never serve
# stale and never need to clear). All memoized values are plain Python
# (sets/dicts/lists), never cursor-bound, so sharing across threads and
# connections is safe; callers must treat them as immutable. Only
# CPU-heavy, small-output derivations live here — the big *_by_snapshot
# dicts are deliberately excluded (holding millions of rows alive between
# imports isn't worth the memory; indexes address those instead).
_SNAP_MEMO: dict[str, tuple[int, object]] = {}
# Reentrant: a memo compute may call another memoized helper (e.g.
# _memo_alias_map builds from _memo_renames) while holding the lock, so a
# plain Lock would self-deadlock on the nested acquire.
_SNAP_MEMO_LOCK = _threading.RLock()


def _snap_memoized(name: str, compute):
    v = _snapshot_version
    hit = _SNAP_MEMO.get(name)
    if hit is not None and hit[0] == v:
        return hit[1]
    with _SNAP_MEMO_LOCK:
        hit = _SNAP_MEMO.get(name)
        if hit is not None and hit[0] == v:
            return hit[1]
        val = compute()
        _SNAP_MEMO[name] = (v, val)
        return val


def _memo_renames(conn) -> list[dict]:
    # detect_renames / detect_reengagements no longer share one whole-history
    # scan (the old _memo_rename_reengagement bundle). Each now runs a LEAN
    # standalone scan that pushes its candidate filter into SQL and pulls only
    # a fraction of the timestamped rows into Python (see q._RENAME_LEAN_SQL /
    # q._REENGAGE_LEAN_SQL) — far cheaper than the shared full scan the bundle
    # ran, so the whole-history materialisation is gone. This also decouples
    # _lookup_globals (which needs only the rename alias map, warmed first to
    # gate the extension overlay) from the reengagement scan it never used but
    # paid for via the bundle. Each result is still memoised per snapshot
    # version, so home/lists/lookup reuse it.
    return _snap_memoized("renames", lambda: q.detect_renames(conn))


def _memo_reengagements(conn) -> set[str]:
    return _snap_memoized("reengagements", lambda: q.detect_reengagements(conn))


def _memo_alias_map(conn) -> dict[str, list[str]]:
    # Same transform username_alias_map applies, but over the memoized
    # rename chains so we don't walk history twice.
    def _compute():
        out: dict[str, list[str]] = {}
        for c in _memo_renames(conn):
            for u in c["sequence"]:
                out[u] = list(c["sequence"])
        return out
    return _snap_memoized("alias_map", _compute)


def _memo_ever_transitions(conn) -> tuple[frozenset[str], frozenset[str]]:
    """(ever_unfollowed_you, ever_left_following): the cumulative follower /
    following "departure" sets that _home_compute and _lists_compute derive
    identically across all history. q.ever_departed_sets pushes the whole
    per-transition fold into SQLite, so only the two small result sets cross
    into Python (replacing the old dict[snapshot_id]->set materialisation of
    ~14M followers/following/pending/incoming rows — the cold home/lists
    dominator). Memoised per snapshot version so lists reads home's result for
    free. frozensets guard against accidental mutation across the two callers."""
    def _compute():
        euy, elf = q.ever_departed_sets(conn)
        return frozenset(euy), frozenset(elf)
    return _snap_memoized("ever_transitions", _compute)


@app.on_event("startup")
def _start_background_watcher():
    """Auto-import zips that land in IG_WATCH_FOLDER. Disabled by default —
    only runs if the user opts in by setting IG_WATCH_POLL=1. The button-
    triggered /api/scan endpoint is cheaper and almost always the right
    choice when watching a large folder like the Drive root."""
    watcher_mod.start_watcher_thread()


# Calibration tracker. The UI shows a top-right banner whenever
# `_calibration_pending_id > _calibration_completed_id`: the user just
# imported (or otherwise bumped snapshot_version) and the heavy SWR
# caches haven't been refreshed yet. Once the reprewarm finishes, the
# completed id catches up and the banner switches to "✓ calibrated".
# Pending IDs are monotonic so the frontend can reason about
# "is THIS bump done" rather than just "is anything pending".
import time as _calib_time
_calibration_lock = _threading.Lock()
_calibration_pending_id = 0
_calibration_completed_id = 0
_calibration_pending_at: float | None = None
_calibration_completed_at: float | None = None
_calibration_last_snapshot_id: int | None = None  # surfaced in the banner copy


def _calibration_mark_pending(_reason: str) -> int:
    global _calibration_pending_id, _calibration_pending_at
    with _calibration_lock:
        _calibration_pending_id += 1
        _calibration_pending_at = _calib_time.time()
        return _calibration_pending_id


def _calibration_mark_completed(target_id: int) -> None:
    global _calibration_completed_id, _calibration_completed_at, _calibration_last_snapshot_id
    with _calibration_lock:
        # Only step forward — a slow reprewarm finishing AFTER a fresher
        # one shouldn't roll the id backwards.
        if target_id <= _calibration_completed_id:
            return
        _calibration_completed_id = target_id
        _calibration_completed_at = _calib_time.time()
        # Stash the latest snapshot id at completion time so the UI can
        # show "Snapshot #4216 calibrated" rather than a bare timestamp.
        try:
            with db_conn() as conn:
                row = conn.execute(
                    "SELECT id FROM snapshots ORDER BY taken_at DESC, id DESC LIMIT 1"
                ).fetchone()
                if row and row["id"] is not None:
                    _calibration_last_snapshot_id = int(row["id"])
        except Exception:
            pass


# Live warm progress — answers "is it actually still working?" for the
# calibration banner. _do_warm updates this as it moves through steps;
# /api/calibration-status exposes it as `warm`, and the banner renders
# the current step + elapsed so a wedged warm is visibly distinguishable
# from a grinding one.
_warm_progress: dict = {
    "running": False, "label": None, "step": None, "steps_done": [],
    "started_at": None, "step_started_at": None, "finished_at": None,
}
_warm_progress_lock = _threading.Lock()

# End-of-pass summary for /api/health: how long the most recently
# COMPLETED warm pass took per step, and whether every step succeeded.
# Distinct from `_warm_progress` above (the LIVE in-flight state the
# calibration banner polls) — this is a frozen snapshot `_do_warm`
# writes once a pass finishes, so `/api/health`/ops tooling can ask "is
# warming actually healthy" without racing a pass that's still running.
# `steps` keys match the names passed to `_warm_mark` below
# (lookup_globals, home, lists, activity_log and timeline).
_WARM_STEP_KEYS = ("lookup_globals", "home", "lists", "activity_log", "timeline")
_last_warm: dict = {"at": None, "steps": {}, "ok": False}
_last_warm_lock = _threading.Lock()

# Per-warm-key CONSECUTIVE-failure counter. `_do_warm` reconciles this once
# per pass — a step that warmed clean resets (pops) its key, a step that
# raised increments it. A key at/over `_WARM_DEGRADED_THRESHOLD` consecutive
# failures is "degraded": surfaced in /api/health (`warm_degraded`) and
# /api/calibration-status (`degraded`), and rendered as a persistent warning
# chip in the calibration banner. Without this a compute that crashes on
# every pass keeps the stale-while-revalidate read path serving old data
# FOREVER with no visible signal — the failure shows only in server logs
# nobody is watching. Guarded by its own lock because request threads
# (/api/health, /api/calibration-status) read it concurrently with the warm
# thread's write.
_WARM_DEGRADED_THRESHOLD = 2
_warm_fail_counts: dict[str, int] = {}
_warm_fail_lock = _threading.Lock()


def _warm_degraded_view() -> dict[str, int]:
    """`{warm_key: consecutive_fail_count}` for keys at/over the degraded
    threshold; empty dict when everything is healthy. Snapshotted under the
    lock so a concurrent warm pass mutating the counters can't raise
    mid-iteration."""
    with _warm_fail_lock:
        return {k: n for k, n in _warm_fail_counts.items()
                if n >= _WARM_DEGRADED_THRESHOLD}


def _warm_mark(step: str | None, *, label: str | None = None,
               begin: bool = False, end: bool = False) -> None:
    with _warm_progress_lock:
        now = _calib_time.time()
        if begin:
            _warm_progress.update(running=True, label=label, step=None,
                                  steps_done=[], started_at=now,
                                  step_started_at=None, finished_at=None)
        prev = _warm_progress.get("step")
        if (step is not None or end) and prev:
            _warm_progress["steps_done"] = [*_warm_progress["steps_done"], prev]
        if step is not None:
            _warm_progress["step"] = step
            _warm_progress["step_started_at"] = now
        if end:
            _warm_progress.update(running=False, step=None,
                                  step_started_at=None, finished_at=now)


def _hms() -> str:
    from datetime import datetime as _dtn
    return _dtn.now().strftime("%m-%d %H:%M:%S")


def _calibration_snapshot_state() -> dict:
    with _calibration_lock:
        pending = _calibration_pending_id > _calibration_completed_id
        state = {
            "pending_id": _calibration_pending_id,
            "completed_id": _calibration_completed_id,
            "pending": pending,
            "pending_at": _calibration_pending_at,
            "completed_at": _calibration_completed_at,
            "snapshot_id": _calibration_last_snapshot_id,
        }
    with _warm_progress_lock:
        state["warm"] = dict(_warm_progress)
    # True when a warm step has failed >= _WARM_DEGRADED_THRESHOLD passes in a
    # row. The calibration banner renders a persistent warning chip on this
    # flag, distinct from the transient "incorporating" (pending) state.
    state["degraded"] = bool(_warm_degraded_view())
    return state


def _do_warm(label: str = "prewarm"):
    """Force-refresh the three heavy endpoints. Uses `_cache_set` (not
    `_cached`) so a stale-but-present entry doesn't short-circuit the
    fresh compute that this warm exists to perform.

    On reprewarm finish, advances the calibration completed id to
    whatever the pending id was at the START of this warm. Means the
    UI banner flips from "calibrating" → "calibrated" as soon as the
    background warm hits all four heavy keys.

    Each of the five steps below is timed with a `time.monotonic()`
    start/stop pair (immune to wall-clock adjustments, unlike
    `_warm_mark`'s own `step_started_at` which is wall-clock and only
    for the live banner). The durations feed the extended "warmed
    caches" log line and `_last_warm` — the frozen end-of-pass summary
    `/api/health` exposes as `last_warm`."""
    target_id = _calibration_pending_id  # snapshot at start of warm
    warmed: list[str] = []
    step_seconds: dict[str, float] = {}
    # Steps whose "failure" this pass is an EXPECTED terminal state (e.g. the
    # empty-DB 404 below), not a crash — excluded from the consecutive-failure
    # reconcile so an intentionally-empty install never reads as degraded.
    warm_exempt: set[str] = set()
    _warm_mark(None, label=label, begin=True)
    # Lookup globals FIRST: they power /api/lookup — the browser-extension
    # overlay's only call — and they're the fastest of the heavy structures
    # to build. Warming them before the four big keys means the extension
    # recovers seconds after an import instead of waiting out the whole
    # 30-100s warm (during which every profile visit used to spin). Bonus:
    # this build populates the snapshot-memoized alias map that home/lists
    # reuse, so total warm time doesn't grow. Keyed on snapshot version, so
    # it's a no-op on tag-bump reprewarms and rebuilds once per snapshot.
    _warm_mark("lookup_globals")
    t0 = _calib_time.monotonic()
    try:
        with db_conn() as conn:
            _lookup_globals(conn)
        warmed.append("lookup_globals")
    except Exception as e:
        log.error(f"[{label}] lookup_globals failed: {e}\n{__import__('traceback').format_exc()}")
    step_seconds["lookup_globals"] = _calib_time.monotonic() - t0
    _warm_mark("home")
    t0 = _calib_time.monotonic()
    try:
        _cache_set("home", _home_compute)
        warmed.append("home")
    except Exception as e:
        log.error(f"[{label}] home failed: {e}\n{__import__('traceback').format_exc()}")
    step_seconds["home"] = _calib_time.monotonic() - t0
    _warm_mark("lists")
    t0 = _calib_time.monotonic()
    try:
        _cache_set("lists_pure", _lists_pure_compute_default, deps=_DEPS_SNAPSHOT_ONLY)
        warmed.append("lists")
    except HTTPException as e:
        # Empty-DB case (reset-snapshots with nothing to re-import, or last
        # snapshot deleted): the cached entry describes wiped data and can
        # never be recomputed, so evict it — SWR must not pin an entry the
        # warm loop can no longer refresh. Next /api/lists takes the cold
        # path and returns 404 exactly like a fresh install. Transient
        # failures (non-404) keep today's stale-serving behavior.
        if e.status_code == 404:
            _cache.pop("lists_pure", None)
            warm_exempt.add("lists")  # empty DB is a terminal state, not a crash — don't degrade
        log.error(f"[{label}] lists failed: {e}\n{__import__('traceback').format_exc()}")
    except Exception as e:
        log.error(f"[{label}] lists failed: {e}\n{__import__('traceback').format_exc()}")
    step_seconds["lists"] = _calib_time.monotonic() - t0
    _warm_mark("activity_log")
    t0 = _calib_time.monotonic()
    try:
        _cache_set("activity_log", _activity_log_compute, deps=_DEPS_BOTH)
        warmed.append("activity_log")
    except Exception as e:
        log.error(f"[{label}] activity_log failed: {e}\n{__import__('traceback').format_exc()}")
    step_seconds["activity_log"] = _calib_time.monotonic() - t0
    _warm_mark("timeline")
    t0 = _calib_time.monotonic()
    try:
        _cache_set("timeline", _timeline_compute, deps=_DEPS_SNAPSHOT_ONLY)
        warmed.append("timeline")
    except Exception as e:
        log.error(f"[{label}] timeline failed: {e}\n{__import__('traceback').format_exc()}")
    step_seconds["timeline"] = _calib_time.monotonic() - t0
    if warmed:
        timings = " ".join(f"{k}={step_seconds[k]:.1f}s" for k in warmed)
        log.info(f"[{_hms()}] [{label}] warmed caches: {timings}")
    if target_id > 0:
        _calibration_mark_completed(target_id)
    # Persist post-warm state for the next restart. Done after each
    # warm (prewarm + reprewarm) so an ingest-then-reboot cycle still
    # serves fresh data instantly. _do_warm has its own try/except per
    # key; this save just no-ops on disk error.
    try:
        _disk_cache_save()
    except Exception as e:
        log.error(f"[{label}] disk save failed: {e}")
    # Checkpoint the WAL now that the warm's long read pass is over. Under
    # constant polling + frequent reprewarms SQLite's passive auto-checkpoint
    # never wins a reader gap, and the WAL was observed at 1.8 GB (nearly the
    # size of the DB itself) — at that point every query pays to read through
    # the overlay and the whole server "gets slower over time". The end of a
    # warm is the natural gap: the heaviest reader (this warm) just finished.
    # TRUNCATE with a short busy timeout; if a reader still holds the DB,
    # fall back to PASSIVE, which moves what it can and never blocks.
    _warm_mark("checkpoint")
    try:
        with db_conn() as conn:
            conn.execute("PRAGMA busy_timeout=2000")
            row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            if row is not None and row[0] == 1:  # busy — no reader gap
                conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
    except Exception as e:
        log.error(f"[{label}] wal checkpoint failed: {e}")
    # Freeze this pass's per-step timings into `_last_warm` for
    # /api/health. `ok` is true only when every tracked step warmed
    # clean — a persistently-failing step is visible here immediately
    # instead of hiding behind a stale-but-present cache entry.
    global _last_warm
    with _last_warm_lock:
        _last_warm = {
            "at": dt_util.now_utc().isoformat(),
            "steps": {k: round(v, 1) for k, v in step_seconds.items()},
            "ok": all(k in warmed for k in _WARM_STEP_KEYS),
        }
    # Reconcile per-key consecutive-failure counters from this pass. A step
    # that warmed clean — or hit an EXEMPT terminal state (empty-DB 404) —
    # resets its counter; a step that raised increments it. Done once here
    # from `warmed`/`warm_exempt` so all five steps share one code path
    # instead of sprinkling counter writes through every try/except.
    with _warm_fail_lock:
        for key in _WARM_STEP_KEYS:
            if key in warmed or key in warm_exempt:
                _warm_fail_counts.pop(key, None)
            else:
                _warm_fail_counts[key] = _warm_fail_counts.get(key, 0) + 1
    # Keep the slow self-healing retry alive iff a key is still degraded.
    _sync_warm_retry()
    _warm_mark(None, end=True)


# Debounced re-prewarm: a snapshot/tag bump invalidates the cache, but
# rather than letting the next user request pay the 30-100s cold-cache
# bill, we kick off a background warm. Debouncing coalesces bursts —
# importing 5 zips in a row should warm once at the end, not 5 times
# overlapping. Timer pattern: each bump cancels the pending timer and
# schedules a fresh one, so the warm runs `_REPREWARM_DELAY_S` after
# the LAST bump in a burst.
_REPREWARM_DELAY_S = 3.0
_reprewarm_timer: _threading.Timer | None = None
_reprewarm_lock = _threading.Lock()


def _schedule_reprewarm():
    global _reprewarm_timer
    with _reprewarm_lock:
        if _reprewarm_timer is not None:
            _reprewarm_timer.cancel()
        t = _threading.Timer(_REPREWARM_DELAY_S, _do_warm, args=("reprewarm",))
        t.daemon = True
        t.name = "igt-reprewarm"
        _reprewarm_timer = t
        t.start()


# Self-healing retry. The debounced reprewarm above only re-attempts a warm
# on the NEXT snapshot/tag bump — so a compute that crashes on every pass
# would stay degraded FOREVER with no bump to rescue it (the user would have
# to re-import to trigger a retry). This adds a slow timed retry: while ANY
# warm key is degraded, re-attempt a full warm every `_WARM_RETRY_DELAY_S`;
# once a pass clears the last degraded key, the loop cancels itself. A
# transient failure (a briefly-locked DB, a blip) thus self-heals with no
# user action and no new import.
#
# `_warm_retry_fire` clears the pending-timer handle BEFORE running the warm,
# so that pass's end-of-pass reconcile arms a fresh Timer if the key is still
# degraded — making the loop self-perpetuating while degraded and
# self-cancelling on recovery. The Timer fires `_do_warm` directly: this
# package runs the warm as a single function (no single-flight coalescing
# wrapper), so the retry inherits the same non-coalescing property as the
# existing reprewarm Timer above — a retry landing exactly as a reprewarm
# runs can overlap, but `_cache_set` is per-key stampede-protected (the
# second pass waits at each key's lock and picks up the first's result
# rather than double-computing), so the overlap is bounded and harmless.
_WARM_RETRY_DELAY_S = 15 * 60  # 15 min between self-healing retries while degraded
_warm_retry_timer: _threading.Timer | None = None
_warm_retry_lock = _threading.Lock()


def _warm_retry_fire() -> None:
    """Timer callback: drop the pending-timer handle first (so this pass's
    end-of-pass reconcile re-arms a fresh Timer if still degraded), then run
    a warm."""
    global _warm_retry_timer
    with _warm_retry_lock:
        _warm_retry_timer = None
    _do_warm("warm-retry")


def _sync_warm_retry() -> None:
    """Arm/cancel the slow self-healing retry to match the current degraded
    state. Called at the end of every warm pass. Idempotent: while degraded
    it keeps exactly ONE pending Timer (re-arming every pass would push the
    retry out indefinitely under a steady reprewarm cadence); when healthy it
    cancels any pending Timer."""
    global _warm_retry_timer
    degraded = bool(_warm_degraded_view())
    with _warm_retry_lock:
        if not degraded:
            if _warm_retry_timer is not None:
                _warm_retry_timer.cancel()
                _warm_retry_timer = None
            return
        if _warm_retry_timer is not None:
            return  # already armed — leave the existing countdown running
        t = _threading.Timer(_WARM_RETRY_DELAY_S, _warm_retry_fire)
        t.daemon = True
        t.name = "igt-warm-retry"
        _warm_retry_timer = t
        t.start()


# Persistent disk-cache for the heavy SWR entries. Lets a server
# restart reach "fully warm" state in ~50ms (unpickle a few MB of
# gzipped state) instead of paying the 30-45s prewarm cost. Save runs
# after each successful _do_warm; load runs once at startup.
_DISK_CACHE_PATH = DB_PATH.parent / ".server_cache.pkl.gz"
_DISK_CACHE_LOCK = _threading.Lock()

# Bump this whenever the SHAPE of any payload that ends up inside a
# _SWR_KEYS cache entry changes — the home alerts dict's keys, the lists
# ctx dict's keys, the lists_json byte-cache encoding, etc. _disk_cache_load()
# refuses to unpickle a file whose "schema" doesn't match this constant, so a
# stale-shape payload from a previous code version can never get restored
# into a live cache entry and blow up (or silently misbehave in) a request
# handler that expects the new shape. Forgetting to bump this after a shape
# change just costs one extra cold prewarm on the next deploy — cheap
# insurance next to the alternative.
_DISK_CACHE_SCHEMA = 2


def _latest_snapshot_id() -> int | None:
    """Returns the id of the newest row in `snapshots`, used as a
    stable identity for cache validation across restarts."""
    try:
        with db_conn() as conn:
            row = conn.execute(
                "SELECT id FROM snapshots ORDER BY taken_at DESC, id DESC LIMIT 1"
            ).fetchone()
            return int(row["id"]) if row and row["id"] is not None else None
    except Exception:
        return None


def _disk_cache_save():
    """Persist the SWR cache entries to disk. Atomic via tmp + rename
    so a crash mid-write doesn't leave a corrupt file. Only persists
    keys in `_SWR_KEYS` — per-username lookups etc. aren't worth the
    disk space and would force opportunistic invalidation logic."""
    import gzip
    import pickle
    import os
    import time
    try:
        latest_id = _latest_snapshot_id()
        # OPTIONAL extra fields (schema deliberately unchanged: a file
        # without them still loads — the loader .get()s and skips — and an
        # older binary reading a newer file just ignores the extras).
        #
        # lookup_globals is nested as its OWN pickle blob rather than
        # embedded in the outer dict: it contains queries.SnapshotData
        # instances (the only non-plain type in the file), so if that
        # class ever changes across a deploy without a schema bump, only
        # this field fails to unpickle (its restore has a per-field
        # try/except) instead of poisoning the whole file's pickle.load
        # and costing a full cold boot.
        lookup_globals = _LOOKUP_GLOBALS
        lookup_globals_pkl = (
            pickle.dumps(lookup_globals, protocol=pickle.HIGHEST_PROTOCOL)
            if lookup_globals is not None else None
        )
        with _DISK_CACHE_LOCK:
            snapshot = {
                "saved_at": time.time(),
                "schema": _DISK_CACHE_SCHEMA,
                "snapshot_id_at_save": latest_id,
                "snapshot_version": _snapshot_version,
                "tag_version": _tag_version,
                "cache": {k: v for k, v in _cache.items() if k in _SWR_KEYS},
                "lookup_globals_pkl": lookup_globals_pkl,
            }
            tmp = str(_DISK_CACHE_PATH) + ".tmp"
            with gzip.open(tmp, "wb", compresslevel=3) as f:
                pickle.dump(snapshot, f, protocol=pickle.HIGHEST_PROTOCOL)
            os.replace(tmp, _DISK_CACHE_PATH)
        size_mb = _DISK_CACHE_PATH.stat().st_size / 1024 / 1024
        log.info(
            f"[disk-cache] saved {len(snapshot['cache'])} keys, "
            f"{size_mb:.1f} MB gz, snapshot_id={latest_id}"
        )
    except Exception as e:
        log.error(f"[disk-cache] save failed: {e}")


def _disk_cache_load() -> bool:
    """Try to restore the SWR cache from disk. Validates the saved
    file against the current latest snapshot_id so we don't serve
    stale data if the user imported new snapshots while the server
    was down. Returns True if entries were loaded."""
    if not _DISK_CACHE_PATH.exists():
        return False
    import gzip
    import pickle
    try:
        with gzip.open(_DISK_CACHE_PATH, "rb") as f:
            data = pickle.load(f)
        saved_schema = data.get("schema")
        if saved_schema != _DISK_CACHE_SCHEMA:
            # Missing (pre-schema file) or mismatched (code shipped since the
            # save changed a cached payload's shape) — don't restore any of
            # it. Unpickling is one thing (that already succeeded above via
            # pickle.load); trusting the CONTENTS to match what current code
            # expects is the risky part, so we stop here instead.
            log.warning(
                f"[disk-cache] schema mismatch (saved={saved_schema!r}, "
                f"current={_DISK_CACHE_SCHEMA}); discarding stale-shape cache file"
            )
            try:
                with _DISK_CACHE_LOCK:
                    _DISK_CACHE_PATH.unlink(missing_ok=True)
            except OSError as e:
                log.error(f"[disk-cache] discard failed: {e}")
            return False
        latest_id = _latest_snapshot_id()
        saved_id = data.get("snapshot_id_at_save")
        if saved_id != latest_id:
            # Snapshots changed while the server was down, so the SWR
            # entries (and the lookup globals — both are snapshot-derived)
            # are discarded and rebuilt by the boot prewarm.
            log.warning(
                f"[disk-cache] stale (saved snapshot_id={saved_id}, "
                f"latest={latest_id}); discarding"
            )
            return False
        global _snapshot_version, _tag_version
        # Restoring the in-memory version counters too so cache
        # entries written with versions (5, 3) still validate as
        # "fresh" against future _cached() lookups after restart.
        _snapshot_version = int(data.get("snapshot_version", 0))
        _tag_version = int(data.get("tag_version", 0))
        loaded = 0
        for k, v in data.get("cache", {}).items():
            _cache[k] = v
            loaded += 1
        # Optional fields (absent in older files → no-ops). The version
        # counters were restored above, so the saved lookup-globals tag
        # keeps its original meaning: tag == restored version → served
        # fresh and the boot warm's lookup_globals step no-ops on the
        # version match instead of paying the full-history rebuild after
        # every restart; an older tag (a bump landed mid-warm before the
        # save) → rebuilt, exactly as the live process would have.
        lg = _lookup_globals_restore(data.get("lookup_globals_pkl"))
        log.info(
            f"[disk-cache] loaded {loaded} keys; snapshot_id={latest_id}, "
            f"snap_v={_snapshot_version}, tag_v={_tag_version}, "
            f"lookup_globals={'yes' if lg else 'none'}"
        )
        return True
    except Exception as e:
        log.error(f"[disk-cache] load failed: {e}")
        return False


def _lookup_globals_restore(blob) -> bool:
    """Restore the persisted `_LOOKUP_GLOBALS` (version, globals-dict)
    tuple from its nested pickle blob (see _disk_cache_save for why it's
    nested). Only called on _disk_cache_load's fresh path — the version
    counters were restored alongside, so the saved tag keeps its meaning.

    Tolerant by design: blob is None for files saved before the field
    existed (or when the saver had nothing built yet), and a per-field
    unpickle failure (e.g. queries.SnapshotData changed shape across a
    deploy without a schema bump) skips JUST this field — the SWR cache
    entries restored by the caller are unaffected. Returns True when a
    value was actually restored."""
    global _LOOKUP_GLOBALS
    if not blob:
        return False
    import pickle
    try:
        restored = pickle.loads(blob)
    except Exception as e:
        log.warning(f"[disk-cache] lookup_globals restore failed (skipped): {e}")
        return False
    if not (
        isinstance(restored, tuple)
        and len(restored) == 2
        and isinstance(restored[0], int)
        and isinstance(restored[1], dict)
    ):
        return False
    _LOOKUP_GLOBALS = restored
    return True


# Keep-warm safety tick. The pinned _SWR_KEYS are DESIGNED to always have
# a cache entry (stale is fine — SWR serves it instantly), because a
# MISSING entry cold-blocks the next request in _cache_set for the full
# compute (tens of seconds to minutes on a large DB). Entries can still
# legitimately go missing outside the warm loop's control — the
# reset-snapshots wipe pops them and an empty-DB 404 leaves lists_pure
# unpinned until the next bump; a warm-step crash on a fresh boot leaves
# that key absent with nothing scheduled to retry for up to 15 minutes.
# This tick is the safety net: every ~10 minutes it recomputes JUST the
# missing pinned keys (via the same per-key computes + stampede locks the
# warm uses). A healthy cache needs only four dictionary checks.
_KEEPWARM_INTERVAL_S = 10 * 60
_keepwarm_stop = _threading.Event()


def _keepwarm_tick() -> list[str]:
    """One safety-net pass; returns what it repaired (normally []).

    Deliberate no-ops:
      · a warm pass in flight (`_warm_progress["running"]`) — it will
        (re)populate every key itself when it finishes; recomputing
        concurrently would double the load. The next tick re-checks.
      · an empty DB (no snapshots) — the computes 404 by design (fresh
        install / post-reset); leave the keys absent rather than
        404-looping every 10 minutes.
      · a degraded key — its compute is CRASHING consecutively, and the
        slow 15-minute _sync_warm_retry loop owns that recovery; a 10-min
        recompute here would just re-crash it more often.
    Logs one line only when it actually repaired something."""
    repaired: list[str] = []
    with _warm_progress_lock:
        warm_running = bool(_warm_progress.get("running"))
    if warm_running:
        return repaired
    missing = [k for k in sorted(_SWR_KEYS) if k not in _cache]
    if missing and _latest_snapshot_id() is not None:
        degraded = _warm_degraded_view()
        # Cache key → (warm-step name for the degraded accounting,
        # compute, deps). Globals resolved at call time so test
        # monkeypatches of the compute fns are honoured.
        specs = {
            "home": ("home", _home_compute, _DEPS_BOTH),
            "lists_pure": ("lists", _lists_pure_compute_default, _DEPS_SNAPSHOT_ONLY),
            "activity_log": ("activity_log", _activity_log_compute, _DEPS_BOTH),
            "timeline": ("timeline", _timeline_compute, _DEPS_SNAPSHOT_ONLY),
        }
        for key in missing:
            spec = specs.get(key)
            if spec is None:
                # A future _SWR_KEYS addition without a spec here must not
                # crash the loop — it just isn't safety-netted yet.
                continue
            step, compute, deps = spec
            if step in degraded:
                continue
            try:
                _cache_set(key, compute, deps=deps)
                repaired.append(key)
            except HTTPException as e:
                if e.status_code == 404:
                    # Terminal empty-data state (mirrors the warm loop's
                    # lists 404 handling): leave the key absent, quietly.
                    continue
                log.error(f"[keep-warm] {key} recompute failed: {e.detail}")
            except Exception as e:
                log.error(f"[keep-warm] {key} recompute failed: {e}")
    if repaired:
        log.info(f"[{_hms()}] [keep-warm] repaired: {', '.join(repaired)}")
    return repaired


def _keepwarm_loop():
    while not _keepwarm_stop.wait(_KEEPWARM_INTERVAL_S):
        try:
            _keepwarm_tick()
        except Exception as e:
            log.error(f"[keep-warm] tick crashed: {e}")


@app.on_event("startup")
def _prewarm_caches():
    """Restore the persisted SWR cache from disk synchronously (so
    early requests already hit a warm cache), then kick off the
    in-thread prewarm to refresh anything missing or stale. Without
    persistence the first /api/home / /api/lists hit after every
    restart took 30-45s; with it, the same paths serve from disk
    in ~50ms.

    Runs after every server boot, including memory-watchdog-triggered
    recycles."""
    import threading

    restored = _disk_cache_load()

    def _boot_warm():
        # Tiny stagger so uvicorn's "startup complete" log lands first
        # in stdout — keeps the boot sequence readable.
        import time as _t
        _t.sleep(0.5)
        # _do_warm() persists to disk at the end on its own.
        _do_warm("prewarm")

    threading.Thread(target=_boot_warm, daemon=True, name="igt-prewarm").start()
    # Keep-warm safety net (see _keepwarm_tick above). Daemon thread, so
    # it never blocks shutdown; first tick fires one interval after boot,
    # well after the prewarm has done the real work.
    threading.Thread(target=_keepwarm_loop, daemon=True, name="igt-keepwarm").start()
    if restored:
        # Mark calibration complete using the most recent pending id
        # so the banner doesn't show "calibrating…" on top of a fully
        # warm cache.
        _calibration_mark_completed(_calibration_pending_id)


@app.get("/api/calibration-status")
def calibration_status():
    """Return the current cache-calibration state so the UI can show a
    "data being incorporated" banner that flips to "✓ calibrated" once
    the background reprewarm finishes after a snapshot bump.

    pending_id increments on every snapshot-version bump (import,
    snapshot delete, reset). completed_id increments after the SWR
    reprewarm finishes for the heavy keys. UI compares the two:
    pending_id > completed_id → calibrating. Equal → idle.
    """
    return _calibration_snapshot_state()


@app.get("/api/scan-status")
def scan_status():
    """Tells the frontend whether a watch folder is configured, so the
    'Scan Drive folder' button can disable itself if not. Also reports
    whether the user has toggled auto-import OFF (drag-drop-only mode)."""
    p = watcher_mod.get_watch_folder()
    return {
        "watch_folder": str(p) if p else None,
        "auto_import_enabled": watcher_mod.is_watcher_enabled(),
    }


@app.post("/api/watcher")
def set_watcher(payload: dict = Body(...)):
    """Toggle the auto-import scanner on/off and/or change the watch
    folder at runtime.

    - `enabled` (bool, optional): when False, /api/scan returns a
      disabled-shape no-op without writing audit rows so the
      minute-by-minute extension polling doesn't fill the log. The
      user falls back to drag-drop / 'Pick zip file' on the home
      page — that path is unaffected and 100% reliable since it
      doesn't touch Drive Desktop's File Provider.
    - `watch_folder` (str, optional): override the IG_WATCH_FOLDER env
      var. Persists in data/watcher_folder_override.txt. Set to empty
      string to clear and fall back to env. Useful for moving off
      Drive's CloudStorage path (where File Provider is flaky) onto
      a regular Mac folder like ~/Downloads."""
    if "enabled" in payload:
        watcher_mod.set_watcher_enabled(bool(payload["enabled"]))
    if "watch_folder" in payload:
        watcher_mod.set_watch_folder_override(str(payload.get("watch_folder") or ""))
    p = watcher_mod.get_watch_folder()
    return {
        "ok": True,
        "auto_import_enabled": watcher_mod.is_watcher_enabled(),
        "watch_folder": str(p) if p else None,
    }


@app.post("/api/scan")
def scan_now(force: bool = False, since_ms: int | None = None):
    """Manually trigger a one-shot scan-and-import of the watch folder.
    Synchronous so the response carries the result; on a slow Drive root
    this can take a couple of minutes, but the user opted in by clicking.

    `force=true` bypasses the path-fingerprint dedup so every file is
    re-extracted and re-evaluated. Catches files that the fingerprint
    incorrectly skipped (Drive cache mismatches, etc.).

    `since_ms` (optional, unix-ms) is used by the extension's arrival
    poller. The response adds `new_files_since` — the number of files
    in the watch folder whose mtime is newer than `since_ms`. The
    arrival poller treats >0 as proof the export landed, regardless
    of whether it imported (duplicates of an existing snapshot still
    count as a successful Drive arrival from the bot's POV — the
    file showed up, we just chose not to keep it)."""
    # The scan itself runs SYNCHRONOUSLY so the response carries the
    # actual result (imports/skips). The backup runs AFTER scan_once
    # and only when something was actually imported — this avoids
    # blocking every no-op poll on a backup of a ~760MB DB. The
    # backup itself is fire-and-forget on a daemon thread so even
    # when it does run, it doesn't gate the response. SQLite's
    # online backup snapshots at the moment it begins so it captures
    # post-scan state consistently regardless of concurrent reads.
    result = watcher_mod.scan_once(force=force)
    if (result.get("imported") or 0) > 0:
        backup_mod.pre_mutation_backup("scan")
    if since_ms is not None:
        try:
            cutoff_s = float(since_ms) / 1000.0
            from pathlib import Path as _Path
            from os import scandir as _scandir
            wf = result.get("watch_folder")
            count = 0
            if wf:
                with _scandir(wf) as it:
                    for entry in it:
                        try:
                            if entry.stat().st_mtime > cutoff_s:
                                count += 1
                        except OSError:
                            continue
            result["new_files_since"] = count
            result["since_ms"] = int(since_ms)
        except (ValueError, TypeError):
            result["new_files_since"] = 0
    # Bump only when something REAL changed — same rule as /api/import.
    # Pure-duplicate skips don't change snapshot data; bumping for them
    # would fire the calibration banner on no-op scans (which run on a
    # 1-minute extension cadence, so this matters).
    had_real_change = bool(result.get("imported")) or any(
        (d.get("outcome") == "backfilled")
        for d in (result.get("details") or [])
    )
    if had_real_change:
        _bump_snapshot_version()
    # When auto-import is disabled, skip the audit log entirely —
    # otherwise every minute's extension-driven scan poll would stamp
    # a no-op row, drowning the genuine import history. The response
    # still tells the caller `disabled: True` so any UI can reflect
    # state.
    if result.get("disabled"):
        return result
    # Audit summary + each error file's reason. Successful imports /
    # backfills are summarised in counts; only error rows get a per-
    # file audit entry so the log doesn't balloon on every scan.
    with db_conn() as conn:
        audit_mod.log(
            conn,
            "scan" if not force else "force_rescan",
            target=str(result.get("watch_folder", "")),
            ok=bool(result.get("ok", True)),
            scanned=result.get("scanned"),
            imported=result.get("imported"),
            skipped=result.get("skipped"),
            already_seen=result.get("already_seen"),
            errors=sum(1 for d in result.get("details", []) if d.get("outcome") == "error"),
            deferred=result.get("deferred", 0),
        )
        for d in result.get("details", []) or []:
            if d.get("outcome") == "error":
                audit_mod.log(
                    conn,
                    "import_error",
                    target=d.get("file"),
                    ok=False,
                    message=(d.get("message") or "")[:500],
                )
    return result


@app.post("/api/reset-snapshots")
def reset_snapshots(rescan: bool = True):
    # Forever-kept backup before the most destructive operation in the
    # system. SYNCHRONOUS + integrity-checked because this op wipes
    # derived data wholesale — if the source DB is corrupt we want
    # the backup to record that loudly (INTEGRITYWARN suffix) before
    # we proceed, and we want the backup file to exist on disk by
    # the time the wipe starts so the recovery path is unambiguous.
    # ~15s on a 760MB DB is acceptable for the only path the user
    # explicitly invokes via a destructive button.
    _backup_path = backup_mod.pre_mutation_backup(
        "reset-snapshots", verify_integrity=True, background=False,
    )
    """Wipe all snapshot-derived data and (optionally) trigger a fresh
    scan. Keep tags, notes, follow-ups and profile observations.

    Use this when the snapshot DB has gone funny (stuck errors that
    won't clear via re-scan, partial imports left ghost rows, etc.) and
    you want to start clean from the export files in Drive.

    Tables wiped: snapshots, followers, following,
    pending_follow_requests, recently_unfollowed,
    incoming_follow_requests. Plus the watcher's path-fingerprint cache
    so every file is re-evaluated on the next scan.

    Returns the post-reset row counts and (if rescan=true) the
    subsequent scan summary."""
    derived_tables = (
        "followers",
        "following",
        "pending_follow_requests",
        "recently_unfollowed",
        "incoming_follow_requests",
        "snapshots",
    )
    with db_conn() as conn:
        before = {t: conn.execute(f"SELECT COUNT(*) AS n FROM {t}").fetchone()["n"] for t in derived_tables}
        for t in derived_tables:
            conn.execute(f"DELETE FROM {t}")
        conn.commit()
        audit_mod.log(
            conn,
            "reset_snapshots",
            target="all derived tables",
            ok=True,
            wiped_counts=before,
        )
    # Clear the watcher's in-memory dedup so subsequent scans re-evaluate
    # every file. Without this, the fingerprint cache would skip files
    # it already processed before the wipe.
    try:
        watcher_mod.clear_seen_cache()
    except AttributeError:
        # Older watcher versions don't expose this; force=True on the
        # next scan is the fallback.
        pass
    _bump_snapshot_version()
    # A wipe is not an import: stale-while-revalidate must NOT keep serving
    # the pre-wipe payloads while the debounced reprewarm runs — and on an
    # empty DB the lists compute can't even refresh (its _resolve raises
    # 404), which would pin the stale entry indefinitely. Drop the pinned
    # SWR entries and the per-username hot overlay (which bypasses version
    # checks for 30s) so the next compute starts from the truly-empty DB.
    # Version-keyed caches (_LOOKUP_GLOBALS, _SNAP_MEMO) self-invalidate
    # via the bump.
    for _swr_key in _SWR_KEYS:
        _cache.pop(_swr_key, None)
    _LOOKUP_HOT.clear()
    # And delete the persisted SWR cache, else a restart before the next
    # successful warm would reload pre-wipe data from disk. The reprewarm's
    # _disk_cache_save() recreates the file from post-wipe state.
    try:
        with _DISK_CACHE_LOCK:
            _DISK_CACHE_PATH.unlink(missing_ok=True)
    except OSError as e:
        log.error(f"[reset-snapshots] disk-cache delete failed: {e}")
    out = {"ok": True, "wiped": before}
    if rescan:
        result = watcher_mod.scan_once(force=True)
        out["scan"] = result
        with db_conn() as conn:
            audit_mod.log(
                conn,
                "post_reset_rescan",
                target=str(result.get("watch_folder", "")),
                ok=bool(result.get("ok", True)),
                scanned=result.get("scanned"),
                imported=result.get("imported"),
                skipped=result.get("skipped"),
                errors=sum(1 for d in result.get("details", []) if d.get("outcome") == "error"),
            )
            for d in result.get("details", []) or []:
                if d.get("outcome") == "error":
                    audit_mod.log(
                        conn,
                        "import_error",
                        target=d.get("file"),
                        ok=False,
                        message=(d.get("message") or "")[:500],
                    )
        if result.get("imported") or result.get("skipped"):
            _bump_snapshot_version()
    return out


@app.get("/api/audit-log")
def audit_log(limit: int = 200):
    """Return the most recent audit rows, newest first. Used by the
    Imports view to show a 'what's happened' panel without making the
    user trawl server stdout."""
    with db_conn() as conn:
        return {"entries": audit_mod.list_recent(conn, limit=max(1, min(limit, 1000)))}


# ---------- push notifications (iMessage / email / ntfy) ----------
#
# The extension and the watchdog don't need to know HOW pushes get
# delivered — they POST to /api/push and the server decides based on
# ~/.config/igtracker/push.json. This keeps the user's phone number /
# email / ntfy topic OUT of the extension and OUT of git.
#
# Config file format (JSON):
#   {
#     "method": "imessage",            // imessage | email | ntfy | none
#     "recipient": "+15551234567",     // phone for imessage, addr for email, topic for ntfy
#     "smtp": { ... }                  // optional, only for method=email
#   }
#
# iMessage path uses osascript → Messages.app. End-to-end encrypted by
# Apple, no third-party server, no new app install on the phone. The
# first invocation may prompt for "Allow Python to control Messages"
# in System Settings → Privacy & Security → Automation; user has to
# approve once.

_PUSH_CONFIG_PATH = (
    __import__("pathlib").Path.home() / ".config" / "igtracker" / "push.json"
)


def _read_push_config() -> dict:
    import json as _json
    if not _PUSH_CONFIG_PATH.exists():
        return {"method": "none"}
    try:
        with _PUSH_CONFIG_PATH.open() as f:
            return _json.load(f)
    except Exception as e:
        return {"method": "none", "error": str(e)}


def _send_reminder(title: str, body: str) -> tuple[bool, str]:
    """Create a Reminders.app reminder due in 5 seconds. iOS pushes a
    notification with sound when the due time hits — works for self-
    addressed alerts where iMessage's banner gets suppressed. Reminder
    syncs via iCloud so the user's iPhone gets it as long as Reminders
    is enabled in iCloud (Settings → Apple ID → iCloud → Reminders)."""
    import subprocess
    safe_title = (title or "IG Bot alert").replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")
    safe_body = (body or "").replace("\\", "\\\\").replace('"', '\\"')
    script = (
        f'tell application "Reminders"\n'
        f'  set newRem to make new reminder with properties {{name:"{safe_title}", body:"{safe_body}", remind me date:((current date) + 5)}}\n'
        f'end tell'
    )
    try:
        result = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True, text=True, timeout=10,
        )
        if result.returncode == 0:
            return True, "reminder created (fires in 5s)"
        return False, (result.stderr or result.stdout or "osascript failed").strip()
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


def _send_imessage(recipient: str, title: str, body: str) -> tuple[bool, str]:
    import subprocess
    text = f"{title}\n\n{body}" if title else body
    # AppleScript escaping: backslashes and quotes. Keep it conservative.
    escaped = text.replace("\\", "\\\\").replace('"', '\\"')
    safe_recipient = recipient.replace('"', "")
    script = (
        f'tell application "Messages"\n'
        f'  set targetService to 1st service whose service type = iMessage\n'
        f'  set targetBuddy to buddy "{safe_recipient}" of targetService\n'
        f'  send "{escaped}" to targetBuddy\n'
        f'end tell'
    )
    try:
        result = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True, text=True, timeout=10,
        )
        if result.returncode == 0:
            return True, "sent"
        return False, (result.stderr or result.stdout or "osascript failed").strip()
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


def _send_email(recipient: str, smtp: dict, title: str, body: str) -> tuple[bool, str]:
    import smtplib
    from email.message import EmailMessage
    msg = EmailMessage()
    msg["Subject"] = title or "(no subject)"
    msg["From"] = smtp.get("from") or smtp.get("user") or "igtracker@localhost"
    msg["To"] = recipient
    msg.set_content(body or "")
    try:
        host = smtp.get("host", "localhost")
        port = int(smtp.get("port", 587))
        with smtplib.SMTP(host, port, timeout=15) as s:
            if smtp.get("starttls", True):
                s.starttls()
            if smtp.get("user") and smtp.get("password"):
                s.login(smtp["user"], smtp["password"])
            s.send_message(msg)
        return True, "sent"
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


def _send_ntfy(topic: str, title: str, body: str, priority: str) -> tuple[bool, str]:
    import urllib.request
    try:
        req = urllib.request.Request(
            f"https://ntfy.sh/{topic}",
            data=(body or "").encode("utf-8"),
            method="POST",
            headers={
                "Title": title or "",
                "Priority": priority or "default",
                "Tags": "warning",
            },
        )
        with urllib.request.urlopen(req, timeout=10):
            return True, "sent"
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


@app.post("/api/push")
def api_push(payload: dict = Body(...)):
    """Send a push via whatever method is configured in
    ~/.config/igtracker/push.json. Body: {title, message, priority}."""
    title = (payload.get("title") or "").strip()
    body = (payload.get("message") or "").strip()
    priority = (payload.get("priority") or "default").strip()
    cfg = _read_push_config()
    method = (cfg.get("method") or "none").lower()
    recipient = (cfg.get("recipient") or "").strip()
    if method == "none":
        return {"ok": False, "method": "none", "error": "push not configured (~/.config/igtracker/push.json)"}
    # Reminders doesn't need a recipient — it's local-to-iCloud.
    if method != "reminders" and not recipient:
        return {"ok": False, "method": method, "error": "no recipient configured"}
    if method == "imessage":
        ok, info = _send_imessage(recipient, title, body)
    elif method == "email":
        ok, info = _send_email(recipient, cfg.get("smtp") or {}, title, body)
    elif method == "ntfy":
        ok, info = _send_ntfy(recipient, title, body, priority)
    elif method == "reminders":
        ok, info = _send_reminder(title, body)
    else:
        return {"ok": False, "method": method, "error": f"unknown method: {method}"}
    return {"ok": ok, "method": method, "info": info}


@app.post("/api/bot-event")
def bot_event(payload: dict = Body(...)):
    """Extension reports the outcome of each scheduled export run.
    Stored in audit_log with op='bot_event' so the watchdog and the
    /api/bot-health endpoint can compute consecutive-failure counts
    without needing chrome.storage access."""
    status = (payload.get("status") or "").strip().lower()
    if status not in ("arrived", "no-arrival", "error", "stopped", "triggered"):
        raise HTTPException(status_code=400, detail="Invalid status.")
    with db_conn() as conn:
        audit_mod.log(
            conn,
            "bot_event",
            target=payload.get("kind") or "scheduled",
            ok=(status == "arrived"),
            status=status,
            elapsed_sec=payload.get("elapsedSec"),
            error=payload.get("error"),
            duplicate=bool(payload.get("duplicate")),
            extension_version=payload.get("extensionVersion"),
        )
    return {"ok": True}


@app.get("/api/bot-health")
def bot_health():
    """Aggregate the last bot run outcomes into a watchdog-friendly
    summary. An external monitor can poll this and alert when
    consecutive_failures >= 2."""
    with db_conn() as conn:
        rows = conn.execute(
            "SELECT ts, ok, details_json FROM audit_log "
            "WHERE op = 'bot_event' "
            "ORDER BY ts DESC LIMIT 50"
        ).fetchall()
    import json as _json
    events = []
    for r in rows:
        det = {}
        try:
            det = _json.loads(r["details_json"] or "{}")
        except Exception:
            pass
        events.append({
            "ts": r["ts"],
            "ok": bool(r["ok"]),
            "status": det.get("status"),
            "elapsed_sec": det.get("elapsed_sec"),
            "error": det.get("error"),
            "duplicate": det.get("duplicate"),
        })
    # Consecutive failures from the most-recent end. We count any
    # event whose status is in {error, no-arrival, stopped} — those
    # are the ones the user wants to be paged about. 'triggered' is
    # an in-flight marker (the run hasn't resolved yet) so it doesn't
    # break a streak in either direction.
    FAIL = {"error", "no-arrival", "stopped"}
    GOOD = {"arrived"}
    consecutive_failures = 0
    last_failure = None
    last_success = None
    for e in events:
        if e["status"] in GOOD:
            last_success = e
            break
        if e["status"] in FAIL:
            consecutive_failures += 1
            if last_failure is None:
                last_failure = e
        # 'triggered' (still in flight) — skip without breaking
    return {
        "consecutive_failures": consecutive_failures,
        "last_failure": last_failure,
        "last_success": last_success,
        "events": events[:20],
        "now": dt_util.now_utc().isoformat(),
    }


def _per_user_sid_chrono(
    conn,
    table: str,
    usernames,
    mode: str,
    extra_join_predicate: str = "",
) -> dict[str, int]:
    """For each username in `usernames`, return the snapshot_id where it
    appeared chronologically first (mode='first') or last (mode='last') in
    `table`. Replaces the older MIN/MAX(snapshot_id) queries — those returned
    the row with the smallest/largest id, which is no longer the same as
    chronological order once out-of-order imports are allowed.

    `extra_join_predicate` lets a caller require an additional condition on
    the same snapshot row (used for the mutuals query, where 'first' means
    'first snapshot they were in BOTH followers AND following')."""
    if not usernames:
        return {}
    direction = "ASC" if mode == "first" else "DESC"
    placeholders = ",".join("?" * len(usernames))
    rows = conn.execute(
        f"""
        SELECT username, snapshot_id FROM (
            SELECT t.username, t.snapshot_id,
                   ROW_NUMBER() OVER (
                       PARTITION BY t.username
                       ORDER BY s.taken_at {direction}, s.id {direction}
                   ) AS rn
            FROM {table} t
            JOIN snapshots s ON s.id = t.snapshot_id
            {extra_join_predicate}
            WHERE t.username IN ({placeholders})
        ) AS x WHERE rn = 1
        """,
        list(usernames),
    ).fetchall()
    return {r["username"]: int(r["snapshot_id"]) for r in rows}


# ---------- error handling: surface ValueError as 400 instead of 500 ----------

@app.exception_handler(ValueError)
async def value_error_handler(_: Request, exc: ValueError):
    return JSONResponse(status_code=400, content={"detail": str(exc)})


# ---------- health & summary ----------

@app.get("/api/health")
def health():
    with _last_warm_lock:
        last_warm = dict(_last_warm)
    # `warm_degraded` is {key: consecutive_fail_count} for any warm step that
    # has failed >= _WARM_DEGRADED_THRESHOLD passes in a row; an empty dict
    # means every step is healthy.
    # L2: cheap ops stats for the health dashboard — file stat() calls and
    # in-memory counters only, NO queries against the DB. A growing WAL
    # despite the post-warm checkpoint, DB file bloat, or an unbounded
    # _cache are all things worth alerting on; uptime distinguishes "just
    # restarted" from "wedged for hours". stat() failures (e.g. a scratch
    # boot pointed at a DB that hasn't been created yet) degrade to 0
    # rather than raising — health must never itself 500.
    import time as _health_time

    try:
        db_size_bytes = DB_PATH.stat().st_size
    except OSError:
        db_size_bytes = 0
    try:
        wal_size_bytes = (DATA_DIR / (DB_PATH.name + "-wal")).stat().st_size
    except OSError:
        wal_size_bytes = 0

    now_monotonic = _health_time.monotonic()
    # Only entries _cache_set() has actually (re)computed in this process
    # carry a timestamp — see _cache_entry_written_at's definition above for
    # why disk-cache-restored entries are deliberately left out rather than
    # mixing wall-clock and monotonic origins.
    cache_entry_ages_seconds = {
        key: round(now_monotonic - written_at, 1)
        for key, written_at in _cache_entry_written_at.items()
    }

    return {
        "ok": True,
        "version": app.version,
        "last_warm": last_warm,
        "warm_degraded": _warm_degraded_view(),
        "db_size_bytes": db_size_bytes,
        "wal_size_bytes": wal_size_bytes,
        "cache_keys": len(_cache),
        "cache_entry_ages_seconds": cache_entry_ages_seconds,
        "uptime_seconds": round(now_monotonic - _PROCESS_START_MONOTONIC, 1),
    }


def _data_age_hours(taken_at: str | None) -> float | None:
    """Age of the latest snapshot in hours, computed against the current
    wall clock. `taken_at` is the naive-but-UTC ISO string this codebase
    stores (see db.parse_label_to_iso / utc_now_iso). We do the timezone
    math server-side so the client never has to — it just gets a float.

    MUST be called in the request path (not inside the cached compute) so
    it reflects current time on every request, not cache-write time."""
    if not taken_at:
        return None
    # dt_util.parse_utc tolerates both the naive form ("2026-04-30T14:31:18")
    # and the aware fallback ("...+00:00") that utc_now_iso produces, and
    # never raises.
    dt = dt_util.parse_utc(taken_at)
    if dt is None:
        return None
    age = (dt_util.now_utc() - dt).total_seconds() / 3600.0
    # Clamp tiny negatives (clock skew / export labelled slightly ahead)
    # to 0 so the client never sees a "data from the future" age.
    return max(0.0, age)


@app.get("/api/home")
def home():
    """Single endpoint that powers the home screen. Cached on snapshot+tag versions."""
    payload = _cached("home", _home_compute)
    # data_age_hours is time-varying, so it must NOT be frozen inside the
    # cached compute. Derive it FRESH here from the static, cache-safe
    # latest_snapshot_taken_at on every request.
    payload = {
        **payload,
        "data_age_hours": _data_age_hours(payload.get("latest_snapshot_taken_at")),
    }
    return payload


# Anchored to the DB's directory rather than a CWD-relative "data/..."
# literal — the server only ever worked from a bare relative path because
# launchd pins WorkingDirectory for the live process; a boot from any
# other CWD would silently read/write the wrong file. Mirrors the
# _DISK_CACHE_PATH idiom already used elsewhere in this file. The .bak
# and .corrupt-<ts> siblings _alerts_cache_read/_alerts_cache_write create
# are derived FROM this path (cache_path.with_name(...)), so anchoring it
# here is the only place that needs to change.
_ALERTS_CACHE_PATH = DB_PATH.parent / "alerts_cache.json"


def _alerts_cache_quarantine(cache_path: Path, err: Exception) -> None:
    """Preserve a corrupt alerts_cache.json for inspection instead of
    silently discarding it: rename it to `<name>.corrupt-<unix_ts>` (a
    plain rename, so worst case it just sits there — nothing under data/
    is ever deleted by this path). Logs loudly either way, since a
    corrupt cache file usually means something upstream (a crash
    mid-write, a full disk) is worth knowing about."""
    import os
    import time
    corrupt_path = cache_path.with_name(f"{cache_path.name}.corrupt-{int(time.time())}")
    try:
        os.replace(cache_path, corrupt_path)
        log.warning(
            f"[alerts-cache] {cache_path} failed to parse ({err}); quarantined "
            f"to {corrupt_path.name} and attempting recovery from .bak"
        )
    except OSError as replace_err:
        log.error(
            f"[alerts-cache] {cache_path} failed to parse ({err}); quarantine "
            f"rename ALSO failed ({replace_err}) — corrupt file left in place"
        )


def _alerts_cache_read(cache_path: Path) -> dict:
    """Load alerts_cache.json. A parse failure must never silently fall
    back to `{}` and get treated as "no history yet" — that's what used
    to erase the user's ack baseline and flash every currently-open alert
    as "new" the moment the cache got corrupted (crash mid-write, full
    disk, etc.), because the empty `{}` was then written straight back
    out as the new baseline. Instead: quarantine the corrupt file (see
    _alerts_cache_quarantine — renamed, not deleted, so it's inspectable)
    and try to recover the baseline from the `.bak` sibling that
    _alerts_cache_write keeps in sync on every successful save. Only
    returns `{}` when there's genuinely nothing to recover (no file yet,
    or corrupt with no usable .bak) — that case is still logged, just not
    fatal to the caller."""
    import json
    if not cache_path.exists():
        return {}
    try:
        return json.loads(cache_path.read_text())
    except Exception as e:
        _alerts_cache_quarantine(cache_path, e)
        bak_path = cache_path.with_name(cache_path.name + ".bak")
        if not bak_path.exists():
            log.warning("[alerts-cache] no .bak sibling to recover from; starting fresh")
            return {}
        try:
            recovered = json.loads(bak_path.read_text())
        except Exception as e2:
            log.error(f"[alerts-cache] .bak sibling also unreadable ({e2}); starting fresh")
            return {}
        log.info(f"[alerts-cache] recovered baseline from {bak_path.name}")
        return recovered


def _alerts_cache_write(cache_path: Path, payload: dict) -> None:
    """Persist alerts_cache.json atomically (tmp + os.replace, mirroring
    _disk_cache_save's pattern), and keep a `.bak` sibling in sync — also
    atomically — so a future corrupt read always has something recent to
    recover from via _alerts_cache_read."""
    import json
    import os
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload)
    tmp = cache_path.with_name(cache_path.name + ".tmp")
    tmp.write_text(text)
    os.replace(tmp, cache_path)
    bak_path = cache_path.with_name(cache_path.name + ".bak")
    bak_tmp = cache_path.with_name(cache_path.name + ".bak.tmp")
    bak_tmp.write_text(text)
    os.replace(bak_tmp, bak_path)


@app.post("/api/alerts/ack")
def alerts_ack():
    """Acknowledge the current alert set — copies the latest computed
    `keys` into `baseline_keys`. Subsequent /api/home calls will then
    treat all currently-listed alerts as not-new. Anything new that
    appears in a future snapshot will be flagged is_new=true and stay
    flagged until the user acks again. Idempotent.

    A corrupt alerts_cache.json is recovered from its `.bak` sibling
    rather than silently treated as empty (see _alerts_cache_read) — an
    ack must never be the thing that erases the user's baseline."""
    cache_path = _ALERTS_CACHE_PATH
    existed = cache_path.exists()
    cache = _alerts_cache_read(cache_path)
    if not cache:
        # Nothing to acknowledge either way: genuinely no cache yet, or a
        # corrupt cache with no recoverable .bak (already quarantined +
        # logged inside _alerts_cache_read). Both are inert, not errors —
        # the note field keeps the two distinguishable for debugging.
        note = "no cache yet" if not existed else "cache unreadable, no backup to recover"
        return {"ok": True, "acknowledged_count": 0, "note": note}
    keys = sorted(set(cache.get("keys") or []))
    cache["baseline_keys"] = keys
    _alerts_cache_write(cache_path, cache)
    # Reflect the ack in the served payload WITHOUT faking a snapshot
    # change. The old `_bump_snapshot_version()` here invalidated every
    # heavy cache, lit the "Incorporating snapshot data…" calibration
    # banner, and kicked a 30-100s four-key rewarm — on every mark-read
    # click, which is why the banner seemed permanent during normal use.
    # An ack only flips is_new flags, so patch the cached home payload in
    # place; the baseline written above keeps every future recompute (and
    # the background reprewarm, if one is already running) consistent.
    entry = _cache.get("home")
    if entry is not None:
        alerts = (entry[1] or {}).get("alerts") or {}
        for a in (alerts.get("stateful") or []) + (alerts.get("diff") or []):
            a["is_new"] = False
        # baseline == current keys ⇒ nothing is "cleared" anymore either.
        alerts["cleared_count"] = 0
        alerts["cleared_sample"] = []
    return {"ok": True, "acknowledged_count": len(keys)}


def _home_compute():
    with db_conn() as conn:
        snaps = q.list_snapshots(conn)
        latest = q.latest_id(conn)
        previous = q.previous_id(conn, latest) if latest is not None else None

        # Latest snapshot's taken_at — hoisted out of the if-latest
        # extension-bridge branch so it's available on every return path
        # (including the no-snapshot case). Stored as a naive-but-UTC ISO
        # string (see db.parse_label_to_iso / utc_now_iso). Static per
        # snapshot, so it's safe to live in the snapshot-keyed cache; the
        # time-varying *age* is computed fresh in the /api/home endpoint.
        latest_taken_at = None
        if latest is not None:
            _ta_row = conn.execute(
                "SELECT taken_at FROM snapshots WHERE id = ?", (latest,)
            ).fetchone()
            latest_taken_at = _ta_row["taken_at"] if _ta_row else None

        summary = None
        # Membership sets derived from the latest snapshot, used further down
        # to build bucket counts / previews. Seed them empty so the
        # no-snapshot case (latest is None → the block below is skipped) still
        # computes a valid all-empty home payload instead of raising
        # UnboundLocalError on a fresh DB. Overwritten below when a snapshot
        # exists.
        active_followers: set[str] = set()
        active_following: set[str] = set()
        active_incoming: set[str] = set()
        ever_pending_observed: set[str] = set()
        suppressed_home: set[str] = set()
        request_dropped: set[str] = set()
        if latest is not None:
            curr = q.snapshot_data(conn, latest)

            # Cumulative across all history, walked by chronological order
            # (taken_at, not id — that's what makes diffs adjacent in time when
            # an older export was imported after a newer one): every account
            # that ever dropped out of followers / following between two
            # consecutive snapshots, with the IG same-transition "bounce"
            # flicker filtered out (a follower momentarily re-surfacing as an
            # incoming request, or a follow momentarily re-surfacing as a
            # pending request, in the very next snapshot). The whole
            # per-transition fold is pushed into SQLite and memoised per
            # snapshot version — see _memo_ever_transitions / q.ever_departed_sets.
            # This replaces materialising dict[snapshot_id]->set for
            # followers/following/pending/incoming (~14M rows) on every compute.
            ever_unfollowed_you, ever_left_following = _memo_ever_transitions(conn)
            ever_self = q.ever_self_unfollowed(conn)
            # "Came back" filter: an account currently in following (or
            # followers) didn't remove you / didn't unfollow you — they had
            # a one-snapshot blip in some past export and reappeared. The
            # latest snapshot's pending/incoming sets are NOT subtracted
            # here — those are now handled per-transition above.
            ever_removed = ever_left_following - ever_self - curr.following
            # Split the inbound "they ended their following of me" set:
            #   ever_unfollowed_you (strict): they unfollowed, you didn't
            #     also unfollow — pure inbound action.
            #   mutual_breaks: both ends broke — they dropped AND you also
            #     unfollowed (or removed them as a follower).
            #
            # NOTE: previously these subtracted `curr.followers` to filter
            # out accounts that "came back" (returned to followers in a
            # later snapshot). That hid real historical events from view —
            # if 9 people unfollowed you in snapshot #904 and 8 of them
            # later sent a new request that you accepted, the cumulative
            # count showed only 1. The unfollow event still happened. The
            # row's per-account 'current relation' field already shows
            # whether they're back, so the user has the came-back signal
            # without having events erased from history.
            ever_unfollowed_you_inbound = ever_unfollowed_you - ever_self
            mutual_breaks = ever_unfollowed_you & ever_self

            # Strip rename chains so renames don't inflate "they unfollowed/removed you" counts.
            alias_map = _memo_alias_map(conn)
            def aliases_active(u: str, in_set: set[str]) -> bool:
                chain = alias_map.get(u)
                if not chain:
                    return False
                return any(a in in_set for a in chain if a != u)

            ever_unfollowed_you_inbound = {u for u in ever_unfollowed_you_inbound if not aliases_active(u, curr.followers)}
            mutual_breaks = {u for u in mutual_breaks if not aliases_active(u, curr.followers)}
            ever_removed = {u for u in ever_removed if not aliases_active(u, curr.following)}

            # NOTE: previously these three historical-event counters
            # subtracted `suppressed_home` (deactivated/unavailable/random
            # tagged users). That's wrong for HISTORICAL counts —
            # users typically get tagged 'unavailable' BECAUSE they
            # unfollowed and went private/deactivated. Subtracting the
            # tag was hiding the very events the counter is supposed
            # to memorialise. Removed: ever_unfollowed_you_inbound 18
            # → 36, ever_removed 2 → 14. Active-relationship counts
            # below still use suppressed_home — that's appropriate
            # there because they describe current state.
            suppressed_home = (
                {r["username"] for r in tags_mod.list_with_flag(conn, "deactivated")}
                | {r["username"] for r in tags_mod.list_with_flag(conn, "unavailable")}
                | {r["username"] for r in tags_mod.list_with_flag(conn, "random_request")}
            )
            # random_request is the EXCEPTION to the historical-counts
            # rule: a random-request tag means the user has confirmed
            # the account was spam/noise, not a real follower
            # relationship. Briefly appearing in followers due to IG
            # export flicker quirks shouldn't count as "they unfollowed
            # you." deactivated/unavailable stay un-subtracted (real
            # accounts that went private/deactivated — see comment
            # above), but random_request is removed from event-history
            # counts and lists.
            random_tagged_home = {r["username"] for r in tags_mod.list_with_flag(conn, "random_request")}
            ever_unfollowed_you = ever_unfollowed_you_inbound | mutual_breaks
            mb_you_first_home, mb_they_first_home = q.split_mutual_breaks_by_initiator(conn, mutual_breaks)

            # Drop anyone who's now following you back — they re-followed, so
            # they're no longer "an unfollower you still follow". History is
            # still in the activity log.
            still_follow_them = (ever_unfollowed_you & curr.following) - curr.followers

            # Cumulative ever_incoming_requests: total inbound interest across
            # the full snapshot history. Defined as the union of:
            #   - every account ever observed in incoming_follow_requests
            #     (the small set IG actually exports — only currently-pending
            #     requests at the moment of each export)
            #   - every account ever observed in your followers across all
            #     snapshots (each of those followers requested to follow you
            #     at some point, even if that request resolved before we
            #     started snapshotting; IG just doesn't keep the request log
            #     once you accept)
            # This is the broadest approximation we can make from the export
            # data — IG only retains a few weeks of the request itself, but
            # the resulting follow is permanent in followers_*.json.
            ever_incoming_observed = {
                r["username"]
                for r in conn.execute("SELECT DISTINCT username FROM incoming_follow_requests").fetchall()
            }
            ever_followed_you = {
                r["username"]
                for r in conn.execute("SELECT DISTINCT username FROM followers").fetchall()
            }
            ever_incoming = ever_incoming_observed | ever_followed_you
            # Strict "incoming request rejected" — appeared in incoming at
            # some snapshot AND never made it into your followers across
            # any snapshot. Excluding ever_followed_you is what makes this
            # a real rejected list rather than "you accepted, then later
            # removed them as a follower".
            incoming_request_dropped = ever_incoming_observed - ever_followed_you - curr.incoming_requests

            ever_pending_observed = {
                r["username"]
                for r in conn.execute(
                    "SELECT DISTINCT username FROM pending_follow_requests "
                    "WHERE source_label IN ('pending_follow_requests', 'both')"
                ).fetchall()
            }
            ever_following = {
                r["username"]
                for r in conn.execute("SELECT DISTINCT username FROM following").fetchall()
            }
            # Cumulative outgoing requests across history. Union of every
            # observed pending request + every account ever in following
            # (each follow implies a request happened at some point — IG
            # only retains the request log a few weeks).
            ever_requested_outgoing = ever_pending_observed | ever_following
            # Strict "request fizzled" — sent a request that NEVER ended
            # up in the following set. Excluding ever_following is what
            # makes this a real "rejected" list rather than a "you
            # followed-then-unfollowed" list.
            #
            # Treat the live extension scrape as a TIE-BREAKER, not a
            # blanket grace window. v1's grace window (last-seen-in-
            # pending within 35 days) collapsed the count from 67 → 7
            # because every recent snapshot has a thousand pending
            # users — far too aggressive. Just trust the export's
            # current pending state, then let extension observations
            # override on a per-user basis.
            ext_still_requested = {
                r["username"] for r in conn.execute(
                    "SELECT username FROM profile_observations "
                    "WHERE follow_button_state = 'requested'"
                ).fetchall()
            }
            request_dropped = ever_pending_observed - ever_following - curr.pending - ext_still_requested

            # Active-relationship counts: subtract suppressed_home so that
            # accounts the user has tagged deactivated / unavailable / random
            # don't pad the "active" totals. Same rule the Lists view applies
            # to its non-bucket sections — keeps home and lists in sync.
            active_followers = curr.followers - suppressed_home
            active_following = curr.following - suppressed_home
            active_pending = curr.pending - suppressed_home
            active_incoming = curr.incoming_requests - suppressed_home

            # Extension-bridged pending/following: union in the rows the
            # extension recorded as "requested" / "following" that the
            # latest export doesn't have yet — IG ships exports every
            # ~25 min so anything you did in between needs to be
            # reflected here.
            #
            # CRITICAL FRESHNESS GATE (added after a sanity-check
            # showed Following inflating by ~55 stale entries on top
            # of the export): only bridge observations made AFTER the
            # latest snapshot was taken. Older observations are
            # superseded by the export — if the export doesn't list
            # them anymore, you've unfollowed them since and the
            # observation is stale.
            # latest_taken_at was hoisted to the top of _home_compute.
            if latest_taken_at:
                _obs_following = {
                    r["username"] for r in conn.execute(
                        "SELECT username FROM profile_observations "
                        "WHERE follow_button_state = 'following' "
                        "AND observed_at > ?",
                        (latest_taken_at,),
                    ).fetchall()
                }
                _obs_requested = {
                    r["username"] for r in conn.execute(
                        "SELECT username FROM profile_observations "
                        "WHERE follow_button_state = 'requested' "
                        "AND observed_at > ?",
                        (latest_taken_at,),
                    ).fetchall()
                }
                # follow_back_available = "they follow you, you don't
                # follow them back yet." Authoritative signal that
                # they're a follower. Fresh observations are bridged
                # into the Followers count the same way we bridge
                # Following — handles the export-lag gap where IG's UI
                # count includes new followers our latest export
                # doesn't have yet. User-confirmed against IG UI:
                # IG shows 2008, export has 2007, extension caught the
                # +1 via this state.
                _obs_follow_back = {
                    r["username"] for r in conn.execute(
                        "SELECT username FROM profile_observations "
                        "WHERE follow_button_state = 'follow_back_available' "
                        "AND observed_at > ?",
                        (latest_taken_at,),
                    ).fetchall()
                }
            else:
                _obs_following = set()
                _obs_requested = set()
                _obs_follow_back = set()
            ext_bridged_pending = _obs_requested - suppressed_home - active_pending - active_following
            ext_bridged_following = _obs_following - suppressed_home - active_following
            ext_bridged_followers = _obs_follow_back - suppressed_home - active_followers
            active_pending = active_pending | ext_bridged_pending
            active_following = active_following | ext_bridged_following
            active_followers = active_followers | ext_bridged_followers

            summary = {
                "snapshot_id": latest,
                "followers": len(active_followers),
                "following": len(active_following),
                "mutuals": len(active_followers & active_following),
                "not_following_you_back": len(active_following - active_followers - active_incoming),
                "feeder_accounts": len(active_followers - active_following),
                "pending": len(active_pending),
                "incoming_requests": len(active_incoming),
                # Cumulative (ever) counts:
                # ever_unfollowed_you = the broad event log. Includes
                # pure inbound + BOTH halves of every mutual break
                # (mb_they_first and mb_you_first), with no random_
                # request filter. The noise-filtered, "they unfollowed
                # first" view is `rats` below.
                "ever_unfollowed_you": len(ever_unfollowed_you_inbound | mutual_breaks),
                # rats = strict subset: pure inbound + mb_they_first,
                # minus random_request AND unavailable-tagged accounts.
                # The user's mental "people who actually unfollowed me
                # first, that I care about" list. mb_you_first omitted
                # because the user initiated those. unavailable is
                # filtered (per user 2026-05-06): pages they can't
                # see anymore aren't worth surfacing in this view,
                # even though we keep them in the broader event log.
                "rats": len(
                    (ever_unfollowed_you_inbound | mb_they_first_home)
                    - random_tagged_home
                    - {r["username"] for r in tags_mod.list_with_flag(conn, "unavailable")}
                ),
                "mutual_break_you_first": len(mb_you_first_home - random_tagged_home),
                "mutual_break_they_first": len(mb_they_first_home - random_tagged_home),
                "ever_removed_you_as_follower": len(ever_removed - random_tagged_home),
                "ever_you_unfollowed": len(ever_self - random_tagged_home),
                "still_follow_after_drop": len(still_follow_them),
                "ever_incoming_requests": len(ever_incoming),
                "ever_requested_outgoing": len(ever_requested_outgoing),
                "incoming_request_dropped": len(incoming_request_dropped),
                "request_dropped": len(request_dropped),
                "deactivated_tagged": len(tags_mod.list_with_flag(conn, "deactivated")),
                "unavailable_tagged": len(tags_mod.list_with_flag(conn, "unavailable")),
                "random_request_tagged": len(tags_mod.list_with_flag(conn, "random_request")),
                "to_follow_tagged": len(tags_mod.list_with_flag(conn, "to_follow")),
                "star_tagged": len(tags_mod.list_with_flag(conn, "star")),
            }

        bucket_counts = {
            "favorites": len(tags_mod.list_with_flag(conn, "favorite")),
            "want_remove": len(tags_mod.list_with_flag(conn, "want_remove")),
            "watchlist": len(tags_mod.list_with_flag(conn, "watchlist")),
            "deactivated": len(tags_mod.list_with_flag(conn, "deactivated")),
            "unavailable": len(tags_mod.list_with_flag(conn, "unavailable")),
            "random_request": len(tags_mod.list_with_flag(conn, "random_request")),
            "now_public": len(tags_mod.list_with_flag(conn, "now_public")),
            "to_follow": len(tags_mod.list_with_flag(conn, "to_follow")),
            "star": len(tags_mod.list_with_flag(conn, "star")),
            "with_notes": conn.execute(
                "SELECT COUNT(*) AS c FROM profile_tags "
                "WHERE notes IS NOT NULL AND TRIM(notes) != ''"
            ).fetchone()["c"],
        }

        # Public-followback / private-accepted-no-followback breakdowns.
        # The dashboard's mutuals total includes both kinds — these
        # carve out the subsets so the user can see who's actually
        # reciprocating (public mutual = trivially mutual since neither
        # side gates on accept) vs. who let them in but didn't return
        # the follow (private account accepted the request but didn't
        # follow back). The latter is a useful "soft-rejection" signal
        # for follow-management.
        relbreak_users = sorted(
            (active_followers & active_following)
            | ((active_following - active_followers) & ever_pending_observed)
        )
        # Snapshot-scoped privacy cache shared between relbreak_priv below
        # and compute_alerts()'s internal lookups (watchlist / want-remove
        # / incoming-pending), which often cover overlapping usernames
        # within the same home compute. Populated lazily, extended on
        # miss, so privacy_status_bulk's per-user DB scan runs once per
        # username per compute instead of once per caller. (A
        # snapshot-version-wide memo would cover more callers; until that
        # exists, this is scoped locally to one _home_compute call.)
        _privacy_cache: dict[str, str] = {}

        def _privacy_resolver(usernames: list[str]) -> dict[str, str]:
            missing = [u for u in usernames if u not in _privacy_cache]
            if missing:
                _privacy_cache.update(q.privacy_status_bulk(conn, missing))
            return {u: _privacy_cache.get(u, "unknown") for u in usernames}

        relbreak_priv = _privacy_resolver(relbreak_users)
        public_followed_back = sorted(
            u for u in (active_followers & active_following)
            if relbreak_priv.get(u, "unknown") in ("public", "likely_public")
        )
        private_accepted_no_follow_back = sorted(
            u for u in ((active_following - active_followers) & ever_pending_observed)
            if relbreak_priv.get(u, "unknown") in ("private", "likely_private")
        )
        # Cap previews at 50 each so the dashboard JSON stays bounded.
        # The full lists live in /api/dashboard sections (added below).
        bucket_counts["public_followed_back"] = len(public_followed_back)
        bucket_counts["private_accepted_no_follow_back"] = len(private_accepted_no_follow_back)
        # "Follow Request Rejected" — outbound requests that never made
        # it into the following set. `request_dropped` is computed
        # above (line ~438) inside the latest-snapshot branch; reuse
        # it here. Suppress users we've tagged as deactivated / random /
        # unavailable so the home count matches the Lists view's
        # request_dropped section.
        request_rejected_home = sorted(set(request_dropped) - suppressed_home)
        bucket_counts["request_dropped"] = len(request_rejected_home)

        # Build per-username timestamp maps for the three home cards.
        # Each card shows TWO timestamps: the action you took, and
        # the action they took (or our best estimate of when their
        # action happened).
        #
        # `followers_ts_home`: when they started following you (current
        #   snapshot's followers row). IG records this exact second.
        # `following_ts_home`: when you started following them (current
        #   snapshot's following row). For private accepted, this
        #   doubles as the "they accepted" timestamp because IG only
        #   creates the following row at the moment of acceptance.
        # `pending_ts_home`: when you sent the request (MAX
        #   export_timestamp across all snapshot pending rows — IG
        #   records this once and it's stable across exports).
        # `last_pending_taken_at_home`: for users no longer in pending,
        #   the taken_at of the last snapshot we saw them in pending.
        #   Used as a "rejected/expired around or after this time"
        #   estimate for the Follow Request Rejected card.
        followers_ts_home = {
            r["username"]: r["export_timestamp"]
            for r in conn.execute(
                "SELECT username, export_timestamp FROM followers WHERE snapshot_id = ?",
                (latest,),
            ).fetchall()
        }
        following_ts_home = {
            r["username"]: r["export_timestamp"]
            for r in conn.execute(
                "SELECT username, export_timestamp FROM following WHERE snapshot_id = ?",
                (latest,),
            ).fetchall()
        }
        pending_ts_home = {
            r["username"]: r["ts"]
            for r in conn.execute(
                "SELECT username, MAX(export_timestamp) AS ts "
                "FROM pending_follow_requests "
                "WHERE source_label IN ('pending_follow_requests', 'both') "
                "GROUP BY username"
            ).fetchall()
        }
        # Earliest-observed incoming-request timestamp per username.
        # MIN because export_timestamp is when THEY made the request
        # (stable across exports), so the earliest sighting is closest
        # to truth — same pattern alerts.py uses for "they requested".
        incoming_ts_home = {
            r["username"]: r["ts"]
            for r in conn.execute(
                "SELECT username, MIN(export_timestamp) AS ts "
                "FROM incoming_follow_requests "
                "GROUP BY username"
            ).fetchall()
        }
        # Last-seen-in-pending: for the Follow Request Rejected card,
        # the rejection happened sometime after this snapshot's
        # taken_at. Stored as ISO string from the snapshots table.
        last_pending_taken_at_home: dict[str, str | None] = {}
        for r in conn.execute(
            "SELECT pfr.username, MAX(s.taken_at) AS last_seen "
            "FROM pending_follow_requests pfr "
            "JOIN snapshots s ON s.id = pfr.snapshot_id "
            "WHERE pfr.source_label IN ('pending_follow_requests', 'both') "
            "GROUP BY pfr.username"
        ).fetchall():
            last_pending_taken_at_home[r["username"]] = r["last_seen"]
        # Sort each preview list by its relevant timestamp, newest
        # first. Username fallback for users without timestamps so
        # they still appear (just at the bottom). Previously capped
        # at 50 each, which made the home cards show a misleading
        # "50" in the heading (= preview length) regardless of the
        # true count. These bucket sizes are bounded by the user's
        # active follow graph so the JSON stays reasonable.
        def _by_ts_desc(users, ts_map):
            return sorted(users, key=lambda u: (-(ts_map.get(u) or 0), u))
        public_followed_back_preview = [
            {
                "username": u,
                "ts": followers_ts_home.get(u),
                "ts2": following_ts_home.get(u),
            }
            for u in _by_ts_desc(public_followed_back, followers_ts_home)
        ]
        # Sort accepted-but-not-followed-back private accounts by:
        #   1. when they accepted my request (oldest first)
        #   2. tiebreak: when I originally requested them (oldest first)
        #   3. final tiebreak: username alphabetical
        # IG often accepts requests in batches with identical
        # timestamps, so the request-time tiebreak preserves the
        # actual chronology within a single batch.
        private_accepted_preview = [
            {
                "username": u,
                "ts": pending_ts_home.get(u),
                "ts2": following_ts_home.get(u),
            }
            for u in sorted(
                private_accepted_no_follow_back,
                key=lambda u: (
                    following_ts_home.get(u) or 0,
                    pending_ts_home.get(u) or 0,
                    u,
                ),
            )
        ]
        request_dropped_preview = [
            {
                "username": u,
                "ts": pending_ts_home.get(u),
                # last-seen-in-pending is an ISO string (taken_at), not
                # an int — render as-is on the client.
                "ts2_iso": last_pending_taken_at_home.get(u),
            }
            for u in _by_ts_desc(request_rejected_home, pending_ts_home)
        ]
        # Currently-requesting-to-follow-you preview: every account in
        # the latest snapshot's incoming_requests that the user hasn't
        # tagged-away (deactivated / unavailable / random / etc.). The
        # Lists view has the same data as "Requests to follow you" but
        # this surfaces it on the home page so the user can act on new
        # incoming requests without drilling in.
        incoming_pending_preview = [
            {
                "username": u,
                "ts": incoming_ts_home.get(u),
            }
            for u in _by_ts_desc(sorted(active_incoming), incoming_ts_home)
        ]

        # Inline preview of noted accounts so the home-page card can
        # show the actual usernames (and a note snippet) instead of
        # just a count. The Notes count heading uses bucket_counts
        # (true total) — capping the inline list made it inconsistent
        # with the heading (heading "302" + 50 entries shown).
        noted_rows = conn.execute(
            "SELECT username, notes FROM profile_tags "
            "WHERE notes IS NOT NULL AND TRIM(notes) != '' "
            "ORDER BY updated_at DESC"
        ).fetchall()
        noted_users = [
            {"username": r["username"], "note": r["notes"]}
            for r in noted_rows
        ]

        # Alert diff: compare current alert set against the user's
        # acknowledged baseline. An alert is "new" if its key isn't in
        # the baseline — and it STAYS new across multiple snapshot
        # imports until the user explicitly clicks "Mark read"
        # (POST /api/alerts/ack).
        #
        # Cache shape (_ALERTS_CACHE_PATH, next to the DB):
        #   {
        #     "baseline_keys": [...],   # the set the user last ack'd
        #     "keys": [...],            # current snapshot's alert set
        #     "snapshot_id": int,       # which snapshot `keys` is from
        #   }
        #
        # Previously this auto-rotated baseline on every new snapshot,
        # which hid alerts that became new mid-window. User feedback:
        # if 3 exports land between visits, alerts from all 3 should
        # stay flagged until acknowledged.
        #
        # Reuse the same _privacy_resolver cache relbreak_priv populated
        # above instead of letting compute_alerts run its own independent
        # privacy_status_bulk scans.
        alerts = alerts_mod.compute_alerts(conn, privacy_resolver=_privacy_resolver)
        try:
            cache_path = _ALERTS_CACHE_PATH
            # A parse failure here must NOT proceed with cache = {} — that
            # silently rewrites the file with an empty baseline, flashing
            # every current alert as "new". _alerts_cache_read quarantines
            # a corrupt file and recovers from its .bak sibling instead.
            cache = _alerts_cache_read(cache_path)
            curr_keys = set()
            for a in (alerts.get("stateful") or []) + (alerts.get("diff") or []):
                k = f"{a.get('kind')}:{a.get('username')}"
                curr_keys.add(k)
            # Migration: old caches had `prev_keys` not `baseline_keys`.
            # Treat the legacy prev_keys as the initial baseline.
            baseline_keys = set(
                cache.get("baseline_keys")
                if cache.get("baseline_keys") is not None
                else cache.get("prev_keys") or []
            )
            # Persist current keys + baseline (baseline only mutates on ack).
            _alerts_cache_write(cache_path, {
                "snapshot_id": latest,
                "keys": sorted(curr_keys),
                "baseline_keys": sorted(baseline_keys),
            })
            # Annotate each current alert with is_new.
            for a in (alerts.get("stateful") or []) + (alerts.get("diff") or []):
                k = f"{a.get('kind')}:{a.get('username')}"
                a["is_new"] = (k not in baseline_keys)
            # Cleared count + sample (in baseline but no longer present).
            cleared = baseline_keys - curr_keys
            alerts["cleared_count"] = len(cleared)
            alerts["cleared_sample"] = sorted(cleared)[:10]
        except Exception as e:
            # Don't let diff failures break the home payload
            log.error(f"alerts diff failed: {e}")
        return {
            "summary": summary,
            "alerts": alerts,
            "bucket_counts": bucket_counts,
            "snapshot_count": len(snaps),
            "noted_users": noted_users,
            # Inline previews (capped) so the home cards can list the
            # actual usernames without a second round-trip. Full lists
            # live under /api/dashboard sections.
            "public_followed_back": public_followed_back_preview,
            "private_accepted_no_follow_back": private_accepted_preview,
            "request_dropped": request_dropped_preview,
            "incoming_pending": incoming_pending_preview,
            # Naive-but-UTC ISO of the latest snapshot, or null. STATIC per
            # snapshot, so it's safe inside this snapshot-version-keyed
            # cache. The /api/home endpoint derives a FRESH data_age_hours
            # from this on every request (see home()).
            "latest_snapshot_taken_at": latest_taken_at,
        }


# ---------- snapshots ----------

@app.get("/api/snapshots")
def get_snapshots():
    with db_conn() as conn:
        return [
            {
                "id": s.id,
                "label": s.label,
                "created_at": s.created_at,
                "source_path": s.source_path,
            }
            for s in q.list_snapshots(conn)
        ]


@app.delete("/api/snapshots/{snapshot_id}")
def delete_snapshot(snapshot_id: int):
    with db_conn() as conn:
        q.delete_snapshot(conn, snapshot_id)
    _bump_snapshot_version()
    return {"deleted": snapshot_id}


@app.get("/api/activity-log")
def get_activity_log():
    # Activity log doesn't read tags — only snapshot data. Tag writes
    # don't need to invalidate it.
    # Tag version is a dep now: the activity log filters out accounts
    # tagged unavailable/deactivated/random_request, so a tag toggle should
    # invalidate the cached log.
    return _cached("activity_log", _activity_log_compute, deps=_DEPS_BOTH)


def _activity_log_compute():
    """Flat chronological feed: one entry per (username × event), newest
    first. Each entry is a single thing that happened between two
    consecutive chronological snapshots.

    Two precision improvements over the snapshot-pair model:

    1. Creation events (someone started following you, you followed someone,
       you sent a request, they sent you a request) carry the EXACT IG
       export_timestamp from the underlying row, not just the snapshot's
       taken_at. Inbound unfollows expose a bounded interval because IG
       only tells us they were present in the previous snapshot and gone
       in the current one. Other disappearances fall back to the current
       snapshot's taken_at because the underlying data is gone.

    2. Resolution events split based on current state so the user sees what
       actually happened: 'they_accepted' vs 'pending_withdrawn',
       'you_accepted' vs 'incoming_withdrawn'.

    Also: skip incoming_request diffs when either side of the pair lacks
    incoming data — otherwise a snapshot from before incoming-parsing
    existed yields a phantom flood of 'every incoming resolved' events."""
    with db_conn() as conn:
        snaps = q.list_snapshots(conn)
        if len(snaps) < 2:
            return {"events": []}

        # Bulk map: snapshot_id -> taken_at.
        taken_at_by_id = {
            int(r["id"]): r["taken_at"]
            for r in conn.execute("SELECT id, taken_at FROM snapshots").fetchall()
        }

        # Single scan per membership table, replacing two separate full reads
        # the feed used to do: a per-(snapshot, username) export_timestamp index
        # (one full scan per table) PLUS a per-snapshot q.snapshot_data (a second
        # read of the very same tables). q.membership_maps builds both from one
        # scan each; reading each table once instead of twice is the activity-log
        # warm win. See its docstring for the map shape.
        maps = q.membership_maps(conn)

        # ts_* indexes the emit() calls read below are the per-table maps:
        # {sid: {u: ts_or_None}} whose `.get(sid, {}).get(u)` matches the old
        # ts_index exactly (which omitted null-timestamp rows, so its `.get(u)`
        # was None for them too — same as a stored None here).
        ts_followers = maps["followers"]
        ts_following = maps["following"]
        ts_pending = maps["pending_ts"]
        ts_incoming = maps["incoming"]
        # Precise per-event time for YOU-unfollowed events. IG records the exact
        # second you tapped Unfollow into recently_unfollowed.
        ts_recently_unfollowed = maps["recently_unfollowed"]

        # Snapshots that actually have incoming-request data populated (vs. never
        # collected) — the sids with any incoming row, == the old SELECT DISTINCT.
        snaps_with_incoming: set[int] = set(maps["incoming"].keys())

        def snap_sets(sid: int) -> q.SnapshotData:
            # q.snapshot_data(conn, sid) rebuilt from the single-scan maps.
            return q.snapshot_data_from_maps(maps, sid)

        # Latest-snapshot state used as a "ground truth" check for the
        # accept/withdraw split. IG's export sometimes shows a request
        # disappearing from incoming a snapshot before the user appears in
        # followers (or vice versa for pending → following). At the moment
        # of the gap, the per-snapshot diff would call it a withdrawal,
        # but if the user is currently a follower / followed account, the
        # truth is "you accepted, IG just split the transition across two
        # snapshots." Using the latest snapshot as the tiebreaker fixes
        # the false-withdrawal flood that produced ~20 phantom events for
        # accounts that are now mutuals.
        latest = q.latest_id(conn)
        if latest is not None:
            latest_sd = snap_sets(latest)
            latest_followers_set = latest_sd.followers
            latest_following_set = latest_sd.following
        else:
            latest_followers_set = set()
            latest_following_set = set()

        from datetime import datetime, timezone

        def epoch_to_iso(epoch: int | None) -> str | None:
            if epoch is None:
                return None
            try:
                return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
            except (OSError, ValueError):
                return None

        def emit(
            events_list,
            kind,
            username,
            snapshot_id,
            fallback_ts,
            actual_epoch=None,
            *,
            time_lower_bound=None,
            time_upper_bound=None,
        ):
            actual_iso = epoch_to_iso(actual_epoch)
            event = {
                # Sort/display timestamp prefers the precise IG-recorded
                # moment when we have one (creation events), otherwise
                # falls back to the snapshot's taken_at.
                "timestamp": actual_iso or fallback_ts,
                "snapshot_id": snapshot_id,
                "kind": kind,
                "username": username,
                # Surfacing both so the UI can render "(detected at #N <date>)"
                # for events whose actual time predates the snapshot.
                "snapshot_at": fallback_ts,
                "actual_event_at": actual_iso,
            }
            if time_lower_bound and time_upper_bound:
                event.update({
                    "time_precision": "bounded",
                    "time_lower_bound": time_lower_bound,
                    "time_upper_bound": time_upper_bound,
                })
            events_list.append(event)

        events: list[dict] = []
        prev_sd = None
        prev_id = None
        for s in snaps:
            curr_sd = snap_sets(s.id)
            curr_ts = taken_at_by_id.get(s.id) or s.created_at
            # Lower bound for disappearance events. Used by every
            # emit() that bounds an event between (prev_ts, curr_ts):
            # they were observed in prev, gone in curr, so the actual
            # transition happened sometime in that window.
            prev_ts = taken_at_by_id.get(prev_id) if prev_id is not None else None

            if prev_sd is not None:
                left_followers = prev_sd.followers - curr_sd.followers
                left_following = prev_sd.following - curr_sd.following

                # ---------- creation events: precise timestamps ----------
                for u in sorted(curr_sd.followers - prev_sd.followers):
                    emit(events, "new_follower", u, s.id, curr_ts,
                         (ts_followers.get(s.id, {})).get(u))
                for u in sorted(curr_sd.following - prev_sd.following):
                    emit(events, "you_followed", u, s.id, curr_ts,
                         (ts_following.get(s.id, {})).get(u))
                for u in sorted(curr_sd.pending - prev_sd.pending):
                    emit(events, "you_requested", u, s.id, curr_ts,
                         (ts_pending.get(s.id, {})).get(u))

                # ---------- pending resolutions: split by outcome ----------
                # An account leaving curr.pending could mean (a) they
                # accepted you and you now follow them, or (b) the request
                # was withdrawn / you cancelled / IG dropped it. Use BOTH
                # the snapshot-at-the-time state AND the latest snapshot
                # state, since IG sometimes splits the transition: you
                # accept at moment T, IG removes them from pending at
                # snapshot S, but doesn't add them to following until
                # snapshot S+1. Without the latest-snapshot fallback, S→S+1
                # gets labeled as a withdrawal even though you actually
                # accepted.
                #
                # Partial-export guard: if more than half of prev's pending
                # list disappeared in this transition, IG truncated the
                # export — don't emit pending-resolution events for the
                # missing accounts. Same scenario produced 1,492 false
                # "rejected" alerts in one snapshot before this guard.
                # Real reject/accept storms in a 20-min window are
                # vanishingly rare; partial pending exports are common.
                prev_pending_n = len(prev_sd.pending)
                curr_pending_n = len(curr_sd.pending)
                pending_partial = (
                    prev_pending_n >= 50
                    and curr_pending_n < prev_pending_n * 0.5
                )
                if not pending_partial:
                    pending_left = prev_sd.pending - curr_sd.pending
                    for u in sorted(pending_left):
                        if u in curr_sd.following or u in latest_following_set:
                            # The accept-event time = the IG follow timestamp
                            # on this user's row in the `following` table.
                            # Prefer the current snapshot's row; fall back to
                            # the latest snapshot's if curr doesn't have it
                            # yet (transition split across snapshots). Without
                            # this, all accepts were tagged with the snapshot's
                            # taken_at, grouping unrelated accepts in the same minute.
                            accept_ts = (ts_following.get(s.id, {}).get(u)
                                      or (ts_following.get(latest, {}).get(u) if latest is not None else None))
                            emit(events, "they_accepted", u, s.id, curr_ts, accept_ts)
                        else:
                            # No precise IG timestamp for "request didn't
                            # become a follow" — IG just removes the row.
                            # Bound between prev and curr snapshot times.
                            emit(events, "pending_withdrawn", u, s.id, curr_ts,
                                 time_lower_bound=prev_ts,
                                 time_upper_bound=curr_ts)

                # ---------- incoming events: only if both sides have data ----------
                # Suppresses the phantom 'every request resolved' flood that
                # happens when one snapshot lacks parsed incoming-requests.
                # Same partial-export guard as the pending side.
                prev_incoming_n = len(prev_sd.incoming_requests)
                curr_incoming_n = len(curr_sd.incoming_requests)
                incoming_partial = (
                    prev_incoming_n >= 50
                    and curr_incoming_n < prev_incoming_n * 0.5
                )
                if (s.id in snaps_with_incoming
                        and prev_id in snaps_with_incoming
                        and not incoming_partial):
                    for u in sorted(curr_sd.incoming_requests - prev_sd.incoming_requests):
                        emit(events, "new_incoming_request", u, s.id, curr_ts,
                             (ts_incoming.get(s.id, {})).get(u))
                    incoming_left = prev_sd.incoming_requests - curr_sd.incoming_requests
                    for u in sorted(incoming_left):
                        # Same latest-snapshot fallback as the pending side —
                        # IG sometimes splits "you accepted" across two
                        # snapshots so the per-transition view sees a gap.
                        if u in curr_sd.followers or u in latest_followers_set:
                            # When YOU accept, the user becomes your follower —
                            # the per-event timestamp is in followers.export_timestamp.
                            accept_ts = (ts_followers.get(s.id, {}).get(u)
                                      or (ts_followers.get(latest, {}).get(u) if latest is not None else None))
                            emit(events, "you_accepted", u, s.id, curr_ts, accept_ts)
                        else:
                            # No precise IG timestamp — they
                            # withdrew, you rejected, or it expired.
                            # Bound between prev and curr.
                            emit(events, "incoming_withdrawn", u, s.id, curr_ts,
                                 time_lower_bound=prev_ts,
                                 time_upper_bound=curr_ts)

                # ---------- follower-side disappearances ----------
                # No bounce filter on the event log. The activity log is
                # an EVENT log — every transition where someone left
                # followers / following gets emitted, even if the next
                # snapshot has them flickering back to pending. Reasons:
                #   1. Matches the per-snapshot diff endpoint (which
                #      shows all unfollowers in 'They unfollowed you').
                #   2. The user can read the SURROUNDING entries to see
                #      if they re-requested (you_requested event) or if
                #      the account re-followed later (started_following
                #      event), so context is preserved.
                #   3. Filtering by "newly in pending this transition"
                #      hid 6 of 9 unfollowed_you events from snapshot
                #      #904 — exactly the cases the user was asking
                #      about, because they had re-requested those
                #      accounts in the same window.
                # The you_unfollowed / removed_you split still uses
                # recently_unfollowed (the ground truth for
                # user-initiated unfollows).
                for u in sorted(left_followers):
                    emit(
                        events,
                        "unfollowed_you",
                        u,
                        s.id,
                        curr_ts,
                        time_lower_bound=prev_ts,
                        time_upper_bound=curr_ts,
                    )
                for u in sorted(left_following & curr_sd.recently_unfollowed):
                    # IG records the exact moment YOU tapped Unfollow
                    # in the recently_unfollowed table. Use that
                    # precise time when available; otherwise bound.
                    unfollow_ts = (
                        ts_recently_unfollowed.get(s.id, {}).get(u)
                        or (ts_recently_unfollowed.get(latest, {}).get(u) if latest is not None else None)
                    )
                    if unfollow_ts is not None:
                        emit(events, "you_unfollowed", u, s.id, curr_ts, unfollow_ts)
                    else:
                        emit(events, "you_unfollowed", u, s.id, curr_ts,
                             time_lower_bound=prev_ts,
                             time_upper_bound=curr_ts)
                for u in sorted(left_following - curr_sd.recently_unfollowed):
                    # No precise IG timestamp — typical reasons are
                    # account deactivation, block, or other forced
                    # removal. Bound between prev and curr.
                    emit(events, "removed_you", u, s.id, curr_ts,
                         time_lower_bound=prev_ts,
                         time_upper_bound=curr_ts)

            prev_sd = curr_sd
            prev_id = s.id

        # Dedupe events that refer to the same underlying IG action.
        # The pending list (and to a lesser extent following / followers /
        # incoming) bounces in/out of consecutive exports — IG re-includes
        # the row with its original export_timestamp. The set-difference
        # diff fires on every re-entry, so a single "you requested" can
        # produce 5 events across 5 bounce cycles, all tagged with the
        # same per-event timestamp. We dedupe by
        # (kind, username, actual_event_at) for events with a precise
        # IG timestamp; for bounded / fallback events we dedupe by
        # (kind, username, snapshot_id) which keeps legitimately separate
        # transitions distinct.
        seen_event_keys: set[tuple] = set()
        deduped: list[dict] = []
        for e in events:
            actual = e.get("actual_event_at")
            if actual:
                key = (e["kind"], e["username"], actual)
            else:
                # No precise time — bounded or pure-snapshot event.
                # Dedupe by snapshot_id so consecutive same-snapshot
                # emits collapse, but real cross-snapshot transitions
                # (e.g. an account that left followers, came back, left
                # again) get one event per transition.
                key = (e["kind"], e["username"], e["snapshot_id"])
            if key in seen_event_keys:
                continue
            seen_event_keys.add(key)
            deduped.append(e)
        events = deduped

        # Bounce-collapse for disappearance kinds. Some accounts flicker
        # in and out of the followers/following/pending/incoming sets
        # across consecutive exports — IG drops a row briefly, then
        # re-includes it on the very next snapshot. Each bounce-out
        # produces a fresh disappearance event, so a single real-world
        # "they removed me" can show up as 3+ events all within an hour.
        #
        # Keep only the FIRST event in each (kind, username) cluster
        # where consecutive events are within BOUNCE_WINDOW_S of each
        # other. Real re-removals (account is stably in your following
        # for days, then disappears again) are preserved because they
        # fall outside the bounce window.
        BOUNCE_WINDOW_S = 24 * 3600  # 24 hours
        BOUNCE_PRONE_KINDS = {
            "removed_you", "unfollowed_you",
            "pending_withdrawn", "incoming_withdrawn",
        }
        def _ev_epoch(e: dict) -> float:
            ts = e.get("actual_event_at") or e.get("time_lower_bound") or e.get("timestamp")
            if not ts:
                return 0.0
            # KNOWN BUG (fixed): this used to be a bare
            # `_dt.fromisoformat(str(ts).replace("Z","+00:00")).timestamp()`.
            # A bare-naive `ts` (no "Z"/offset — a shape these timestamps do
            # take) parses to a naive datetime, and `.timestamp()` on a
            # naive datetime assumes LOCAL wall-clock time, silently
            # skewing the epoch used for bounce-window sort order by the
            # machine's UTC offset. `epoch_utc` treats naive input as UTC
            # (matching how it was actually written) and never raises.
            return dt_util.epoch_utc(ts) or 0.0
        # Bucket bounce-prone events by (kind, username). Sort each
        # bucket chronologically and walk it forward, dropping any
        # event whose distance from the previous KEPT event is below
        # the threshold. Non-bounce-prone events pass through unchanged.
        bucketed: dict[tuple, list[dict]] = {}
        passthrough: list[dict] = []
        for e in events:
            if e.get("kind") in BOUNCE_PRONE_KINDS:
                key = (e["kind"], e["username"])
                bucketed.setdefault(key, []).append(e)
            else:
                passthrough.append(e)
        kept_bounces: list[dict] = []
        for key, group in bucketed.items():
            group.sort(key=_ev_epoch)
            last_kept_ts: float | None = None
            for e in group:
                ts = _ev_epoch(e)
                if last_kept_ts is not None and (ts - last_kept_ts) < BOUNCE_WINDOW_S:
                    continue  # bounce flicker — suppress
                kept_bounces.append(e)
                last_kept_ts = ts
        events = passthrough + kept_bounces

        # Filter out events involving accounts the user has tagged as
        # ✕ unavailable, ⚠ deactivated, or 🎲 random_request. The user has
        # already declared "this account is gone / spam," so surfacing
        # their inevitable unfollows / removals in the activity log is
        # noise that drowns out events from accounts the user actually
        # cares about.
        suppressed_users = {
            r["username"] for r in tags_mod.list_with_flag(conn, "unavailable")
        } | {
            r["username"] for r in tags_mod.list_with_flag(conn, "deactivated")
        } | {
            r["username"] for r in tags_mod.list_with_flag(conn, "random_request")
        }
        events = [e for e in events if e["username"] not in suppressed_users]

        # Self-unfollow filter for `removed_you` only. `removed_you`
        # means "left your following list without you tapping Unfollow"
        # — IG's `recently_unfollowed` is the ground truth for "you
        # unfollowed." If the rolling window has aged out, we'd label
        # a known self-unfollow as `removed_you` (misleading: "they
        # blocked you / deactivated"). ever_self captures the
        # cumulative outbound log to fix that retroactively.
        #
        # We do NOT apply this filter to `unfollowed_you`. That kind
        # represents "they left your followers list" — independent of
        # whether you also unfollowed them later. Keep both events
        # when someone unfollows you and you later reciprocate.
        ever_self = q.ever_self_unfollowed(conn)
        events = [
            e for e in events
            if not (e["kind"] == "removed_you" and e["username"] in ever_self)
        ]

        # NOTE: previously this code applied a "came back" filter —
        # hiding unfollowed_you / removed_you events for accounts
        # currently back in followers / following. That was wrong for
        # an EVENT LOG. Per-snapshot diffs (the boxes at the top of
        # the History tab) showed the events correctly, but the
        # activity log feed below silently erased them, making it
        # look like only one person unfollowed when 9 actually did.
        # Came-back events are still visible IN CONTEXT — the user
        # can scroll the same timeline and see "started following
        # you" / "you accepted them" lines for the re-follow, which
        # tells them visually that the relationship was restored.

        # Sort newest first by the precise timestamp; tiebreak by snapshot_id then username.
        events.sort(
            key=lambda e: (e["timestamp"] or "", e["snapshot_id"], e["username"]),
            reverse=True,
        )
        return {"events": events}


@app.get("/api/timeline")
def get_timeline():
    # Timeline is pure snapshot counts — no tag dependency.
    return _cached("timeline", _timeline_compute, deps=_DEPS_SNAPSHOT_ONLY)


def _timeline_compute():
    """Per-snapshot counts in chronological order, plus a cumulative
    'unfollowers' running total — distinct users who left your followers set
    at any transition up to and including this snapshot. Used by the History
    tab chart."""
    with db_conn() as conn:
        snaps = q.list_snapshots(conn)
        if not snaps:
            return {"snapshots": []}

        # Every per-snapshot series the chart needs — the five membership
        # counts (followers/following/pending/incoming/mutuals), the four
        # per-transition "arrival" deltas (new_followers/new_follows/
        # new_outgoing_requests/new_incoming_requests), and the cumulative
        # unfollowers running total — comes from q.timeline_flux, which scans
        # each membership table exactly ONCE and derives all of them from the
        # same in-memory sets. This replaces the previous five COUNT(*) GROUP BY
        # queries (one a followers⋈following self-join) PLUS four full
        # dict[snapshot_id]->set materialisations — every table read ~twice,
        # the cold-timeline dominator. Payload shape + values are byte-identical
        # (the counts are derived via len() and set-intersection, which equal
        # the old COUNT(*)/join counts because (snapshot_id, username) is a
        # primary key); see timeline_flux for the full parity argument.
        flux = q.timeline_flux(conn)

        # Resolve each snapshot's taken_at from a single bulk query.
        taken_at_by_id = {
            int(r["id"]): r["taken_at"]
            for r in conn.execute("SELECT id, taken_at FROM snapshots").fetchall()
        }

        out = []
        for s in snaps:
            out.append({
                "snapshot_id": s.id,
                "label": s.label,
                "created_at": s.created_at,
                "taken_at": taken_at_by_id.get(s.id),
                "followers": flux["followers"].get(s.id, 0),
                "following": flux["following"].get(s.id, 0),
                "mutuals": flux["mutuals"].get(s.id, 0),
                "pending": flux["pending"].get(s.id, 0),
                "incoming": flux["incoming"].get(s.id, 0),
                "cumulative_unfollowers": flux["cumulative_unfollowers"].get(s.id, 0),
                # Deltas vs. the previous chronological snapshot.
                # First snapshot is 0 for all four (no prior).
                "new_followers": flux["new_followers"].get(s.id, 0),
                "new_follows": flux["new_follows"].get(s.id, 0),
                "new_outgoing_requests": flux["new_outgoing_requests"].get(s.id, 0),
                "new_incoming_requests": flux["new_incoming_requests"].get(s.id, 0),
            })
        return {"snapshots": out}


# ---------- import ----------

# Concurrent-import serialization. The ingest path uses content_hash to
# dedupe, so two zips with the same content can't both be inserted. But
# without this lock, dueling imports of DIFFERENT zips race the duplicate
# check + INSERT, both extract to tmp dirs, both spend the SQLite-busy
# budget elbowing each other on the snapshots write. Serializing keeps
# the user's home page warm (the second import doesn't fight the first).
# AsyncIO Lock works inside the FastAPI thread pool — fine for this rate.
import asyncio as _asyncio
_import_lock = _asyncio.Lock()
_IMPORT_MAX_BYTES = 500 * 1024 * 1024  # 500MB — a typical IG export is <50MB


@app.post("/api/import")
async def import_export(
    file: UploadFile | None = File(default=None),
    folder_path: str | None = Form(default=None),
    label: str | None = Form(default=None),
):
    """Either upload a zip (`file`) OR pass a server-local folder path (`folder_path`).

    Folder uploads from a browser cannot stream a directory, so the supported
    web flow is: zip the export folder, drop the zip. Power users can pass
    `folder_path` to point at a folder that's already on the Mac.

    Edge cases handled:
      * concurrent imports → serialized so the second one waits, no
        race between content-hash dedup and INSERT
      * file size > _IMPORT_MAX_BYTES → 413 with a clean message
        (streamed cap so a malicious 50GB upload doesn't fill /tmp)
      * unsupported extension → 400 (".zip" required for the file path)
      * malformed zip / no followers_and_following dir / empty folder
        → 400 with the underlying message, not a 500 stack trace
      * pure-duplicate imports → snapshot version is NOT bumped, so
        the calibration banner doesn't fire on no-op imports
      * backfilled imports → snapshot version IS bumped, since
        timeline counts depend on the newly-inserted rows
    """
    if file is None and not folder_path:
        raise HTTPException(status_code=400, detail="Provide a zip file or folder_path.")
    if file is not None and file.filename and not file.filename.lower().endswith(".zip"):
        raise HTTPException(status_code=400, detail="Only .zip files are accepted via upload.")

    async with _import_lock:
        cleanup: Path | None = None
        try:
            if file is not None:
                tmp = Path(tempfile.mkdtemp(prefix="ig_upload_"))
                cleanup = tmp
                target = tmp / (file.filename or "upload.zip")
                # Streamed copy with a hard size cap. Without this, a 50GB
                # upload would happily fill /tmp before we ever touched the
                # ingest pipeline.
                bytes_written = 0
                chunk_size = 1 << 20  # 1 MB
                with target.open("wb") as out:
                    while True:
                        chunk = await file.read(chunk_size)
                        if not chunk:
                            break
                        bytes_written += len(chunk)
                        if bytes_written > _IMPORT_MAX_BYTES:
                            raise HTTPException(
                                status_code=413,
                                detail=f"Upload exceeds {_IMPORT_MAX_BYTES // (1024*1024)}MB cap.",
                            )
                        out.write(chunk)
                if bytes_written == 0:
                    raise HTTPException(status_code=400, detail="Uploaded file is empty.")
                import_target = target
            else:
                import_target = Path(folder_path).expanduser().resolve()
                if not import_target.exists():
                    raise HTTPException(status_code=400, detail=f"folder_path not found: {folder_path}")

            # Pre-mutation backup before touching snapshots. Rolling
            # window (last 20 import backups kept; older auto-pruned).
            # Backgrounded so the import endpoint doesn't block on the
            # ~1s sqlite3.backup() copy. SQLite's online backup
            # snapshots at the moment it begins, so concurrent writes
            # from the ingest below don't corrupt the copy — the
            # backup just captures pre-this-batch state, which is the
            # rollback target if this batch corrupts something.
            backup_mod.pre_mutation_backup("import")

            try:
                # Run the ingest in a worker thread. It's seconds of pure-CPU
                # zip parsing + thousands of INSERTs; doing it inline in this
                # async endpoint parked the entire event loop, so EVERY other
                # request — extension lookups, even /health —
                # froze until the import finished. The _import_lock is held
                # across the await, so imports stay serialized while normal
                # traffic keeps flowing.
                def _run_ingest():
                    with db_conn() as conn:
                        return ingest_mod.import_path(conn, import_target, label)
                from starlette.concurrency import run_in_threadpool
                run = await run_in_threadpool(_run_ingest)
            except ValueError as e:
                # ingest raises ValueError for: missing path, unsupported
                # path type, no followers_and_following dir. All are user-
                # facing input errors, not server crashes.
                raise HTTPException(status_code=400, detail=str(e)) from None
            except __import__("zipfile").BadZipFile:
                raise HTTPException(status_code=400, detail="Uploaded file is not a valid .zip archive.") from None

            # Cache invalidation rule: bump snapshot_version only when
            # something REAL changed in snapshot data — either a new
            # snapshot row was inserted (imports) OR an existing one
            # got rows backfilled (e.g. incoming_follow_requests for a
            # snapshot that predates that column). A pure-duplicate
            # skip means nothing changed and we shouldn't trigger a
            # calibration cycle for nothing.
            had_real_change = bool(run.imports) or any(
                s.reason == "backfilled" for s in run.skipped
            )
            if had_real_change:
                _bump_snapshot_version()

            return {
                "imports": [
                    {
                        "snapshot_id": r.snapshot_id,
                        "label": r.label,
                        "counts": r.counts,
                        "missing_files": r.missing_files,
                    }
                    for r in run.imports
                ],
                "skipped": [
                    {
                        "label": s.label,
                        "reason": s.reason,
                        "message": s.message,
                        "existing_snapshot_id": s.existing_snapshot_id,
                        "existing_label": s.existing_label,
                    }
                    for s in run.skipped
                ],
            }
        finally:
            if cleanup is not None and cleanup.exists():
                shutil.rmtree(cleanup, ignore_errors=True)


# ---------- diffs & lists ----------

def _resolve(conn: sqlite3.Connection, snapshot_id: int | None) -> int:
    sid = snapshot_id or q.latest_id(conn)
    if sid is None:
        raise HTTPException(status_code=404, detail="No snapshots found.")
    return sid


@app.get("/api/diff")
def get_diff(old: int | None = None, new: int | None = None):
    with db_conn() as conn:
        new_id = _resolve(conn, new)
        old_id = old or q.previous_id(conn, new_id)
        if old_id is None:
            raise HTTPException(status_code=400, detail="No previous snapshot to compare against.")
        # Pass ever_self_unfollowed so the diff distinguishes user-initiated
        # unfollows from "they removed you" — the recently_unfollowed log
        # has a 14-day window so without this, older self-unfollows look
        # like the other party removed you.
        ever_self = q.ever_self_unfollowed(conn)
        sections = diffs_mod.diff(
            q.snapshot_data(conn, old_id),
            q.snapshot_data(conn, new_id),
            ever_self_unfollowed=ever_self,
        )
        # Filter out users tagged as gone (unavailable / deactivated / random):
        # they always show up in the unfollow / removal sections after the
        # user marks them, but the user has already declared "this account
        # is gone, stop bothering me about it."
        suppressed = (
            {r["username"] for r in tags_mod.list_with_flag(conn, "unavailable")}
            | {r["username"] for r in tags_mod.list_with_flag(conn, "deactivated")}
            | {r["username"] for r in tags_mod.list_with_flag(conn, "random_request")}
        )
        # NOTE: previously this endpoint applied two extra filters that
        # we've now removed:
        #   1. A post-hoc ever_self subtraction on `they_unfollowed_you`.
        #      diffs.diff() now does the inbound split natively
        #      (you_removed_as_follower vs they_unfollowed_you), so the
        #      post-hoc filter would double-strip.
        #   2. A "came back" filter that hid any disappearance whose
        #      account is now in followers/following. That's appropriate
        #      for cumulative views (Lists, Home) but WRONG for the per-
        #      snapshot diff — if 6 followers left in a given transition
        #      and 5 came back later, the History view should still show
        #      "6 followers left this snapshot" and let the user see what
        #      actually happened in that moment. Hiding it because of
        #      future state was producing empty 'they unfollowed' / 'they
        #      removed' sections in History even though the snapshot
        #      header showed -6 followers.
        # Carve suppressed entries off into a parallel map so the
        # History detail panel can render them as a muted "hidden — tagged
        # gone" section. The main `sections` stay filtered so the alert
        # / lists views keep their existing "don't bother me" behaviour;
        # the History view consumes `suppressed_sections` explicitly when
        # the user is investigating a specific snapshot transition.
        suppressed_sections: dict[str, list[str]] = {}
        if suppressed:
            for kind, users in sections.items():
                hits = [u for u in users if u in suppressed]
                if hits:
                    suppressed_sections[kind] = hits
            sections = {
                kind: [u for u in users if u not in suppressed]
                for kind, users in sections.items()
            }
        return {
            "old_snapshot_id": old_id,
            "new_snapshot_id": new_id,
            "sections": sections,
            "suppressed_sections": suppressed_sections,
        }


@app.get("/api/diff-range")
def get_diff_range(ids: str):
    """Aggregate per-pair diffs across a chronological list of snapshot IDs.

    Frontend passes `ids=A,B,C,D` (already sorted chronologically) when the
    user drag-selects a range on the History chart. Each adjacent pair
    (A→B, B→C, C→D) is diffed using the same machinery as /api/diff, then
    the per-pair sections are union'd by category so the response is a
    flat "who moved into / out of each set anywhere in this window."
    Same suppressed-tag carve-out: tagged-gone usernames go into a
    parallel `suppressed_sections` map.

    Note that net-counts (start vs. end) ARE different from event-counts
    (everyone who churned through). Someone who joined and left within
    the window appears in BOTH new_followers and they_unfollowed_you for
    that range — the response captures both, the frontend can decide
    which to show."""
    raw = [x.strip() for x in (ids or "").split(",") if x.strip()]
    snapshot_ids: list[int] = []
    for s in raw:
        try:
            snapshot_ids.append(int(s))
        except ValueError:
            raise HTTPException(status_code=400, detail=f"Invalid snapshot id: {s!r}")
    if len(snapshot_ids) < 2:
        raise HTTPException(status_code=400, detail="Need at least two snapshot ids in the range.")

    with db_conn() as conn:
        ever_self = q.ever_self_unfollowed(conn)
        suppressed = (
            {r["username"] for r in tags_mod.list_with_flag(conn, "unavailable")}
            | {r["username"] for r in tags_mod.list_with_flag(conn, "deactivated")}
            | {r["username"] for r in tags_mod.list_with_flag(conn, "random_request")}
        )
        agg: dict[str, set[str]] = {}
        supp_agg: dict[str, set[str]] = {}
        for old_id, new_id in zip(snapshot_ids[:-1], snapshot_ids[1:]):
            sections = diffs_mod.diff(
                q.snapshot_data(conn, old_id),
                q.snapshot_data(conn, new_id),
                ever_self_unfollowed=ever_self,
            )
            for kind, users in sections.items():
                for u in users:
                    if u in suppressed:
                        supp_agg.setdefault(kind, set()).add(u)
                    else:
                        agg.setdefault(kind, set()).add(u)
    return {
        "from_snapshot_id": snapshot_ids[0],
        "to_snapshot_id": snapshot_ids[-1],
        "snapshot_count": len(snapshot_ids),
        "transition_count": len(snapshot_ids) - 1,
        "sections": {k: sorted(v) for k, v in agg.items()},
        "suppressed_sections": {k: sorted(v) for k, v in supp_agg.items()},
    }


# Fields the mobile UI reads from /api/lists row objects. Anything
# outside this set is desktop-only chrome and gets stripped on the
# server when the client passes `&minimal=1`. Audited against
# `listRowSub()` + the row-render loop in mobile.html — the title
# uses `username`, the sub-text uses `bucket_status` for non-tag
# lists and a `*_added_at` field for the five tag-bucket kinds.
#
# Keep this list in sync if mobile starts reading new fields! A
# missing field results in `undefined` in JS, which most templates
# coerce to "" — silent visual regression rather than a thrown error.
_MOBILE_MINIMAL_FIELDS = frozenset({
    "username",
    "bucket_status",
    "watchlist_added_at",
    "favorite_added_at",
    "to_follow_added_at",
    "want_remove_added_at",
    "star_added_at",
})


def _minimal_row(row):
    """Strip a row object to just the fields mobile actually renders.
    Drops null/falsy values too — they take 4+ bytes in JSON for no
    benefit, and mobile checks truthiness (`if row.x_added_at`) so
    missing-key and null are indistinguishable for the UI's purposes."""
    if not isinstance(row, dict):
        return row
    out = {}
    for k in _MOBILE_MINIMAL_FIELDS:
        v = row.get(k)
        if v:
            out[k] = v
    return out


@app.get("/api/lists")
def get_lists(
    snapshot_id: int | None = None,
    kind: str | None = None,
    kinds: str | None = None,
    minimal: int = 0,
):
    """Default snapshot_id uses a two-phase cache: the heavy snapshot-derived
    data (helpers, chronological maps, non-bucket rows) is cached on
    snapshot_version; the cheap tag overlay (bucket sections, tag flags,
    suppression filter, sort) runs every request.

    `kind` filter: when set (and `kinds` isn't), the response strips all
    sections except the requested one (and 'pill counts' kept for the
    UI's pill bar). Trims the response from ~18MB to typically <2MB and
    lets gzip cut it further. L1: the single-kind slice (overlay +
    filter) is itself memoized per `(kind, minimal)` on the default
    snapshot, so a repeat request at the same snapshot/tag version skips
    straight to the cached dict — see the `lists_kind:` cache branch
    below.

    `kinds` filter: a CSV of kind names (e.g. `kinds=everyone,favorite`).
    Like `kind` but for several sections at once — the UI's pill-bar
    intersect/exclude set-ops need the primary list plus every active
    intersect/exclude pill's `sections_full`, and used to fall back to
    the entire unfiltered payload to get them. Returns just those
    sections (+ `sections_full`) plus the same full `pill_counts` map
    every filtered response carries.

    `minimal=1`: additionally strip each row to just the fields the
    mobile UI renders (`username` + a couple bucket-specific date
    fields). Used by the iPhone client; desktop omits the flag and
    keeps the full per-row metadata for its richer row chrome.
    Drops the mutuals payload from ~1.9 MB raw → ~50 KB raw (~25x
    smaller), and lets Brotli get below 5 KB on wire.

    Fully-unfiltered requests (no snapshot_id override, no kind/kinds, no
    minimal) are the common case (full desktop load, pill-bar baseline)
    and used to pay a fresh json.dumps/encode pass of the whole payload
    every single time despite the underlying data only changing on a
    snapshot/tag version bump. That path is served from
    `_lists_json_compute`'s pre-serialized bytes instead — see there."""
    if snapshot_id is None and not kind and not kinds and not minimal:
        payload_bytes = _cached("lists_json", _lists_json_compute, deps=_DEPS_BOTH)
        return Response(content=payload_bytes, media_type="application/json")

    if snapshot_id is None and kind and not kinds:
        # L1: memoize the single-kind slice itself — both the tag overlay
        # and the _filter_lists_response() slicing were re-running on every
        # identical `kind=` request. Follows H4a's key idiom: the _cache
        # dict key is a plain string, and the (snap_version, tag_version)
        # pair the entry was computed at lives in the cache VALUE tuple
        # (see _cached()/_cache_set() above) — not encoded into the key
        # itself. `minimal` isn't part of H4a's precedent but does change
        # the sliced shape, so it's folded into the key to avoid serving
        # the wrong variant. Non-SWR: not in _SWR_KEYS, so it's just
        # lazily (re)computed on the first request after a version bump
        # and subject to the ordinary LRU eviction cap like any other
        # _cached() entry. Scoped to snapshot_id is None (the default/live
        # view) — an explicit snapshot_id's payload isn't version-keyed
        # the same way (see _lists_compute's "uncached and infrequent"
        # custom-snapshot path) so it keeps using the uncached branch
        # below.
        kind_cache_key = f"lists_kind:{kind}:{'m' if minimal else 'f'}"

        def _kind_slice_compute():
            pure = _cached("lists_pure", _lists_pure_compute_default, deps=_DEPS_SNAPSHOT_ONLY)
            full = _lists_apply_overlay(pure)
            return _filter_lists_response(full, kind, minimal=bool(minimal))

        return _cached(kind_cache_key, _kind_slice_compute, deps=_DEPS_BOTH)

    if snapshot_id is None:
        pure = _cached("lists_pure", _lists_pure_compute_default, deps=_DEPS_SNAPSHOT_ONLY)
        full = _lists_apply_overlay(pure)
    else:
        full = _lists_compute(snapshot_id)

    if kinds:
        kind_list = [k.strip() for k in kinds.split(",") if k.strip()]
        if kind_list:
            return _filter_lists_response(full, kind_list, minimal=bool(minimal))
    if kind:
        return _filter_lists_response(full, kind, minimal=bool(minimal))
    if minimal:
        return _minimize_full_response(full)
    return full


def _lists_json_compute() -> bytes:
    """Build + serialize the fully-unfiltered /api/lists payload once per
    (snapshot_version, tag_version) pair, and cache the encoded bytes
    themselves rather than the dict. Reuses the same "lists_pure" cache
    entry the kind-filtered/minimal paths already populate, so this adds
    no duplicate compute over the tag-independent half — only the
    per-request tag overlay + json.dumps/encode pass, which _cached()
    now also runs once per version pair instead of once per request.
    Cached under the plain "lists_json" key (non-SWR — not in
    _SWR_KEYS — so it's simply recomputed lazily on the first request
    after either version counter moves, and subject to the ordinary
    non-SWR LRU eviction cap like any other _cached() entry)."""
    pure = _cached("lists_pure", _lists_pure_compute_default, deps=_DEPS_SNAPSHOT_ONLY)
    full = _lists_apply_overlay(pure)
    import json as _json
    return _json.dumps(full).encode()


def _minimize_full_response(resp: dict) -> dict:
    """Apply per-row trim across every section in a full /api/lists
    response. Only used when the caller skips `kind` and wants every
    section minimized — rare on mobile, but supported for completeness."""
    sections = resp.get("sections") or {}
    sections_full = resp.get("sections_full") or {}
    return {
        **{k: v for k, v in resp.items() if k not in ("sections", "sections_full")},
        "sections": {k: [_minimal_row(r) for r in rows] for k, rows in sections.items()},
        "sections_full": {k: [_minimal_row(r) for r in rows] for k, rows in sections_full.items()} if sections_full else {},
        "minimal": True,
    }


def _filter_lists_response(resp: dict, kind: str | list[str], minimal: bool = False) -> dict:
    """Strip everything except the requested kind(s) from a /api/lists
    response. `kind` accepts either a single kind string (the original
    single-list filter used by the list-detail view) or a list of kinds
    (H4b's multi-kind slice: the pill bar's intersect/exclude set-ops
    need the primary list plus every active pill's `sections_full` at
    once, and used to fall back to the entire unfiltered payload just to
    get them). `sections`/`sections_full` are reduced to just the
    requested kind(s); `pill_counts`/`pill_counts_full` always cover
    EVERY kind regardless (cheap — a length per section that's already
    fully computed), so the pill bar's other counts stay correct no
    matter which kinds were sliced out of the row data.

    `minimal=True`: rows are further stripped via `_minimal_row` so
    only fields mobile renders ship over the wire."""
    sections = resp.get("sections") or {}
    sections_full = resp.get("sections_full") or {}
    pill_counts = {k: len(v) for k, v in sections.items()}
    pill_counts_full = {k: len(v) for k, v in sections_full.items()}
    kind_list = [kind] if isinstance(kind, str) else list(kind)

    out_sections: dict[str, list] = {}
    out_sections_full: dict[str, list] = {}
    for k in kind_list:
        rows = sections.get(k, [])
        rows_full = sections_full.get(k, []) if sections_full else []
        if minimal:
            rows = [_minimal_row(r) for r in rows]
            rows_full = [_minimal_row(r) for r in rows_full]
        out_sections[k] = rows
        if sections_full:
            out_sections_full[k] = rows_full

    out = {
        "snapshot_id": resp.get("snapshot_id"),
        "previous_snapshot_id": resp.get("previous_snapshot_id"),
        "sections": out_sections,
        "sections_full": out_sections_full,
        "pill_counts": pill_counts,
        "pill_counts_full": pill_counts_full,
        # Single-kind callers get the plain string back (unchanged
        # shape); multi-kind callers also get the full list under
        # "kinds" — "kind" stays the first one for any caller that
        # still reads it as a scalar.
        "kind": kind_list[0] if kind_list else None,
        "kinds": kind_list,
    }
    if minimal:
        out["minimal"] = True
    return out


def _lists_compute_default():
    return _lists_compute(None)


def _lists_pure_compute_default():
    return _lists_pure_compute(None)


def _lists_pure_compute(snapshot_id: int | None):
    """Tag-independent half of the Lists computation. Returns a context dict
    with everything needed to assemble the final response, plus pre-built
    non-bucket rows (without tag fields). The overlay step applies tags."""
    return _lists_compute(snapshot_id, _pure_only=True)


def _lists_compute(snapshot_id: int | None, _pure_only: bool = False):
    """Single source of truth for the Lists endpoint. When _pure_only=True,
    skips tag-dependent work (bucket sections, suppressed_set filter, tag
    fields on rows, bucket priority sort) and returns a pure context dict
    that the overlay function can finalise on a per-request basis. When
    _pure_only=False, computes everything inline and returns the final
    response — used by the custom-snapshot-id codepath which is uncached
    and infrequent."""
    from datetime import datetime, timezone

    with db_conn() as conn:
        sid = _resolve(conn, snapshot_id)
        sd = q.snapshot_data(conn, sid)
        sections = diffs_mod.current_lists(sd)
        # Cumulative "everyone you've ever had any interaction with" — union
        # across every snapshot's followers, following, pending,
        # recently-unfollowed, and incoming-requests sets. Replaces the
        # earlier "current snapshot only" definition because you wanted to
        # be able to find anybody you've ever crossed paths with.
        all_seen: set[str] = set()
        for table in ("followers", "following", "pending_follow_requests",
                      "recently_unfollowed", "incoming_follow_requests"):
            for r in conn.execute(f"SELECT DISTINCT username FROM {table}").fetchall():
                all_seen.add(r["username"])
        sections["everyone"] = sorted(all_seen)

        prev_id = q.previous_id(conn, sid)
        if prev_id is not None:
            prev = q.snapshot_data(conn, prev_id)
            # Same-snapshot rule: a disappearance from `following` is "I unfollowed them"
            # only if Instagram logged it in this snapshot's recently_unfollowed list.
            left_followers = prev.followers - sd.followers
            left_following = prev.following - sd.following
            sections["they_unfollowed_you"] = sorted(left_followers)
            sections["unfollowers_you_still_follow"] = sorted(left_followers & sd.following)
            sections["you_unfollowed"] = sorted(left_following & sd.recently_unfollowed)
            # Suppress pending-bounces: an account currently in pending hasn't
            # really been removed — IG's export just flipped them from
            # following back to pending without a real relationship change.
            sections["they_removed_you_as_follower"] = sorted(
                left_following - sd.recently_unfollowed - sd.pending
            )
        else:
            sections["they_unfollowed_you"] = []
            sections["unfollowers_you_still_follow"] = []
            sections["you_unfollowed"] = []
            sections["they_removed_you_as_follower"] = []

        # Bucket lists. Skipped in pure mode — overlay rebuilds them from
        # current tags so a tag toggle doesn't invalidate the snapshot cache.
        if not _pure_only:
            for flag in ("favorite", "want_remove", "watchlist", "deactivated", "unavailable", "random_request", "now_public", "to_follow", "star"):
                sections[flag] = sorted(r["username"] for r in tags_mod.list_with_flag(conn, flag))

        # ---- Cumulative / historical lists across ALL snapshots ----
        # Anyone who was a follower at some snapshot and absent in the next
        # (ever_unfollowed_you), and anyone who left your following at any
        # transition (ever_left_following) — both walked in chronological
        # order with the IG same-transition "bounce" flicker filtered out (a
        # follower re-surfacing as an incoming request, or a follow re-surfacing
        # as a pending request, in the very next snapshot). The per-transition
        # fold is pushed into SQLite and memoised per snapshot version, so this
        # is the same result _home_compute computed and lists reads it for free.
        # See _memo_ever_transitions / q.ever_departed_sets. Replaces
        # materialising dict[snapshot_id]->set for followers/following/pending/
        # incoming (~14M rows) on every lists compute.
        ever_unfollowed_you, ever_left_following = _memo_ever_transitions(conn)

        # Stricter rule for the cumulative "they removed you" set:
        # exclude anyone who EVER appeared in your recently_unfollowed at any snapshot.
        # This guards against Instagram's per-snapshot reporting lag (where a self-initiated
        # unfollow doesn't show up in recently_unfollowed until 1+ snapshots later).
        ever_self = q.ever_self_unfollowed(conn)
        # "Came back" filter: an account CURRENTLY in your following (or
        # followers) didn't remove you / didn't unfollow you — they had
        # a blip in some past export and reappeared. We do NOT subtract
        # the latest sd.pending / sd.incoming_requests here — that was
        # over-correcting and was hiding real removals where the user
        # later re-requested the account. Same-transition flickers (the
        # actual IG export quirk) are stripped per-transition above.
        ever_removed_you = ever_left_following - ever_self - sd.following
        # Capture the "raw" inbound set BEFORE the self-unfollow
        # exclusion, so we can split the population into:
        #   ever_unfollowed_you (strict): they unfollowed AND you didn't
        #     reciprocate — pure inbound action.
        #   mutual_breaks: both ends broke — they dropped from your
        #     followers AND you also unfollowed.
        # See the matching note in _home_compute. Came-back filter
        # (- sd.followers) deliberately removed: hiding events because
        # the account later returned was erasing real history.
        ever_unfollowed_you_inbound = ever_unfollowed_you - ever_self
        mutual_breaks = ever_unfollowed_you & ever_self

        # Also exclude usernames that are part of a detected rename chain whose CURRENT
        # alias is still in your following/followers — they didn't really leave.
        alias_map = _memo_alias_map(conn)
        def aliases_active(u: str, in_set: set[str]) -> bool:
            chain = alias_map.get(u)
            if not chain:
                return False
            return any(a in in_set for a in chain if a != u)

        ever_removed_you = {u for u in ever_removed_you if not aliases_active(u, sd.following)}
        ever_unfollowed_you_inbound = {u for u in ever_unfollowed_you_inbound if not aliases_active(u, sd.followers)}
        mutual_breaks = {u for u in mutual_breaks if not aliases_active(u, sd.followers)}

        # Split mutual breaks by who initiated. you_first = my unfollow
        # ts predates their last-as-follower snapshot (clear evidence I
        # acted first while they were still following). they_first =
        # everything else, which conservatively includes same-window
        # cases the snapshot cadence can't disambiguate.
        mb_you_first, mb_they_first = q.split_mutual_breaks_by_initiator(conn, mutual_breaks)
        # ever_unfollowed_you = the broad event log: ANYONE who was
        # ever in your followers and stopped, regardless of whether
        # you reciprocated, who initiated, or whether they're tagged
        # as random_request. Includes both halves of every mutual
        # break (mb_they_first AND mb_you_first) plus pure inbound.
        # If the user wants the noise-filtered "they unfollowed me
        # first, ignoring random spam" view, that's the `rats` list
        # below.
        sections["ever_unfollowed_you"] = sorted(ever_unfollowed_you_inbound | mutual_breaks)
        # rats = the strict, noise-free version of ever_unfollowed_you:
        # only counts when THEY unfollowed first (pure inbound, where
        # you never reciprocated, OR mutual breaks where they
        # initiated). mb_you_first is intentionally omitted (you
        # initiated). Whether the user still follows them or not
        # doesn't matter — historical event, not current state. The
        # additional tag-based filters (random_request and unavailable
        # are stripped) live in `_lists_apply_overlay()` so changes
        # take effect immediately when the user toggles a tag,
        # without waiting for a snapshot reimport.
        sections["rats"] = sorted(ever_unfollowed_you_inbound | mb_they_first)
        sections["mutual_break_you_first"] = sorted(mb_you_first)
        sections["mutual_break_they_first"] = sorted(mb_they_first)
        sections["ever_removed_you_as_follower"] = sorted(ever_removed_you)
        # Keep the original raw set name available for "still_follow_after_drop"
        # below — the user-still-follows logic should consider both pure
        # inbound unfollows AND mutual breaks (since the user re-following
        # someone post-mutual-break is still a "follow but no follow-back"
        # situation worth surfacing).
        ever_unfollowed_you = ever_unfollowed_you_inbound | mutual_breaks
        # Subset of ever_unfollowed_you that you still follow AND who aren't
        # currently following you back. Once they re-follow (mutual again),
        # they fall off this list — the unfollow event itself stays in the
        # activity log, which is what preserves the history.
        sections["still_follow_after_drop"] = sorted(
            (ever_unfollowed_you & sd.following) - sd.followers
        )

        # Cumulative "you unfollowed" — anyone who ever appeared in your recently_unfollowed.
        sections["you_unfollowed_ever"] = sorted(ever_self)

        # Public follow-backs and private accept-no-follow-back. Same
        # definitions as the home dashboard summary. The 'suppressed'
        # variable doesn't exist in this scope (it lives in
        # _activity_log_compute), so we recompute the suppress-set
        # locally — accounts the user has tagged deactivated / unavailable
        # / random_request shouldn't pad these counts either.
        suppressed_lists = (
            {r["username"] for r in tags_mod.list_with_flag(conn, "unavailable")}
            | {r["username"] for r in tags_mod.list_with_flag(conn, "deactivated")}
            | {r["username"] for r in tags_mod.list_with_flag(conn, "random_request")}
        )
        ever_pending_observed_lists = {
            r["username"] for r in conn.execute(
                "SELECT DISTINCT username FROM pending_follow_requests "
                "WHERE source_label IN ('pending_follow_requests', 'both')"
            ).fetchall()
        }
        relbreak_candidates_lists = (
            (sd.followers & sd.following)
            | ((sd.following - sd.followers) & ever_pending_observed_lists)
        ) - suppressed_lists
        rel_priv = q.privacy_status_bulk(conn, sorted(relbreak_candidates_lists))
        sections["public_followed_back"] = sorted(
            u for u in (sd.followers & sd.following) - suppressed_lists
            if rel_priv.get(u, "unknown") in ("public", "likely_public")
        )
        sections["private_accepted_no_follow_back"] = sorted(
            u for u in ((sd.following - sd.followers) & ever_pending_observed_lists) - suppressed_lists
            if rel_priv.get(u, "unknown") in ("private", "likely_private")
        )

        # Renamed accounts — show one row per chain, keyed by the latest username.
        chains = _memo_renames(conn)
        sections["renamed"] = sorted({c["sequence"][-1] for c in chains})

        # Cumulative incoming follow requests: total inbound interest across
        # the full snapshot history. Union of observed incoming + every
        # account that has ever been a follower (since each follower
        # requested you at some point — IG just trims the request log
        # once it resolves into a follow).
        ever_incoming_observed = {
            r["username"]
            for r in conn.execute("SELECT DISTINCT username FROM incoming_follow_requests").fetchall()
        }
        ever_followed_you_set = {
            r["username"]
            for r in conn.execute("SELECT DISTINCT username FROM followers").fetchall()
        }
        sections["ever_incoming_requests"] = sorted(ever_incoming_observed | ever_followed_you_set)
        # "Real requests": everyone observed in incoming_follow_requests across
        # all snapshots, with random-request-tagged accounts removed downstream
        # by the suppressed_set filter. The complement of the random_request
        # bucket — what's left to triage once the noise is tagged out.
        sections["real_requests"] = sorted(ever_incoming_observed)
        # Strict "incoming rejected" — observed in incoming at some snapshot
        # AND never made it into followers across any snapshot. Without
        # excluding ever_followed_you_set, accounts you accepted and later
        # removed would appear here, which isn't what "rejected" means.
        sections["incoming_request_dropped"] = sorted(
            ever_incoming_observed - ever_followed_you_set - sd.incoming_requests
        )

        # Cumulative outgoing — mirror of ever_incoming. Union of every
        # pending request you've sent + every account you've ever followed
        # (each follow implies a request happened at some point).
        ever_pending_outgoing = {
            r["username"]
            for r in conn.execute(
                "SELECT DISTINCT username FROM pending_follow_requests "
                "WHERE source_label IN ('pending_follow_requests', 'both')"
            ).fetchall()
        }
        ever_following_set = {
            r["username"]
            for r in conn.execute("SELECT DISTINCT username FROM following").fetchall()
        }
        sections["ever_requested_outgoing"] = sorted(ever_pending_outgoing | ever_following_set)

        # Cumulative "you requested → never accepted": appeared in your
        # pending_follow_requests at some snapshot AND never made it into
        # the following set across any snapshot. Excluding ever_following
        # is what makes this a real rejected list — without it, anyone
        # you followed-and-then-unfollowed would show up here as if their
        # request had been rejected.
        #
        # Extension-scrape override: anyone whose live follow button is
        # currently 'requested' is treated as still pending regardless
        # of whether they appear in the latest export.
        _ext_still_requested = {
            r["username"] for r in conn.execute(
                "SELECT username FROM profile_observations "
                "WHERE follow_button_state = 'requested'"
            ).fetchall()
        }
        sections["request_dropped"] = sorted(
            ever_pending_outgoing - ever_following_set - sd.pending - _ext_still_requested
        )

        # Per-username exact timestamps from Instagram's export. IG records
        # the moment of every follow / request to the second; these maps let
        # rows render "you followed Apr 30 · 3:14 PM" instead of just the date,
        # and let chronological sorts break ties precisely.
        following_ts: dict[str, int | None] = {}
        for r in conn.execute(
            "SELECT username, export_timestamp FROM following WHERE snapshot_id = ?",
            (sid,),
        ).fetchall():
            following_ts[r["username"]] = r["export_timestamp"]

        followers_ts: dict[str, int | None] = {}
        for r in conn.execute(
            "SELECT username, export_timestamp FROM followers WHERE snapshot_id = ?",
            (sid,),
        ).fetchall():
            followers_ts[r["username"]] = r["export_timestamp"]

        # Pending / incoming / unfollowed timestamps are pulled across ALL
        # snapshots, not just the current one. IG's export records the
        # original event time per row (request-sent / request-received /
        # unfollow), and that timestamp is stable across re-exports, so
        # MAX() is safe and gives us a non-null timestamp even after the
        # user disappears from the current snapshot's table.
        #
        # Without this, dropped requests (request_dropped list), rejected
        # incoming requests (incoming_request_dropped), and historical
        # unfollow events all rendered with no time at all once they
        # rolled out of the most recent export.
        pending_ts: dict[str, int | None] = {}
        for r in conn.execute(
            "SELECT username, MAX(export_timestamp) AS ts "
            "FROM pending_follow_requests "
            "WHERE source_label IN ('pending_follow_requests', 'both') "
            "GROUP BY username"
        ).fetchall():
            pending_ts[r["username"]] = r["ts"]

        incoming_ts: dict[str, int | None] = {}
        for r in conn.execute(
            "SELECT username, MAX(export_timestamp) AS ts "
            "FROM incoming_follow_requests GROUP BY username"
        ).fetchall():
            incoming_ts[r["username"]] = r["ts"]

        unfollowed_ts: dict[str, int | None] = {}
        for r in conn.execute(
            "SELECT username, MAX(export_timestamp) AS ts "
            "FROM recently_unfollowed GROUP BY username"
        ).fetchall():
            unfollowed_ts[r["username"]] = r["ts"]

        # Historical exact-ts maps populated below, after the chrono sid maps
        # are computed (they need first_in_followers_sid etc. as input).
        first_followed_you_ts: dict[str, int | None] = {}
        last_followed_you_ts:  dict[str, int | None] = {}
        last_unfollowed_ts:    dict[str, int | None] = {}

        now = dt_util.now_utc()

        # Snapshot id -> label/created_at/taken_at for resolving "when did <X>
        # happen". taken_at is the canonical chronological time (parsed from
        # the export's filename); created_at is when the import ran.
        snap_meta: dict[int, dict] = {}
        for s in q.list_snapshots(conn):
            snap_meta[s.id] = {"label": s.label, "created_at": s.created_at, "taken_at": s.taken_at}

        # Pre-parse each snapshot's label and taken_at into datetimes once,
        # so build_row's per-row date lookups (~30k calls across sections)
        # don't re-parse the same string repeatedly. Maps below are read by
        # build_row and days_ago_for_sid via dict access. dt_util.parse_utc
        # always returns an aware-UTC datetime (or None) even for the naive
        # label/taken_at strings this codebase stores, so every value in
        # these two maps is safe to subtract from `now` (also aware) without
        # a per-call-site tzinfo check.
        _sid_label_dt: dict[int, datetime | None] = {}
        _sid_last_seen_dt: dict[int, datetime | None] = {}
        for _sid, _meta in snap_meta.items():
            _lbl = _meta.get("label")
            _lbl_dt: datetime | None = None
            if _lbl and len(_lbl) >= 10 and _lbl[4] == "-":
                _lbl_dt = dt_util.parse_utc(_lbl[:10])
            _sid_label_dt[_sid] = _lbl_dt
            _ta = _meta.get("taken_at")
            _last_seen: datetime | None = dt_util.parse_utc(_ta) if _ta else None
            if _last_seen is None:
                _last_seen = _lbl_dt
            _sid_last_seen_dt[_sid] = _last_seen

        def parse_label_date(label: str | None):
            if not label or len(label) < 10 or label[4] != "-":
                return None
            return dt_util.parse_utc(label[:10])

        def days_ago_for_sid(snap_id: int | None) -> tuple[str | None, int | None]:
            if snap_id is None:
                return (None, None)
            d = _sid_label_dt.get(snap_id)
            if not d:
                return (snap_meta.get(snap_id, {}).get("label"), None)
            return (d.date().isoformat(), (now - d).days)

        # For "not following you back" rows: when (if ever) did this account last follow you?
        nfb_set = set(sections.get("not_following_you_back", []))
        last_followers_sid = _per_user_sid_chrono(conn, "followers", nfb_set, "last")

        # For mutuals: when did they first appear in BOTH following and followers in the same snapshot?
        mutual_set = sd.followers & sd.following
        mutual_since_sid = _per_user_sid_chrono(
            conn,
            "following",
            mutual_set,
            "first",
            extra_join_predicate=(
                "JOIN followers fr ON fr.snapshot_id = t.snapshot_id "
                "AND fr.username = t.username"
            ),
        )

        # For currently-pending: when did the request first appear?
        pending_since_sid = _per_user_sid_chrono(
            conn, "pending_follow_requests", sd.pending, "first"
        )

        TIMED_KINDS = {
            "not_following_you_back",
            "unfollowers_you_still_follow",
            "mutuals",
            "public_mutuals",
            "private_following",
            "public_following",
            "they_followed_first",
            "you_followed_first",
            "all_following",
            "pending",
            "all_followers",
            "feeder_accounts",
        }
        BUCKET_KINDS = {"favorite", "want_remove", "watchlist", "deactivated", "unavailable", "random_request", "now_public", "to_follow", "star"}

        # Tag state — empty in pure mode so pre-built rows have tag fields = False;
        # overlay attaches the real values per request.
        flagged = {} if _pure_only else tags_mod.all_flagged_usernames(conn)

        reengaged = _memo_reengagements(conn)

        # Privacy inference: union of every username that will appear in any section,
        # so each row can show a "likely private/public" hint. One bulk query, cached
        # for all build_row calls below.
        all_usernames: set[str] = set()
        for usernames in sections.values():
            all_usernames.update(usernames)
        privacy_map = q.privacy_status_bulk(conn, list(all_usernames))

        # Public mutuals — accounts that follow you, that you follow, AND
        # that are public (or you've manually flipped them to now_public).
        # Useful as a separate browse view from the all-mutuals list since
        # public follow-backs are the ones you can act on without going
        # through a request gate.
        now_public_set = {
            u for u, flags in flagged.items() if flags.get("now_public")
        }
        sections["public_mutuals"] = sorted(
            u for u in mutual_set
            if privacy_map.get(u) == "likely_public" or u in now_public_set
        )

        # Private vs public following — subsets of all_following by
        # inferred privacy. Useful on the mobile app to scan "who I'm
        # waiting on" (private accounts where I've sent a request OR
        # silently follow without seeing posts) separately from public
        # accounts I follow freely. Manual now_public override flips
        # toward the public bucket the same way public_mutuals handles
        # it. Uses sd.following (the latest snapshot's following set)
        # — same source as sections["all_following"].
        sections["private_following"] = sorted(
            u for u in sd.following
            if privacy_map.get(u) == "likely_private" and u not in now_public_set
        )
        sections["public_following"] = sorted(
            u for u in sd.following
            if privacy_map.get(u) == "likely_public" or u in now_public_set
        )

        # "They followed you first" / "You followed them first":
        # subsets of the current mutual set, partitioned by which
        # side IG's per-row export_timestamp says happened earlier.
        # Useful for spotting "who's been actively engaging with me"
        # vs. "who I added and they reciprocated later." Skips users
        # with missing timestamps on either side — older imports
        # before IG started recording per-row export_timestamp can
        # lack the data, and there's no useful answer in that case.
        sections["they_followed_first"] = sorted(
            u for u in mutual_set
            if followers_ts.get(u) is not None
            and following_ts.get(u) is not None
            and followers_ts[u] < following_ts[u]
        )
        sections["you_followed_first"] = sorted(
            u for u in mutual_set
            if followers_ts.get(u) is not None
            and following_ts.get(u) is not None
            and following_ts[u] < followers_ts[u]
        )

        # Per-row chronological dates for history lists. Without these, lists like
        # "you_unfollowed_ever" had no date fields populated (the user isn't
        # currently in followers/following) so the chronological sort silently
        # collapsed to alphabetical. Compute three bulk sid maps once and let
        # build_row pick the right one per kind:
        #   last_in_followers_sid  -> when they were last seen following you
        #   first_in_followers_sid -> when they first started following you
        #   last_unfollow_sid      -> when you most recently unfollowed them
        last_in_followers_sid  = _per_user_sid_chrono(conn, "followers",            all_usernames, "last")
        first_in_followers_sid = _per_user_sid_chrono(conn, "followers",            all_usernames, "first")
        last_in_following_sid  = _per_user_sid_chrono(conn, "following",            all_usernames, "last")
        last_unfollow_sid      = _per_user_sid_chrono(conn, "recently_unfollowed",  all_usernames, "last")

        # Per-row exact timestamps from historical snapshots — sharpen the
        # "they first/last followed you" and "you unfollowed them" fields from
        # snapshot-label precision (a date) to per-row precision (the actual
        # second IG recorded). Bulk-fetch in one query per table to avoid the
        # per-username SELECT loop.
        def _bulk_exact_ts(table: str, sid_map: dict[str, int]) -> dict[str, int]:
            if not sid_map:
                return {}
            keys = list(sid_map.items())
            placeholders = ",".join("(?,?)" for _ in keys)
            params: list = []
            for u, sid_v in keys:
                params.extend([u, sid_v])
            rows = conn.execute(
                f"SELECT username, export_timestamp FROM {table} "
                f"WHERE (username, snapshot_id) IN (VALUES {placeholders}) "
                f"AND export_timestamp IS NOT NULL",
                params,
            ).fetchall()
            return {r["username"]: r["export_timestamp"] for r in rows}

        first_followed_you_ts = _bulk_exact_ts("followers",           first_in_followers_sid)
        last_followed_you_ts  = _bulk_exact_ts("followers",           last_in_followers_sid)
        last_unfollowed_ts    = _bulk_exact_ts("recently_unfollowed", last_unfollow_sid)

        # "Last followed you" date: kinds where the row is someone who used to
        # follow you and stopped. Pulls from last_in_followers_sid.
        LAST_FOLLOWED_YOU_KINDS = {
            "not_following_you_back",
            "they_unfollowed_you",
            "ever_unfollowed_you",
            "rats",
            "mutual_break_you_first",
            "mutual_break_they_first",
            "unfollowers_you_still_follow",
        }
        # "Last appeared in your following" date: kinds where they used to
        # appear in your following list and disappeared (i.e. they removed you,
        # so the entry vanished from your export). Pulls from last_in_following_sid.
        LAST_IN_FOLLOWING_KINDS = {
            "they_removed_you_as_follower",
            "ever_removed_you_as_follower",
        }
        # "When you unfollowed them" date: kinds populated from your
        # recently_unfollowed history.
        YOU_UNFOLLOWED_KINDS = {
            "you_unfollowed",
            "you_unfollowed_ever",
            "recently_unfollowed",
        }
        # "When they first started following you" date: kinds where the natural
        # chronological ordering is by their entry into your followers list.
        FIRST_FOLLOWED_YOU_KINDS = {
            "all_followers",
            "feeder_accounts",
            "mutuals",
        }

        def relationship(u: str) -> tuple[str, str]:
            in_fol = u in sd.following
            in_back = u in sd.followers
            in_pend = u in sd.pending
            in_inc = u in sd.incoming_requests
            if in_fol and in_back:
                return ("mutual", "good")
            if in_fol and in_inc:
                return ("requesting to follow back", "pending")
            if in_fol and not in_back:
                return ("doesn't follow back", "warn")
            if in_back and not in_fol:
                return ("follows you only", "info")
            if in_pend:
                return ("request pending", "info")
            return ("no current relation", "muted")

        def bucket_status(kind: str, u: str) -> tuple[str, str]:
            in_fol = u in sd.following
            in_back = u in sd.followers
            in_pend = u in sd.pending
            if kind == "watchlist":
                # Three distinct waiting states:
                #  - in_pend         → request you sent hasn't been accepted yet
                #  - in_fol, not in_back → they accepted (or it's public); they
                #                          haven't followed you back yet
                #  - in_back          → mutual, success
                #  - none of above    → you no longer follow them (withdrew or unfollowed)
                if in_pend:
                    return ("request pending", "pending")
                if in_back:
                    return ("now follows back ✓", "good")
                if in_fol:
                    return ("no follow back yet", "pending")
                return ("you've unfollowed", "stopped")
            if kind == "want_remove":
                if not in_fol:
                    return ("already unfollowed ✓", "good")
                return ("still following", "action")
            if kind == "favorite":
                if not in_fol and not in_back:
                    return ("neither follows", "warn")
                if not in_fol:
                    return ("you don't follow them", "stopped")
                if not in_back:
                    return ("doesn't follow back", "warn")
                return ("mutual", "good")
            if kind == "deactivated":
                # Anyone tagged deactivated who shows up in any current relationship → reactivated.
                if in_fol or in_back or in_pend:
                    return ("⚠ BACK ONLINE", "action")
                return ("still gone", "good")
            if kind == "unavailable":
                # Same proof-of-life rule as deactivated, but tied to "Instagram says
                # the page doesn't exist" rather than user's manual judgement.
                if in_fol or in_back or in_pend:
                    return ("✕ PAGE BACK", "action")
                return ("still gone", "good")
            if kind == "random_request":
                # If a random-request-tagged account became a real follower (you
                # accepted) or you ended up following them, they probably weren't
                # actually a random request — surface so you can clear the tag.
                if in_back or in_fol:
                    return ("now connected — tag stale", "warn")
                return ("flagged random request", "muted")
            if kind == "to_follow":
                # Bookmark to follow later. If user already follows them
                # OR sent a request, the bookmark is fulfilled — surface
                # so they can clear it. Otherwise still pending action.
                if in_fol:
                    return ("now following ✓", "good")
                if in_pend:
                    return ("request sent ✓", "good")
                return ("haven't followed yet", "action")
            if kind == "star":
                # ⭐ creator/celebrity/model bucket — parallel to ★
                # favorite (which is for everyday people the user
                # actually knows). Surface current relation so the
                # user can see at a glance who they follow vs not.
                if in_fol and in_back:
                    return ("mutual", "good")
                if in_fol:
                    return ("you follow", "info")
                if in_pend:
                    return ("request pending", "pending")
                return ("not following", "muted")
            return ("", "")

        def parse_label_date(label: str | None) -> datetime | None:
            if not label or len(label) < 10 or label[4] != "-":
                return None
            return dt_util.parse_utc(label[:10])

        def build_row(u: str, kind: str) -> dict:
            rel, rel_kind = relationship(u)
            user_flags = flagged.get(u, {})
            row = {
                "username": u,
                "favorite": user_flags.get("favorite", False),
                "want_remove": user_flags.get("want_remove", False),
                "watchlist": user_flags.get("watchlist", False),
                "deactivated": user_flags.get("deactivated", False),
                "unavailable": user_flags.get("unavailable", False),
                "random_request": user_flags.get("random_request", False),
                "currently_following": u in sd.following,
                "currently_follower": u in sd.followers,
                "currently_pending": u in sd.pending,
                "relationship": rel,
                "relationship_kind": rel_kind,
            }
            # For bucket lists (favorite / to_follow / want_remove /
            # watchlist / star / deactivated / unavailable / random_request /
            # now_public): surface 'when did I tag this?' as tag_added_at so
            # the row caption can render '📌 added 3d ago'. Same column maps
            # 1:1 from the tag key — there's a <tag>_added_at column for
            # each.
            if kind in _TAG_FLAGS:
                added_at = user_flags.get(f"{kind}_added_at")
                if added_at:
                    row["tag_added_at"] = added_at
            if u in reengaged:
                row["history_status"] = "re-engaged"
            priv = privacy_map.get(u)
            if priv and priv != "unknown":
                row["privacy"] = priv  # "likely_private" | "likely_public"
            # Aliases (rename chain).
            chain = alias_map.get(u)
            if chain:
                row["aliases"] = chain
            # When you started following them (exact, from IG export).
            ts = following_ts.get(u)
            if ts:
                followed_at = datetime.fromtimestamp(ts, tz=timezone.utc)
                row["followed_ts"] = ts
                row["followed_at"] = followed_at.date().isoformat()
                row["days_since"] = (now - followed_at).days
            # When they followed you (exact, from current followers row).
            if u in followers_ts and followers_ts[u]:
                row["followers_ts"] = followers_ts[u]
            # When you sent the request (exact).
            if u in pending_ts and pending_ts[u]:
                row["pending_ts"] = pending_ts[u]
            # When they sent the request to you (exact).
            if u in incoming_ts and incoming_ts[u]:
                row["incoming_ts"] = incoming_ts[u]
            # When you unfollowed them (exact, from recently_unfollowed).
            if u in unfollowed_ts and unfollowed_ts[u]:
                row["unfollowed_ts"] = unfollowed_ts[u]
            # When you became mutual (first overlap — coarse, snapshot-bound).
            if u in mutual_since_sid:
                d, ago = days_ago_for_sid(mutual_since_sid[u])
                row["mutual_since_at"] = d
                row["mutual_since_days_ago"] = ago
            # When pending request first appeared (coarse).
            if u in pending_since_sid:
                d, ago = days_ago_for_sid(pending_since_sid[u])
                row["pending_since_at"] = d
                row["pending_since_days_ago"] = ago
            if kind in BUCKET_KINDS:
                row["currently_following"] = u in sd.following
                row["currently_follower"] = u in sd.followers
                text, severity = bucket_status(kind, u)
                row["bucket_status"] = text
                row["bucket_status_kind"] = severity
            # "Last followed you" semantics: the snapshot we LAST observed
            # them as a follower. The unfollow itself happened sometime
            # between this snapshot's taken_at and the next one's. Use the
            # snapshot's taken_at (chronological time) as the timestamp —
            # NOT the per-row export_timestamp, which is when they originally
            # started following you (a fact IG persists across every snapshot
            # they remain a follower in, so it never changes).
            #
            # Separately, expose `started_following_you_ts` so the row can
            # still show the precise moment they began following — that fact
            # is meaningful and accurate.
            # Thin shim around the precomputed map so the rest of build_row
            # reads identically. The map is built once per _lists_compute.
            def _last_seen_follower_dt(sid: int):
                return _sid_last_seen_dt.get(sid)

            if kind == "not_following_you_back":
                last_sid = last_followers_sid.get(u)
                if last_sid is None:
                    row["ever_followed_you"] = False
                    row["last_followed_you_at"] = None
                    row["last_followed_you_days_ago"] = None
                else:
                    d = _last_seen_follower_dt(last_sid)
                    row["ever_followed_you"] = True
                    if d:
                        if d.tzinfo is None:
                            d = d.replace(tzinfo=timezone.utc)
                        row["last_followed_you_at"] = d.date().isoformat()
                        row["last_followed_you_days_ago"] = (now - d).days
                        row["last_followed_you_ts"] = int(d.timestamp())
                    row["last_followed_you_snapshot_id"] = last_sid
                    started_ts = last_followed_you_ts.get(u)
                    if started_ts:
                        row["started_following_you_ts"] = started_ts

            # History-list dates: populate the chronological field that's actually
            # meaningful for the row's list, so the sort dropdown does the right
            # thing instead of falling back to alphabetical.
            if kind in LAST_FOLLOWED_YOU_KINDS and "last_followed_you_at" not in row:
                last_sid = last_in_followers_sid.get(u)
                if last_sid is not None:
                    d = _last_seen_follower_dt(last_sid)
                    if d:
                        if d.tzinfo is None:
                            d = d.replace(tzinfo=timezone.utc)
                        row["last_followed_you_at"] = d.date().isoformat()
                        row["last_followed_you_days_ago"] = (now - d).days
                        row["last_followed_you_ts"] = int(d.timestamp())
                    started_ts = last_followed_you_ts.get(u)
                    if started_ts:
                        row["started_following_you_ts"] = started_ts
            if kind in LAST_IN_FOLLOWING_KINDS:
                last_sid = last_in_following_sid.get(u)
                if last_sid is not None:
                    d = _sid_label_dt.get(last_sid)
                    row["removed_you_at"] = d.date().isoformat() if d else snap_meta.get(last_sid, {}).get("label")
            if kind in YOU_UNFOLLOWED_KINDS:
                last_sid = last_unfollow_sid.get(u)
                if last_sid is not None:
                    exact_ts = last_unfollowed_ts.get(u)
                    if exact_ts:
                        d = datetime.fromtimestamp(exact_ts, tz=timezone.utc)
                        row["unfollowed_by_you_ts"] = exact_ts
                    else:
                        d = _sid_label_dt.get(last_sid)
                    if d:
                        row["unfollowed_by_you_at"] = d.date().isoformat()
                        row["unfollowed_by_you_days_ago"] = (now - d).days
            if kind in FIRST_FOLLOWED_YOU_KINDS:
                first_sid = first_in_followers_sid.get(u)
                if first_sid is not None:
                    exact_ts = first_followed_you_ts.get(u)
                    if exact_ts:
                        d = datetime.fromtimestamp(exact_ts, tz=timezone.utc)
                        row["first_followed_you_ts"] = exact_ts
                    else:
                        d = _sid_label_dt.get(first_sid)
                    if d:
                        row["first_followed_you_at"] = d.date().isoformat()

            return row

        if _pure_only:
            # Pre-build non-bucket rows with empty tag fields. Pack helpers
            # so the overlay can rebuild bucket rows on demand without
            # re-querying the snapshot data.
            non_bucket_rows: dict[str, dict[str, dict]] = {}
            for kind, usernames in sections.items():
                non_bucket_rows[kind] = {u: build_row(u, kind) for u in usernames}
            return {
                "_pure": True,
                "snapshot_id": sid,
                "prev_id": prev_id,
                "non_bucket_sections": dict(sections),
                "non_bucket_rows": non_bucket_rows,
                # build_row helpers — overlay calls a re-implementation that
                # pulls these fields. Sets are converted to frozensets at the
                # boundary so cache mutation is impossible.
                "ctx": {
                    "sd_followers": frozenset(sd.followers),
                    "sd_following": frozenset(sd.following),
                    "sd_pending": frozenset(sd.pending),
                    "sd_incoming_requests": frozenset(sd.incoming_requests),
                    "reengaged": frozenset(reengaged),
                    "privacy_map": privacy_map,
                    "alias_map": alias_map,
                    "snap_meta": snap_meta,
                    "following_ts": following_ts,
                    "followers_ts": followers_ts,
                    "pending_ts": pending_ts,
                    "incoming_ts": incoming_ts,
                    "unfollowed_ts": unfollowed_ts,
                    "mutual_since_sid": mutual_since_sid,
                    "pending_since_sid": pending_since_sid,
                    "last_followers_sid": last_followers_sid,
                    "last_in_followers_sid": last_in_followers_sid,
                    "first_in_followers_sid": first_in_followers_sid,
                    "last_in_following_sid": last_in_following_sid,
                    "last_unfollow_sid": last_unfollow_sid,
                    "last_followed_you_ts": last_followed_you_ts,
                    "first_followed_you_ts": first_followed_you_ts,
                    "last_unfollowed_ts": last_unfollowed_ts,
                    "now_iso": now.isoformat(),
                },
            }

        # Exclude deactivated- or unavailable-tagged accounts from every non-bucket list.
        # Once you've tagged something as gone, you don't want to keep seeing it in
        # the follower / following / unfollow analyses — only in its bucket.
        suppressed_set = (
            {r["username"] for r in tags_mod.list_with_flag(conn, "deactivated")}
            | {r["username"] for r in tags_mod.list_with_flag(conn, "unavailable")}
            | {r["username"] for r in tags_mod.list_with_flag(conn, "random_request")}
        )
        for kind in list(sections.keys()):
            if kind in BUCKET_KINDS:
                continue
            sections[kind] = [u for u in sections[kind] if u not in suppressed_set]

        annotated = {
            kind: [build_row(u, kind) for u in usernames]
            for kind, usernames in sections.items()
        }

        # Default sort for not_following_you_back: most-recent stop first, never-followed last.
        if "not_following_you_back" in annotated:
            def nfb_key(r):
                if not r.get("ever_followed_you"):
                    return (1, r["username"])
                days = r.get("last_followed_you_days_ago")
                return (0, days if days is not None else 1_000_000, r["username"])
            annotated["not_following_you_back"].sort(key=nfb_key)

        # Bucket lists: surface actionable rows first.
        BUCKET_PRIORITY = {"action": 0, "warn": 1, "pending": 2, "stopped": 3, "good": 4, "": 5}
        for bk in BUCKET_KINDS:
            if bk in annotated:
                annotated[bk].sort(
                    key=lambda r: (BUCKET_PRIORITY.get(r.get("bucket_status_kind", ""), 9), r["username"])
                )

        return {"snapshot_id": sid, "previous_snapshot_id": prev_id, "sections": annotated}


_TAG_FLAGS = ("favorite", "want_remove", "watchlist", "deactivated", "unavailable", "random_request", "now_public", "to_follow", "star")
_BUCKET_KINDS_SET = {"favorite", "want_remove", "watchlist", "deactivated", "unavailable", "random_request", "now_public", "to_follow", "star"}
_BUCKET_PRIORITY = {"action": 0, "warn": 1, "pending": 2, "stopped": 3, "good": 4, "": 5}


def _build_bucket_row(ctx: dict, flagged: dict, u: str, kind: str) -> dict:
    """Re-implementation of build_row for bucket kinds, working from the
    cached pure context instead of closure variables. Bucket lists are small
    (typically <100 rows) so this runs once per bucket per request."""
    from datetime import datetime, timezone
    in_fol = u in ctx["sd_following"]
    in_back = u in ctx["sd_followers"]
    in_pend = u in ctx["sd_pending"]
    in_inc = u in ctx["sd_incoming_requests"]

    # Relationship label.
    if in_fol and in_back:
        rel, rel_kind = "mutual", "good"
    elif in_fol and in_inc:
        rel, rel_kind = "requesting to follow back", "pending"
    elif in_fol and not in_back:
        rel, rel_kind = "doesn't follow back", "warn"
    elif in_back and not in_fol:
        rel, rel_kind = "follows you only", "info"
    elif in_pend:
        rel, rel_kind = "request pending", "info"
    else:
        rel, rel_kind = "no current relation", "muted"

    # Bucket status.
    if kind == "watchlist":
        # Three distinct waiting states (mirrors the bucket_status helper above).
        if in_pend:
            bs = ("request pending", "pending")
        elif in_back:
            bs = ("now follows back ✓", "good")
        elif in_fol:
            bs = ("no follow back yet", "pending")
        else:
            bs = ("you've unfollowed", "stopped")
    elif kind == "want_remove":
        bs = ("already unfollowed ✓", "good") if not in_fol else ("still following", "action")
    elif kind == "favorite":
        if not in_fol and not in_back:
            bs = ("neither follows", "warn")
        elif not in_fol:
            bs = ("you don't follow them", "stopped")
        elif not in_back:
            bs = ("doesn't follow back", "warn")
        else:
            bs = ("mutual", "good")
    elif kind == "deactivated":
        bs = ("⚠ BACK ONLINE", "action") if (in_fol or in_back or in_pend) else ("still gone", "good")
    elif kind == "unavailable":
        bs = ("✕ PAGE BACK", "action") if (in_fol or in_back or in_pend) else ("still gone", "good")
    elif kind == "random_request":
        bs = ("now connected — tag stale", "warn") if (in_back or in_fol) else ("flagged random request", "muted")
    elif kind == "to_follow":
        if in_fol:
            bs = ("now following ✓", "good")
        elif in_pend:
            bs = ("request sent ✓", "good")
        else:
            bs = ("haven't followed yet", "action")
    elif kind == "star":
        if in_fol and in_back:
            bs = ("mutual", "good")
        elif in_fol:
            bs = ("you follow", "info")
        elif in_pend:
            bs = ("request pending", "pending")
        else:
            bs = ("not following", "muted")
    else:
        bs = ("", "")

    row = {
        "username": u,
        "currently_following": in_fol,
        "currently_follower": in_back,
        "currently_pending": in_pend,
        "relationship": rel,
        "relationship_kind": rel_kind,
        "bucket_status": bs[0],
        "bucket_status_kind": bs[1],
    }
    # Tag flags from current state.
    user_flags = flagged.get(u, {})
    for f in _TAG_FLAGS:
        row[f] = user_flags.get(f, False)
    # 'When did I tag this?' for the current bucket. Same 1:1 column
    # convention as build_row above — used by the frontend to render
    # '📌 added Xd ago' on To-follow / Wait-back / etc. rows.
    if kind in _TAG_FLAGS:
        added_at = user_flags.get(f"{kind}_added_at")
        if added_at:
            row["tag_added_at"] = added_at
    # Optional context fields when present.
    if u in ctx["reengaged"]:
        row["history_status"] = "re-engaged"
    priv = ctx["privacy_map"].get(u)
    if priv and priv != "unknown":
        row["privacy"] = priv
    chain = ctx["alias_map"].get(u)
    if chain:
        row["aliases"] = chain
    ts = ctx["following_ts"].get(u)
    if ts:
        followed_at = datetime.fromtimestamp(ts, tz=timezone.utc)
        now = dt_util.parse_utc(ctx["now_iso"]) or dt_util.now_utc()
        row["followed_ts"] = ts
        row["followed_at"] = followed_at.date().isoformat()
        row["days_since"] = (now - followed_at).days
    if ctx["followers_ts"].get(u):
        row["followers_ts"] = ctx["followers_ts"][u]
    if ctx["pending_ts"].get(u):
        row["pending_ts"] = ctx["pending_ts"][u]
    if ctx["incoming_ts"].get(u):
        row["incoming_ts"] = ctx["incoming_ts"][u]
    if ctx["unfollowed_ts"].get(u):
        row["unfollowed_ts"] = ctx["unfollowed_ts"][u]
    return row


def _lists_apply_overlay(pure: dict) -> dict:
    """Tag overlay: filters non-bucket sections by current suppressed_set,
    attaches current tag flags to pre-built rows, builds bucket sections
    from current tags, sorts. Runs every request — must be cheap."""
    if not pure.get("_pure"):
        # Custom-snapshot path returns a fully-finalised response — pass through.
        return pure
    with db_conn() as conn:
        flagged = tags_mod.all_flagged_usernames(conn)
        # Free-form per-account notes. Lives outside the lists_pure
        # cache so editing a note shows up immediately. Empty/whitespace
        # notes are stored as NULL and excluded.
        notes_map: dict[str, str] = {
            r["username"]: r["notes"]
            for r in conn.execute(
                "SELECT username, notes FROM profile_tags "
                "WHERE notes IS NOT NULL AND TRIM(notes) != ''"
            ).fetchall()
        }
        # Set of usernames the extension confirmed are private (saw the
        # banner on the IG page). Cheap query; ~one row per profile the
        # user has visited. Used to upgrade rows from "likely private" →
        # "private" in the lists + modal display.
        confirmed_private = {
            r["username"]
            for r in conn.execute(
                "SELECT username FROM profile_observations WHERE is_private = 1"
            ).fetchall()
        }
        # Set of usernames the extension confirmed are unavailable (saw the
        # "Sorry, this page isn't available" banner). Authoritative current
        # state — overrides the bucket-status logic that would otherwise say
        # "PAGE BACK" just because the user is still in the latest snapshot's
        # following list (IG keeps deactivated accounts there for ages).
        confirmed_unavailable = {
            r["username"]
            for r in conn.execute(
                "SELECT username FROM profile_observations WHERE is_unavailable = 1"
            ).fetchall()
        }
        # Pending requests confirmed by the extension's button-state observer
        # but not yet reflected in any export. We surface these in the
        # "pending" section so the count + list update instantly when the
        # user clicks Follow on a private account.
        ext_pending_usernames = {
            r["username"]
            for r in conn.execute(
                "SELECT username FROM profile_observations "
                "WHERE follow_button_state = 'requested'"
            ).fetchall()
        }
        # Same for "following" — public account follow not yet in export.
        ext_following_usernames = {
            r["username"]
            for r in conn.execute(
                "SELECT username FROM profile_observations "
                "WHERE follow_button_state = 'following'"
            ).fetchall()
        }
    suppressed = {
        u for u, t in flagged.items()
        if t.get("deactivated") or t.get("unavailable") or t.get("random_request")
    }
    # random_request alone — used to suppress noise from the cumulative
    # event-log lists. deactivated/unavailable stay visible in those lists
    # because users typically get tagged that BECAUSE they unfollowed,
    # so suppressing them would hide the event we're trying to log.
    # random_request is the user's explicit "this was spam, not a real
    # interaction" flag, so we DO suppress it everywhere.
    random_only = {u for u, t in flagged.items() if t.get("random_request")}
    # rats list = random_only + unavailable. The user explicitly asked
    # for unavailable-tagged accounts (pages they can't see anymore)
    # to be hidden from the curated rats list, while keeping them
    # visible in the broader ever_unfollowed_you log and in the other
    # event-history lists.
    rats_suppression = random_only | {u for u, t in flagged.items() if t.get("unavailable")}
    # Cumulative event-log lists. Full suppression (deactivated/unavailable/
    # random_request) MUST NOT apply here — see comment above. We only
    # apply random_only to keep these lists noise-free without hiding
    # the deactivated/unavailable accounts whose tag is itself a
    # consequence of the historical event. Note that `ever_unfollowed_you`
    # is intentionally NOT in this set: it's the broad event log, no
    # filtering at all (`rats` is the noise-filtered counterpart).
    _EVENT_HISTORY_KINDS = {
        "mutual_break_you_first",
        "mutual_break_they_first",
        "ever_removed_you_as_follower",
        "you_unfollowed_ever",
    }
    # `ever_unfollowed_you` is the unfiltered event log — bypasses
    # all suppression (including random_request). The user explicitly
    # wants this list to show "anyone who's ever unfollowed me, even
    # if I tagged them as random spam" so they can audit the full
    # set; `rats` is the curated view.
    _NO_SUPPRESSION_KINDS = {"ever_unfollowed_you"}
    annotated: dict[str, list[dict]] = {}
    # Parallel "full" view that doesn't apply suppressed_set — used by the
    # frontend's cross-list intersection feature, where the user explicitly
    # wants to see suppressed-tagged users (e.g. "show me everyone I follow
    # who is tagged unavailable"). Same row data, but bucket-tagged accounts
    # remain in the non-bucket sections instead of being filtered out.
    sections_full: dict[str, list[dict]] = {}
    for kind, usernames in pure["non_bucket_sections"].items():
        rows_for_kind = pure["non_bucket_rows"].get(kind, {})
        out = []
        out_full = []
        if kind in _NO_SUPPRESSION_KINDS:
            suppressed_for_kind: set[str] = set()
        elif kind == "rats":
            suppressed_for_kind = rats_suppression
        elif kind in _EVENT_HISTORY_KINDS:
            suppressed_for_kind = random_only
        else:
            suppressed_for_kind = suppressed
        for u in usernames:
            base = rows_for_kind.get(u)
            if base is None:
                continue
            row = dict(base)
            user_flags = flagged.get(u, {})
            for f in _TAG_FLAGS:
                row[f] = user_flags.get(f, False)
            if u in confirmed_private:
                row["privacy_confirmed_private"] = True
            if u in notes_map:
                row["note"] = notes_map[u]
            out_full.append(row)
            if u not in suppressed_for_kind:
                out.append(row)
        annotated[kind] = out
        sections_full[kind] = out_full
    # Bucket sections: rebuild from current tags using cached context.
    ctx = pure["ctx"]
    for flag in _TAG_FLAGS:
        usernames = sorted(u for u, t in flagged.items() if t.get(flag))
        bucket_rows = [_build_bucket_row(ctx, flagged, u, flag) for u in usernames]
        for r in bucket_rows:
            if r["username"] in confirmed_private:
                r["privacy_confirmed_private"] = True
            if r["username"] in notes_map:
                r["note"] = notes_map[r["username"]]
        annotated[flag] = bucket_rows
        sections_full[flag] = bucket_rows
    # Has-notes list — every account with a saved note. Sourced from
    # notes_map directly so unfollowed / deactivated / unavailable accounts
    # all stay visible. Reuses _build_bucket_row (an unknown kind gets
    # an empty bucket_status, which is what we want).
    noted_usernames = sorted(notes_map.keys())
    noted_rows = [_build_bucket_row(ctx, flagged, u, "with_notes") for u in noted_usernames]
    for r in noted_rows:
        if r["username"] in confirmed_private:
            r["privacy_confirmed_private"] = True
        r["note"] = notes_map[r["username"]]
    annotated["with_notes"] = noted_rows
    sections_full["with_notes"] = noted_rows
    # NFB sort.
    if "not_following_you_back" in annotated:
        def nfb_key(r):
            if not r.get("ever_followed_you"):
                return (1, r["username"])
            days = r.get("last_followed_you_days_ago")
            return (0, days if days is not None else 1_000_000, r["username"])
        annotated["not_following_you_back"].sort(key=nfb_key)

    # Bucket-status override: if the extension confirmed an account is
    # unavailable / deactivated (page-not-found banner), trust that over the
    # snapshot-derived "PAGE BACK" / "BACK ONLINE" alarm. The snapshot may
    # still show them in your following because IG keeps deactivated
    # accounts there indefinitely, but the live page check is authoritative.
    for bk in ("unavailable", "deactivated"):
        for r in annotated.get(bk, []):
            if r["username"] in confirmed_unavailable:
                r["bucket_status"] = "still gone (extension confirms)"
                r["bucket_status_kind"] = "good"

    # Extension-confirmed pending requests not yet reflected in any export.
    # Append minimal rows to the "pending" section so the count + list
    # update instantly when the user clicks Follow on a private account.
    # These get auto-removed on the next export when the snapshot catches up
    # (the username will then be in the regular pending set).
    sd_pending_set = set(pure["ctx"]["sd_pending"])
    sd_following_set = set(pure["ctx"]["sd_following"])
    new_pending = ext_pending_usernames - sd_pending_set - sd_following_set - suppressed
    if new_pending:
        existing_pending = {r["username"] for r in annotated.get("pending", [])}
        for u in sorted(new_pending - existing_pending):
            user_flags = flagged.get(u, {})
            row = {
                "username": u,
                "currently_following": False,
                "currently_follower": False,
                "currently_pending": True,
                "currently_incoming_request": False,
                "relationship": "request pending",
                "relationship_kind": "info",
                "pending_via_extension": True,
            }
            for f in _TAG_FLAGS:
                row[f] = user_flags.get(f, False)
            if u in confirmed_private:
                row["privacy_confirmed_private"] = True
            annotated.setdefault("pending", []).append(row)
        # Re-sort pending: most-recently-requested first (extension-confirmed
        # ones go to the top since they have no pending_since_at to sort by).
        annotated["pending"].sort(
            key=lambda r: (
                0 if r.get("pending_via_extension") else 1,
                -(r.get("pending_ts") or 0),
                r["username"],
            )
        )

    new_following = ext_following_usernames - sd_following_set - suppressed
    if new_following:
        existing_all_fol = {r["username"] for r in annotated.get("all_following", [])}
        existing_nfb = {r["username"] for r in annotated.get("not_following_you_back", [])}
        # Mirror current_lists' definition of nfb: following \ followers \
        # incoming_requests. An account that's currently requesting to
        # follow you back is "requesting to follow back," not "doesn't
        # follow back," and shouldn't show up in the nfb list.
        sd_incoming_set = set(pure["ctx"]["sd_incoming_requests"])
        for u in sorted(new_following - existing_all_fol):
            user_flags = flagged.get(u, {})
            row = {
                "username": u,
                "currently_following": True,
                "currently_follower": False,
                "currently_pending": False,
                "currently_incoming_request": False,
                "relationship": "doesn't follow back",
                "relationship_kind": "warn",
                "following_via_extension": True,
            }
            for f in _TAG_FLAGS:
                row[f] = user_flags.get(f, False)
            if u in confirmed_private:
                row["privacy_confirmed_private"] = True
            annotated.setdefault("all_following", []).append(row)
            # Extension-bridged follows aren't in s.followers (we never know
            # whether they follow back from a profile visit), so by the
            # current_lists definition they belong in not_following_you_back
            # too. Skip if they're in incoming_requests — that case is
            # "requesting to follow back," not "doesn't follow back."
            # Without this, the per-list counts diverge from the
            # all_following total — bug surfaced as "Mutuals + Don't follow
            # back ≠ All following".
            if u not in existing_nfb and u not in sd_incoming_set:
                annotated.setdefault("not_following_you_back", []).append(dict(row))

    # Bucket priority sort.
    for bk in _BUCKET_KINDS_SET:
        if bk in annotated:
            annotated[bk].sort(
                key=lambda r: (_BUCKET_PRIORITY.get(r.get("bucket_status_kind", ""), 9), r["username"])
            )
    return {
        "snapshot_id": pure["snapshot_id"],
        "previous_snapshot_id": pure["prev_id"],
        "sections": annotated,
        "sections_full": sections_full,
    }


# ---------- per-account lookup ----------

# Hot TTL cache for the per-account lookup endpoint. The general
# _cached() machinery invalidates on snapshot version bump, which
# happens every 15–30 min when a new export lands. With multiple
# tabs / runner profiles all calling /api/lookup post-bump, that
# cliff is exactly when concurrency was hurting. A 30-second hot
# overlay smooths that out: stale-by-30s is fine for the overlay's
# "ever followed you" history, and it caps the post-bump stampede.
import time as _time
_LOOKUP_HOT: dict[str, tuple[float, dict]] = {}
_LOOKUP_HOT_TTL_S = 30.0
_LOOKUP_HOT_MAX = 500


def _evict_lookup(username: str) -> None:
    """Surgically drop one username's lookup caches: the versioned _cache
    entry AND the 30-second hot overlay. Every write path that changes what
    /api/lookup returns for an account (tag toggle, note save, alt-link,
    profile observation) must call this — the hot overlay ignores version
    counters, so without the eviction the extension/iOS app keeps seeing
    the pre-write payload for up to 30s and the edit looks broken."""
    _cache.pop(f"lookup:{username}", None)
    _LOOKUP_HOT.pop(username, None)


# Per-snapshot-version cache for the heavy globals every /api/lookup
# rebuilds: the latest snapshot's full follower/following/pending sets,
# and the rename-chain alias map (which scans all 1M+ rows in
# following/followers/pending). Without this, 10 concurrent lookups
# each loaded 1.3M rows from SQLite and serialised on the GIL,
# causing timeouts. Refreshes lazily when
# _snapshot_version bumps; thread-safe via a per-cache lock.
_LOOKUP_GLOBALS: tuple[int, dict] | None = None
_LOOKUP_GLOBALS_LOCK = _threading.Lock()


def _lookup_globals(conn):
    """Return globals shared by every lookup, cached per snapshot version.
    Stampede-protected so a burst of concurrent first-callers compute once
    and the rest pick up the cached result."""
    global _LOOKUP_GLOBALS
    cached = _LOOKUP_GLOBALS
    if cached is not None and cached[0] == _snapshot_version:
        return cached[1]
    with _LOOKUP_GLOBALS_LOCK:
        cached = _LOOKUP_GLOBALS
        if cached is not None and cached[0] == _snapshot_version:
            return cached[1]
        latest = q.latest_id(conn)
        snap = q.snapshot_data(conn, latest) if latest is not None else None
        alias_map = _memo_alias_map(conn)
        # taken_at of the latest snapshot — exposed on the lookup
        # response so clients can implement freshness gates on
        # extension-observed state. (If an observation is older than
        # the latest snapshot, the snapshot wins because it's more
        # authoritative for "what is true today".)
        latest_taken_at = None
        if latest is not None:
            row = conn.execute(
                "SELECT taken_at FROM snapshots WHERE id = ?", (latest,)
            ).fetchone()
            if row is not None:
                latest_taken_at = row["taken_at"]
        result = {
            "latest_id": latest,
            "latest_taken_at": latest_taken_at,
            "snapshot_data": snap,
            "alias_map": alias_map,
        }
        _LOOKUP_GLOBALS = (_snapshot_version, result)
        return result


# Ring buffer of recent iOS-originated /api/lookup hits. Powers the
# "📱 iPhone activity" card on the web Home view — the Mac polls
# /api/recent-iphone-views every few seconds and mirrors whatever
# the user is currently looking at on their phone.
#
# Bounded so a long browsing session doesn't grow unbounded. We
# de-dup by username, keeping only the most recent timestamp per
# account (re-opening the same profile bumps it to the front).
_IPHONE_VIEWS: list[dict] = []
_IPHONE_VIEWS_MAX = 20
# How long an iPhone-mirror entry remains visible before auto-evicting.
# Tradeoff: longer = better recall for "what was I looking at?";
# shorter = less iOS-browsing-trace leaked onto the Mac. 30 minutes
# matches the practical "I just walked from couch to desk" window
# without being a persistent surveillance log of an entire day's
# phone activity.
_IPHONE_VIEW_TTL_S = 30 * 60


def _record_iphone_view(username: str, request: Request | None) -> None:
    """Append a view to the iPhone ring buffer if the request came
    from the iOS app. We detect iOS via an explicit X-Client header
    the iOS APIClient sets — relying on User-Agent alone would be
    fragile because URLSession's default UA is implementation-defined
    across OS versions.

    Privacy override: iOS sends `X-Suppress-Mirror: 1` when Private
    Reveal Mode is on, so a user who's hidden usernames on the phone
    isn't surfacing those exact lookups on the Mac mirror seconds
    later. Skipped silently when set.
    """
    if request is None:
        return
    client = (request.headers.get("X-Client") or "").lower()
    if "ios" not in client:
        return
    # Privacy gate — iOS Private Reveal Mode sends this to opt out.
    if request.headers.get("X-Suppress-Mirror") == "1":
        return
    import time as _t
    now_ts = _t.time()
    # De-dup: drop any prior entry for this username, then prepend.
    # Also prune anything older than TTL while we're at it.
    cutoff = now_ts - _IPHONE_VIEW_TTL_S
    global _IPHONE_VIEWS
    _IPHONE_VIEWS = [
        v for v in _IPHONE_VIEWS
        if v.get("username") != username and (v.get("ts") or 0) >= cutoff
    ]
    _IPHONE_VIEWS.insert(0, {"username": username, "ts": now_ts})
    if len(_IPHONE_VIEWS) > _IPHONE_VIEWS_MAX:
        _IPHONE_VIEWS = _IPHONE_VIEWS[:_IPHONE_VIEWS_MAX]


def _prune_iphone_views() -> None:
    """Evict ring-buffer entries older than the TTL. Called on every
    GET of /api/recent-iphone-views so the Mac never sees stale views
    even if no new iOS lookups have happened (which would otherwise
    keep an old entry visible until something pushed it out by count)."""
    import time as _t
    cutoff = _t.time() - _IPHONE_VIEW_TTL_S
    global _IPHONE_VIEWS
    _IPHONE_VIEWS = [v for v in _IPHONE_VIEWS if (v.get("ts") or 0) >= cutoff]


@app.get("/api/recent-iphone-views")
def recent_iphone_views(limit: int = 10):
    """Return the most-recently iOS-opened profiles, newest first.
    Each entry contains a username and a timestamp in Unix seconds.

    Entries older than the TTL are pruned on every read so the Mac
    never displays stale views from hours ago."""
    _prune_iphone_views()
    limit = max(1, min(limit, _IPHONE_VIEWS_MAX))
    return {"views": _IPHONE_VIEWS[:limit]}


@app.post("/api/recent-iphone-views/clear")
def clear_iphone_views():
    """Wipe the iPhone-mirror ring buffer. Wired into the 'Clear'
    button on the home-view mirror card so the user can dismiss
    accumulated views without waiting for the ring to fill and
    evict naturally."""
    global _IPHONE_VIEWS
    _IPHONE_VIEWS = []
    return {"ok": True}


@app.get("/api/lookup")
def lookup(account: str, request: Request = None):
    username, profile_url = normalize_account_input(account)
    # Tag iOS-originated lookups for the live mirror card. Done
    # BEFORE the cache path so a re-open of a recently-viewed
    # profile still bumps the ring buffer.
    _record_iphone_view(username, request)
    now = _time.monotonic()
    hot = _LOOKUP_HOT.get(username)
    if hot is not None and (now - hot[0]) < _LOOKUP_HOT_TTL_S:
        return hot[1]
    result = _cached(f"lookup:{username}", lambda: _lookup_compute(username, profile_url))
    if len(_LOOKUP_HOT) >= _LOOKUP_HOT_MAX:
        # Evict the oldest entry (insertion order preserved by dict).
        try:
            _LOOKUP_HOT.pop(next(iter(_LOOKUP_HOT)))
        except StopIteration:
            pass
    _LOOKUP_HOT[username] = (now, result)
    return result


def _lookup_compute(username: str, profile_url: str):
    with db_conn() as conn:
        # Heavy globals (latest snapshot data + rename map) come from
        # the per-snapshot-version cache so we don't rebuild them on
        # every lookup.
        globals_ = _lookup_globals(conn)
        latest = globals_["latest_id"]
        sd = globals_["snapshot_data"]
        alias_map = globals_["alias_map"]

        summary = q.ever_summary(conn, username)
        tags = tags_mod.get_tags(conn, username)
        aliases = alias_map.get(username, [])
        privacy = q.privacy_status_bulk(conn, [username]).get(username, "unknown")

        # Current-snapshot relationship state — needed by the browser
        # extension overlay so it can render "mutual" / "doesn't follow back"
        # without making a second request.
        currently_following = currently_follower = currently_pending = currently_incoming = False
        if sd is not None:
            currently_following = username in sd.following
            currently_follower = username in sd.followers
            currently_pending = username in sd.pending
            currently_incoming = username in sd.incoming_requests

        # Latest extension-captured profile observation (counts, bio,
        # verified, etc.). Returned alongside the snapshot data so the UI
        # can render live profile facts without re-visiting the IG page.
        obs_row = conn.execute(
            "SELECT observed_at, display_name, bio, external_link, "
            "follower_count, following_count, post_count, verified, "
            "is_private, follow_button_state, "
            "follow_state_changed_at, is_unavailable "
            "FROM profile_observations WHERE username = ?",
            (username,),
        ).fetchone()
        observation = None
        if obs_row is not None:
            observation = {k: obs_row[k] for k in obs_row.keys()}
            observation["verified"] = bool(observation.get("verified"))
            ip = observation.get("is_private")
            observation["is_private"] = (
                None if ip is None else bool(ip)
            )
            iu = observation.get("is_unavailable")
            observation["is_unavailable"] = (
                None if iu is None else bool(iu)
            )

        # Bridge the gap between extension observation and next export:
        # if the extension confirmed the user just clicked Follow on a
        # private account (button_state="requested") and the snapshot
        # doesn't yet reflect it, treat them as pending. Same for
        # following — public account follow that hasn't been exported yet.
        # Cleared automatically when the next export refreshes the
        # snapshot OR when the extension observes a state revert.
        pending_via_extension = following_via_extension = False
        if observation is not None:
            obs_btn = observation.get("follow_button_state")
            if obs_btn == "requested" and not currently_pending and not currently_following:
                currently_pending = True
                pending_via_extension = True
            elif obs_btn == "following" and not currently_following:
                currently_following = True
                following_via_extension = True

        current_state = {
            "currently_following": currently_following,
            "currently_follower": currently_follower,
            "currently_pending": currently_pending,
            "currently_incoming_request": currently_incoming,
            "pending_via_extension": pending_via_extension,
            "following_via_extension": following_via_extension,
            "observation": observation,
            # When the latest snapshot was taken. Clients use this
            # to decide whether to trust extension-observed state:
            # if observation.observed_at < latest_snapshot_taken_at
            # the snapshot is more authoritative for "do they follow
            # right now". Without this, a 6-month-old observation
            # row would still claim authority via the union resolver.
            "latest_snapshot_taken_at": globals_.get("latest_taken_at"),
        }

        # Compute "who acted first" using IG's per-row export_timestamp
        # (the second-precision moment of the follow / request, captured
        # by IG itself). MIN() across the relevant rows gives the
        # earliest record of each side's first interaction; missing
        # rows return NULL so we treat them as None.
        def _min_ts(table: str) -> int | None:
            r = conn.execute(
                f"SELECT MIN(export_timestamp) AS ts FROM {table} "
                f"WHERE username = ? AND export_timestamp IS NOT NULL",
                (username,),
            ).fetchone()
            return None if r is None or r["ts"] is None else int(r["ts"])

        ts_you_followed = _min_ts("following")
        ts_you_requested = _min_ts("pending_follow_requests")
        ts_them_followed = _min_ts("followers")
        ts_them_requested = _min_ts("incoming_follow_requests")

        you_first_ts = min(
            (t for t in (ts_you_followed, ts_you_requested) if t is not None),
            default=None,
        )
        them_first_ts = min(
            (t for t in (ts_them_followed, ts_them_requested) if t is not None),
            default=None,
        )

        if you_first_ts is not None and them_first_ts is not None:
            first_mover = "you" if you_first_ts < them_first_ts else (
                "them" if them_first_ts < you_first_ts else "tie"
            )
        elif you_first_ts is not None:
            first_mover = "you"
        elif them_first_ts is not None:
            first_mover = "them"
        else:
            first_mover = None

        first_action = {
            "first_mover": first_mover,
            "you_first_ts": you_first_ts,
            "them_first_ts": them_first_ts,
            # Surface the sub-kind of each side's first action so the UI
            # can be precise ("you requested first" vs "you followed first").
            "you_first_kind": (
                None if you_first_ts is None
                else ("request" if ts_you_requested == you_first_ts and (
                        ts_you_followed is None or ts_you_requested < ts_you_followed
                      ) else "follow")
            ),
            "them_first_kind": (
                None if them_first_ts is None
                else ("request" if ts_them_requested == them_first_ts and (
                        ts_them_followed is None or ts_them_requested < ts_them_followed
                      ) else "follow")
            ),
        }

        if summary is None:
            return {
                "username": username,
                "profile_url": profile_url,
                "found": False,
                "tags": tags,
                "aliases": aliases,
                "privacy": privacy,
                **current_state,
                **first_action,
            }
        return {
            **summary,
            "found": True,
            "tags": tags,
            "aliases": aliases,
            "privacy": privacy,
            **current_state,
            **first_action,
        }


@app.get("/api/renames")
def renames():
    with db_conn() as conn:
        return {"chains": _memo_renames(conn)}


@app.get("/api/history")
def history(username: str):
    name, _ = normalize_account_input(username)
    with db_conn() as conn:
        return {
            "username": name,
            "profile_url": q.latest_profile_url(conn, name),
            "tags": tags_mod.get_tags(conn, name),
            "history": q.account_history_lines(conn, name),
        }


# ---------- filter list (replaces prune-ever-file) ----------

@app.post("/api/filter-list")
def filter_list(payload: dict = Body(...)):
    text = payload.get("text", "")
    save_to_queue = payload.get("save_to_queue", True)
    with db_conn() as conn:
        result = filtering_mod.analyze(conn, text)
        if save_to_queue and result.get("new"):
            added = followup_mod.add_many(conn, result["new"])
            result["queue_added"] = added
            result["queue_total"] = followup_mod.count(conn)
        return result


# Follow-up queue endpoints have moved to routes_followup.py. The router
# is registered above (search "app.include_router(routes_followup.router)").


# ---------- tags ----------

def _parse_count(s):
    """Parse IG's count format ("1,234", "5.5K", "1.2M") into an integer.
    Returns None on unparseable input — callers store NULL in that case."""
    if s is None:
        return None
    try:
        s = str(s).strip().replace(",", "").replace(" ", "")
        if not s:
            return None
        mult = 1
        if s[-1].upper() in "KMB":
            mult = {"K": 1_000, "M": 1_000_000, "B": 1_000_000_000}[s[-1].upper()]
            s = s[:-1]
        return int(round(float(s) * mult))
    except (ValueError, TypeError):
        return None


@app.post("/api/profile-observation")
def profile_observation(payload: dict = Body(...)):
    """Upsert a profile observation captured by the browser extension as the
    user browses Instagram. Each call overwrites the previous observation
    for that username — current state only, no history (the user can rely
    on visiting the profile again if they want a refresh)."""
    username = (payload.get("username") or "").strip()
    if not username:
        raise HTTPException(status_code=400, detail="Need 'username'.")
    # Live follow-button state observed in the extension. One of:
    # not_following / requested / following / follow_back_available / null.
    button_state = payload.get("follow_button_state") or None
    # is_unavailable: extension confirmed "Sorry, this page isn't available"
    # at observation time. Overrides the bucket-status logic which would
    # otherwise say "PAGE BACK" purely because the user is still in the
    # latest snapshot's following set (IG keeps deactivated accounts in
    # following.json for ages).
    is_unavailable = (
        1 if payload.get("is_unavailable") is True
        else (0 if payload.get("is_unavailable") is False else None)
    )
    fields = {
        "username": username,
        "observed_at": dt_util.now_utc().isoformat(),
        "display_name":     (payload.get("display_name") or None),
        "bio":              (payload.get("bio") or None),
        "external_link":    (payload.get("external_link") or None),
        "follower_count":   _parse_count(payload.get("followers")),
        "following_count":  _parse_count(payload.get("following")),
        "post_count":       _parse_count(payload.get("posts")),
        "verified":         1 if payload.get("verified") else 0,
        "is_private":       (1 if payload.get("is_private") is True
                              else (0 if payload.get("is_private") is False else None)),
        "follow_button_state": button_state,
        "follow_state_changed_at": (
            dt_util.now_utc().isoformat() if payload.get("button_state_changed") else None
        ),
        "is_unavailable": is_unavailable,
    }
    with db_conn() as conn:
        conn.execute(
            """
            INSERT INTO profile_observations (
                username, observed_at, display_name, bio, external_link,
                follower_count, following_count, post_count, verified,
                is_private, follow_button_state,
                follow_state_changed_at, is_unavailable
            ) VALUES (
                :username, :observed_at, :display_name, :bio, :external_link,
                :follower_count, :following_count, :post_count, :verified,
                :is_private, :follow_button_state,
                :follow_state_changed_at, :is_unavailable
            )
            ON CONFLICT(username) DO UPDATE SET
                observed_at      = excluded.observed_at,
                display_name     = COALESCE(excluded.display_name, display_name),
                bio              = COALESCE(excluded.bio, bio),
                external_link    = COALESCE(excluded.external_link, external_link),
                follower_count   = COALESCE(excluded.follower_count, follower_count),
                following_count  = COALESCE(excluded.following_count, following_count),
                post_count       = COALESCE(excluded.post_count, post_count),
                verified         = excluded.verified,
                is_private       = COALESCE(excluded.is_private, is_private),
                follow_button_state = COALESCE(excluded.follow_button_state, follow_button_state),
                follow_state_changed_at = COALESCE(excluded.follow_state_changed_at, follow_state_changed_at),
                is_unavailable   = COALESCE(excluded.is_unavailable, is_unavailable)
            """,
            fields,
        )
        # Auto-clear the "to_follow" tag once the user has acted on the
        # intent — either followed (public) or sent a request (private).
        # Done in the same transaction as the observation upsert so the
        # state can't go out of sync. Only fires when the button state
        # was explicitly changed (the live Follow click in the extension
        # or an "I followed" / "I requested" tap in the iOS app), so a
        # passive re-observation of an already-following profile doesn't
        # repeatedly thrash the tag.
        cleared_to_follow = 0
        if (
            button_state in ("following", "requested")
            and payload.get("button_state_changed")
        ):
            cleared_to_follow = conn.execute(
                "UPDATE profile_tags SET to_follow = 0, to_follow_added_at = NULL "
                "WHERE username = ? AND to_follow = 1",
                (username,),
            ).rowcount
        conn.commit()
    # Surgically invalidate only this username's lookup caches —
    # observations are extension-driven and arrive on every profile
    # page load, so calling _bump_tag_version() here would schedule a
    # full reprewarm of home/lists/activity_log every time the user
    # browses a profile. That cumulative compute peaks at 2+ GB / 300%
    # CPU and starves concurrent lookup threads, causing the
    # extension-overlay delays. Targeted eviction
    # leaves the global aggregates alone.
    _evict_lookup(username)
    # If we actually cleared a to_follow tag, the to_follow list view
    # and home's to_follow count changed too — those ARE tag-version-
    # gated, so a bump (not just a surgical eviction) is needed.
    if cleared_to_follow:
        _bump_tag_version()
    return {"ok": True, "cleared_to_follow": bool(cleared_to_follow)}


@app.get("/api/tags/{flag}")
def list_tags(flag: str):
    with db_conn() as conn:
        return tags_mod.list_with_flag(conn, flag)


@app.post("/api/tags")
def update_tag(payload: dict = Body(...)):
    account = payload.get("account") or payload.get("username")
    flag = payload.get("flag")
    value = bool(payload.get("value"))
    if not account or flag not in tags_mod.VALID_FLAGS:
        valid = " | ".join(sorted(tags_mod.VALID_FLAGS))
        raise HTTPException(status_code=400, detail=f"Need account and a valid flag ({valid}).")
    username, profile_url = normalize_account_input(account)
    # Final shape check — IG usernames are 1-30 chars of alnum + . + _.
    # Pasted page text and other accidental input have made it into
    # the tags table before; once stored, the queue endpoint chokes
    # because the filesystem path it derives is over the OS name limit.
    import re as _re
    if not _re.fullmatch(r"[A-Za-z0-9._]{1,30}", username):
        raise HTTPException(
            status_code=400,
            detail=f"'{username[:60]}' isn't a valid Instagram username (must be 1–30 chars of letters, digits, '.' or '_').",
        )
    with db_conn() as conn:
        result = tags_mod.set_flag(conn, username, flag, value, profile_url)
    _bump_tag_version()
    # Invalidate the per-username lookup caches so the next
    # /api/lookup actually sees the new tag state. Without this, the
    # 30-second _LOOKUP_HOT overlay (and the lower _cache entry) keep
    # serving the pre-change snapshot, making the iOS app's "tag this
    # profile" feel broken — the button toggles, the toast says
    # success, but the next refresh shows the old state. Matches the
    # surgical-eviction pattern in /api/profile-observation.
    _evict_lookup(username)
    return result


@app.get("/api/note/{username}")
def get_note(username: str):
    """Return the free-form note saved for an account, or empty string if
    there isn't one. The note lives in profile_tags.notes — a per-user
    free-text scratchpad for things like 'met at X',
    'do not unfollow until Y'."""
    with db_conn() as conn:
        row = conn.execute(
            "SELECT notes FROM profile_tags WHERE username = ?", (username,)
        ).fetchone()
    return {"username": username, "note": (row["notes"] if row and row["notes"] else "")}


@app.post("/api/note/bulk")
def set_note_bulk(payload: dict = Body(...)):
    """Apply the same note to a list of accounts in one transaction.
    `mode`: 'replace' (default) overwrites existing notes; 'append'
    concatenates "\\n\\n<new>" to whatever's there (no-op when the new
    note is empty). One tag-version bump for the whole batch instead
    of one per account, so the bulk path doesn't cause N reprewarms.

    Response includes per-account final-note length so the UI can
    summarize the result without re-fetching each account."""
    accounts = payload.get("accounts") or []
    note_raw = payload.get("note", "")
    mode = (payload.get("mode") or "replace").lower()
    if mode not in ("replace", "append"):
        raise HTTPException(status_code=400, detail="mode must be 'replace' or 'append'")
    if not isinstance(accounts, list) or not accounts:
        raise HTTPException(status_code=400, detail="accounts must be a non-empty list")
    new_note = (note_raw or "").strip()
    # Append-mode + empty input is a no-op — don't pollute existing notes
    # with phantom blank appends.
    if mode == "append" and not new_note:
        return {"updated": 0, "mode": mode, "results": []}
    results: list[dict] = []
    with db_conn() as conn:
        for raw in accounts:
            if not raw:
                continue
            try:
                username, profile_url = normalize_account_input(raw)
            except Exception:
                results.append({"input": raw, "error": "invalid"})
                continue
            if mode == "replace":
                final = new_note or None
            else:
                row = conn.execute(
                    "SELECT notes FROM profile_tags WHERE username = ?",
                    (username,),
                ).fetchone()
                existing = (row["notes"] if row and row["notes"] else "").strip()
                final = (existing + "\n\n" + new_note).strip() if existing else new_note
                final = final or None
            conn.execute(
                """INSERT INTO profile_tags (username, notes, profile_url, updated_at)
                   VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                   ON CONFLICT(username) DO UPDATE SET
                       notes = excluded.notes,
                       profile_url = COALESCE(excluded.profile_url, profile_tags.profile_url),
                       updated_at = CURRENT_TIMESTAMP""",
                (username, final, profile_url),
            )
            results.append({"username": username, "length": len(final or "")})
        conn.commit()
    _bump_tag_version()
    # Evict every touched username's lookup caches (same as set_note) so
    # the next /api/lookup reflects the new note immediately instead of
    # after the 30s hot-overlay TTL.
    for r in results:
        if "username" in r:
            _evict_lookup(r["username"])
    return {"updated": sum(1 for r in results if "username" in r), "mode": mode, "results": results}


@app.post("/api/note")
def set_note(payload: dict = Body(...)):
    """Save (or clear) the free-form note for an account. Whitespace-only
    notes are stored as NULL so empty submissions don't keep an empty
    profile_tags row alive forever."""
    account = payload.get("account") or payload.get("username")
    if not account:
        raise HTTPException(status_code=400, detail="Need account.")
    note_raw = payload.get("note", "")
    note = (note_raw or "").strip()
    username, profile_url = normalize_account_input(account)
    with db_conn() as conn:
        conn.execute(
            """INSERT INTO profile_tags (username, notes, profile_url, updated_at)
               VALUES (?, ?, ?, CURRENT_TIMESTAMP)
               ON CONFLICT(username) DO UPDATE SET
                   notes = excluded.notes,
                   profile_url = COALESCE(excluded.profile_url, profile_tags.profile_url),
                   updated_at = CURRENT_TIMESTAMP""",
            (username, note or None, profile_url),
        )
        conn.commit()
    # Notes are part of the lists overlay, not snapshot-derived cache —
    # bumping the tag version invalidates the overlay so the new note
    # shows up on the next /api/lists request. The per-username lookup
    # caches bypass that version check (30s hot overlay), so evict them
    # too — same as update_tag — or the extension/iOS overlay keeps
    # showing the pre-save note for up to 30s.
    _bump_tag_version()
    _evict_lookup(username)
    return {"username": username, "note": note}


@app.post("/api/link-alt")
def link_alt_account(payload: dict = Body(...)):
    """Reciprocally mark two profiles as alt accounts of each other by
    appending an 'alt of @<other>' line to each side's free-form notes.
    Idempotent — if the marker line is already present on a side, that
    side is left alone. Lets the user say 'this dump/finsta/work account
    belongs to <person>' in one click instead of typing a free-form note
    on both profiles."""
    a_raw = payload.get("username") or payload.get("a")
    b_raw = payload.get("alt") or payload.get("b")
    if not a_raw or not b_raw:
        raise HTTPException(status_code=400, detail="Need both username and alt.")
    a, _a_url = normalize_account_input(a_raw)
    b, _b_url = normalize_account_input(b_raw)
    if a == b:
        raise HTTPException(status_code=400, detail="Cannot link an account to itself.")

    results: dict[str, dict] = {}
    with db_conn() as conn:
        for username, other in ((a, b), (b, a)):
            marker = f"alt of @{other}"
            row = conn.execute(
                "SELECT notes FROM profile_tags WHERE username = ?", (username,)
            ).fetchone()
            existing = (row["notes"] if row and row["notes"] else "").strip()
            if marker.lower() in existing.lower():
                results[username] = {"changed": False, "note": existing}
                continue
            final = (existing + "\n" + marker).strip() if existing else marker
            conn.execute(
                """INSERT INTO profile_tags (username, notes, updated_at)
                   VALUES (?, ?, CURRENT_TIMESTAMP)
                   ON CONFLICT(username) DO UPDATE SET
                       notes = excluded.notes,
                       updated_at = CURRENT_TIMESTAMP""",
                (username, final),
            )
            results[username] = {"changed": True, "note": final}
        conn.commit()
    _bump_tag_version()
    # Both sides' notes (potentially) changed — evict both lookup caches
    # so the alt-link marker shows up on the next /api/lookup for either
    # account instead of after the 30s hot-overlay TTL.
    _evict_lookup(a)
    _evict_lookup(b)
    return {"username": a, "alt": b, "results": results}


# ---------- static frontend ----------

class NoCacheStaticFiles(StaticFiles):
    """Cache policy for /static, matched to the ?v= cache-busting scheme the
    HTML shells already use (every <script>/<link> reference carries a ?v=N
    that gets bumped on each edit):

    - Versioned requests (?v= present) are immutable: the URL itself changes
      whenever the content changes, so the response can never go stale —
      browsers may cache it for a year and skip the request entirely on the
      next load. This un-blocks the synchronous <head> scripts (stealth.js /
      applock.js) that otherwise cost a network round-trip before first
      paint on every single navigation, plus the ~400KB of app.js/styles.css.
    - Unversioned requests (icon.svg, manifest-referenced files, direct
      fetches) stay conservative: no-cache lets the browser STORE the bytes
      but revalidate by ETag before every use — unchanged files come back
      as ~0-byte 304s (Starlette's StaticFiles answers If-None-Match
      itself), while any edit changes the size/mtime ETag and shows up on
      the next load. Same policy the /m mobile shell uses.

    The HTML shells (/ and /m) are NOT served by this class and keep
    their no-store handling — that's what guarantees freshly bumped ?v=
    references propagate instantly."""

    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        from urllib.parse import parse_qs
        query = (scope.get("query_string") or b"").decode("latin-1", "ignore")
        if response.status_code < 400 and "v" in parse_qs(query):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        else:
            response.headers["Cache-Control"] = "no-cache, must-revalidate"
        return response


_NO_CACHE = {"Cache-Control": "no-store, must-revalidate"}

# For the mobile shell: tell the client to cache but always revalidate
# via ETag. WKWebView already sets If-None-Match on subsequent app
# launches; FastAPI's FileResponse responds 304 if the file hasn't
# changed, so the 166 KB mobile.html transfers as ~5 KB of headers
# only. Cuts app-launch perceived latency without any code changes
# inside mobile.html itself.
_REVALIDATE = {"Cache-Control": "no-cache, must-revalidate"}

app.mount("/static", NoCacheStaticFiles(directory=STATIC_DIR), name="static")


@app.get("/")
def root():
    return FileResponse(STATIC_DIR / "index.html", headers=_NO_CACHE)


def _etag_of(path) -> str:
    """Return a stable weak ETag for a file based on size + mtime.
    Same shape Starlette's FileResponse already emits, so existing
    cached entries on the client (with the autogenerated ETag from
    the previous /m response) still match after this code path takes
    over the conditional-request handling."""
    import hashlib
    st = path.stat()
    sig = f"{st.st_size}-{st.st_mtime_ns}".encode()
    return '"' + hashlib.md5(sig).hexdigest() + '"'


@app.get("/m")
def mobile_root(request: Request):
    """Mobile-optimised stripped-down lookup view. Designed to be
    'Add to Home Screen'-installed on a phone and deep-linked from
    iOS Shortcuts via /m?u=<username>. Talks to the same /api/lookup
    + /api/tags endpoints as the desktop app — no separate state.

    Implements a manual 304 path because Starlette's FileResponse
    doesn't honour If-None-Match. With the cached ETag matching, the
    Capacitor app launches with a near-empty response instead of
    re-downloading the full 166 KB HTML — turning a ~500-2000 ms
    cold-launch into a ~50 ms 304 round-trip."""
    path = STATIC_DIR / "mobile.html"
    etag = _etag_of(path)
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={
            "ETag": etag,
            **_REVALIDATE,
        })
    return FileResponse(
        path,
        headers={"ETag": etag, **_REVALIDATE},
    )


@app.get("/manifest.webmanifest")
def manifest():
    return FileResponse(
        STATIC_DIR / "manifest.webmanifest",
        media_type="application/manifest+json",
        headers=_NO_CACHE,
    )


@app.get("/mobile.webmanifest")
def mobile_manifest():
    """Separate PWA manifest for the /m mobile page. Sets start_url
    to /m so the home-screen icon launches into the phone-optimized
    app, not the desktop SPA. iOS Safari sometimes overrides
    start_url with the URL at add-time, but Android Chrome (and
    later iOS) honours this — and even on iOS the explicit scope
    keeps the install bound to the mobile shell."""
    return FileResponse(
        STATIC_DIR / "mobile.webmanifest",
        media_type="application/manifest+json",
        headers=_NO_CACHE,
    )
