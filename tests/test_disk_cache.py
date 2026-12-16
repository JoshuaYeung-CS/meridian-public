"""M2: version-stamped pickle disk cache.

_disk_cache_load() used to unpickle whatever was on disk unconditionally.
A cached payload's shape can change between deploys (the home alerts dict
gains a key, the lists ctx dict's keys change, the lists_json byte-cache
encoding changes, ...) — restoring an old-shape payload into a live _cache
entry risks a request handler that assumes the new shape either serving
wrong data silently or raising deep inside a request. _disk_cache_save()
now stamps a "schema" int into the saved dict, and _disk_cache_load()
discards (rather than restores) anything whose schema is missing or
doesn't match the code's current _DISK_CACHE_SCHEMA.
"""

from __future__ import annotations

import collections
import gzip
import pickle
import sqlite3
from contextlib import contextmanager

import pytest

from social_climber import server


@contextmanager
def _fake_db_conn():
    """_latest_snapshot_id() opens `with db_conn() as conn` to read the
    newest snapshot id. Stand in with an empty in-memory DB (no
    `snapshots` table) so that lookup deterministically fails over to
    None via _latest_snapshot_id's own except-Exception handling,
    without ever touching the real data/ DB."""
    conn = sqlite3.connect(":memory:")
    try:
        yield conn
    finally:
        conn.close()


@pytest.fixture
def disk_cache_env(monkeypatch, tmp_path):
    """Clean in-memory cache + a scratch on-disk path, so nothing here
    reads or writes the real data/.server_cache.pkl.gz."""
    monkeypatch.setattr(server, "_cache", collections.OrderedDict())
    monkeypatch.setattr(server, "_DISK_CACHE_PATH", tmp_path / ".server_cache.pkl.gz")
    monkeypatch.setattr(server, "db_conn", _fake_db_conn)
    return tmp_path


def _write_raw_cache_file(payload: dict) -> None:
    with gzip.open(server._DISK_CACHE_PATH, "wb") as f:
        pickle.dump(payload, f, protocol=pickle.HIGHEST_PROTOCOL)


def test_save_then_load_round_trips_with_current_schema(disk_cache_env):
    assert "home" in server._SWR_KEYS  # sanity: this key is actually persisted
    server._cache["home"] = ((1, 1), {"fake": "home-payload"})

    server._disk_cache_save()
    assert server._DISK_CACHE_PATH.exists()

    # Simulate a fresh process: the in-memory cache starts empty, and
    # loading from disk should repopulate it.
    server._cache.clear()
    loaded = server._disk_cache_load()

    assert loaded is True
    assert server._cache.get("home") == ((1, 1), {"fake": "home-payload"})


def test_save_stamps_current_schema_constant(disk_cache_env):
    server._cache["home"] = ((1, 1), {"fake": "home-payload"})
    server._disk_cache_save()

    with gzip.open(server._DISK_CACHE_PATH, "rb") as f:
        data = pickle.load(f)

    assert data["schema"] == server._DISK_CACHE_SCHEMA


def test_load_discards_file_with_missing_schema(disk_cache_env):
    """A cache file saved before the schema field existed (or hand-crafted
    without one) must be discarded, not unpickled into the live cache."""
    _write_raw_cache_file({
        "saved_at": 0.0,
        # no "schema" key at all — simulates a pre-M2 save.
        "snapshot_id_at_save": None,
        "snapshot_version": 0,
        "tag_version": 0,
        "cache": {"home": ((1, 1), {"stale": "shape"})},
    })

    loaded = server._disk_cache_load()  # must not raise

    assert loaded is False
    assert "home" not in server._cache
    # Discarded means removed from disk too, so a restart doesn't keep
    # re-reading (and re-discarding) the same stale file forever — the
    # next successful warm's _disk_cache_save() recreates it clean.
    assert not server._DISK_CACHE_PATH.exists()


def test_load_discards_file_with_old_schema(disk_cache_env):
    """A crafted file with a present-but-stale schema number is discarded
    the same way as a missing one — this must not raise."""
    _write_raw_cache_file({
        "saved_at": 0.0,
        "schema": server._DISK_CACHE_SCHEMA - 1,
        "snapshot_id_at_save": None,
        "snapshot_version": 0,
        "tag_version": 0,
        "cache": {"home": ((1, 1), {"stale": "shape"})},
    })

    loaded = server._disk_cache_load()  # must not raise

    assert loaded is False
    assert "home" not in server._cache


def test_load_missing_file_returns_false(disk_cache_env):
    assert not server._DISK_CACHE_PATH.exists()
    assert server._disk_cache_load() is False
