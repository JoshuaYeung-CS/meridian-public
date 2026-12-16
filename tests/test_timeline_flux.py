"""Parity harness for the M9 timeline refactor.

``_timeline_compute`` used to read each membership table roughly twice — a
``COUNT(*) GROUP BY snapshot_id`` per metric (plus a followers⋈following
self-join for mutuals) AND a full ``dict[snapshot_id] -> set(username)``
materialisation to fold the per-transition arrival deltas + cumulative
unfollowers. ``q.timeline_flux`` now scans each table exactly once and derives
every series from the same in-memory sets.

This test reproduces a faithful copy of the OLD derivation and asserts the new
``timeline_flux`` yields identical per-snapshot values for every metric, over a
synthetic history covering the edges the refactor must preserve: a backfilled
snapshot (id order != taken_at order), the ``pending`` ``source_label`` filter,
mutuals, an empty-followers gap snapshot, and a follower who leaves / returns /
leaves again (counted once in the cumulative total).
"""
from __future__ import annotations

import sqlite3

from social_climber import queries as q


# Chronological layout: ordinal -> snapshot id. Ordinal 3 is a "backfill" — a
# snapshot imported late (high id 10) but chronologically 4th — so id order
# (1,2,3,4,5,10) differs from taken_at order (1,2,3,10,4,5). Anything that
# leans on id order instead of taken_at diverges here.
SID_BY_ORD = {0: 1, 1: 2, 2: 3, 3: 10, 4: 4, 5: 5}
TAKEN_AT = {
    1: "2026-02-01T12:00:00",
    2: "2026-02-02T12:00:00",
    3: "2026-02-03T12:00:00",
    10: "2026-02-04T12:00:00",   # backfill: chronologically 4th, highest id
    4: "2026-02-05T12:00:00",
    5: "2026-02-06T12:00:00",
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

    # Stable mutuals — in followers AND following at every ordinal. Drive the
    # mutuals count; never arrive/depart after ord0.
    for u in ("m1", "m2", "m3"):
        for ord_ in SID_BY_ORD:
            at("followers", ord_, u)
            at("following", ord_, u)

    # follower fa: present ord0,1 -> gone ord2 (departs) -> back ord4 (arrival)
    # -> gone ord5 (departs again). Cumulative unfollowers counts fa ONCE.
    for ord_ in (0, 1, 4):
        at("followers", ord_, "fa")

    # follower fb: fresh arrival at ord2 (new_followers[ord2] includes fb).
    at("followers", 2, "fb")

    # follower fc: present ord2, absent at the backfill ord3 (empty-followers
    # gap for fc), back ord4 -> departs at ord3, arrives again at ord4.
    at("followers", 2, "fc")
    at("followers", 4, "fc")

    # following ga: present ord0,1 -> gone ord2 (a following departure; not a
    # follower metric, but exercises new_follows returning to 0 there).
    for ord_ in (0, 1):
        at("following", ord_, "ga")
    # following gb: fresh arrival at ord3 (the backfill snapshot).
    at("following", 3, "gb")

    # pending: pa (plain) present ord0,1; pb ('both') arrives ord1; pc
    # ('recent_follow_requests') must be EXCLUDED from pending count + delta.
    at("pending_follow_requests", 0, "pa", source_label="pending_follow_requests")
    at("pending_follow_requests", 1, "pa", source_label="pending_follow_requests")
    at("pending_follow_requests", 1, "pb", source_label="both")
    at("pending_follow_requests", 1, "pc", source_label="recent_follow_requests")

    # incoming: ia ord0, ib arrives ord1.
    at("incoming_follow_requests", 0, "ia")
    at("incoming_follow_requests", 1, "ib")

    conn.commit()


def _old_flux(conn) -> dict:
    """Faithful copy of the pre-M9 inline derivation (five COUNT(*) GROUP BY
    queries + four full materialisations + the two Python fold loops)."""
    snaps = q.list_snapshots(conn)

    followers_count: dict[int, int] = {}
    following_count: dict[int, int] = {}
    pending_count: dict[int, int] = {}
    mutuals_count: dict[int, int] = {}
    incoming_count: dict[int, int] = {}
    for r in conn.execute("SELECT snapshot_id, COUNT(*) AS c FROM followers GROUP BY snapshot_id"):
        followers_count[int(r["snapshot_id"])] = int(r["c"])
    for r in conn.execute("SELECT snapshot_id, COUNT(*) AS c FROM following GROUP BY snapshot_id"):
        following_count[int(r["snapshot_id"])] = int(r["c"])
    for r in conn.execute(
        "SELECT snapshot_id, COUNT(*) AS c FROM pending_follow_requests "
        "WHERE source_label IN ('pending_follow_requests', 'both') GROUP BY snapshot_id"
    ):
        pending_count[int(r["snapshot_id"])] = int(r["c"])
    for r in conn.execute(
        "SELECT f.snapshot_id AS sid, COUNT(*) AS c FROM followers f "
        "INNER JOIN following g ON f.snapshot_id = g.snapshot_id AND f.username = g.username "
        "GROUP BY f.snapshot_id"
    ):
        mutuals_count[int(r["sid"])] = int(r["c"])
    for r in conn.execute("SELECT snapshot_id, COUNT(*) AS c FROM incoming_follow_requests GROUP BY snapshot_id"):
        incoming_count[int(r["snapshot_id"])] = int(r["c"])

    def by(sql: str) -> dict[int, set[str]]:
        out: dict[int, set[str]] = {}
        for r in conn.execute(sql):
            out.setdefault(int(r["snapshot_id"]), set()).add(r["username"])
        return out

    followers_by_sid = by("SELECT snapshot_id, username FROM followers")
    cumulative: set[str] = set()
    prev_followers = None
    cum: dict[int, int] = {}
    for s in snaps:
        cur = followers_by_sid.get(s.id, set())
        if prev_followers is not None:
            cumulative |= prev_followers - cur
        cum[s.id] = len(cumulative)
        prev_followers = cur

    following_by_sid = by("SELECT snapshot_id, username FROM following")
    pending_by_sid = by(
        "SELECT snapshot_id, username FROM pending_follow_requests "
        "WHERE source_label IN ('pending_follow_requests', 'both')"
    )
    incoming_by_sid = by("SELECT snapshot_id, username FROM incoming_follow_requests")

    nf: dict[int, int] = {}
    ng: dict[int, int] = {}
    no: dict[int, int] = {}
    ni: dict[int, int] = {}
    pf = pg = pp = pi = None
    for s in snaps:
        cf = followers_by_sid.get(s.id, set())
        cg = following_by_sid.get(s.id, set())
        cp = pending_by_sid.get(s.id, set())
        ci = incoming_by_sid.get(s.id, set())
        nf[s.id] = len(cf - pf) if pf is not None else 0
        ng[s.id] = len(cg - pg) if pg is not None else 0
        no[s.id] = len(cp - pp) if pp is not None else 0
        ni[s.id] = len(ci - pi) if pi is not None else 0
        pf, pg, pp, pi = cf, cg, cp, ci

    return {
        "followers": followers_count,
        "following": following_count,
        "pending": pending_count,
        "incoming": incoming_count,
        "mutuals": mutuals_count,
        "new_followers": nf,
        "new_follows": ng,
        "new_outgoing_requests": no,
        "new_incoming_requests": ni,
        "cumulative_unfollowers": cum,
    }


_METRICS = (
    "followers", "following", "pending", "incoming", "mutuals",
    "new_followers", "new_follows", "new_outgoing_requests",
    "new_incoming_requests", "cumulative_unfollowers",
)


def test_timeline_flux_matches_old_derivation(tmp_conn):
    _build(tmp_conn)
    old = _old_flux(tmp_conn)
    new = q.timeline_flux(tmp_conn)

    all_sids = [s.id for s in q.list_snapshots(tmp_conn)]
    # Compare via .get(sid, 0) exactly as _timeline_compute emits each series —
    # a missing key and an explicit 0 are the same in the payload.
    for metric in _METRICS:
        for sid in all_sids:
            assert new[metric].get(sid, 0) == old[metric].get(sid, 0), (
                f"{metric} @ sid {sid}: new={new[metric].get(sid, 0)} "
                f"old={old[metric].get(sid, 0)}"
            )


def test_timeline_flux_spot_checks(tmp_conn):
    """Explicit values documenting the edges the equality above guarantees."""
    _build(tmp_conn)
    flux = q.timeline_flux(tmp_conn)
    s0, s1, s2, s3, s4, s5 = (SID_BY_ORD[i] for i in range(6))

    # Counts: mutuals = 3 stable users everywhere; pending excludes the
    # 'recent_follow_requests' row (pc) at ord1 -> {pa, pb} = 2.
    assert flux["mutuals"][s0] == 3
    assert flux["pending"][s1] == 2            # pa + pb, pc filtered out
    assert flux["followers"][s2] == 3 + 2      # m1..m3 + fb + fc (fa gone)
    assert flux["incoming"][s1] == 1           # ib only (ia gone)

    # Arrivals: first snapshot is 0 for all; fb+fc arrive at ord2; pb at ord1;
    # ib at ord1; gb (following) at the backfill ord3.
    assert flux["new_followers"][s0] == 0
    assert flux["new_followers"][s2] == 2      # fb, fc
    assert flux["new_outgoing_requests"][s1] == 1   # pb (pa carried over)
    assert flux["new_incoming_requests"][s1] == 1   # ib
    assert flux["new_follows"][s3] == 1        # gb, at the backfilled snapshot

    # Cumulative unfollowers (distinct union across all transitions): fa leaves
    # at ord2; fb (ord2-only blip) and fc both leave at the ord3 backfill; fa
    # leaves AGAIN at ord5 but is only counted once -> distinct {fa, fb, fc}.
    assert flux["cumulative_unfollowers"][s0] == 0
    assert flux["cumulative_unfollowers"][s2] == 1   # fa gone
    assert flux["cumulative_unfollowers"][s3] == 3   # + fb + fc gone at backfill
    assert flux["cumulative_unfollowers"][s5] == 3   # fa's 2nd departure not double-counted


def test_timeline_flux_empty_db(tmp_conn):
    assert q.timeline_flux(tmp_conn) == {
        "followers": {}, "following": {}, "pending": {}, "incoming": {},
        "mutuals": {}, "new_followers": {}, "new_follows": {},
        "new_outgoing_requests": {}, "new_incoming_requests": {},
        "cumulative_unfollowers": {},
    }
