"""M8(a): /api/alerts/ack must patch the cached home payload in place and
must NOT bump _snapshot_version.

Regression test for the fix documented inline in server.py's alerts_ack():
the old _bump_snapshot_version() call there invalidated every heavy cache,
lit the "Incorporating snapshot data..." calibration banner, and kicked a
30-100s four-key rewarm on every mark-read click. The endpoint now writes
the new baseline to alerts_cache.json and flips is_new=False directly on
whatever's already sitting in _cache["home"], leaving snapshot_version
(and the calibration banner it drives) untouched.

test_alerts_cache.py already covers _alerts_cache_read/_alerts_cache_write
(the corruption-recovery helpers) in isolation; these tests exercise the
alerts_ack() endpoint itself and its effect on server state.
"""

from __future__ import annotations

import collections

from social_climber import server


def _seed_alerts_cache(tmp_path, monkeypatch, *, keys):
    cache_path = tmp_path / "alerts_cache.json"
    monkeypatch.setattr(server, "_ALERTS_CACHE_PATH", cache_path)
    server._alerts_cache_write(cache_path, {"snapshot_id": 1, "keys": keys, "baseline_keys": []})
    return cache_path


def test_ack_does_not_bump_snapshot_version(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "_cache", collections.OrderedDict())
    _seed_alerts_cache(tmp_path, monkeypatch, keys=["a:1", "b:2"])
    before = server._snapshot_version

    result = server.alerts_ack()

    assert server._snapshot_version == before, "ack must not invalidate every heavy cache via a version bump"
    assert result == {"ok": True, "acknowledged_count": 2}


def test_ack_patches_cached_home_alerts_in_place(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "_cache", collections.OrderedDict())
    _seed_alerts_cache(tmp_path, monkeypatch, keys=["a:1"])
    home_payload = {
        "alerts": {
            "stateful": [{"key": "a:1", "is_new": True}],
            "diff": [{"key": "x:9", "is_new": True}],
            "cleared_count": 3,
            "cleared_sample": ["z:1", "z:2"],
        },
        "other_field": "untouched",
    }
    server._cache["home"] = ((server._snapshot_version, server._tag_version), home_payload)

    result = server.alerts_ack()

    assert result["ok"] is True
    cached_entry = server._cache["home"]
    # Same object, genuinely patched in place — not replaced by a recompute.
    assert cached_entry[1] is home_payload
    assert all(a["is_new"] is False for a in home_payload["alerts"]["stateful"])
    assert all(a["is_new"] is False for a in home_payload["alerts"]["diff"])
    assert home_payload["alerts"]["cleared_count"] == 0
    assert home_payload["alerts"]["cleared_sample"] == []
    # The patch only touches the alerts sub-dict.
    assert home_payload["other_field"] == "untouched"


def test_ack_with_no_cached_home_is_a_safe_noop_on_the_cache(monkeypatch, tmp_path):
    """No prior /api/home compute yet (_cache has no "home" entry) — ack
    must still succeed (the baseline write to disk is the real effect)
    and simply skip the in-place patch rather than raising."""
    monkeypatch.setattr(server, "_cache", collections.OrderedDict())
    _seed_alerts_cache(tmp_path, monkeypatch, keys=["a:1"])

    result = server.alerts_ack()

    assert result["ok"] is True
    assert "home" not in server._cache


def test_ack_with_no_cache_file_is_inert(monkeypatch, tmp_path):
    """Genuinely nothing to acknowledge yet — must report 0 rather than
    error, and must not touch _cache at all."""
    monkeypatch.setattr(server, "_cache", collections.OrderedDict())
    monkeypatch.setattr(server, "_ALERTS_CACHE_PATH", tmp_path / "alerts_cache.json")
    before = server._snapshot_version

    result = server.alerts_ack()

    assert result == {"ok": True, "acknowledged_count": 0, "note": "no cache yet"}
    assert server._snapshot_version == before
