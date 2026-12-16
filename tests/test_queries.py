"""queries.py — chronological ordering, privacy inference, rename detection.

These exercise the read-side logic the home screen depends on:

  * `latest_id` / `previous_id` — chronological navigation across
    snapshots, including the NULL-`taken_at` coalesce regression.
  * `privacy_status_bulk` — the private / public / unknown evidence
    tiers used to badge every account.
  * `detect_renames` — A→B alias chains inferred from a shared
    Instagram-side `export_timestamp`.

They build real snapshots through the ingest path (so the row shapes
and timestamps match production), then assert on the query output.
Fixture timestamps are deterministic: `make_export` stamps each
username with `1700000000 + list_index`, so putting two accounts at the
same list position across snapshots gives them a shared
`export_timestamp` — exactly the signal `detect_renames` keys on.
"""

from __future__ import annotations

from social_climber import ingest as ingest_mod
from social_climber import queries as q


# ---------- latest_id / previous_id ----------

def test_latest_id_returns_chronologically_newest(tmp_conn, make_export):
    older = make_export(followers=["me"], following=["a"], label_dir="2026-05-01_12-00-00")
    newer = make_export(followers=["me"], following=["a", "b"], label_dir="2026-05-02_12-00-00")
    id_old = ingest_mod.import_path(tmp_conn, older).imports[0].snapshot_id
    id_new = ingest_mod.import_path(tmp_conn, newer).imports[0].snapshot_id

    assert q.latest_id(tmp_conn) == id_new
    assert q.latest_id(tmp_conn) != id_old


def test_latest_id_none_on_empty_db(tmp_conn):
    assert q.latest_id(tmp_conn) is None


def test_previous_id_returns_chronological_predecessor(tmp_conn, make_export):
    """previous_id walks back one step by (taken_at, id). Build three
    snapshots and check the middle one's predecessor is the earliest,
    and the earliest one has no predecessor."""
    a = make_export(followers=["me"], following=["a"], label_dir="2026-05-01_12-00-00")
    b = make_export(followers=["me"], following=["a", "b"], label_dir="2026-05-02_12-00-00")
    c = make_export(followers=["me"], following=["a", "b", "c"], label_dir="2026-05-03_12-00-00")
    id_a = ingest_mod.import_path(tmp_conn, a).imports[0].snapshot_id
    id_b = ingest_mod.import_path(tmp_conn, b).imports[0].snapshot_id
    id_c = ingest_mod.import_path(tmp_conn, c).imports[0].snapshot_id

    assert q.previous_id(tmp_conn, id_c) == id_b
    assert q.previous_id(tmp_conn, id_b) == id_a
    assert q.previous_id(tmp_conn, id_a) is None


def test_previous_id_survives_null_taken_at_via_coalesce(tmp_conn, make_export):
    """Regression: a snapshot row with a NULL `taken_at` must still
    participate in predecessor ordering by coalescing to `created_at`.

    The bug (just fixed) used the raw `taken_at` in the tuple
    comparison `(taken_at, id) < (?, ?)`. A NULL on either side makes
    the whole tuple comparison evaluate to NULL (never true), so the
    NULL-taken_at row was silently dropped and `previous_id` returned
    None — killing every diff/alert against the successor snapshot.

    Setup: two chronological snapshots, then NULL out the predecessor's
    `taken_at` while giving it an early `created_at` (mirrors a legacy
    row imported before taken_at existed). With the coalesce fix it's
    still found as the predecessor; without it, it vanishes."""
    a = make_export(followers=["me"], following=["a"], label_dir="2026-05-01_12-00-00")
    b = make_export(followers=["me"], following=["a", "b"], label_dir="2026-05-02_12-00-00")
    id_a = ingest_mod.import_path(tmp_conn, a).imports[0].snapshot_id
    id_b = ingest_mod.import_path(tmp_conn, b).imports[0].snapshot_id

    # Sanity: predecessor resolves normally before we mangle the row.
    assert q.previous_id(tmp_conn, id_b) == id_a

    # Legacy-row simulation: NULL taken_at, early created_at so the
    # coalesced sort key keeps id_a chronologically before id_b.
    tmp_conn.execute(
        "UPDATE snapshots SET taken_at = NULL, created_at = ? WHERE id = ?",
        ("2026-05-01T12:00:00", id_a),
    )
    tmp_conn.commit()

    # The fix: coalesce(taken_at, created_at, '') keeps id_a in the
    # ordering, so it's still the predecessor of id_b.
    assert q.previous_id(tmp_conn, id_b) == id_a, (
        "NULL taken_at predecessor was dropped — the coalesce fix regressed"
    )

    # Cross-check that this genuinely exercises the coalesce: a query
    # that compares raw taken_at (the pre-fix behaviour) would drop it.
    pair = tmp_conn.execute(
        "SELECT taken_at AS k, id FROM snapshots WHERE id = ?", (id_b,)
    ).fetchone()
    buggy = tmp_conn.execute(
        "SELECT id FROM snapshots WHERE (taken_at, id) < (?, ?) "
        "ORDER BY taken_at DESC, id DESC LIMIT 1",
        (pair["k"], pair["id"]),
    ).fetchone()
    assert buggy is None, (
        "Test scaffolding invalid: the pre-fix raw-taken_at query should "
        "drop the NULL row so the coalesce assertion above is meaningful"
    )


# ---------- privacy_status_bulk ----------

def test_privacy_bulk_private_from_pending_before_follow(tmp_conn, make_export):
    """Strongest evidence tier: the per-row timestamps show a pending
    request preceded (or equalled) the follow → the account required an
    approval → likely_private.

    Both `priv`'s pending row (snapshot 1) and following row (snapshot
    2) sit at list index 0, so both carry export_timestamp
    1700000000 → pending_ts <= follow_ts → likely_private."""
    s1 = make_export(followers=["me"], following=["m0"], pending=["priv"], label_dir="2026-05-01_12-00-00")
    s2 = make_export(followers=["me"], following=["priv"], label_dir="2026-05-02_12-00-00")
    ingest_mod.import_path(tmp_conn, s1)
    ingest_mod.import_path(tmp_conn, s2)

    result = q.privacy_status_bulk(tmp_conn, ["priv"])
    assert result == {"priv": "likely_private"}


def test_privacy_bulk_public_from_following_only_with_coverage(tmp_conn, make_export):
    """A public follow never generates a pending row. `pub` first
    appears in `following` at a NON-first snapshot (we had earlier
    coverage that would have caught a pending entry if one existed) and
    never appears in pending → likely_public."""
    s1 = make_export(followers=["me"], following=["base"], label_dir="2026-05-01_12-00-00")
    s2 = make_export(followers=["me"], following=["base", "pub"], label_dir="2026-05-02_12-00-00")
    ingest_mod.import_path(tmp_conn, s1)
    ingest_mod.import_path(tmp_conn, s2)

    result = q.privacy_status_bulk(tmp_conn, ["pub"])
    assert result == {"pub": "likely_public"}


def test_privacy_bulk_unknown_without_evidence(tmp_conn, make_export):
    """No pending evidence AND no pre-follow snapshot coverage → we
    can't tell. `only` shows up in the very first snapshot's following
    (position 0), and its follow export_timestamp (2023-era 1700000000)
    predates the earliest snapshot's taken_at (2026-05), so there's no
    'we watched before the follow' coverage → unknown.

    An account that never appears anywhere is likewise unknown."""
    s1 = make_export(followers=["me"], following=["only"], label_dir="2026-05-01_12-00-00")
    ingest_mod.import_path(tmp_conn, s1)

    result = q.privacy_status_bulk(tmp_conn, ["only", "never_seen"])
    assert result["only"] == "unknown"
    assert result["never_seen"] == "unknown"


def test_privacy_bulk_empty_input_returns_empty(tmp_conn, make_export):
    ingest_mod.import_path(
        tmp_conn, make_export(followers=["me"], following=["a"], label_dir="2026-05-01_12-00-00")
    )
    assert q.privacy_status_bulk(tmp_conn, []) == {}


# ---------- detect_renames ----------

def test_detect_renames_builds_alias_chain_from_shared_timestamp(tmp_conn, make_export):
    """A→B rename: the same Instagram account (same export_timestamp)
    appears as `alice_v1` in snapshot 1's following and `alice_v2` in
    snapshot 2's following, in non-overlapping contiguous snapshot
    ranges. detect_renames should stitch them into one chain.

    Both names sit at list index 0 → shared export_timestamp
    1700000000. `keep` (index 1) is a stable account that anchors the
    two snapshots as distinct."""
    s1 = make_export(followers=["me"], following=["alice_v1", "keep"], label_dir="2026-05-01_12-00-00")
    s2 = make_export(followers=["me"], following=["alice_v2", "keep"], label_dir="2026-05-02_12-00-00")
    ingest_mod.import_path(tmp_conn, s1)
    ingest_mod.import_path(tmp_conn, s2)

    chains = q.detect_renames(tmp_conn)

    # Exactly one rename chain, alice_v1 -> alice_v2 (oldest -> newest).
    assert len(chains) == 1, f"Expected one rename chain, got {chains}"
    chain = chains[0]
    assert chain["sequence"] == ["alice_v1", "alice_v2"]
    assert chain["timestamp"] == 1700000000
    assert "following" in chain["evidence_tables"]

    # The alias map exposes the chain keyed by every alias in it.
    amap = q.username_alias_map(tmp_conn)
    assert amap["alice_v1"] == ["alice_v1", "alice_v2"]
    assert amap["alice_v2"] == ["alice_v1", "alice_v2"]


def test_detect_renames_ignores_stable_usernames(tmp_conn, make_export):
    """Accounts that keep the same username across snapshots are NOT
    renames — detect_renames must not invent a chain for them."""
    s1 = make_export(followers=["me"], following=["steady", "other"], label_dir="2026-05-01_12-00-00")
    s2 = make_export(followers=["me"], following=["steady", "other", "extra"], label_dir="2026-05-02_12-00-00")
    ingest_mod.import_path(tmp_conn, s1)
    ingest_mod.import_path(tmp_conn, s2)

    chains = q.detect_renames(tmp_conn)
    renamed_names = {name for c in chains for name in c["sequence"]}
    assert "steady" not in renamed_names
    assert "other" not in renamed_names
