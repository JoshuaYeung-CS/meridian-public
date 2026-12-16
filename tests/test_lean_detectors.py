"""Parity harness for the M11 lean detector scans.

``detect_renames`` and ``detect_reengagements`` used to consume the full
``membership_ts_history`` scan (~14M timestamped rows pulled into Python). They
now run LEAN standalone scans that push each detector's candidate filter into
SQL:

  * renames — only rows whose ``export_timestamp`` is shared by >=2 distinct
    usernames in that table (a timestamp carried by one username can never form
    a chain), and
  * reengagements — only rows for users with >=2 distinct timestamps in that
    table (a single constant timestamp can never produce the gap-with-changed-
    timestamp a re-engagement needs).

Both filters drop only rows the detector would discard anyway, so the lean
result must equal the full-scan result. This fixture deliberately mixes
candidates with non-candidates the filters must exclude.
"""
from __future__ import annotations

import sqlite3

from social_climber import queries as q


SID_BY_ORD = {0: 1, 1: 2, 2: 3, 3: 4, 4: 5, 5: 6}
TAKEN_AT = {sid: f"2026-04-{sid:02d}T12:00:00" for sid in SID_BY_ORD.values()}


def _ins(conn, table, sid, username, ts):
    if table == "pending_follow_requests":
        conn.execute(
            "INSERT INTO pending_follow_requests (snapshot_id, username, export_timestamp, source_label) "
            "VALUES (?, ?, ?, 'pending_follow_requests')",
            (sid, username, ts),
        )
    else:
        conn.execute(
            f"INSERT INTO {table} (snapshot_id, username, export_timestamp) VALUES (?, ?, ?)",
            (sid, username, ts),
        )


def _build(conn: sqlite3.Connection) -> None:
    for sid in SID_BY_ORD.values():
        conn.execute(
            "INSERT INTO snapshots (id, created_at, taken_at, label) VALUES (?, ?, ?, ?)",
            (sid, TAKEN_AT[sid], TAKEN_AT[sid], f"s{sid}"),
        )

    def at(table, ord_, username, ts):
        _ins(conn, table, SID_BY_ORD[ord_], username, ts)

    # --- non-candidates the lean filters must drop ---
    # Each has a UNIQUE timestamp and a SINGLE timestamp -> excluded from both
    # the rename filter (ts not shared) and the reengagement filter (one ts).
    for i in range(40):
        u = f"solo_{i:02d}"
        for ord_ in range(6):
            at("following", ord_, u, 9_000_000 + i)   # constant per-user ts

    # --- rename candidate (shared timestamp, non-overlapping runs) ---
    # aa (ords 0-1) then bb (ords 3-4) share timestamp 111 in `following`.
    at("following", 0, "aa", 111)
    at("following", 1, "aa", 111)
    at("following", 3, "bb", 111)
    at("following", 4, "bb", 111)

    # A NON-rename: two users share a timestamp but their runs OVERLAP -> the
    # detector must reject it (the lean scan includes them; the run check drops).
    at("followers", 0, "cc", 222)
    at("followers", 1, "cc", 222)
    at("followers", 1, "dd", 222)
    at("followers", 2, "dd", 222)

    # --- reengagement candidate (2 distinct ts across a gap) ---
    # ee: present ords 0-1 (ts 333), absent ord2, back ords 3-4 (ts 444).
    at("followers", 0, "ee", 333)
    at("followers", 1, "ee", 333)
    at("followers", 3, "ee", 444)
    at("followers", 4, "ee", 444)

    # A NON-reengagement: 2 distinct ts but CONTIGUOUS (no gap) -> excluded by
    # the detector even though the lean filter includes ff (2 distinct ts).
    at("pending_follow_requests", 0, "ff", 555)
    at("pending_follow_requests", 1, "ff", 666)

    conn.commit()


def _norm(chains):
    return sorted(
        (c["timestamp"], tuple(c["sequence"]), tuple(sorted(c["evidence_tables"])))
        for c in chains
    )


def test_lean_renames_match_full_scan(tmp_conn):
    _build(tmp_conn)
    full = q.membership_ts_history(tmp_conn)
    assert _norm(q.detect_renames(tmp_conn)) == _norm(q.detect_renames(tmp_conn, full))


def test_lean_reengagements_match_full_scan(tmp_conn):
    _build(tmp_conn)
    full = q.membership_ts_history(tmp_conn)
    assert q.detect_reengagements(tmp_conn) == q.detect_reengagements(tmp_conn, full)


def test_lean_scan_spot_checks(tmp_conn):
    _build(tmp_conn)
    ren = q.detect_renames(tmp_conn)
    ree = q.detect_reengagements(tmp_conn)

    # aa -> bb is detected (shared ts, non-overlapping); no solo_* leaks in.
    assert ["aa", "bb"] in [c["sequence"] for c in ren]
    assert not any(u.startswith("solo_") for c in ren for u in c["sequence"])
    # cc/dd overlap -> not a rename chain.
    assert not any(set(c["sequence"]) == {"cc", "dd"} for c in ren)

    # ee re-engaged across the gap; ff (contiguous) and solo_* did not.
    assert "ee" in ree
    assert "ff" not in ree
    assert not any(u.startswith("solo_") for u in ree)


def test_lean_scan_empty_db(tmp_conn):
    assert q.detect_renames(tmp_conn) == []
    assert q.detect_reengagements(tmp_conn) == set()
