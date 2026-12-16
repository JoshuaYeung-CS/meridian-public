"""All read-side queries.

Multi-snapshot queries load all rows in a single SQL roundtrip, then group in
memory — much faster than re-fetching per snapshot in a loop.
"""

import bisect
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone


@dataclass(frozen=True)
class SnapshotMeta:
    id: int
    created_at: str
    label: str | None
    source_path: str | None
    taken_at: str | None = None


@dataclass(frozen=True)
class SnapshotData:
    followers: set[str]
    following: set[str]
    pending: set[str]              # current pending requests you've sent (not yet accepted)
    recent_follow_requests: set[str]
    recently_unfollowed: set[str]
    incoming_requests: set[str]    # accounts that have requested to follow you (still pending)


# ---------- snapshot listing ----------

def list_snapshots(conn: sqlite3.Connection) -> list[SnapshotMeta]:
    """Snapshots in chronological order (taken_at ASC, id as tiebreaker for
    same-second imports)."""
    rows = conn.execute(
        "SELECT id, created_at, label, source_path, taken_at FROM snapshots "
        "ORDER BY taken_at ASC, id ASC"
    ).fetchall()
    return [
        SnapshotMeta(r["id"], r["created_at"], r["label"], r["source_path"], r["taken_at"])
        for r in rows
    ]


def latest_id(conn: sqlite3.Connection) -> int | None:
    """Most-recent snapshot by FRESHEST-SIGNAL time.

    Picks the snapshot whose `MAX(taken_at, created_at)` is highest.
    `taken_at` and `created_at` carry different semantics depending on
    the import source:

      * Zip uploads — `taken_at` and `created_at` are both set to the
        upload time. Meaningful as "when this data entered our system."
      * Drive-folder deliveries — `taken_at` is parsed from the folder
        name (Meta's export-REQUEST time), while `created_at` is the
        time the watcher imported it (the DELIVERY time, hours later).

    Both source types encode the IG-side generation moment in taken_at:
      * Zip uploads — taken_at = the moment IG generated the zip
      * Drive folders — taken_at = the export-request moment

    So taken_at IS the freshness signal for both. created_at is just
    'when it landed in our DB' — a delivery time, not a data time.

    Previous logic used MAX(taken_at, created_at) to handle a
    hypothetical case where taken_at was missing on zip uploads —
    but that's not how zip imports populate taken_at, and the MAX
    biased toward backfills (recently-imported old exports) over
    actually-recent exports. A 'Reset & re-import' that bulk-imported
    a March 2025 backfill at the same instant as a fresh May 6
    delivery would pick the March one (highest id among same-second
    created_at), so home showed 1544 followers when the latest real
    export had 1652.

    Fix: order by taken_at DESC, fall back to created_at when
    taken_at is missing, tiebreak by id.
    """
    row = conn.execute(
        "SELECT id FROM snapshots "
        "ORDER BY coalesce(taken_at, created_at, '') DESC, id DESC LIMIT 1"
    ).fetchone()
    return None if row is None else int(row["id"])


def previous_id(conn: sqlite3.Connection, snapshot_id: int) -> int | None:
    """The chronologically-prior snapshot to `snapshot_id`. Compares on the
    pair (taken_at, id) so two same-second imports still have a deterministic
    order (the lower id is 'earlier'). taken_at is coalesced to created_at
    (then '') so a legacy row with a NULL taken_at still participates — the
    same ordering latest_id() uses. Without the coalesce, a NULL on either
    side makes the tuple comparison evaluate to NULL and the predecessor is
    silently skipped, which kills every diff/alert against that snapshot."""
    pair = conn.execute(
        "SELECT coalesce(taken_at, created_at, '') AS sort_key, id "
        "FROM snapshots WHERE id = ?", (snapshot_id,)
    ).fetchone()
    if pair is None:
        return None
    row = conn.execute(
        "SELECT id FROM snapshots "
        "WHERE (coalesce(taken_at, created_at, ''), id) < (?, ?) "
        "ORDER BY coalesce(taken_at, created_at, '') DESC, id DESC LIMIT 1",
        (pair["sort_key"], pair["id"]),
    ).fetchone()
    return None if row is None else int(row["id"])


def delete_snapshot(conn: sqlite3.Connection, snapshot_id: int) -> None:
    conn.execute("DELETE FROM snapshots WHERE id = ?", (snapshot_id,))
    conn.commit()


# ---------- per-snapshot data ----------

def _names(conn: sqlite3.Connection, table: str, snapshot_id: int) -> set[str]:
    rows = conn.execute(f"SELECT username FROM {table} WHERE snapshot_id = ?", (snapshot_id,)).fetchall()
    return {r["username"] for r in rows}


def snapshot_data(conn: sqlite3.Connection, snapshot_id: int) -> SnapshotData:
    followers = _names(conn, "followers", snapshot_id)
    following = _names(conn, "following", snapshot_id)
    pending_rows = conn.execute(
        """
        SELECT username, source_label FROM pending_follow_requests WHERE snapshot_id = ?
        """,
        (snapshot_id,),
    ).fetchall()
    pending = {r["username"] for r in pending_rows if r["source_label"] in ("pending_follow_requests", "both")}
    recent_requests = {r["username"] for r in pending_rows if r["source_label"] in ("recent_follow_requests", "both")}
    pending = pending - followers  # if they accepted, drop from "current pending"
    recently_unfollowed = _names(conn, "recently_unfollowed", snapshot_id)
    incoming = _names(conn, "incoming_follow_requests", snapshot_id)
    # Anyone you already follow back has effectively resolved their incoming
    # request — strip them so the "they want to follow you" count isn't
    # inflated by your-existing-followers leaking into the incoming set.
    incoming = incoming - followers
    return SnapshotData(
        followers=followers,
        following=following,
        pending=pending,
        recent_follow_requests=recent_requests,
        recently_unfollowed=recently_unfollowed,
        incoming_requests=incoming,
    )


def membership_maps(conn: sqlite3.Connection) -> dict:
    """Single-scan-per-table membership + export_timestamp maps for the
    activity feed.

    The feed used to read every membership table TWICE — once per snapshot via
    ``snapshot_data`` (one point-range query per snapshot) and once as a
    whole-table per-(snapshot, username) timestamp index — so on a cold page
    cache each table was scanned twice. This reads each table exactly once and
    serves both.

    Returns a dict with:

      * ``followers`` / ``following`` / ``incoming`` / ``recently_unfollowed`` —
        ``{snapshot_id: {username: export_timestamp_or_None}}``. The keys are
        the raw per-snapshot membership (identical to ``_names``); ``.get(u)``
        yields the timestamp or None, matching the old per-table timestamp index
        (which omitted null-timestamp rows, so its ``.get(u)`` was None for them
        too — the same as a stored None here).
      * ``pending_ts`` — ``{snapshot_id: {username: export_timestamp}}``,
        non-null only (pending's timestamp index).
      * ``pending_members`` — ``{snapshot_id: {username, ...}}`` for rows whose
        ``source_label`` is ``pending_follow_requests`` or ``both``.
      * ``pending_recent`` — the same for ``recent_follow_requests`` / ``both``.

    Feed ``snapshot_data_from_maps`` these to rebuild a ``SnapshotData`` per
    snapshot without touching the DB.
    """
    def scan(table: str) -> dict[int, dict[str, int | None]]:
        out: dict[int, dict[str, int | None]] = {}
        for r in conn.execute(
            f"SELECT snapshot_id, username, export_timestamp FROM {table}"
        ).fetchall():
            sid = int(r["snapshot_id"])
            d = out.get(sid)
            if d is None:
                d = out[sid] = {}
            ts = r["export_timestamp"]
            d[r["username"]] = int(ts) if ts is not None else None
        return out

    followers = scan("followers")
    following = scan("following")
    incoming = scan("incoming_follow_requests")
    recently_unfollowed = scan("recently_unfollowed")

    pending_ts: dict[int, dict[str, int]] = {}
    pending_members: dict[int, set[str]] = {}
    pending_recent: dict[int, set[str]] = {}
    for r in conn.execute(
        "SELECT snapshot_id, username, export_timestamp, source_label "
        "FROM pending_follow_requests"
    ).fetchall():
        sid = int(r["snapshot_id"])
        u = r["username"]
        ts = r["export_timestamp"]
        if ts is not None:
            pending_ts.setdefault(sid, {})[u] = int(ts)
        sl = r["source_label"]
        if sl in ("pending_follow_requests", "both"):
            pending_members.setdefault(sid, set()).add(u)
        if sl in ("recent_follow_requests", "both"):
            pending_recent.setdefault(sid, set()).add(u)

    return {
        "followers": followers,
        "following": following,
        "incoming": incoming,
        "recently_unfollowed": recently_unfollowed,
        "pending_ts": pending_ts,
        "pending_members": pending_members,
        "pending_recent": pending_recent,
    }


def snapshot_data_from_maps(maps: dict, snapshot_id: int) -> SnapshotData:
    """Rebuild ``snapshot_data(conn, snapshot_id)`` from ``membership_maps``
    output, with no DB access and byte-identical result.

    followers / following / recently_unfollowed are the raw memberships;
    ``pending`` is the (pending|both) set minus followers (accepted requests
    drop out of "current pending"); ``incoming`` is the raw incoming set minus
    followers (accounts you already follow back resolve their request);
    ``recent_follow_requests`` is the (recent|both) set.
    """
    followers = set(maps["followers"].get(snapshot_id, {}).keys())
    following = set(maps["following"].get(snapshot_id, {}).keys())
    pending = maps["pending_members"].get(snapshot_id, set()) - followers
    recent = set(maps["pending_recent"].get(snapshot_id, set()))
    recently_unfollowed = set(maps["recently_unfollowed"].get(snapshot_id, {}).keys())
    incoming = set(maps["incoming"].get(snapshot_id, {}).keys()) - followers
    return SnapshotData(
        followers=followers,
        following=following,
        pending=pending,
        recent_follow_requests=recent,
        recently_unfollowed=recently_unfollowed,
        incoming_requests=incoming,
    )


# Compute the successor once for each export carrying membership. Both
# directions use the existing (snapshot_id, username) primary keys to test
# the next export. This bounds the window sort by the number of snapshots
# instead of sorting the entire membership history twice. Check the request
# tables only for actual drops, including the old side of each flicker.
_EVER_DEPARTED_SQL = """
WITH snaps AS (
    SELECT s.id AS id,
           LEAD(s.id) OVER (ORDER BY s.taken_at ASC, s.id ASC) AS next_id
    FROM snapshots s
    WHERE EXISTS (SELECT 1 FROM followers f WHERE f.snapshot_id = s.id)
       OR EXISTS (SELECT 1 FROM following g WHERE g.snapshot_id = s.id)
)
SELECT DISTINCT 'unfollowed_you' AS kind, f.username AS u
FROM snaps sn JOIN followers f ON f.snapshot_id = sn.id
WHERE sn.next_id IS NOT NULL
  AND NOT EXISTS (SELECT 1 FROM followers n WHERE n.snapshot_id = sn.next_id AND n.username = f.username)
  AND NOT (EXISTS (SELECT 1 FROM incoming_follow_requests x WHERE x.snapshot_id = sn.next_id AND x.username = f.username)
           AND NOT EXISTS (SELECT 1 FROM incoming_follow_requests x WHERE x.snapshot_id = sn.id AND x.username = f.username))
UNION ALL
SELECT DISTINCT 'left_following' AS kind, g.username AS u
FROM snaps sn JOIN following g ON g.snapshot_id = sn.id
WHERE sn.next_id IS NOT NULL
  AND NOT EXISTS (SELECT 1 FROM following n WHERE n.snapshot_id = sn.next_id AND n.username = g.username)
  AND NOT (EXISTS (SELECT 1 FROM pending_follow_requests p WHERE p.snapshot_id = sn.next_id AND p.username = g.username)
           AND NOT EXISTS (SELECT 1 FROM pending_follow_requests p WHERE p.snapshot_id = sn.id AND p.username = g.username))
"""


def ever_departed_sets(conn: sqlite3.Connection) -> tuple[set[str], set[str]]:
    """Cumulative ``(ever_unfollowed_you, ever_left_following)`` folded across
    the whole snapshot history.

      * ``ever_unfollowed_you`` — anyone present in ``followers`` at some
        snapshot and absent in the very next (chronological) one, EXCLUDING
        same-transition "newly incoming" flickers (appears in
        ``incoming_follow_requests`` at the new snapshot but not the old — the
        IG export quirk where a follower momentarily re-surfaces as an incoming
        request).
      * ``ever_left_following`` — the same shape over ``following``, excluding
        same-transition "newly pending" flickers.

    Chronological adjacency matches the previous implementation exactly:
    snapshots are ranked by ``(taken_at, id)`` over the set that appears in
    followers OR following, and "the next snapshot" is that ranking's successor
    (a snapshot with neither followers nor following is skipped, so a drop is
    measured against the next snapshot that actually carries membership data).

    This replaces the old "materialise ``dict[snapshot_id] -> set(username)``
    for followers/following/pending/incoming, then fold in Python" derivation,
    which pulled ~14M rows into Python on every home/lists compute (the
    ~145s/262s cold dominator). Only the two small result sets cross back into
    Python here.
    """
    euy: set[str] = set()
    elf: set[str] = set()
    for kind, username in conn.execute(_EVER_DEPARTED_SQL):
        (euy if kind == "unfollowed_you" else elf).add(username)
    return euy, elf


def timeline_flux(conn: sqlite3.Connection) -> dict:
    """All per-snapshot series the History-tab chart plots, in one place.

    Returns a dict of ``dict[snapshot_id, int]`` keyed by metric:

      * ``followers`` / ``following`` / ``pending`` / ``incoming`` / ``mutuals``
        — the per-snapshot membership counts (``mutuals`` = accounts in both
        followers and following).
      * ``new_followers`` / ``new_follows`` / ``new_outgoing_requests`` /
        ``new_incoming_requests`` — the per-transition "arrival" deltas: how
        many usernames were present at a snapshot but ABSENT in the
        chronologically-previous one. The first snapshot has no predecessor, so
        its delta is 0.
      * ``cumulative_unfollowers`` — running count of DISTINCT usernames who
        left your followers set at any transition up to and including each
        snapshot.

    Why this shape: the arrival deltas are GROSS set-differences
    (``len(curr - prev)``), not net count changes, so they genuinely need
    per-snapshot set membership — a plain ``COUNT(*) GROUP BY`` can't derive
    them. The previous ``_timeline_compute`` therefore materialised each table
    into ``dict[snapshot_id] -> set`` AND separately ran a ``COUNT(*) GROUP BY``
    per metric — reading followers/following/pending/incoming roughly twice
    each (plus a mutuals self-join), which dominated the cold warm. Here every
    table is scanned exactly ONCE and the counts + mutuals + arrivals +
    cumulative are all derived from those same in-memory sets. Counts are
    identical to the old ``COUNT(*) GROUP BY`` because ``(snapshot_id,
    username)`` is a primary key (rows == distinct usernames per snapshot), and
    ``mutuals`` is identical to the old ``followers ⋈ following`` self-join
    count (``|followers ∩ following|``). Chronological adjacency is the same
    ``(taken_at, id)`` order ``list_snapshots`` uses, over ALL snapshots, so a
    snapshot with no rows in a table still counts as a gap for it.
    """
    def by_sid(sql: str) -> dict[int, set[str]]:
        out: dict[int, set[str]] = {}
        for r in conn.execute(sql).fetchall():
            out.setdefault(int(r["snapshot_id"]), set()).add(r["username"])
        return out

    followers_by_sid = by_sid("SELECT snapshot_id, username FROM followers")
    following_by_sid = by_sid("SELECT snapshot_id, username FROM following")
    pending_by_sid = by_sid(
        "SELECT snapshot_id, username FROM pending_follow_requests "
        "WHERE source_label IN ('pending_follow_requests', 'both')"
    )
    incoming_by_sid = by_sid("SELECT snapshot_id, username FROM incoming_follow_requests")

    followers_count: dict[int, int] = {}
    following_count: dict[int, int] = {}
    pending_count: dict[int, int] = {}
    incoming_count: dict[int, int] = {}
    mutuals_count: dict[int, int] = {}
    new_followers: dict[int, int] = {}
    new_follows: dict[int, int] = {}
    new_outgoing: dict[int, int] = {}
    new_incoming: dict[int, int] = {}
    cumulative_unfollowers: dict[int, int] = {}

    cum_set: set[str] = set()
    prev_f: set[str] | None = None
    prev_g: set[str] | None = None
    prev_p: set[str] | None = None
    prev_i: set[str] | None = None
    for s in list_snapshots(conn):  # chronological (taken_at, id)
        sid = s.id
        cf = followers_by_sid.get(sid, set())
        cg = following_by_sid.get(sid, set())
        cp = pending_by_sid.get(sid, set())
        ci = incoming_by_sid.get(sid, set())

        followers_count[sid] = len(cf)
        following_count[sid] = len(cg)
        pending_count[sid] = len(cp)
        incoming_count[sid] = len(ci)
        mutuals_count[sid] = len(cf & cg)

        new_followers[sid] = len(cf - prev_f) if prev_f is not None else 0
        new_follows[sid] = len(cg - prev_g) if prev_g is not None else 0
        new_outgoing[sid] = len(cp - prev_p) if prev_p is not None else 0
        new_incoming[sid] = len(ci - prev_i) if prev_i is not None else 0

        if prev_f is not None:
            cum_set |= prev_f - cf
        cumulative_unfollowers[sid] = len(cum_set)

        prev_f, prev_g, prev_p, prev_i = cf, cg, cp, ci

    return {
        "followers": followers_count,
        "following": following_count,
        "pending": pending_count,
        "incoming": incoming_count,
        "mutuals": mutuals_count,
        "new_followers": new_followers,
        "new_follows": new_follows,
        "new_outgoing_requests": new_outgoing,
        "new_incoming_requests": new_incoming,
        "cumulative_unfollowers": cumulative_unfollowers,
    }


# ---------- per-username helpers ----------

def _runs_in(conn: sqlite3.Connection, table: str, username: str) -> list[dict]:
    """Distinct on/off cycles for a username across all snapshots in `table`.

    A run is a maximal contiguous sequence of snapshots where the username is present.
    Returns [{start_snapshot_id, end_snapshot_id, length}, ...].
    """
    snaps = [r["id"] for r in conn.execute(
        "SELECT id FROM snapshots ORDER BY taken_at ASC, id ASC"
    ).fetchall()]
    if not snaps:
        return []
    present = {
        r["snapshot_id"]
        for r in conn.execute(
            f"SELECT snapshot_id FROM {table} WHERE username = ?", (username,)
        ).fetchall()
    }
    runs: list[dict] = []
    start: int | None = None
    end: int | None = None
    for sid in snaps:
        is_in = sid in present
        if is_in and start is None:
            start = sid
            end = sid
        elif is_in:
            end = sid
        elif not is_in and start is not None:
            runs.append({"start_snapshot_id": start, "end_snapshot_id": end, "length": _count_between(snaps, start, end)})
            start = None
            end = None
    if start is not None:
        runs.append({"start_snapshot_id": start, "end_snapshot_id": end, "length": _count_between(snaps, start, end)})
    return runs


def _count_between(ordered: list[int], start: int, end: int) -> int:
    return bisect.bisect_right(ordered, end) - bisect.bisect_left(ordered, start)


def follow_runs(conn: sqlite3.Connection, username: str) -> list[dict]:
    return _runs_in(conn, "following", username)


def follower_runs(conn: sqlite3.Connection, username: str) -> list[dict]:
    return _runs_in(conn, "followers", username)


def latest_profile_url(conn: sqlite3.Connection, username: str) -> str | None:
    """Most recent (chronological) profile URL for a username across any table.

    Perf note: profile_url lives in no index, so the old shape (UNION ALL of
    every row for the user, then sort) heap-probed EVERY row — ~3,000
    scattered page reads for a long-standing mutual, measured at ~95% of a
    cold /api/lookup's ~7-10s. Each branch below walks the user's covering
    index newest-first and heap-probes only the single winning row, so the
    whole thing costs ≤3 probes. snapshot_id order within one table is a
    faithful proxy for taken_at order here because each branch only ranks
    rows against itself; the cross-table winner is still picked by
    snapshots.taken_at."""
    row = conn.execute(
        """
        SELECT u.profile_url
        FROM (
            SELECT profile_url, snapshot_id FROM (
                SELECT profile_url, snapshot_id FROM following
                WHERE username = ? AND profile_url IS NOT NULL AND profile_url != ''
                ORDER BY snapshot_id DESC LIMIT 1
            )
            UNION ALL
            SELECT profile_url, snapshot_id FROM (
                SELECT profile_url, snapshot_id FROM followers
                WHERE username = ? AND profile_url IS NOT NULL AND profile_url != ''
                ORDER BY snapshot_id DESC LIMIT 1
            )
            UNION ALL
            SELECT profile_url, snapshot_id FROM (
                SELECT profile_url, snapshot_id FROM pending_follow_requests
                WHERE username = ? AND profile_url IS NOT NULL AND profile_url != ''
                ORDER BY snapshot_id DESC LIMIT 1
            )
        ) AS u
        JOIN snapshots s ON s.id = u.snapshot_id
        ORDER BY s.taken_at DESC, s.id DESC
        LIMIT 1
        """,
        (username, username, username),
    ).fetchone()
    return row["profile_url"] if row else None


def ever_summary(conn: sqlite3.Connection, username: str) -> dict | None:
    """Single-username history summary computed entirely from snapshot rows."""
    following = conn.execute(
        """
        SELECT s.id, s.created_at, COALESCE(s.label, '') AS label
        FROM following f JOIN snapshots s ON s.id = f.snapshot_id
        WHERE f.username = ? ORDER BY s.taken_at ASC, s.id ASC
        """,
        (username,),
    ).fetchall()
    pending = conn.execute(
        """
        SELECT s.id, s.created_at, COALESCE(s.label, '') AS label
        FROM pending_follow_requests p JOIN snapshots s ON s.id = p.snapshot_id
        WHERE p.username = ? ORDER BY s.taken_at ASC, s.id ASC
        """,
        (username,),
    ).fetchall()
    followers = conn.execute(
        """
        SELECT s.id, s.created_at, COALESCE(s.label, '') AS label
        FROM followers f JOIN snapshots s ON s.id = f.snapshot_id
        WHERE f.username = ? ORDER BY s.taken_at ASC, s.id ASC
        """,
        (username,),
    ).fetchall()

    if not following and not pending and not followers:
        return None

    def pack(rows):
        if not rows:
            return None, None, 0
        first = {"snapshot_id": rows[0]["id"], "created_at": rows[0]["created_at"], "label": rows[0]["label"]}
        last = {"snapshot_id": rows[-1]["id"], "created_at": rows[-1]["created_at"], "label": rows[-1]["label"]}
        return first, last, len(rows)

    f_first, f_last, f_count = pack(following)
    p_first, p_last, p_count = pack(pending)
    fr_first, fr_last, fr_count = pack(followers)

    runs = follow_runs(conn, username)
    follower_run_list = follower_runs(conn, username)

    return {
        "username": username,
        "profile_url": latest_profile_url(conn, username),
        "ever_followed": bool(following),
        "ever_requested": bool(pending),
        "ever_was_follower": bool(followers),
        "first_followed_snapshot": f_first,
        "last_followed_snapshot": f_last,
        "followed_snapshot_count": f_count,
        "first_requested_snapshot": p_first,
        "last_requested_snapshot": p_last,
        "requested_snapshot_count": p_count,
        "first_follower_snapshot": fr_first,
        "last_follower_snapshot": fr_last,
        "follower_snapshot_count": fr_count,
        "follow_runs": runs,
        "follow_runs_count": len(runs),
        "follower_runs": follower_run_list,
        "follower_runs_count": len(follower_run_list),
    }


def ever_self_unfollowed(conn: sqlite3.Connection) -> set[str]:
    """Every username that has ever appeared in the user's recently_unfollowed list,
    across all snapshots. Authoritative record of self-initiated unfollows."""
    rows = conn.execute("SELECT DISTINCT username FROM recently_unfollowed").fetchall()
    return {r["username"] for r in rows}


def membership_ts_history(conn: sqlite3.Connection) -> dict:
    """Shared whole-history `export_timestamp` scan feeding both detect_renames
    and detect_reengagements.

    Both detectors need the identical stream — every ``(username, snapshot_id,
    export_timestamp)`` row from following/followers/pending_follow_requests
    that carries a timestamp, plus the chronological snapshot ordering — and
    each used to run this 3-table scan independently (~2x the work per warm).
    Computing it once and passing it to both halves that cost.

    Returns ``{"all_snaps": [id, ...], "snap_index": {id: ordinal},
    "tables": {table_name: [(username, snapshot_id, export_timestamp), ...]}}``.
    Rows whose snapshot_id is missing from ``snap_index`` (a snapshot inserted
    between the snapshot query and a table scan, with the watcher always
    running) are dropped here — exactly the guard each detector applied inline.
    """
    all_snaps = [int(r["id"]) for r in conn.execute(
        "SELECT id FROM snapshots ORDER BY taken_at ASC, id ASC"
    ).fetchall()]
    snap_index = {sid: i for i, sid in enumerate(all_snaps)}
    tables: dict[str, list[tuple[str, int, int]]] = {}
    for table in ("following", "followers", "pending_follow_requests"):
        rows = conn.execute(
            f"SELECT username, snapshot_id, export_timestamp FROM {table} "
            f"WHERE export_timestamp IS NOT NULL"
        ).fetchall()
        collected: list[tuple[str, int, int]] = []
        for r in rows:
            sid = int(r["snapshot_id"])
            if sid in snap_index:
                collected.append((r["username"], sid, int(r["export_timestamp"])))
        tables[table] = collected
    return {"all_snaps": all_snaps, "snap_index": snap_index, "tables": tables}


# Only rows whose (table, export_timestamp) is shared by >=2 DISTINCT usernames
# can form a rename chain: detect_renames discards any timestamp carried by a
# single username (its `len(distinct_names) < 2` guard), so pre-filtering to
# shared timestamps in SQL drops only rows the detector would discard anyway —
# exact, and a fraction of the rows cross into Python. {t} is a hardcoded table
# name, never user input.
_RENAME_LEAN_SQL = """
SELECT username, snapshot_id, export_timestamp FROM {t}
WHERE export_timestamp IS NOT NULL
  AND export_timestamp IN (
    SELECT export_timestamp FROM {t}
    WHERE export_timestamp IS NOT NULL
    GROUP BY export_timestamp HAVING COUNT(DISTINCT username) >= 2
  )
"""

# Only users with >=2 DISTINCT timestamps in a table can re-engage: a
# re-engagement requires a timestamp CHANGE across a gap (``curr_ts != prev_ts``),
# so a user with one constant timestamp is never flagged. Pre-filtering to
# multi-timestamp users in SQL is exact for the same reason.
_REENGAGE_LEAN_SQL = """
SELECT username, snapshot_id, export_timestamp FROM {t}
WHERE export_timestamp IS NOT NULL
  AND username IN (
    SELECT username FROM {t}
    WHERE export_timestamp IS NOT NULL
    GROUP BY username HAVING COUNT(DISTINCT export_timestamp) >= 2
  )
"""


def _lean_ts_history(conn: sqlite3.Connection, sql_template: str) -> dict:
    """A ``membership_ts_history``-shaped result over a PRE-FILTERED scan.

    ``sql_template`` is a rename- or reengagement-specific candidate filter
    pushed into SQL; it drops only rows the consuming detector would discard
    anyway, so the detector's output is identical while a small fraction of the
    timestamped rows cross into Python. Uses the same chronological ordering and
    the same "snapshot inserted mid-scan" guard as ``membership_ts_history``.
    The candidate GROUP BY still scans the covering index in SQLite, so this is
    chiefly a Python-materialisation (warm) win — the cold cost is the index
    scan either way.
    """
    all_snaps = [int(r["id"]) for r in conn.execute(
        "SELECT id FROM snapshots ORDER BY taken_at ASC, id ASC"
    ).fetchall()]
    snap_index = {sid: i for i, sid in enumerate(all_snaps)}
    tables: dict[str, list[tuple[str, int, int]]] = {}
    for table in ("following", "followers", "pending_follow_requests"):
        collected: list[tuple[str, int, int]] = []
        for r in conn.execute(sql_template.format(t=table)).fetchall():
            sid = int(r["snapshot_id"])
            if sid in snap_index:
                collected.append((r["username"], sid, int(r["export_timestamp"])))
        tables[table] = collected
    return {"all_snaps": all_snaps, "snap_index": snap_index, "tables": tables}


def detect_renames(conn: sqlite3.Connection, history: dict | None = None) -> list[dict]:
    """Heuristic: usernames sharing an Instagram-side `export_timestamp` in the same
    table, but appearing in non-overlapping CONTIGUOUS snapshot ranges, are almost
    certainly the same account renamed. Handles back-and-forth renames (A->B->A)
    by tracking each contiguous run separately.

    Pass `history` (from membership_ts_history) to reuse a whole-history scan;
    omit it and this runs a LEAN standalone scan that pulls only the shared-
    timestamp rename candidates into Python (see _RENAME_LEAN_SQL) — identical
    output, a fraction of the rows.

    Returns chains: [{evidence_tables, timestamp, sequence: [name1, name2, ...], ...}, ...]
    """
    if history is None:
        history = _lean_ts_history(conn, _RENAME_LEAN_SQL)
    snap_index = history["snap_index"]
    if not snap_index:
        return []

    chains: list[dict] = []
    for table in ("following", "followers", "pending_follow_requests"):
        # Group rows by (username, timestamp) -> snapshot ids. membership_ts_history
        # already dropped any snapshot_id missing from snap_index, so the
        # snap_index lookups in the contiguity check below never KeyError.
        per_user_ts: dict[tuple, list[int]] = {}
        for username, sid, ts in history["tables"][table]:
            key = (username, ts)
            per_user_ts.setdefault(key, []).append(sid)

        # Slice into contiguous runs per (username, ts)
        runs_by_ts: dict[int, list[dict]] = {}
        for (username, ts), sids in per_user_ts.items():
            if not sids:
                continue
            sorted_sids = sorted(sids)
            run_start = sorted_sids[0]
            run_end = sorted_sids[0]
            for sid in sorted_sids[1:]:
                if snap_index[sid] == snap_index[run_end] + 1:
                    run_end = sid
                else:
                    runs_by_ts.setdefault(ts, []).append({"username": username, "smin": run_start, "smax": run_end})
                    run_start = sid
                    run_end = sid
            runs_by_ts.setdefault(ts, []).append({"username": username, "smin": run_start, "smax": run_end})

        for ts, runs in runs_by_ts.items():
            distinct_names = {r["username"] for r in runs}
            if len(distinct_names) < 2:
                continue
            runs.sort(key=lambda x: x["smin"])
            non_overlap = all(runs[i]["smax"] < runs[i + 1]["smin"] for i in range(len(runs) - 1))
            if not non_overlap:
                continue
            chains.append({
                "table": table,
                "timestamp": ts,
                "sequence": [r["username"] for r in runs],
                "snapshots": [(r["smin"], r["smax"]) for r in runs],
            })

    def collapse(seq):
        out = []
        for x in seq:
            if not out or out[-1] != x:
                out.append(x)
        return out

    # Deduplicate by (timestamp, set-of-distinct-names) so the same chain detected via
    # multiple tables is merged. Use the longest collapsed sequence as canonical.
    merged: dict[tuple, dict] = {}
    for c in chains:
        seq = collapse(c["sequence"])
        if len(set(seq)) < 2:
            continue
        key = frozenset(seq)
        if key in merged:
            existing = merged[key]
            existing["evidence_tables"].add(c["table"])
            if len(seq) > len(existing["sequence"]):
                existing["sequence"] = seq
                existing["snapshots"] = c["snapshots"]
        else:
            merged[key] = {
                "timestamp": c["timestamp"],
                "sequence": seq,
                "snapshots": c["snapshots"],
                "evidence_tables": {c["table"]},
            }

    out = list(merged.values())
    for c in out:
        c["evidence_tables"] = sorted(c["evidence_tables"])
    out.sort(key=lambda x: (-len(x["evidence_tables"]), x["sequence"][0]))
    return out


def split_mutual_breaks_by_initiator(
    conn: sqlite3.Connection, usernames: set[str]
) -> tuple[set[str], set[str]]:
    """For accounts in a mutual-break set (both you and they ended the
    relationship), determine who initiated by comparing your unfollow
    timestamp to the last snapshot they were a follower.

    Returns (you_first, they_first).
      you_first: your unfollow timestamp is strictly before the taken_at
        of the last snapshot they appeared in your followers — they were
        still following you when you unfollowed, so you initiated.
      they_first: everything else — they had already dropped (or the
        events happened in the same snapshot window and we can't
        distinguish precisely; default to "they first" so the headline
        list ("you initiated") only contains rows we're confident about).
    """
    if not usernames:
        return set(), set()
    placeholders = ",".join("?" * len(usernames))
    args = list(usernames)

    my_ts_map: dict[str, int] = {}
    for r in conn.execute(
        f"""
        SELECT username, MAX(export_timestamp) AS ts
        FROM recently_unfollowed
        WHERE username IN ({placeholders}) AND export_timestamp IS NOT NULL
        GROUP BY username
        """,
        args,
    ).fetchall():
        if r["ts"] is not None:
            my_ts_map[r["username"]] = int(r["ts"])

    their_last_ts_map: dict[str, int] = {}
    for r in conn.execute(
        f"""
        SELECT followers.username AS username, MAX(snapshots.taken_at) AS taken_at
        FROM followers
        JOIN snapshots ON followers.snapshot_id = snapshots.id
        WHERE followers.username IN ({placeholders})
        GROUP BY followers.username
        """,
        args,
    ).fetchall():
        try:
            dt = datetime.fromisoformat(r["taken_at"])
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            their_last_ts_map[r["username"]] = int(dt.timestamp())
        except (ValueError, TypeError):
            pass

    you_first: set[str] = set()
    they_first: set[str] = set()
    for u in usernames:
        my_ts = my_ts_map.get(u)
        their_ts = their_last_ts_map.get(u)
        if my_ts is not None and their_ts is not None and my_ts < their_ts:
            you_first.add(u)
        else:
            they_first.add(u)
    return you_first, they_first


def username_alias_map(conn: sqlite3.Connection) -> dict[str, list[str]]:
    """Returns username -> ordered list of all aliases (including itself) per detected chain.
    Order is oldest -> newest by first-appearance snapshot."""
    chains = detect_renames(conn)
    out: dict[str, list[str]] = {}
    for c in chains:
        for u in c["sequence"]:
            out[u] = list(c["sequence"])
    return out


def detect_reengagements(conn: sqlite3.Connection, history: dict | None = None) -> set[str]:
    """Returns the set of usernames whose follow timestamp changed across a gap in
    their followers/following/pending history — i.e. they left and explicitly
    re-followed (Instagram assigns a new timestamp on a fresh follow). Used to
    surface a "re-engaged" tag on rows.

    Pass `history` (from membership_ts_history) to reuse a whole-history scan;
    omit it and this runs a LEAN standalone scan that pulls only users with >=2
    distinct timestamps into Python (see _REENGAGE_LEAN_SQL) — identical output,
    a fraction of the rows.
    """
    if history is None:
        history = _lean_ts_history(conn, _REENGAGE_LEAN_SQL)
    snap_index = history["snap_index"]
    if not snap_index:
        return set()

    out: set[str] = set()
    for table in ("followers", "following", "pending_follow_requests"):
        per_user: dict[str, list[tuple[int, int, int]]] = {}
        for username, sid, ts in history["tables"][table]:
            per_user.setdefault(username, []).append((snap_index[sid], sid, ts))
        for username, hist in per_user.items():
            hist.sort()  # by chronological position
            for i in range(1, len(hist)):
                prev_pos, _, prev_ts = hist[i - 1]
                curr_pos, _, curr_ts = hist[i]
                if curr_pos - prev_pos > 1 and curr_ts != prev_ts:
                    out.add(username)
                    break
    return out


def recently_unfollowed_by_snapshot(conn: sqlite3.Connection) -> dict[int, set[str]]:
    rows = conn.execute("SELECT snapshot_id, username FROM recently_unfollowed").fetchall()
    out: dict[int, set[str]] = {}
    for r in rows:
        out.setdefault(int(r["snapshot_id"]), set()).add(r["username"])
    return out


def privacy_status_bulk(conn: sqlite3.Connection, usernames: list[str]) -> dict[str, str]:
    """For each username, infer likely_private / likely_public / unknown.

    Three sources of evidence, applied in order:

      1. Per-row export_timestamp evidence (most precise).
         IG records the exact second of every follow + every pending request.
         If a pending observation's timestamp precedes the follow timestamp,
         a request was needed → likely_private. If we have *snapshot coverage*
         (i.e. some snapshot was taken before the follow's exact second) and
         saw no pending across that period, no request was needed →
         likely_public.

      2. Snapshot-position evidence (fallback when timestamps missing).
         Compare the chronological position of the user's first appearance
         in `pending_follow_requests` vs `following`. Pending earlier →
         likely_private; following earlier with no pending → likely_public.

      3. Same-snapshot ambiguity (sharpened from the prior version).
         When pending and following both first appear in the *same* snapshot
         (and that snapshot isn't the chronologically first one — i.e. we
         had earlier coverage), the pending entry caught a request that
         IG accepted between the two file-generation moments. This happens
         only for private accounts; public follows never produce a pending
         entry. Treat as likely_private rather than the prior "unknown".

    Comparisons are by chronological position (taken_at) — never by raw
    snapshot_id, so out-of-order imports don't lie about who came first.
    """
    if not usernames:
        return {}

    snap_rows = conn.execute(
        "SELECT id, taken_at FROM snapshots ORDER BY taken_at ASC, id ASC"
    ).fetchall()
    if not snap_rows:
        return {}
    snap_order: dict[int, int] = {int(r["id"]): i for i, r in enumerate(snap_rows)}
    earliest_taken_at = snap_rows[0]["taken_at"]

    placeholders = ",".join("?" * len(usernames))

    # 1) Most-recent follow timestamp from `following` (the canonical "when
    #    they followed" — IG's per-row export_timestamp). MAX collapses
    #    multiple snapshots-per-user into one anchor point.
    follow_ts: dict[str, int] = {}
    for r in conn.execute(
        f"""
        SELECT username, MAX(export_timestamp) AS ts
        FROM following
        WHERE username IN ({placeholders}) AND export_timestamp IS NOT NULL
        GROUP BY username
        """,
        usernames,
    ).fetchall():
        if r["ts"] is not None:
            follow_ts[r["username"]] = int(r["ts"])

    # 2) Earliest pending observation per user — both timestamp and
    #    chronological snapshot position. Two views because the pending row
    #    might not have a timestamp on older imports.
    first_pending_ts: dict[str, int] = {}
    first_pending_pos: dict[str, int] = {}
    for r in conn.execute(
        f"""
        SELECT username, export_timestamp, snapshot_id
        FROM pending_follow_requests
        WHERE username IN ({placeholders})
        """,
        usernames,
    ).fetchall():
        u = r["username"]
        if r["export_timestamp"] is not None:
            ts = int(r["export_timestamp"])
            if u not in first_pending_ts or ts < first_pending_ts[u]:
                first_pending_ts[u] = ts
        pos = snap_order.get(int(r["snapshot_id"]))
        if pos is not None and (u not in first_pending_pos or pos < first_pending_pos[u]):
            first_pending_pos[u] = pos

    # 3) First chronological appearance in following (snapshot position).
    first_following_pos: dict[str, int] = {}
    for r in conn.execute(
        f"SELECT username, snapshot_id FROM following WHERE username IN ({placeholders})",
        usernames,
    ).fetchall():
        u = r["username"]
        pos = snap_order.get(int(r["snapshot_id"]))
        if pos is not None and (u not in first_following_pos or pos < first_following_pos[u]):
            first_following_pos[u] = pos

    def has_pre_follow_coverage(ft: int) -> bool:
        """True iff our earliest snapshot was taken before the follow happened —
        meaning we'd have seen a pending entry if there was one."""
        if not earliest_taken_at:
            return False
        ft_iso = datetime.fromtimestamp(ft, tz=timezone.utc).isoformat()
        # Both ISO 8601, lexically comparable.
        return earliest_taken_at < ft_iso

    out: dict[str, str] = {}
    for u in usernames:
        ft = follow_ts.get(u)
        pt = first_pending_ts.get(u)

        # Strongest signal: the per-row timestamps say the request preceded the follow.
        if ft is not None and pt is not None and pt <= ft:
            out[u] = "likely_private"
            continue

        ff_pos = first_following_pos.get(u)
        fp_pos = first_pending_pos.get(u)

        # Snapshot-order evidence (used when timestamps are missing or
        # when timestamps alone don't decide).
        if ff_pos is not None and fp_pos is not None:
            if fp_pos < ff_pos:
                out[u] = "likely_private"
                continue
            if fp_pos == ff_pos and ff_pos > 0:
                # Pending and following first appeared in the same snapshot
                # we observed — pending caught a request that IG resolved
                # between file generation. Public follows never appear in
                # pending → this is private with high confidence.
                out[u] = "likely_private"
                continue

        # No pending evidence. Now decide between likely_public and unknown.
        if ft is not None and has_pre_follow_coverage(ft):
            # Snapshots from before the follow happened, no pending observed → public.
            out[u] = "likely_public"
            continue
        if ff_pos is not None and ff_pos > 0:
            # No timestamp, but snapshot-position evidence shows they appeared
            # in following at a non-first snapshot — same coverage argument
            # in coarser form.
            out[u] = "likely_public"
            continue

        out[u] = "unknown"
    return out


def account_history_lines(conn: sqlite3.Connection, username: str) -> list[dict]:
    """Per-snapshot status of a username across all snapshots."""
    snaps = list_snapshots(conn)
    if not snaps:
        return []

    sids = [s.id for s in snaps]
    placeholders = ",".join("?" * len(sids))

    def names_per_snapshot(table: str) -> dict[int, bool]:
        rows = conn.execute(
            f"SELECT snapshot_id FROM {table} WHERE username = ? AND snapshot_id IN ({placeholders})",
            (username, *sids),
        ).fetchall()
        return {int(r["snapshot_id"]): True for r in rows}

    in_followers = names_per_snapshot("followers")
    in_following = names_per_snapshot("following")
    in_pending_rows = conn.execute(
        f"SELECT snapshot_id, COALESCE(source_label, '') AS source_label FROM pending_follow_requests WHERE username = ? AND snapshot_id IN ({placeholders})",
        (username, *sids),
    ).fetchall()
    pending_by_sid: dict[int, str] = {int(r["snapshot_id"]): r["source_label"] for r in in_pending_rows}
    in_recently_unfollowed = names_per_snapshot("recently_unfollowed")

    out: list[dict] = []
    prev_was_follower = False
    prev_was_following = False
    for s in snaps:
        statuses: list[str] = []
        is_follower = s.id in in_followers
        is_following = s.id in in_following
        if is_follower and is_following:
            statuses.append("mutual")
        elif is_following:
            statuses.append("not-following-you-back")
        elif is_follower:
            statuses.append("feeder-account")
        else:
            statuses.append("not-connected")

        src = pending_by_sid.get(s.id, "")
        if src in ("pending_follow_requests", "both"):
            statuses.append("pending")
        if src in ("recent_follow_requests", "both"):
            statuses.append("recent-follow-request")
        if s.id in in_recently_unfollowed:
            statuses.append("recently-unfollowed-by-you")
        if prev_was_follower and not is_follower:
            statuses.append("unfollowed-you")
        if prev_was_follower and not is_follower and is_following:
            statuses.append("you-still-follow")
        if not prev_was_following and is_following:
            statuses.append("started-following")

        out.append(
            {
                "snapshot_id": s.id,
                "label": s.label,
                "created_at": s.created_at,
                "statuses": statuses,
            }
        )
        prev_was_follower = is_follower
        prev_was_following = is_following

    return out
