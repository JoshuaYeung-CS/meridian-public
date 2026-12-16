"""Shared fixtures for the ingest test suite.

The goal is to make each test a few lines: build a tiny fake IG
export with `make_export(...)`, run ingest, assert on the result
or the DB state. No I/O against the real DB; every test gets a
fresh temp DB.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest


# ---------- DB fixtures ----------

@pytest.fixture
def tmp_db_path(tmp_path: Path) -> Path:
    """Empty SQLite file in a per-test temp dir. The schema gets
    materialised when we call `db.connect(path)`; passing the path
    to the production code path keeps the test exercising the same
    init path the real server uses."""
    return tmp_path / "test.db"


@pytest.fixture
def tmp_conn(tmp_db_path: Path) -> sqlite3.Connection:
    """Open a connection through the production `connect()` helper so
    the schema + idempotent migrations run once. The fixture yields
    the connection and closes it on teardown."""
    from social_climber import db as db_mod

    conn = db_mod.connect(tmp_db_path)
    yield conn
    conn.close()


# ---------- export-zip / folder builders ----------

def _wrap_simple(usernames: list[str], *, ts_base: int = 1700000000):
    """Wrap a list of usernames in the bare-list shape used by
    followers_*.json. Each entry gets a synthetic export_timestamp
    so wait-time-pair tests have something deterministic to match
    against."""
    return [
        {
            "string_list_data": [
                {
                    "value": u,
                    "href": f"https://www.instagram.com/{u}/",
                    "timestamp": ts_base + i,
                }
            ]
        }
        for i, u in enumerate(usernames)
    ]


def _wrap_keyed(usernames: list[str], key: str, *, ts_base: int = 1700000000):
    """Old-format wrapper for the keyed shapes (following,
    pending_follow_requests, recently_unfollowed,
    follow_requests_you*received)."""
    return {
        key: [
            {
                "title": "",
                "string_list_data": [
                    {
                        "value": u,
                        "href": f"https://www.instagram.com/{u}/",
                        "timestamp": ts_base + i,
                    }
                ],
            }
            for i, u in enumerate(usernames)
        ]
    }


def _write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


@pytest.fixture
def make_export(tmp_path: Path):
    """Factory fixture: each call builds a fake Instagram export
    folder under `tmp_path` and returns its path. Every IG-side
    file is opt-in so tests can construct partial exports to
    exercise the missing-file / placeholder guards.

    Usage:
        export_dir = make_export(
            followers=["alice", "bob"],
            following=["alice"],
            pending=["carol"],            # optional
            recent=[],                    # optional
            unfollowed=[],                # optional
            incoming=["dave"],            # optional
            # filename overrides (default ascii apostrophe variant):
            incoming_filename="follow_requests_you've_received.json",
            label_dir="instagram-test-2026-05-26-XYZ",
        )

    Pass None for any keyword to OMIT that file entirely. Pass an
    empty list to write an empty-list file (legitimate IG behaviour
    when the list happens to be empty).
    """
    counter = [0]

    def _make(
        *,
        followers: list[str] | None = None,
        following: list[str] | None = None,
        pending: list[str] | None = None,
        recent: list[str] | None = None,
        unfollowed: list[str] | None = None,
        incoming: list[str] | None = None,
        incoming_filename: str = "follow_requests_you_ve_received.json",
        label_dir: str | None = None,
        malformed: dict[str, str] | None = None,
    ) -> Path:
        counter[0] += 1
        # Default to a date string the label parser recognises so
        # taken_at sorts deterministically across tests.
        # Format: YYYY-MM-DD_HH-MM-SS (matched by db.parse_label_to_iso)
        default_label = f"2026-05-{counter[0]:02d}_12-00-00"
        label = label_dir or default_label
        root = tmp_path / f"export_{counter[0]}_{label}"
        ff = root / "followers_and_following"
        ff.mkdir(parents=True, exist_ok=True)

        if followers is not None:
            _write_json(ff / "followers_1.json", _wrap_simple(followers))
        if following is not None:
            _write_json(
                ff / "following.json",
                _wrap_keyed(following, "relationships_following"),
            )
        if pending is not None:
            _write_json(
                ff / "pending_follow_requests.json",
                _wrap_keyed(pending, "relationships_follow_requests_sent"),
            )
        if recent is not None:
            _write_json(
                ff / "recent_follow_requests.json",
                _wrap_keyed(recent, "relationships_follow_requests_sent"),
            )
        if unfollowed is not None:
            _write_json(
                ff / "recently_unfollowed_profiles.json",
                _wrap_keyed(unfollowed, "relationships_unfollowed_users"),
            )
        if incoming is not None:
            _write_json(
                ff / incoming_filename,
                _wrap_keyed(incoming, "relationships_follow_requests_received"),
            )
        # `malformed`: write raw garbage into a named file. Used to
        # test that a malformed SECONDARY file doesn't break ingest.
        if malformed:
            for name, content in malformed.items():
                (ff / name).write_text(content, encoding="utf-8")

        return root

    return _make
