"""GET /api/lists — H4a (cached serialized unfiltered payload) and H4b
(multi-kind server-side slice) coverage.

_lists_compute/_lists_apply_overlay read through the real DB (via
db_conn()). Every test here redirects that to a throwaway tmp_conn
fixture so nothing under data/ is ever touched, and resets
server._cache per the project's mandatory test-isolation rule:
_cache_set()/_cached() short-circuit on a version-matching entry, so a
test reusing cache keys from an earlier test (or an earlier run of the
same test) can silently skip the code path it means to exercise.
"""

from __future__ import annotations

import collections
import json
from contextlib import contextmanager

import pytest
from fastapi import Response

from social_climber import ingest as ingest_mod
from social_climber import server
from social_climber import tags


@contextmanager
def _wrap_conn(conn):
    """Stands in for deps.db_conn(): server.py's compute functions open
    their own connection via `with db_conn() as conn`, so tests redirect
    that to the already-open, schema-migrated tmp_conn fixture instead
    of the real data/social_climber.db. Doesn't close on exit — the
    tmp_conn fixture owns that connection's lifecycle."""
    yield conn


@pytest.fixture
def lists_env(monkeypatch, tmp_conn):
    """Point server.py's lists-compute path at the test's tmp_conn and
    start with a clean cache."""
    monkeypatch.setattr(server, "_cache", collections.OrderedDict())
    monkeypatch.setattr(server, "db_conn", lambda: _wrap_conn(tmp_conn))
    return tmp_conn


def _seed_one_snapshot(tmp_conn, make_export):
    export = make_export(followers=["alice"], following=["bob"], label_dir="2026-05-01_12-00-00")
    ingest_mod.import_path(tmp_conn, export)


def test_unfiltered_lists_response_is_byte_identical_to_json_dumps(lists_env, make_export, monkeypatch):
    """The whole point of H4a: the endpoint must serve literally
    json.dumps(full_payload).encode() — not an equivalent-but-different
    re-encoding. Captures the exact `full` dict the production code
    built (via a spy on _lists_apply_overlay) and compares its own
    re-serialization against the response bytes, so there's no risk of
    a second independent compute drifting for unrelated reasons."""
    _seed_one_snapshot(lists_env, make_export)

    captured: dict[str, dict] = {}
    real_overlay = server._lists_apply_overlay

    def _spy_overlay(pure):
        full = real_overlay(pure)
        captured["full"] = full
        return full

    monkeypatch.setattr(server, "_lists_apply_overlay", _spy_overlay)

    resp = server.get_lists()

    assert isinstance(resp, Response)
    assert resp.media_type == "application/json"
    assert "full" in captured, "unfiltered fast path didn't run the overlay compute"
    assert resp.body == json.dumps(captured["full"]).encode()


def test_unfiltered_lists_response_cached_across_repeat_requests(lists_env, make_export, monkeypatch):
    """A second request at the same snapshot/tag version must be served
    from cache — no re-run of the tag overlay or a fresh json.dumps
    pass. That reuse (not just correctness of the bytes) is the actual
    performance fix."""
    _seed_one_snapshot(lists_env, make_export)

    calls: list[int] = []
    real_overlay = server._lists_apply_overlay

    def _counting_overlay(pure):
        calls.append(1)
        return real_overlay(pure)

    monkeypatch.setattr(server, "_lists_apply_overlay", _counting_overlay)

    first = server.get_lists()
    second = server.get_lists()

    assert len(calls) == 1, f"expected the overlay compute to run once and be cached, ran {len(calls)} times"
    assert first.body == second.body


def test_filtered_and_minimal_requests_bypass_the_json_byte_cache(lists_env, make_export):
    """kind= and minimal=1 requests must keep returning plain dict
    payloads through the pre-existing code path, unaffected by the new
    unfiltered-only fast path."""
    _seed_one_snapshot(lists_env, make_export)

    by_kind = server.get_lists(kind="everyone")
    assert isinstance(by_kind, dict)
    assert by_kind.get("kind") == "everyone"
    everyone_usernames = {r["username"] for r in by_kind["sections"]["everyone"]}
    assert {"alice", "bob"} <= everyone_usernames

    minimal = server.get_lists(minimal=1)
    assert isinstance(minimal, dict)
    assert minimal.get("minimal") is True


def test_kinds_csv_returns_only_requested_sections(lists_env, make_export, monkeypatch):
    """kinds=<csv> (H4b) must slice several sections in one request, with
    exactly the same row data the full unfiltered payload would have
    served for those kinds — the server-side equivalent of what the
    client used to get by fetching the entire unfiltered payload and
    slicing it client-side for pill intersect/exclude."""
    _seed_one_snapshot(lists_env, make_export)
    tags.set_flag(lists_env, "alice", "favorite", True)

    captured: dict[str, dict] = {}
    real_overlay = server._lists_apply_overlay

    def _spy_overlay(pure):
        full = real_overlay(pure)
        captured["full"] = full
        return full

    monkeypatch.setattr(server, "_lists_apply_overlay", _spy_overlay)

    sliced = server.get_lists(kinds="everyone,favorite")

    assert isinstance(sliced, dict)
    # Only the requested kinds come back — not every section.
    assert set(sliced["sections"].keys()) == {"everyone", "favorite"}
    if sliced["sections_full"]:
        assert set(sliced["sections_full"].keys()) == {"everyone", "favorite"}

    full = captured["full"]
    assert sliced["sections"]["everyone"] == full["sections"]["everyone"]
    assert sliced["sections"]["favorite"] == full["sections"]["favorite"]
    favorite_usernames = {r["username"] for r in sliced["sections"]["favorite"]}
    assert favorite_usernames == {"alice"}

    # pill_counts covers EVERY kind, not just the two requested — the
    # pill bar's other counts must stay correct even though only two
    # sections' row data was actually shipped.
    assert sliced["pill_counts"] == {k: len(v) for k, v in full["sections"].items()}
    assert len(sliced["pill_counts"]) > 2


def test_single_kind_slice_is_computed_once_across_repeat_requests(lists_env, make_export, monkeypatch):
    """L1: a warm `kind=` request must be served from the per-kind memo
    instead of re-running the tag overlay + _filter_lists_response slice
    every time. Spies on both to prove the second identical request hits
    neither — mirrors the existing unfiltered-payload cache test above."""
    _seed_one_snapshot(lists_env, make_export)

    overlay_calls: list[int] = []
    real_overlay = server._lists_apply_overlay

    def _counting_overlay(pure):
        overlay_calls.append(1)
        return real_overlay(pure)

    filter_calls: list[int] = []
    real_filter = server._filter_lists_response

    def _counting_filter(resp, kind, minimal=False):
        filter_calls.append(1)
        return real_filter(resp, kind, minimal=minimal)

    monkeypatch.setattr(server, "_lists_apply_overlay", _counting_overlay)
    monkeypatch.setattr(server, "_filter_lists_response", _counting_filter)

    first = server.get_lists(kind="everyone")
    second = server.get_lists(kind="everyone")

    assert len(overlay_calls) == 1, f"expected the overlay compute to run once and be cached, ran {len(overlay_calls)} times"
    assert len(filter_calls) == 1, f"expected the kind slice to be computed once and be cached, ran {len(filter_calls)} times"
    assert first == second
    assert first is second, "the cached entry should be the same object, not just an equal one"


def test_single_kind_slice_cache_keys_on_minimal_flag(lists_env, make_export):
    """A cached kind= slice must not leak across minimal=0/minimal=1 —
    the two variants have different row shapes, so they need distinct
    cache keys (the plan's key spec didn't call this out explicitly, but
    reusing the same key would silently serve the wrong shape)."""
    _seed_one_snapshot(lists_env, make_export)

    full_rows = server.get_lists(kind="everyone")
    minimal_rows = server.get_lists(kind="everyone", minimal=1)

    assert minimal_rows.get("minimal") is True
    assert "minimal" not in full_rows
    everyone_full = full_rows["sections"]["everyone"]
    everyone_minimal = minimal_rows["sections"]["everyone"]
    assert len(everyone_full) == len(everyone_minimal) > 0
    # Minimal rows are trimmed — fewer keys than the full row shape.
    assert set(everyone_minimal[0].keys()) <= set(everyone_full[0].keys())


def test_kinds_csv_falls_back_to_full_payload_when_empty(lists_env, make_export):
    """A degenerate kinds= value (blank / all-commas) must not crash —
    it falls through to the ordinary unfiltered-dict path rather than
    returning a broken empty response."""
    _seed_one_snapshot(lists_env, make_export)

    resp = server.get_lists(kinds=",,")

    assert isinstance(resp, dict)
    assert "everyone" in resp["sections"]
