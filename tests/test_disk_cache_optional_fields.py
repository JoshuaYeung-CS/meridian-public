"""Optional cached lookup globals must remain compatible with earlier snapshots."""

from __future__ import annotations

import collections
import gzip
import pickle
import sqlite3
from contextlib import contextmanager

import pytest

from social_climber import queries as q
from social_climber import server


@contextmanager
def _fake_db_conn():
    """In-memory DB without a `snapshots` table so _latest_snapshot_id()
    deterministically returns None (its own except handler) — never the
    real data/ DB."""
    conn = sqlite3.connect(":memory:")
    try:
        yield conn
    finally:
        conn.close()


@pytest.fixture
def disk_cache_env(monkeypatch, tmp_path):
    """Use a fresh lookup singleton, cache, scratch path and counters."""
    monkeypatch.setattr(server, "_cache", collections.OrderedDict())
    monkeypatch.setattr(server, "_DISK_CACHE_PATH", tmp_path / ".server_cache.pkl.gz")
    monkeypatch.setattr(server, "db_conn", _fake_db_conn)
    monkeypatch.setattr(server, "_LOOKUP_GLOBALS", None)
    monkeypatch.setattr(server, "_snapshot_version", 0)
    monkeypatch.setattr(server, "_tag_version", 0)
    return tmp_path


def _write_raw_cache_file(payload: dict) -> None:
    with gzip.open(server._DISK_CACHE_PATH, "wb") as f:
        pickle.dump(payload, f, protocol=pickle.HIGHEST_PROTOCOL)


def _sample_lookup_globals(tag: int = 3) -> tuple[int, dict]:
    """A realistic _LOOKUP_GLOBALS value, including a real SnapshotData
    instance — the one non-plain type the disk cache now carries, so the
    roundtrip proves class pickling works end to end."""
    snap = q.SnapshotData(
        followers={"a", "b"},
        following={"b"},
        pending={"c"},
        recent_follow_requests=set(),
        recently_unfollowed=set(),
        incoming_requests=set(),
    )
    return (tag, {
        "latest_id": 41,
        "latest_taken_at": "2026-07-01T00:00:00",
        "snapshot_data": snap,
        "alias_map": {"a": ["a", "a_old"]},
    })


# ---------------------------------------------------------------------------
# THE deploy guard: an existing schema-2 file (no new fields) loads warm.
# ---------------------------------------------------------------------------

def test_schema2_file_without_new_fields_loads_warm(disk_cache_env):
    """A file with exactly the pre-change schema-2 field set — what any
    deployment saved before this change — must restore every SWR key
    (warm restart) and leave the new singletons untouched."""
    _write_raw_cache_file({
        "saved_at": 0.0,
        "schema": server._DISK_CACHE_SCHEMA,
        "snapshot_id_at_save": None,  # matches _latest_snapshot_id() → loads
        "snapshot_version": 5,
        "tag_version": 2,
        "cache": {
            "home": ((5, 2), {"fake": "home-payload"}),
            "lists_pure": ((5, 2), {"fake": "lists-payload"}),
            "activity_log": ((5, 2), {"fake": "activity-payload"}),
            "timeline": ((5, 2), {"fake": "timeline-payload"}),
        },
    })

    assert server._disk_cache_load() is True

    assert set(server._cache) == {"home", "lists_pure", "activity_log", "timeline"}
    assert server._cache["home"] == ((5, 2), {"fake": "home-payload"})
    assert server._snapshot_version == 5 and server._tag_version == 2
    # The optional fields were absent → skipped, not errored.
    assert server._LOOKUP_GLOBALS is None


def test_schema_constant_unchanged():
    """The whole point of optional fields: no discard-on-mismatch bump.
    If this fails, the next restart cold-boots — go re-read the plan."""
    assert server._DISK_CACHE_SCHEMA == 2


# ---------------------------------------------------------------------------
# lookup globals roundtrip
# ---------------------------------------------------------------------------

def test_lookup_globals_roundtrip(disk_cache_env, monkeypatch):
    lg = _sample_lookup_globals(tag=3)
    monkeypatch.setattr(server, "_LOOKUP_GLOBALS", lg)
    monkeypatch.setattr(server, "_snapshot_version", 3)
    server._cache["home"] = ((3, 0), {"fake": "home"})
    server._disk_cache_save()

    # Fresh process: singleton empty, counters reset.
    monkeypatch.setattr(server, "_LOOKUP_GLOBALS", None)
    monkeypatch.setattr(server, "_snapshot_version", 0)
    server._cache.clear()

    assert server._disk_cache_load() is True

    restored = server._LOOKUP_GLOBALS
    assert restored is not None
    assert restored[0] == 3  # original version tag kept
    assert restored[1]["latest_id"] == 41
    assert restored[1]["snapshot_data"].followers == {"a", "b"}
    assert restored[1]["alias_map"] == {"a": ["a", "a_old"]}
    # Counters restored alongside → the request path serves it as FRESH
    # without any conn (this is what deletes the post-restart lookup
    # stall). Passing conn=None proves no DB touch happens.
    assert server._snapshot_version == 3
    assert server._lookup_globals(None) is restored[1]


def test_corrupt_lookup_globals_blob_skipped_swr_keys_survive(disk_cache_env):
    """Nested-pickle containment: a lookup_globals blob that fails to
    unpickle (class drift without a schema bump, disk corruption) must
    cost ONLY that field — the SWR entries still restore warm."""
    _write_raw_cache_file({
        "saved_at": 0.0,
        "schema": server._DISK_CACHE_SCHEMA,
        "snapshot_id_at_save": None,
        "snapshot_version": 1,
        "tag_version": 1,
        "cache": {"home": ((1, 1), {"fake": "home"})},
        "lookup_globals_pkl": b"not-a-pickle",
    })

    assert server._disk_cache_load() is True
    assert server._cache["home"] == ((1, 1), {"fake": "home"})
    assert server._LOOKUP_GLOBALS is None
