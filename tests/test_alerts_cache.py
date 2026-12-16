"""M3: alerts_cache.json survives corruption instead of silently wiping
the user's ack baseline.

_home_compute's alerts-diff block used to catch a JSON parse failure by
falling through to `cache = {}` and then writing that empty shape straight
back out as the new "baseline_keys": [] — which flashed every currently-
open alert as "new" and permanently lost whatever the user had actually
acknowledged. _alerts_cache_read / _alerts_cache_write (shared by both
_home_compute and alerts_ack) fix this: a corrupt primary file is
quarantined (renamed, not deleted) rather than discarded, and the baseline
is recovered from a `.bak` sibling that every successful write keeps in
sync via atomic os.replace.

These tests exercise the helpers directly against tmp_path — no server
state, DB, or the real data/ dir involved.
"""

from __future__ import annotations

import json

from social_climber import server


def _bak_path(cache_path):
    return cache_path.with_name(cache_path.name + ".bak")


def test_read_missing_file_returns_empty_without_quarantine(tmp_path):
    cache_path = tmp_path / "alerts_cache.json"

    assert server._alerts_cache_read(cache_path) == {}
    # Nothing to quarantine when there was never a file in the first place.
    assert list(tmp_path.iterdir()) == []


def test_write_then_read_round_trips_and_keeps_bak_in_sync(tmp_path):
    cache_path = tmp_path / "alerts_cache.json"
    payload = {"snapshot_id": 5, "keys": ["a:b"], "baseline_keys": ["a:b"]}

    server._alerts_cache_write(cache_path, payload)

    assert server._alerts_cache_read(cache_path) == payload
    # A .bak sibling is written alongside every successful save.
    bak_path = _bak_path(cache_path)
    assert bak_path.exists()
    assert json.loads(bak_path.read_text()) == payload
    # No leftover .tmp files from the atomic-write dance.
    assert not list(tmp_path.glob("*.tmp"))


def test_corrupt_primary_recovers_baseline_from_valid_bak(tmp_path):
    """The core M3 assertion: pointed at a tmp dir with a garbage primary
    file and a valid .bak present, the baseline must survive (recovered
    from .bak) and the corrupt file must be preserved (renamed), not
    deleted."""
    cache_path = tmp_path / "alerts_cache.json"
    good_payload = {"snapshot_id": 3, "keys": ["k1", "k2"], "baseline_keys": ["k1"]}
    _bak_path(cache_path).write_text(json.dumps(good_payload))
    cache_path.write_text("{not valid json!!")

    recovered = server._alerts_cache_read(cache_path)

    assert recovered == good_payload
    # The corrupt file was renamed (preserved for inspection), not deleted.
    assert not cache_path.exists()
    corrupt_matches = list(tmp_path.glob("alerts_cache.json.corrupt-*"))
    assert len(corrupt_matches) == 1
    assert corrupt_matches[0].read_text() == "{not valid json!!"
    # The .bak itself is left untouched by the recovery.
    assert json.loads(_bak_path(cache_path).read_text()) == good_payload


def test_corrupt_primary_with_no_bak_returns_empty_but_preserves_corrupt_file(tmp_path):
    """No .bak to recover from: the caller gets {} (equivalent to "no
    history yet") but the corrupt file is still quarantined, not silently
    discarded — an operator can find and inspect it later."""
    cache_path = tmp_path / "alerts_cache.json"
    cache_path.write_text("{not valid json!!")

    recovered = server._alerts_cache_read(cache_path)  # must not raise

    assert recovered == {}
    assert not cache_path.exists()
    corrupt_matches = list(tmp_path.glob("alerts_cache.json.corrupt-*"))
    assert len(corrupt_matches) == 1


def test_corrupt_primary_and_corrupt_bak_both_unusable_returns_empty(tmp_path):
    cache_path = tmp_path / "alerts_cache.json"
    _bak_path(cache_path).write_text("also not valid json!!")
    cache_path.write_text("{not valid json!!")

    recovered = server._alerts_cache_read(cache_path)  # must not raise

    assert recovered == {}
    # Primary is still quarantined even though recovery ultimately failed.
    assert not cache_path.exists()
    assert len(list(tmp_path.glob("alerts_cache.json.corrupt-*"))) == 1


def test_valid_primary_is_never_quarantined(tmp_path):
    """Sanity check: the happy path must not trigger any of the
    corruption machinery."""
    cache_path = tmp_path / "alerts_cache.json"
    payload = {"snapshot_id": 1, "keys": [], "baseline_keys": []}
    cache_path.write_text(json.dumps(payload))

    recovered = server._alerts_cache_read(cache_path)

    assert recovered == payload
    assert cache_path.exists()
    assert not list(tmp_path.glob("*.corrupt-*"))


def test_recovered_baseline_can_be_written_back_cleanly(tmp_path):
    """End-to-end of the fix within the helpers: after a corrupt-primary
    recovery, writing a fresh payload back out (as _home_compute does
    every compute) succeeds and the corrupt sibling from the earlier
    failure is left alone rather than being cleaned up implicitly."""
    cache_path = tmp_path / "alerts_cache.json"
    good_payload = {"snapshot_id": 3, "keys": ["k1"], "baseline_keys": ["k1"]}
    _bak_path(cache_path).write_text(json.dumps(good_payload))
    cache_path.write_text("{not valid json!!")

    recovered = server._alerts_cache_read(cache_path)
    new_payload = {
        "snapshot_id": 4,
        "keys": ["k1", "k2"],
        "baseline_keys": sorted(recovered.get("baseline_keys") or []),
    }
    server._alerts_cache_write(cache_path, new_payload)

    assert json.loads(cache_path.read_text()) == new_payload
    assert json.loads(_bak_path(cache_path).read_text()) == new_payload
    # The original corruption is still preserved on disk, untouched by
    # the subsequent successful write.
    assert len(list(tmp_path.glob("alerts_cache.json.corrupt-*"))) == 1
