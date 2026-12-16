# Tests

Pytest fixture suite. **Run before any change to ingest, queries, or
the backup module.** No CI configured — these are pre-mutation
manual checks.

## Running

```bash
.venv/bin/pytest tests/                # run everything
.venv/bin/pytest tests/ -v             # verbose (lists each test)
.venv/bin/pytest tests/test_ingest.py::test_duplicate_export_skipped_by_content_hash
```

Each test uses a fresh temp SQLite DB via the `tmp_conn` fixture, so
the real `data/social_climber.db` is never touched.

## What's covered (`tests/test_ingest.py`)

| Test | Asserts |
|---|---|
| `test_missing_followers_skips_snapshot` | Missing `followers_*.json` → `SkippedImport(reason="missing_files")`, no DB write |
| `test_missing_following_skips_snapshot` | Missing `following.json` → same as above |
| `test_missing_secondary_files_imports_with_warnings` | All four secondary files absent → still imports, all four listed in `missing_files` |
| `test_apostrophe_filename_variant_still_parses` | Smart-apostrophe `follow_requests_you've_received.json` is found by the glob |
| `test_duplicate_export_skipped_by_content_hash` | Identical row sets → `SkippedImport(reason="duplicate")`, only one snapshot in DB |
| `test_backfill_when_existing_snapshot_missing_secondary_data` | Re-drop with new secondary data → existing snapshot backfilled, not duplicated |
| `test_out_of_order_import_slots_into_past` | Newer-then-older inserts → `latest_id()` returns the chronologically-latest, not the most-recently-inserted |
| `test_placeholder_collapse_rejects_obvious_drop` | >90% follower-count drop vs predecessor → rejected |
| `test_placeholder_guard_uses_chronological_predecessor_not_latest` | Regression test for the placeholder guard in [ingest.py](../social_climber/ingest.py): old-era backfill against today's-much-larger-count is **not** rejected |
| `test_empty_lists_import_successfully` | File-present-but-empty ≠ file-missing |
| `test_no_critical_files_at_all_skips` | Pure-junk drop fails cleanly via `ValueError` or `SkippedImport` |
| `test_backup_module_smoke` | `pre_mutation_backup()` writes a valid SQLite copy + sets no `INTEGRITYWARN` suffix on a healthy DB |

## Adding new tests

Most tests are <10 lines because [`conftest.py`](conftest.py) carries
the fixtures:

- `tmp_conn` — fresh `sqlite3.Connection` against a temp DB with
  the production schema initialized.
- `make_export(**kwargs)` — build a fake Instagram export folder
  on disk with whichever files you want present (pass `None` to
  omit a file, `[]` for "present but empty").

Naming: prefix with `test_`, group by area (`test_ingest.py`,
`test_queries.py`, etc.).
