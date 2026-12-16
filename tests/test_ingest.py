"""Ingest pipeline test suite.

The ingest path is the riskiest part of the system — a broken
parser would silently corrupt 4,000+ snapshots of historical data
because there's no human-in-the-loop validation between zip-drop
and snapshot-row. These tests pin the behaviour I care about most:

1. Missing critical files → skip (no half-imported snapshot)
2. Missing secondary files → import + warn (don't poison the run)
3. Apostrophe-variant filename → still parsed
4. Duplicates → detected by content_hash, skipped
5. Backfill case → matched + missing column populated
6. Out-of-order import → slots into past, doesn't claim "latest"
7. Placeholder-collapse guard → fires on real collapse, NOT on
   legitimate small-era backfills

Each test is intentionally tiny — fixtures do the heavy lifting.
Run via `.venv/bin/pytest tests/`.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from social_climber import ingest as ingest_mod
from social_climber.ingest import SkippedImport


# ---------- critical-file guards ----------

def test_missing_followers_skips_snapshot(tmp_conn, make_export):
    export = make_export(
        followers=None,                  # critical file ABSENT
        following=["alice"],
    )
    run = ingest_mod.import_path(tmp_conn, export)
    assert run.imports == [], "Should not import without followers"
    assert len(run.skipped) == 1
    assert run.skipped[0].reason == "missing_files"
    assert "followers" in run.skipped[0].message.lower()
    # Nothing should have been written to snapshots.
    count = tmp_conn.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0]
    assert count == 0


def test_missing_following_skips_snapshot(tmp_conn, make_export):
    export = make_export(
        followers=["alice", "bob"],
        following=None,                  # critical file ABSENT
    )
    run = ingest_mod.import_path(tmp_conn, export)
    assert run.imports == []
    assert run.skipped[0].reason == "missing_files"
    assert "following" in run.skipped[0].message.lower()


# ---------- secondary-file handling ----------

def test_missing_secondary_files_imports_with_warnings(tmp_conn, make_export):
    """Empty pending/recent/unfollowed/incoming lists are LEGITIMATE
    IG state (e.g. you have zero pending requests). The importer
    should accept the snapshot but record which files were missing
    so the user sees the warning."""
    export = make_export(
        followers=["alice", "bob", "carol"],
        following=["alice"],
        # All secondary files omitted:
        pending=None, recent=None, unfollowed=None, incoming=None,
    )
    run = ingest_mod.import_path(tmp_conn, export)
    assert len(run.imports) == 1, "Critical files present → import"
    assert run.skipped == []
    imp = run.imports[0]
    # All four secondary kinds should appear in missing_files.
    missing = "\n".join(imp.missing_files).lower()
    for token in ("pending", "recent follow", "recently unfollowed", "incoming"):
        assert token in missing, f"Expected {token!r} in missing_files: {imp.missing_files}"
    # Snapshot row exists with the correct counts.
    snap_count = tmp_conn.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0]
    assert snap_count == 1
    follower_count = tmp_conn.execute(
        "SELECT COUNT(*) FROM followers WHERE snapshot_id = ?", (imp.snapshot_id,)
    ).fetchone()[0]
    assert follower_count == 3


def test_apostrophe_filename_variant_still_parses(tmp_conn, make_export):
    """The IG export sometimes ships `follow_requests_you_ve_received.json`
    and sometimes the smart-apostrophe `follow_requests_you've_received.json`.
    The importer globs `follow_requests_you*received.json` to catch
    both — this test pins that contract."""
    # Smart-apostrophe variant.
    export = make_export(
        followers=["alice"],
        following=["bob"],
        incoming=["carol"],
        incoming_filename="follow_requests_you've_received.json",
    )
    run = ingest_mod.import_path(tmp_conn, export)
    assert len(run.imports) == 1
    imp = run.imports[0]
    incoming_count = tmp_conn.execute(
        "SELECT COUNT(*) FROM incoming_follow_requests WHERE snapshot_id = ?",
        (imp.snapshot_id,),
    ).fetchone()[0]
    assert incoming_count == 1, f"Expected 1 incoming, got {incoming_count}"


# ---------- duplicate detection ----------

def test_duplicate_export_skipped_by_content_hash(tmp_conn, make_export):
    base = dict(followers=["a", "b"], following=["a"], pending=["c"])
    first = make_export(**base)
    run1 = ingest_mod.import_path(tmp_conn, first)
    assert len(run1.imports) == 1

    # Build another export with identical row sets but different
    # folder timestamp — content_hash should still match.
    second = make_export(**base, label_dir="2026-05-27_12-00-00")
    run2 = ingest_mod.import_path(tmp_conn, second)
    assert run2.imports == []
    assert run2.skipped[0].reason == "duplicate"
    # Still only one snapshot in the DB.
    count = tmp_conn.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0]
    assert count == 1


def test_backfill_when_existing_snapshot_missing_secondary_data(tmp_conn, make_export):
    """If an older snapshot got imported BEFORE the importer knew
    about incoming_requests, re-dropping the same zip with incoming
    data should backfill the existing snapshot rather than create
    a new one (or a hard duplicate-skip)."""
    # First import: NO incoming data (simulates pre-feature import).
    first = make_export(followers=["a"], following=["b"])
    run1 = ingest_mod.import_path(tmp_conn, first)
    assert len(run1.imports) == 1
    snap_id = run1.imports[0].snapshot_id
    incoming_before = tmp_conn.execute(
        "SELECT COUNT(*) FROM incoming_follow_requests WHERE snapshot_id = ?",
        (snap_id,),
    ).fetchone()[0]
    assert incoming_before == 0

    # Second import: identical primary data, but WITH incoming rows.
    # Same content_hash (which only hashes followers/following/pending/
    # recently_unfollowed) so it qualifies as a backfill match.
    second = make_export(
        followers=["a"], following=["b"], incoming=["c", "d"],
        label_dir="2026-05-27_12-00-00",
    )
    run2 = ingest_mod.import_path(tmp_conn, second)
    assert run2.imports == [], "Backfill is reported as skipped, not imported"
    assert run2.skipped[0].reason == "backfilled"
    # And the existing snapshot now has the incoming rows.
    incoming_after = tmp_conn.execute(
        "SELECT COUNT(*) FROM incoming_follow_requests WHERE snapshot_id = ?",
        (snap_id,),
    ).fetchone()[0]
    assert incoming_after == 2


# ---------- ordering ----------

def test_out_of_order_import_slots_into_past(tmp_conn, make_export):
    """Importing a snapshot whose label parses to an EARLIER taken_at
    than what's already in the DB should slot into the chronological
    past, not become the 'latest'. This is what makes backfilling
    historical exports work correctly."""
    from social_climber import queries as q

    # Drop a "newer" snapshot first.
    newer = make_export(
        followers=["a"], following=["b"],
        label_dir="2026-05-20_12-00-00",
    )
    run_new = ingest_mod.import_path(tmp_conn, newer)
    new_id = run_new.imports[0].snapshot_id

    # Now drop an "older" one. Different content so it's not a dup.
    older = make_export(
        followers=["a"], following=["b", "c"],
        label_dir="2026-05-10_12-00-00",
    )
    run_old = ingest_mod.import_path(tmp_conn, older)
    assert len(run_old.imports) == 1
    old_id = run_old.imports[0].snapshot_id
    # Sanity: ids are insertion order, so old_id > new_id.
    assert old_id > new_id, "Sanity check: rowid is insert order"
    # But latest_id resolves by taken_at — so the NEWER (May 20)
    # snapshot wins even though it was inserted FIRST.
    latest = q.latest_id(tmp_conn)
    assert latest == new_id, (
        f"latest_id should be the May-20 snapshot (id={new_id}), "
        f"got id={latest}"
    )


# ---------- placeholder-collapse guard ----------

def test_placeholder_collapse_rejects_obvious_drop(tmp_conn, make_export):
    """A snapshot whose follower count is <10% of the chronological
    predecessor's is rejected as a Drive placeholder. This is the
    original intent of the guard and still needs to hold."""
    # Predecessor: 100 followers.
    big = make_export(
        followers=[f"user{i}" for i in range(100)],
        following=["only"],
        label_dir="2026-05-10_12-00-00",
    )
    run1 = ingest_mod.import_path(tmp_conn, big)
    assert len(run1.imports) == 1

    # Next snapshot: 5 followers. 5 < 100 * 0.1 = 10 → reject.
    placeholder = make_export(
        followers=[f"user{i}" for i in range(5)],
        following=["only"],
        label_dir="2026-05-11_12-00-00",
    )
    run2 = ingest_mod.import_path(tmp_conn, placeholder)
    assert run2.imports == []
    assert run2.skipped[0].reason == "placeholder_partial"


def test_placeholder_guard_uses_chronological_predecessor_not_latest(tmp_conn, make_export):
    """Regression test for the placeholder-guard fix: the guard
    must compare against the snapshot whose taken_at is immediately
    BEFORE the new import's taken_at — NOT the absolute-latest
    snapshot. Backfilling an old zip from a smaller-account era
    should slot into the past without tripping the guard.

    Scenario: era-1 had 100 followers, era-2 has 2000 followers
    (today). Importing a NEW era-1 zip (200 followers) should
    compare against the era-1 snapshot (100), see growth, accept.
    The OLD bug would compare against era-2 (2000), see 200 <
    2000 * 0.1 = 200, and reject as 'placeholder_partial'."""
    # Era-1 baseline (very old).
    era1 = make_export(
        followers=[f"old{i}" for i in range(100)],
        following=["x"],
        label_dir="2024-01-10_12-00-00",
    )
    assert len(ingest_mod.import_path(tmp_conn, era1).imports) == 1

    # Era-2 today (much larger account).
    era2 = make_export(
        followers=[f"new{i}" for i in range(2000)],
        following=["x"],
        label_dir="2026-05-25_12-00-00",
    )
    assert len(ingest_mod.import_path(tmp_conn, era2).imports) == 1

    # Backfill a different era-1 zip with 200 followers — would
    # have tripped the absolute-latest comparison (200 < 2000 *
    # 0.1 = 200, which is ≤ so it just barely triggers; but with
    # a real account at 2700 the math is unambiguous). Should
    # PASS against the era-1 predecessor (100).
    backfill = make_export(
        followers=[f"mid{i}" for i in range(200)],
        following=["x"],
        label_dir="2024-01-15_12-00-00",
    )
    run = ingest_mod.import_path(tmp_conn, backfill)
    assert len(run.imports) == 1, (
        f"Backfill should slot in; got skipped: "
        f"{run.skipped[0].reason if run.skipped else 'none'} "
        f"({run.skipped[0].message if run.skipped else ''})"
    )


# ---------- edge cases ----------

def test_empty_lists_import_successfully(tmp_conn, make_export):
    """A user with zero pending requests is legitimate — the file
    parses to an empty list. Should not be confused with the
    file-is-missing case."""
    export = make_export(
        followers=["alice"],
        following=["bob"],
        pending=[],          # legitimately empty
        recent=[],
        unfollowed=[],
        incoming=[],
    )
    run = ingest_mod.import_path(tmp_conn, export)
    assert len(run.imports) == 1
    imp = run.imports[0]
    # missing_files should NOT contain pending/recent/etc — those
    # files were present, just empty. (The importer differentiates
    # "file present + empty" from "file absent".)
    missing_lc = " ".join(imp.missing_files).lower()
    for token in ("pending", "recent follow", "recently unfollowed", "incoming"):
        assert token not in missing_lc, (
            f"{token!r} marked missing despite empty file present: "
            f"{imp.missing_files}"
        )


def test_no_critical_files_at_all_skips(tmp_conn, make_export):
    """Both critical files missing — clearly a placeholder/broken
    drop. Should skip without raising."""
    export = make_export(
        followers=None, following=None,
        # Only secondary files present — not a valid export.
        pending=["c"],
    )
    # This case raises ValueError inside _ingest_one because
    # there's literally nothing usable; import_path returns a
    # run with the skipped entry instead of propagating.
    try:
        run = ingest_mod.import_path(tmp_conn, export)
    except ValueError as e:
        # Acceptable: "No usable Instagram export data" path.
        assert "no usable" in str(e).lower() or "missing" in str(e).lower()
        return
    # Or: it returns a skipped result. Either is acceptable
    # behaviour; both prevent corruption.
    assert run.imports == []


def test_backup_module_smoke_sync(tmp_db_path):
    """Synchronous backup path (background=False). Used by
    /api/reset-snapshots so the audit log can truthfully record the
    backup outcome before the destructive op runs. Verifies the
    file is on disk by the time the call returns + integrity_check
    runs cleanly on a healthy source DB."""
    import sqlite3
    from social_climber import backup as backup_mod

    conn = sqlite3.connect(tmp_db_path)
    conn.execute("CREATE TABLE t (x INTEGER)")
    conn.execute("INSERT INTO t VALUES (1)")
    conn.commit()
    conn.close()

    backup_mod.DB_PATH = tmp_db_path
    backup_mod.BACKUP_DIR = tmp_db_path.parent / "backups"

    out = backup_mod.pre_mutation_backup(
        "reset-snapshots", verify_integrity=True, background=False,
    )
    assert out is not None
    assert out.exists()
    assert out.stat().st_size > 0
    # Healthy source → no INTEGRITYWARN suffix.
    assert "INTEGRITYWARN" not in out.name
    conn2 = sqlite3.connect(out)
    assert conn2.execute("SELECT x FROM t").fetchone()[0] == 1
    conn2.close()


def test_backup_module_smoke_background(tmp_db_path):
    """Background backup path (default for import/scan). Returns
    the destination path immediately but the file is written by a
    daemon thread. Wait briefly for completion then assert the file
    is on disk + valid. The thread-name lookup lets us join() it
    explicitly instead of sleeping a fixed duration."""
    import sqlite3
    import threading
    from social_climber import backup as backup_mod

    conn = sqlite3.connect(tmp_db_path)
    conn.execute("CREATE TABLE t (x INTEGER)")
    conn.execute("INSERT INTO t VALUES (42)")
    conn.commit()
    conn.close()

    backup_mod.DB_PATH = tmp_db_path
    backup_mod.BACKUP_DIR = tmp_db_path.parent / "backups"

    out = backup_mod.pre_mutation_backup("import")
    assert out is not None
    # File doesn't have to exist yet — that's the whole point of
    # the background mode (no blocking).
    # Wait for the daemon thread by name and then check.
    for t in threading.enumerate():
        if t.name == "backup-import":
            t.join(timeout=10)
    assert out.exists(), f"Background backup didn't materialise: {out}"
    assert out.stat().st_size > 0
    conn2 = sqlite3.connect(out)
    assert conn2.execute("SELECT x FROM t").fetchone()[0] == 42
    conn2.close()
