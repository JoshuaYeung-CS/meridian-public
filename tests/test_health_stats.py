"""L2: /api/health ops stats — WAL/DB file size, cache key count, cache-entry
ages, process uptime.

All cheap file-stat()/in-memory reads, no DB queries. Tests point DB_PATH/
DATA_DIR at a scratch tmp_path (never the real data/social_climber.db) and
reset server._cache + the new _cache_entry_written_at side table per the
project's mandatory test-isolation rule.
"""

from __future__ import annotations

import collections
import time

from social_climber import server


def _reset_cache_state(monkeypatch):
    monkeypatch.setattr(server, "_cache", collections.OrderedDict())
    monkeypatch.setattr(server, "_cache_entry_written_at", {})


def test_health_new_fields_present_and_numeric(monkeypatch, tmp_path):
    _reset_cache_state(monkeypatch)
    db_path = tmp_path / "social_climber.db"
    db_path.write_bytes(b"x" * 1234)
    monkeypatch.setattr(server, "DB_PATH", db_path)
    monkeypatch.setattr(server, "DATA_DIR", tmp_path)

    health = server.health()

    for field in (
        "db_size_bytes", "wal_size_bytes", "cache_keys", "uptime_seconds",
    ):
        assert field in health, f"missing field: {field}"
        assert isinstance(health[field], (int, float)), f"{field} not numeric: {health[field]!r}"
    assert isinstance(health["cache_entry_ages_seconds"], dict)
    # Existing T0/H7 fields must still be there — L2 only extends the dict.
    assert "last_warm" in health
    assert "warm_degraded" in health


def test_health_reports_exact_db_and_wal_sizes(monkeypatch, tmp_path):
    _reset_cache_state(monkeypatch)
    db_path = tmp_path / "social_climber.db"
    db_path.write_bytes(b"a" * 5000)
    (tmp_path / "social_climber.db-wal").write_bytes(b"b" * 777)
    monkeypatch.setattr(server, "DB_PATH", db_path)
    monkeypatch.setattr(server, "DATA_DIR", tmp_path)

    health = server.health()

    assert health["db_size_bytes"] == 5000
    assert health["wal_size_bytes"] == 777


def test_health_degrades_gracefully_when_files_missing(monkeypatch, tmp_path):
    """A scratch boot pointed at a DB that hasn't been created yet (or a
    fresh DB with no WAL written yet) must not make /api/health raise —
    it's the ops liveness probe; it has to answer even when the DB layer
    is unhealthy."""
    _reset_cache_state(monkeypatch)
    monkeypatch.setattr(server, "DB_PATH", tmp_path / "does-not-exist.db")
    monkeypatch.setattr(server, "DATA_DIR", tmp_path)

    health = server.health()

    assert health["ok"] is True
    assert health["db_size_bytes"] == 0
    assert health["wal_size_bytes"] == 0


def test_health_cache_keys_reflects_cache_size(monkeypatch, tmp_path):
    _reset_cache_state(monkeypatch)
    monkeypatch.setattr(server, "DB_PATH", tmp_path / "db")
    monkeypatch.setattr(server, "DATA_DIR", tmp_path)

    assert server.health()["cache_keys"] == 0

    server._cache_set("some_key", lambda: {"v": 1}, deps=server._DEPS_BOTH)
    server._cache_set("another_key", lambda: {"v": 2}, deps=server._DEPS_BOTH)

    assert server.health()["cache_keys"] == 2


def test_health_cache_entry_ages_grow_over_real_time(monkeypatch, tmp_path):
    """Proves cache_entry_ages_seconds is a real time.monotonic() delta
    (like T0's warm-step timings), not a hardcoded/zeroed placeholder:
    the reported age for a freshly-set key must increase across a real
    sleep."""
    _reset_cache_state(monkeypatch)
    monkeypatch.setattr(server, "DB_PATH", tmp_path / "db")
    monkeypatch.setattr(server, "DATA_DIR", tmp_path)

    server._cache_set("some_key", lambda: {"v": 1}, deps=server._DEPS_BOTH)

    first = server.health()["cache_entry_ages_seconds"]["some_key"]
    assert first >= 0
    time.sleep(0.1)
    second = server.health()["cache_entry_ages_seconds"]["some_key"]

    assert second > first
    assert second - first >= 0.05


def test_health_uptime_is_nonnegative(monkeypatch, tmp_path):
    _reset_cache_state(monkeypatch)
    monkeypatch.setattr(server, "DB_PATH", tmp_path / "db")
    monkeypatch.setattr(server, "DATA_DIR", tmp_path)

    assert server.health()["uptime_seconds"] >= 0
