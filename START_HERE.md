# Start here

## What this is
Social Climber: a local-first Instagram analytics app. It turns Meta's data exports into a timeline of who followed, unfollowed or removed you, using a FastAPI + SQLite server, a vanilla-JS web UI and a Chrome extension.
Status: **active**. No hosted URL; it runs on your own machine at `http://localhost:8000`.

## Look here first
- [README.md](README.md): features, architecture diagram, how to run.
- [DESIGN.md](DESIGN.md): data model, caching, ingest pipeline, web client and extension in depth.
- [social_climber/server.py](social_climber/server.py): the FastAPI app and most endpoints.
- [social_climber/static/](social_climber/static/): the single-page web UI (no build step).
- [extension/chrome/](extension/chrome/): the Manifest V3 Chrome extension.
- [run.sh](run.sh): launcher (creates `.venv`, installs deps, starts the server).

## Where things are
- `social_climber/`: Python server package (ingest, queries, diffs, alerts, tags, `routes_*.py` routers, `db.py` schema).
- `social_climber/static/`: HTML, JS and CSS for the desktop and phone pages.
- `extension/chrome/`: extension service worker (`background.js`), popup, and `content/` scripts (profile overlay, export wizard).
- `tests/`: pytest suite (`conftest.py` fixtures, `tests/README.md`).
- `scripts/`: helpers (self-signed cert, demo data seeding, DB reset, version bump, export audits).

## Search for
- `import_path` (social_climber/ingest.py): import entry point for zips and folders.
- `compute_alerts` (social_climber/alerts.py): home-screen alert engine.
- `CREATE TABLE` (social_climber/db.py): schema (`snapshots`, `followers`, `following`, `profile_tags`, `profile_observations`, `audit_log`).
- `include_router` (social_climber/server.py): which route modules are mounted.
- `/api/health`, `/api/home`, `/api/timeline`: key endpoints.
- `_PUSH_CONFIG_PATH` (social_climber/server.py): push-notification config location.
- `chrome.alarms`, `chrome.debugger` (extension/chrome/background.js): export scheduling and trusted clicks.

## Set up & run
```bash
./run.sh                              # Python 3.10+; first run creates .venv from requirements.txt
.venv/bin/pytest tests/               # tests (install pytest into .venv first if missing)
python scripts/seed_demo.py           # optional: fill an empty DB with invented demo data
./scripts/make-cert.sh && IG_HTTPS=1 ./run.sh   # optional HTTPS for phone clipboard access
```
Env vars (names only): `IG_WATCH_FOLDER`, `IG_WATCH_POLL`, `IG_WATCH_INTERVAL_S`, `IG_HTTPS`, `IG_CERT`, `IG_KEY`, `IG_RELOAD`.
Local data lives in `data/` (gitignored; database at `data/social_climber.db`).
Extension: open `chrome://extensions`, enable Developer mode, **Load unpacked** and pick `extension/chrome/`. Optional machine-local settings go in `extension/chrome/local-config.json` (gitignored). See [extension/README.md](extension/README.md).

## Continue working
- Architecture notes and the "do not build" list: [DESIGN.md](DESIGN.md).
- Test conventions and how to add tests: [tests/README.md](tests/README.md).
- After changing the extension or web assets, run `./scripts/bump_version.sh` so a reload shows the fresh version.
- No CI is configured; run the test suite locally before committing.
