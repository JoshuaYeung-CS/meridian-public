"""Tests for the Drive-placeholder watcher rescue hardening (M4):
quarantine of genuinely-stuck meta-dirs + audit surfacing.

No real Google Drive or DB access is needed — a FAKE rescue function
simulates the stuck-folder failure, and the skiplist / stuck-counter
state files are redirected to a scratch dir so the real data/ files are
never read or written.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from social_climber import audit, watcher


@pytest.fixture
def scratch_data(tmp_path, monkeypatch):
    """Point the watcher's data dir (skiplist + stuck-counter files) at a
    scratch dir and reset its in-memory state, so tests never touch the
    real data/ files."""
    monkeypatch.setattr(watcher, "_DATA_DIR", tmp_path)
    monkeypatch.setattr(watcher, "_stuck_counts_loaded", False)
    watcher._DEFERRED_RETRY_COUNTS.clear()
    watcher._DEFERRED_PATHS.clear()
    yield tmp_path
    watcher._DEFERRED_RETRY_COUNTS.clear()
    watcher._DEFERRED_PATHS.clear()


def _make_meta_dir(root: Path, name: str = "meta-2026-Jan-02-03-04-05") -> Path:
    d = root / name
    d.mkdir()
    return d


def test_repeated_rescue_failure_quarantines_and_audits(scratch_data, tmp_conn, monkeypatch):
    """Simulate a rescue that fails every scan (Drive never hydrates):
    after _MAX_DEFERRED_RETRIES the dir is quarantined to the skiplist AND
    a durable drive_stuck audit row is recorded."""
    p = _make_meta_dir(scratch_data)
    monkeypatch.setattr(watcher, "_MAX_DEFERRED_RETRIES", 3)

    calls = {"n": 0}

    def fake_rescue(meta_dir):
        calls["n"] += 1
        return None  # rescue could not read the folder

    outcomes = []
    for _ in range(3):
        run, detail = watcher._rescue_stuck_dir(tmp_conn, p, rescue=fake_rescue)
        assert run is None
        outcomes.append(detail["outcome"])

    # First two attempts defer; the third crosses the cap and quarantines.
    assert outcomes == ["deferred", "deferred", "stuck_in_drive"]
    assert calls["n"] == 3

    # Quarantined to the skiplist with the drive-stuck marker so it stops
    # being retried on future scans.
    assert str(p.resolve()) in watcher._load_skiplist()
    assert watcher.count_stuck_exports() == 1

    # A durable drive_stuck audit row was written and is surfaceable via
    # /api/audit-log (the Home activity log).
    rows = audit.list_recent(tmp_conn)
    stuck_rows = [r for r in rows if r["op"] == "drive_stuck"]
    assert len(stuck_rows) == 1
    assert stuck_rows[0]["ok"] is False
    assert stuck_rows[0]["target"] == str(p.resolve())
    assert "hydrate" in (stuck_rows[0]["details"] or {}).get("message", "").lower()

    # The stuck-in-drive detail message tells the user what to do.
    assert "hydrate" in detail["message"].lower()


def test_successful_rescue_clears_counter_no_quarantine(scratch_data, tmp_conn, monkeypatch):
    """A rescue that eventually succeeds proves the dir is NOT stuck: no
    quarantine, no audit row, and the stuck counter is cleared."""
    p = _make_meta_dir(scratch_data)
    monkeypatch.setattr(watcher, "_MAX_DEFERRED_RETRIES", 3)

    # Two failures accrue a stuck count.
    for _ in range(2):
        run, detail = watcher._rescue_stuck_dir(tmp_conn, p, rescue=lambda md: None)
        assert detail["outcome"] == "deferred"
    assert watcher._DEFERRED_RETRY_COUNTS.get(str(p)) == 2

    # Then the rescue succeeds → translated into a real ImportRun, no detail.
    def ok_rescue(meta_dir):
        return {
            "imports": [
                {"snapshot_id": 7, "label": "snap", "counts": {"followers": 3, "following": 2}}
            ],
            "skipped": [],
        }

    run, detail = watcher._rescue_stuck_dir(tmp_conn, p, rescue=ok_rescue)
    assert detail is None
    assert run is not None and run.imports and run.imports[0].snapshot_id == 7

    # The loop clears the counter on a proven-not-stuck result; emulate it.
    watcher._clear_stuck(str(p))
    assert str(p) not in watcher._DEFERRED_RETRY_COUNTS
    assert watcher.count_stuck_exports() == 0
    assert not any(r["op"] == "drive_stuck" for r in audit.list_recent(tmp_conn))


def test_stuck_counts_persist_across_reload(scratch_data, tmp_conn, monkeypatch):
    """The stuck counter is persisted to disk so a process restart during
    the pre-quarantine climb doesn't reset progress (the 'spam every cycle
    forever' bug: the count never survived long enough to reach the cap)."""
    p = _make_meta_dir(scratch_data)
    monkeypatch.setattr(watcher, "_MAX_DEFERRED_RETRIES", 3)

    for _ in range(2):
        watcher._rescue_stuck_dir(tmp_conn, p, rescue=lambda md: None)
    assert watcher._DEFERRED_RETRY_COUNTS.get(str(p)) == 2

    # Simulate a restart: drop in-memory state, keep the on-disk file.
    watcher._DEFERRED_RETRY_COUNTS.clear()
    monkeypatch.setattr(watcher, "_stuck_counts_loaded", False)

    # One more failure after the "restart" crosses the cap (2 persisted + 1).
    run, detail = watcher._rescue_stuck_dir(tmp_conn, p, rescue=lambda md: None)
    assert detail["outcome"] == "stuck_in_drive"
    assert watcher.count_stuck_exports() == 1


def test_count_stuck_exports_ignores_plain_skiplist_entries(scratch_data):
    """A genuine not-an-IG-export skiplist entry must NOT count as stuck;
    only drive-stuck-marked entries do."""
    watcher._append_to_skiplist(scratch_data / "drive-download-xyz.zip")
    assert watcher.count_stuck_exports() == 0

    watcher._append_to_skiplist(
        scratch_data / "meta-2026-Feb-01-00-00-00",
        comment="drive-stuck: open Drive to hydrate",
    )
    assert watcher.count_stuck_exports() == 1


def test_hydrate_via_read_empty_dir_is_noop(tmp_path):
    """The hydration pre-step is best-effort and must never raise; on a dir
    with no files it simply reports nothing attempted."""
    empty = tmp_path / "meta-empty"
    empty.mkdir()
    out = watcher._hydrate_via_read(empty)
    assert out == {"attempted": 0, "read": 0}
