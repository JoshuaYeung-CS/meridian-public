"""Parity harness for the H1/H2 whole-history refactor.

H1 replaced the "materialise dict[snapshot_id]->set for followers/following/
pending/incoming, then fold in Python" derivation with q.ever_departed_sets
(the per-transition fold pushed into SQLite). H2 gave detect_renames and
detect_reengagements a single shared export_timestamp scan.

These tests build a synthetic history covering every edge the refactor has to
preserve — a rename A->B->A, a re-engagement across a gap, partial-coverage
users, the same-transition incoming/pending "bounce" flickers, a stale-pending
drop that must still count, and a backfilled snapshot whose id order differs
from its chronological (taken_at) order — then assert the new derivations equal
a faithful copy of the old ones, and that the shared scan equals standalone.
"""
from __future__ import annotations

import sqlite3

from social_climber import queries as q


# Chronological layout: ordinal -> snapshot id. Ordinal 4 is a "backfill" — a
# snapshot imported late (high id 10) but chronologically the 5th — so id order
# (1,2,3,4,5,6,7,10) differs from taken_at order (1,2,3,4,10,5,6,7). Any
# derivation that leans on id order instead of taken_at diverges here.
SID_BY_ORD = {0: 1, 1: 2, 2: 3, 3: 4, 4: 10, 5: 5, 6: 6, 7: 7}
TAKEN_AT = {
    1: "2026-01-01T12:00:00",
    2: "2026-01-02T12:00:00",
    3: "2026-01-03T12:00:00",
    4: "2026-01-04T12:00:00",
    10: "2026-01-05T12:00:00",   # backfill: chronologically 5th, highest id
    5: "2026-01-06T12:00:00",
    6: "2026-01-07T12:00:00",
    7: "2026-01-08T12:00:00",
}
N_STABLE = 30
RENAME_TS = 5_000_000


def _insert(conn, table, sid, username, ts, source_label=None):
    if table == "pending_follow_requests":
        conn.execute(
            "INSERT INTO pending_follow_requests (snapshot_id, username, export_timestamp, source_label) "
            "VALUES (?, ?, ?, ?)",
            (sid, username, ts, source_label or "pending_follow_requests"),
        )
    else:
        conn.execute(
            f"INSERT INTO {table} (snapshot_id, username, export_timestamp) VALUES (?, ?, ?)",
            (sid, username, ts),
        )


def _build(conn: sqlite3.Connection) -> None:
    for ord_, sid in SID_BY_ORD.items():
        conn.execute(
            "INSERT INTO snapshots (id, created_at, taken_at, label) VALUES (?, ?, ?, ?)",
            (sid, TAKEN_AT[sid], TAKEN_AT[sid], f"snap-ord{ord_}"),
        )

    def at(table, ord_, username, ts, **kw):
        _insert(conn, table, SID_BY_ORD[ord_], username, ts, **kw)

    # Stable mutuals: present in followers AND following at every ordinal, each
    # with a constant per-user timestamp — never drop, never rename, never
    # re-engage. Bulk that keeps the fixture at a few hundred rows.
    for i in range(N_STABLE):
        u = f"stable_{i:02d}"
        for ord_ in SID_BY_ORD:
            at("followers", ord_, u, 1_000_000 + i)
            at("following", ord_, u, 1_000_000 + i)

    # delta: follower at ords 0,1 then gone -> ever_unfollowed_you (no incoming).
    at("followers", 0, "delta", 2_000_001)
    at("followers", 1, "delta", 2_000_001)

    # theta: following at ords 0,1 then gone, no pending -> ever_left_following.
    at("following", 0, "theta", 2_000_002)
    at("following", 1, "theta", 2_000_002)

    # zeta: follower at ord0, absent ord1, but NEWLY incoming at ord1 -> the
    # same-transition bounce flicker; must be EXCLUDED from ever_unfollowed_you.
    at("followers", 0, "zeta", 2_000_003)
    at("incoming_follow_requests", 1, "zeta", 2_000_003)

    # eta: following at ord0, absent ord1, NEWLY pending at ord1 -> excluded
    # from ever_left_following.
    at("following", 0, "eta", 2_000_004)
    at("pending_follow_requests", 1, "eta", 2_000_004)

    # iota: following at ord0, absent ord1, pending at BOTH ord0 and ord1 (a
    # stale pending row, NOT newly added) -> the drop must still COUNT.
    at("following", 0, "iota", 2_000_005)
    at("pending_follow_requests", 0, "iota", 2_000_005)
    at("pending_follow_requests", 1, "iota", 2_000_005)

    # Rename A->B->A in `following`, one shared export_timestamp, non-overlapping
    # contiguous runs (kept off the backfill ordinal so sid order == chrono
    # order for these): alpha ords 0-1, beta ords 2-3, alpha ords 5-6.
    for ord_ in (0, 1, 5, 6):
        at("following", ord_, "alpha", RENAME_TS)
    for ord_ in (2, 3):
        at("following", ord_, "beta", RENAME_TS)

    # gamma re-engagement: follower at ords 0-1 (ts G1), absent ord2, back at
    # ords 3-4 (ts G2 != G1) -> a gap with a changed timestamp.
    at("followers", 0, "gamma", 6_000_000)
    at("followers", 1, "gamma", 6_000_000)
    at("followers", 3, "gamma", 6_000_001)
    at("followers", 4, "gamma", 6_000_001)

    conn.commit()


def _old_ever_departed(conn) -> tuple[set[str], set[str]]:
    """Faithful copy of the pre-refactor per-transition Python fold."""
    def by(table):
        out: dict[int, set[str]] = {}
        for r in conn.execute(f"SELECT snapshot_id, username FROM {table}").fetchall():
            out.setdefault(int(r["snapshot_id"]), set()).add(r["username"])
        return out

    followers_by_sid = by("followers")
    following_by_sid = by("following")
    pending_by_sid = by("pending_follow_requests")
    incoming_by_sid = by("incoming_follow_requests")
    chrono = {
        int(r["id"]): i
        for i, r in enumerate(
            conn.execute("SELECT id FROM snapshots ORDER BY taken_at ASC, id ASC").fetchall()
        )
    }
    ordered_sids = sorted(
        set(followers_by_sid) | set(following_by_sid),
        key=lambda sid: chrono.get(sid, sid),
    )
    euy: set[str] = set()
    elf: set[str] = set()
    for old_id, new_id in zip(ordered_sids[:-1], ordered_sids[1:]):
        newly_pending = pending_by_sid.get(new_id, set()) - pending_by_sid.get(old_id, set())
        newly_incoming = incoming_by_sid.get(new_id, set()) - incoming_by_sid.get(old_id, set())
        euy |= (followers_by_sid.get(old_id, set()) - followers_by_sid.get(new_id, set())) - newly_incoming
        elf |= (following_by_sid.get(old_id, set()) - following_by_sid.get(new_id, set())) - newly_pending
    return euy, elf


def test_ever_departed_matches_old_fold(tmp_conn):
    _build(tmp_conn)
    old_euy, old_elf = _old_ever_departed(tmp_conn)
    new_euy, new_elf = q.ever_departed_sets(tmp_conn)

    assert new_euy == old_euy
    assert new_elf == old_elf

    # Spot-checks documenting the edge cases the equality above guarantees.
    assert "delta" in new_euy            # plain unfollow
    assert "gamma" in new_euy            # re-engager also dropped once
    assert "zeta" not in new_euy         # newly-incoming bounce flicker excluded
    assert "theta" in new_elf            # plain leave-following
    assert "iota" in new_elf             # stale (not newly) pending still counts
    assert "eta" not in new_elf          # newly-pending bounce flicker excluded
    # Stable mutuals never drop.
    assert not any(u.startswith("stable_") for u in new_euy | new_elf)


def test_ever_departed_empty_db(tmp_conn):
    assert q.ever_departed_sets(tmp_conn) == (set(), set())


def test_departures_across_sparse_and_tied_snapshots(tmp_conn):
    """Compare the indexed successor lookup with an independent set fold.

    Vary insertion and timestamp order, skipped exports, one-sided exports,
    repeated departures and both new and continuing request rows.
    """
    import random

    rng = random.Random(2701)
    ids = list(range(101, 261, 2))
    rng.shuffle(ids)
    for index, sid in enumerate(ids):
        day = rng.randrange(1, 24)
        stamp = f"2026-02-{day:02d}T10:00:00"
        tmp_conn.execute(
            "INSERT INTO snapshots (id, created_at, taken_at, label) VALUES (?, ?, ?, ?)",
            (sid, stamp, stamp, f"synthetic-{sid}"),
        )
        for n in range(18):
            name = f"sample_{n}"
            if index % 5 and rng.randrange(3):
                _insert(tmp_conn, "followers", sid, name, sid)
            if index % 4 and rng.randrange(3):
                _insert(tmp_conn, "following", sid, name, sid)
            if rng.randrange(3) == 0:
                _insert(tmp_conn, "incoming_follow_requests", sid, name, sid)
            if rng.randrange(3) == 0:
                _insert(tmp_conn, "pending_follow_requests", sid, name, sid)
        if index < 10 or index % 9 == 0 or index == len(ids) - 1:
            assert q.ever_departed_sets(tmp_conn) == _old_ever_departed(tmp_conn)


def _norm(chains):
    return sorted(
        (c["timestamp"], tuple(c["sequence"]), tuple(sorted(c["evidence_tables"])))
        for c in chains
    )


def test_rename_reengagement_shared_scan_matches_standalone(tmp_conn):
    _build(tmp_conn)

    ren_standalone = q.detect_renames(tmp_conn)
    ree_standalone = q.detect_reengagements(tmp_conn)

    history = q.membership_ts_history(tmp_conn)
    ren_shared = q.detect_renames(tmp_conn, history)
    ree_shared = q.detect_reengagements(tmp_conn, history)

    # Shared scan must produce byte-identical results to the standalone scans.
    assert _norm(ren_standalone) == _norm(ren_shared)
    assert ree_standalone == ree_shared

    # The A->B->A rename is detected as one chain.
    seqs = [c["sequence"] for c in ren_shared]
    assert ["alpha", "beta", "alpha"] in seqs

    # gamma re-engaged across the gap; stable users never do.
    assert "gamma" in ree_shared
    assert not any(u.startswith("stable_") for u in ree_shared)


def test_membership_history_drops_unknown_snapshots(tmp_conn):
    """A row whose snapshot_id isn't in the snapshot ordering is dropped, so
    detect_* never KeyErrors on a snapshot inserted mid-scan."""
    _build(tmp_conn)
    # Simulate the race the guard defends against: a membership row whose
    # snapshot_id isn't in the ordering the scan captured. FK off just to
    # construct that transient inconsistency directly.
    tmp_conn.execute("PRAGMA foreign_keys=OFF")
    tmp_conn.execute(
        "INSERT INTO following (snapshot_id, username, export_timestamp) VALUES (999999, 'ghost', 7)"
    )
    tmp_conn.commit()
    tmp_conn.execute("PRAGMA foreign_keys=ON")
    history = q.membership_ts_history(tmp_conn)
    all_rows = [row for rows in history["tables"].values() for row in rows]
    assert not any(sid == 999999 for _, sid, _ in all_rows)
    # detect_renames tolerates it too (would KeyError if the guard regressed).
    q.detect_renames(tmp_conn, history)
