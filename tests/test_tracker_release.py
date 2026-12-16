"""Contracts for the text-only edition and the pre-import backup boundary."""
import sqlite3
from pathlib import Path

from social_climber import backup, server, tags


def test_tracker_only_surface():
    routes = {getattr(row, "path", "") for row in server.app.routes}
    assert {"/", "/m", "/api/home", "/api/lists", "/api/lookup", "/api/activity-log"} <= routes
    assert tags.VALID_FLAGS == {
        "favorite", "star", "to_follow", "want_remove", "watchlist",
        "deactivated", "unavailable", "random_request", "now_public",
    }


def _source(tmp_path, monkeypatch):
    db = tmp_path / "demo.db"
    monkeypatch.setattr(backup, "DB_PATH", db)
    monkeypatch.setattr(backup, "BACKUP_DIR", tmp_path / "backups")
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE demo (id INTEGER)")
    conn.execute("INSERT INTO demo VALUES (1)")
    conn.commit()
    return conn


def test_worker_sees_state_from_before_import(tmp_path, monkeypatch):
    db = _source(tmp_path, monkeypatch)
    jobs = []
    monkeypatch.setattr(backup.threading.Thread, "start", lambda job: jobs.append(job))
    path = backup.pre_mutation_backup("import")
    assert path and not path.exists() and backup.list_backups() == []
    db.execute("INSERT INTO demo VALUES (2)")
    db.commit()
    worker = jobs.pop()
    worker.run()
    db.close()
    saved = sqlite3.connect(path)
    try:
        assert saved.execute("SELECT id FROM demo").fetchall() == [(1,)]
    finally:
        saved.close()
    assert [row["name"] for row in backup.list_backups()] == [path.name]


def test_failed_publication_keeps_the_previous_backup(tmp_path, monkeypatch):
    _source(tmp_path, monkeypatch).close()
    path = backup.pre_mutation_backup("scan", verify_integrity=True, background=False)
    assert isinstance(path, Path)
    before = path.read_bytes()

    def interrupted(*_):
        raise OSError("simulated full disk")

    monkeypatch.setattr(backup.os, "replace", interrupted)
    assert backup.pre_mutation_backup("scan", background=False) is None
    assert list(backup.BACKUP_DIR.iterdir()) == [path]
    assert path.read_bytes() == before


def test_extension_permissions_match_the_tracker():
    import json

    chrome = Path(__file__).resolve().parents[1] / "extension" / "chrome"
    manifest = json.loads((chrome / "manifest.json").read_text(encoding="utf-8"))
    assert "downloads" not in manifest["permissions"]
    assert "http://127.0.0.1:8000/*" in manifest["host_permissions"]
    assert set(manifest["host_permissions"]) == {
        "https://www.instagram.com/*", "https://accountscenter.instagram.com/*",
        "https://accounts.google.com/*", "http://localhost:8000/*",
        "http://127.0.0.1:8000/*",
    }
    assert all((chrome / path).is_file() for script in manifest["content_scripts"]
               for path in script["js"] + script.get("css", []))
