"""M7: working-directory hygiene.

Several state files (alerts_cache.json, the watcher's skiplist / stuck-
counter / watch-folder-override / disabled-flag files) used to be built
from a bare `Path("data/...")` literal — relative to the process's
current working directory at the moment the path was constructed. The
live server only ever worked because launchd pins `WorkingDirectory`; a
boot from any other CWD would silently read and write a *different*
`data/` directory (or fail outright) with no error, since `data/` always
resolves to *something* relative to wherever the process happens to be
running from.

Every such path is now anchored to `config.DB_PATH.parent` (exposed as
`config.DATA_DIR`) instead, which is itself derived from the package's
own install location (`Path(__file__)`) rather than the CWD. These tests
prove the anchored constants are absolute and DB-relative, that the
actual read/write call sites land there regardless of CWD, and (as a
repo-hygiene regression guard) that no bare CWD-relative literal has
crept back in anywhere under the package.
"""

from __future__ import annotations

import collections
import re
from pathlib import Path

import pytest

from social_climber import server, watcher
from social_climber.config import DATA_DIR, DB_PATH


def test_config_data_dir_is_absolute_and_matches_db_parent():
    assert DATA_DIR.is_absolute()
    assert DATA_DIR == DB_PATH.parent


def test_alerts_cache_path_is_absolute_and_db_anchored():
    assert server._ALERTS_CACHE_PATH.is_absolute()
    assert server._ALERTS_CACHE_PATH == DB_PATH.parent / "alerts_cache.json"


def test_alerts_ack_lands_at_anchored_path_regardless_of_cwd(tmp_path, monkeypatch):
    """The concrete M7 regression case for the alerts cache: booting (or
    just handling a request) from an unrelated CWD must not change where
    alerts_ack reads or writes. Before the fix, alerts_ack built
    `Path("data/alerts_cache.json")` fresh on every call — relative to
    whatever `os.getcwd()` happened to be at that instant."""
    scratch_cache = tmp_path / "anchored-data" / "alerts_cache.json"
    scratch_cache.parent.mkdir()
    other_cwd = tmp_path / "unrelated-cwd"
    other_cwd.mkdir()

    monkeypatch.setattr(server, "_cache", collections.OrderedDict())
    monkeypatch.setattr(server, "_ALERTS_CACHE_PATH", scratch_cache)
    monkeypatch.chdir(other_cwd)

    server._alerts_cache_write(scratch_cache, {
        "snapshot_id": 1,
        "keys": ["k1"],
        "baseline_keys": [],
    })
    result = server.alerts_ack()

    assert result == {"ok": True, "acknowledged_count": 1}
    assert scratch_cache.exists()
    # Definitely not written relative to the CWD we just chdir'd into.
    assert not (other_cwd / "data" / "alerts_cache.json").exists()
    assert not (other_cwd / "alerts_cache.json").exists()


def test_watcher_data_dir_is_absolute_and_db_anchored():
    assert watcher._DATA_DIR.is_absolute()
    assert watcher._DATA_DIR == DB_PATH.parent


def test_watcher_state_paths_independent_of_cwd(tmp_path, monkeypatch):
    other_cwd = tmp_path / "unrelated-cwd"
    other_cwd.mkdir()
    monkeypatch.chdir(other_cwd)

    for p in (
        watcher._WATCH_FOLDER_OVERRIDE_FILE,
        watcher._WATCHER_DISABLED_FILE,
        watcher._skiplist_path(),
        watcher._stuck_counts_path(),
    ):
        assert p.is_absolute()
        assert not str(p).startswith(str(other_cwd))


def test_no_cwd_relative_data_path_literals_remain():
    """Repo-hygiene regression guard mirroring the task's own verification
    command (`grep -rn 'Path("data/' social_climber/`), run in pure
    Python so it executes as part of the normal suite rather than a
    one-off manual check."""
    pkg_dir = Path(server.__file__).resolve().parent
    pattern = re.compile(r'''Path\(\s*["']data/''')
    offenders = []
    for py_file in pkg_dir.rglob("*.py"):
        for lineno, line in enumerate(py_file.read_text().splitlines(), start=1):
            if pattern.search(line):
                offenders.append(f"{py_file.relative_to(pkg_dir)}:{lineno}: {line.strip()}")
    assert offenders == []
