"""Parity harness for the M10 activity-feed refactor.

``_activity_log_compute`` used to read every membership table TWICE — once per
snapshot via ``q.snapshot_data`` (1543 point-range queries) and once as a
whole-table per-(snapshot, username) ``export_timestamp`` index. It now scans
each table exactly once via ``q.membership_maps`` and rebuilds both the
per-snapshot ``SnapshotData`` (``q.snapshot_data_from_maps``) and the timestamp
indexes from those maps.

The event-building logic itself is UNCHANGED, so proving the two data sources
are byte-identical to the old ones transitively proves the emitted events are
identical:

  1. ``snapshot_data_from_maps(maps, sid) == snapshot_data(conn, sid)`` for
     every snapshot, and
  2. the map's ``.get(sid, {}).get(u)`` equals the old ``ts_index`` for every
     (snapshot, username) in each of the five tables.

The synthetic history exercises the edges those two derivations must preserve:
the pending ``source_label`` split (pending / recent / both), incoming and
pending rows that are ALSO followers (dropped by the ``- followers``
subtractions), null-timestamp rows, an empty-in-a-table snapshot, and a
backfilled snapshot (id order != taken_at order).
"""
from __future__ import annotations

import sqlite3

from social_climber import queries as q


SID_BY_ORD = {0: 1, 1: 2, 2: 3, 3: 10, 4: 4}
TAKEN_AT = {
    1: "2026-03-01T12:00:00",
    2: "2026-03-02T12:00:00",
    3: "2026-03-03T12:00:00",
    10: "2026-03-04T12:00:00",   # backfill: chronologically 4th, highest id
    4: "2026-03-05T12:00:00",
}


def _ins(conn, table, sid, username, ts=None, source_label=None):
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

    def at(table, ord_, username, **kw):
        _ins(conn, table, SID_BY_ORD[ord_], username, **kw)

    # followers: some churn + null-timestamp rows (ts omitted -> NULL).
    at("followers", 0, "alice", ts=1000)
    at("followers", 0, "bob")                 # null timestamp
    at("followers", 1, "alice", ts=1000)
    at("followers", 1, "carol", ts=1100)      # new follower
    at("followers", 2, "alice", ts=1000)
    at("followers", 3, "alice", ts=1000)      # backfill snapshot
    at("followers", 4, "alice", ts=1000)

    # following: includes a user who is also pending (accept split) and one who
    # is also incoming.
    at("following", 0, "dave", ts=2000)
    at("following", 1, "dave", ts=2000)
    at("following", 1, "erin", ts=2100)       # erin becomes followed AND is incoming
    at("following", 4, "dave", ts=2000)

    # pending: 'pending_follow_requests', 'both', and 'recent_follow_requests'
    # variants; plus a pending row that is ALSO a follower (dropped by
    # pending - followers).
    at("pending_follow_requests", 0, "frank", ts=3000, source_label="pending_follow_requests")
    at("pending_follow_requests", 0, "grace", ts=3100, source_label="both")
    at("pending_follow_requests", 0, "heidi", ts=3200, source_label="recent_follow_requests")
    at("pending_follow_requests", 0, "alice", ts=3300, source_label="pending_follow_requests")  # also a follower
    at("pending_follow_requests", 1, "frank", ts=3000, source_label="pending_follow_requests")
    at("pending_follow_requests", 1, "ivan")  # null ts, default label

    # incoming: includes erin (also in following) and alice (also a follower ->
    # dropped by incoming - followers).
    at("incoming_follow_requests", 0, "erin", ts=4000)
    at("incoming_follow_requests", 0, "alice", ts=4100)   # also a follower
    at("incoming_follow_requests", 1, "erin", ts=4000)
    at("incoming_follow_requests", 1, "judy")             # null ts

    # recently_unfollowed: a couple of rows, one null ts.
    at("recently_unfollowed", 1, "bob", ts=5000)
    at("recently_unfollowed", 2, "mallory")               # null ts

    conn.commit()


def _old_ts_index(conn, table: str) -> dict:
    out: dict[int, dict[str, int]] = {}
    for r in conn.execute(
        f"SELECT snapshot_id, username, export_timestamp FROM {table} "
        f"WHERE export_timestamp IS NOT NULL"
    ).fetchall():
        out.setdefault(int(r["snapshot_id"]), {})[r["username"]] = int(r["export_timestamp"])
    return out


def test_snapshot_data_from_maps_matches_snapshot_data(tmp_conn):
    """The core parity claim: the single-scan maps rebuild the exact same
    SnapshotData the per-snapshot q.snapshot_data returned, for every snapshot
    (including empty/absent tables)."""
    _build(tmp_conn)
    maps = q.membership_maps(tmp_conn)
    # Cover every real snapshot plus an id that has no rows at all.
    sids = [s.id for s in q.list_snapshots(tmp_conn)] + [99999]
    for sid in sids:
        assert q.snapshot_data_from_maps(maps, sid) == q.snapshot_data(tmp_conn, sid), sid


def test_membership_maps_ts_match_old_ts_index(tmp_conn):
    """Each map's .get(sid, {}).get(u) equals the old ts_index for every
    (snapshot, username) — the exact lookup the emit() calls perform."""
    _build(tmp_conn)
    maps = q.membership_maps(tmp_conn)
    pairs = [
        ("followers", maps["followers"]),
        ("following", maps["following"]),
        ("incoming_follow_requests", maps["incoming"]),
        ("recently_unfollowed", maps["recently_unfollowed"]),
        ("pending_follow_requests", maps["pending_ts"]),
    ]
    for table, new_map in pairs:
        old = _old_ts_index(tmp_conn, table)
        sids = set(new_map) | set(old)
        for sid in sids:
            users = set(new_map.get(sid, {})) | set(old.get(sid, {}))
            for u in users:
                assert new_map.get(sid, {}).get(u) == old.get(sid, {}).get(u), (table, sid, u)


def test_membership_maps_pending_split(tmp_conn):
    """Spot-check the pending source_label split + the '- followers' drops."""
    _build(tmp_conn)
    maps = q.membership_maps(tmp_conn)
    s0 = SID_BY_ORD[0]
    sd = q.snapshot_data_from_maps(maps, s0)
    # frank + grace('both') are current pending; heidi(recent-only) is not;
    # alice is pending in the raw rows but also a follower -> dropped.
    assert sd.pending == {"frank", "grace"}
    # grace('both') + heidi(recent|both) are recent requests; not '- followers'.
    assert sd.recent_follow_requests == {"grace", "heidi"}
    # incoming erin + alice raw, minus followers (alice) -> just erin.
    assert sd.incoming_requests == {"erin"}
    # bob is a null-timestamp follower -> present in membership, None timestamp.
    assert "bob" in sd.followers
    assert maps["followers"][s0].get("bob") is None


def test_snaps_with_incoming_derivation(tmp_conn):
    """set(maps['incoming']) == the old SELECT DISTINCT snapshot_id."""
    _build(tmp_conn)
    maps = q.membership_maps(tmp_conn)
    old = {
        int(r["snapshot_id"])
        for r in tmp_conn.execute("SELECT DISTINCT snapshot_id FROM incoming_follow_requests").fetchall()
    }
    assert set(maps["incoming"].keys()) == old


def test_membership_maps_empty_db(tmp_conn):
    maps = q.membership_maps(tmp_conn)
    assert maps == {
        "followers": {}, "following": {}, "incoming": {},
        "recently_unfollowed": {}, "pending_ts": {},
        "pending_members": {}, "pending_recent": {},
    }
    # Empty maps still rebuild an empty SnapshotData without touching the DB.
    sd = q.snapshot_data_from_maps(maps, 1)
    assert sd.followers == set() and sd.pending == set() and sd.incoming_requests == set()
