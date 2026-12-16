# Social Climber — Architecture & design

> A local-first Instagram relationship tracker. Meta's official data exports
> are frozen snapshots in time; Social Climber persists every export and lets
> the diffs between them answer the questions Instagram's UI won't — who
> unfollowed you, who removed you as a follower, who renamed or deactivated,
> and when each of it happened.

This document describes how the system is put together: the data model, the
server's caching strategy, the ingest pipeline, the single-page web client,
and the Chrome extension. Everything runs on one machine; no data leaves it.

---

## 1. Product

Instagram lets you download your data as a zip of JSON files (followers,
following, pending requests, recent unfollows, incoming requests). Each export
is a snapshot of one moment. On its own it's static — Instagram's "Activity"
page only shows a few weeks and never tells you *who* unfollowed you. Social
Climber:

- **Ingests** each export zip into a `snapshots` row plus per-table membership
  rows, ordered by the export's real generation timestamp (not import order).
- **Diffs** consecutive snapshots to surface "X just unfollowed you", "Y now
  follows you back", "Z removed you as a follower (the silent kick)", filtering
  out renames and deactivations so the counts mean something.
- Lets you **tag** accounts (favorite, watchlist, want-remove, to-follow, star,
  deactivated, unavailable, and more) and attach free-text notes.
- Computes **cumulative analyses** across all history — everyone who ever
  unfollowed you, one-sided follows, follow-back wait-time distributions,
  request→mutual conversion — that don't reset on Instagram's rolling windows.
- Is **local-first by construction**: the server binds to your LAN so your
  phone can reach it, makes zero outbound requests, and stores everything in a
  single SQLite file you own.

The whole thing is one Python process serving a web UI plus an API that a
Chrome extension talks to.

---

## 2. Tech stack

| Layer | Tech | Notes |
|---|---|---|
| **Server** | Python 3.10+, FastAPI, SQLite (WAL) | One `server.py` of route + cache logic plus focused helper modules. WAL mode because the server and the extension can hit the DB concurrently. |
| **Middleware** | brotli-asgi, GZip, CORS | The full Lists payload is multi-MB raw; brotli + a `minimal=1` row-trimming mode drop it to tens of KB on the wire. |
| **Cache** | Per-snapshot-version compute cache + bounded LRUs + disk-persisted SWR pickle.gz | See §4.1. |
| **Web client** | Vanilla JS + CSS, no framework, no build step | Single-page, hash-routed, `<script src=app.js?v=N>` cache-buster. A separate `/m` view is tuned for phones. |
| **Extension** | Manifest V3, vanilla JS | Overlays your local history onto live profile pages and automates the Meta export wizard. |

No frontend framework and no CSS framework — deliberate. The UI is small
enough that vanilla DOM with a few render helpers iterates faster than the
toolchain tax, and the whole thing stays a zero-build static bundle.

---

## 3. Data model

A single SQLite database. Two families of tables: immutable snapshot history,
and mutable per-account overlay state.

### 3.1 Snapshot-membership tables (one row per username per snapshot)

- `snapshots(id, label, taken_at, created_at, content_hash, source_*)` — one
  row per ingested export
- `followers(snapshot_id, username, profile_url, export_timestamp)`
- `following(...)`, `pending_follow_requests(...)`,
  `recent_follow_requests(...)`, `recently_unfollowed(...)`,
  `incoming_follow_requests(...)`

These are append-only history. `export_timestamp` is Instagram's own per-row
timestamp — the actual second the follow/request happened — which powers the
precise wait-time math. A `content_hash` per snapshot makes re-importing the
same export a no-op, and a newer schema version back-fills columns that didn't
exist when an old snapshot was first imported.

### 3.2 Overlay tables (one row per username, mutable)

- `profile_tags(username, <flag>, <flag>_added_at, notes, profile_url,
  updated_at)` — the tag flags and saved note. Each flag column is added by an
  idempotent `ALTER TABLE` migration in `db.py` on boot, so the schema
  self-heals across versions.
- `profile_observations(username, observed_at, display_name, bio,
  follower_count, following_count, verified, is_private, follow_button_state,
  ...)` — facts the extension scraped from your most recent visit to a profile.
  These also drive **extension bridging**: when `/api/home` and `/api/lists`
  compute "active followers/following", they union the latest snapshot's
  membership with derived sets from fresh observation rows (someone observed
  as `follow_button_state = "following"` counts as followed even before the
  next export ingests). Observations are the single source of that truth — no
  separate confirmation tables.
- `aliases` — the username→username chain when a handle gets renamed.

### 3.3 Lifecycle

- `audit_log(ts, op, summary, details_json)` — one row per major operation
  (import, reset, scan, delete).
- A small in-memory ring of recent cross-device lookups powers a live "opened
  on your phone" card on the desktop home page; it's intentionally not
  persisted (a last-N log isn't worth the schema).

---

## 4. Server architecture

### 4.1 Cache layers

Three layers, cheapest first:

1. **Lookup hot map** — a ~30-second overlay cache for `/api/lookup`. The same
   username re-requested inside the window skips even the version check.
2. **`_cached(key, fn, deps=...)`** — a per-snapshot-version compute cache.
   It's invalidated when `_snapshot_version` (bumped by ingest) or
   `_tag_version` (bumped by any tag/note write) changes. Each entry *declares*
   which versions it depends on (`_DEPS_SNAPSHOT_ONLY`, `_DEPS_TAGS_ONLY`,
   `_DEPS_BOTH`), so a tag edit doesn't blow away snapshot-only derivations and
   vice-versa. This is the biggest single performance lever — the heavy
   full-history scans that power the home screen compute once per snapshot
   version and are then served from memory.
3. **Disk-persisted SWR layer** — a `pickle.gz` of computed payloads. A client
   gets the stale value immediately while a background recompute refreshes it,
   so a relaunch is instant even after a restart.

### 4.2 Representative endpoints

| Path | Cache deps | Purpose |
|---|---|---|
| `/api/home` | both versions | Summary counts, alerts feed, tag-bucket counts |
| `/api/lists?kind=X&minimal=N` | both versions | Single-bucket drill-down; `minimal=1` strips per-row fields for the phone |
| `/api/lookup?account=X` | own hot cache | Per-account history, tags, observation, privacy, current relationship, and "who acted first" |
| `/api/activity-log` | both versions | Flat chronological event feed powering the analytics tab |
| `/api/tags` / `/api/note` (POST) | bump `_tag_version` | Toggle a flag / save a note |
| `/api/profile-observation` (POST) | bumps own cache | Record an extension scrape |
| `/api/import`, `/api/scan-drive` (POST) | bump `_snapshot_version` | Ingest path |

### 4.3 Ingest pipeline

`ingest.py` discovers the relevant JSON files at any nesting depth inside the
export, in this order of importance:

```
followers_*.json              ← critical, skip snapshot if missing
following.json                ← critical, skip snapshot if missing
pending_follow_requests.json  ← secondary
recent_follow_requests.json   ← secondary
recently_unfollowed_profiles.json  ← secondary
follow_requests_you*received.json  ← secondary (the apostrophe varies)
```

The pipeline is defensive because a corrupt import would poison every future
diff:

- **Critical-file guard** — if a critical file is missing *and* the list would
  be empty, the snapshot is skipped whole rather than half-imported.
- **Placeholder-collapse guard** — a suspiciously-empty export that would look
  like "everyone unfollowed you at once" is compared against its chronological
  predecessor and rejected.
- **Content-hash dedup + back-fill** — re-importing an identical export is a
  no-op; re-importing an old export under a newer schema back-fills the new
  columns.
- **Chronological insertion** — snapshots sort by the export's own timestamp,
  so dropping in a six-month-old export tomorrow slots it into the right place
  on the timeline without breaking adjacent diffs.

---

## 5. Web client

A single-page app, hash-routed, no build step.

- **Home** — import drop-zone, latest-snapshot summary, an alerts feed (who
  came/went/was silently removed since last snapshot), and tag-bucket cards.
- **Lists** — a pill bar (mutuals, one-sided follows, pending, incoming
  requests, ever-unfollowed-you, plus tag buckets) with **intersection and
  exclusion** set-ops: cmd-click intersects two lists, alt-click subtracts one.
- **Check** — the `/api/lookup` UI: paste usernames or profile links to see
  which you already follow/requested and which are net-new.
- **History** — a multi-series time chart (followers / following / mutuals /
  pending / unfollowers) with drag-to-zoom and a per-snapshot activity log.

Conventions worth noting: render functions are top-level (hoisted) helpers; a
handful of module globals act as a poor-man's store that a single
`invalidatePostImportCache()` clears coherently after every import; and
user-controlled state (cleared sets, sort choices) lives in `localStorage`.

---

## 6. Chrome extension (Manifest V3)

Two surfaces:

1. **Profile overlay** — a content script scrapes the profile page on visit
   (bio, counts, verified, private, and the live Follow/Following/Requested
   button state), POSTs it to `/api/profile-observation`, and overlays your
   local history right on the page — including which of you followed first.
2. **Export automation** — drives Instagram's data-export wizard so new
   exports land on a schedule. Instagram's React buttons reject synthetic
   clicks, so trusted-click dispatch via `chrome.debugger` is available — but
   it's gated behind an explicit, default-off toggle (attaching the debugger
   shows Chrome's yellow banner), so day-to-day browsing never triggers it.

Screen detection deliberately requires exact matches rather than loose
substring tests, and the automation skips its own injected UI.

---

## 7. Privacy posture

- **Local-first by default** — the server binds to the LAN so a phone on the
  same Wi-Fi can reach it; it makes no outbound requests. Nothing is sent to a
  third party.
- **Optional self-signed HTTPS** — a helper script mints a cert covering
  `localhost` + your current LAN IP so phone-side browser features work; the
  cert never leaves your machine.
- **Optional PIN gate** — a server-enforced app lock (localhost always
  bypasses; wrong tries become a self-clearing cooldown, never a permanent
  lockout).
- **Stealth screen** — a keyboard shortcut blanks the UI to a plain page; a
  passphrase typed on the blank page reveals it. A curtain for shoulder-
  surfing, explicitly not authentication.
- The database and all local artifacts are git-ignored — sharing the repo
  never ships your follower history.

---

## 8. Performance notes

The heavy work is the full-history derivations behind the home and lists
screens. The three-layer cache (§4.1) turns a cold multi-second compute into a
sub-millisecond memory hit for every request within a snapshot version, and the
`minimal=1` + brotli path cuts the lists payload from multiple MB to tens of KB
on the wire. Covering `(username, export_timestamp, snapshot_id)` indexes turn
the rename/re-engagement and privacy scans from table scans into index scans.

---

## 9. Design principles — the do-not-build list

This is a reference tool you open with a question, not a daily-engagement
surface. Deliberately out of scope:

| Not building | Why |
|---|---|
| Scores / leaderboards | Frames people as a game; optimizes for the score, not the relationships. |
| Streaks / gamification | Creates compulsion loops. This tool should be *pulled*, not pull you in. |
| Widgets / push notifications | Push data into your field of view without intention. |
| Per-person "AI insights" | Hallucinates on small samples; creepy to be the subject of. |
| Trending / "what's hot" feeds | Exactly the addictive pattern this tool is the antidote to. |

The through-line: any feature that turns this into something you check out of
habit changes what the tool *is*.

---

## 10. Known limitations

Honest open questions:

1. **Snapshot retention** — snapshots accumulate with no pruning UI; the reset
   endpoint is nuclear. A "keep last N days" affordance would be sensible.
2. **Activity log is derived, not incremental** — every refetch re-derives the
   whole feed from snapshots. Fast in practice, but linear in snapshot count;
   an event table written at ingest time would trade schema cost for speed.
3. **Some export files are intentionally unparsed** — `close_friends.json`,
   `blocked_profiles.json`, etc. are present but not ingested today.
4. **The web client is one large `app.js`** — no module system, function
   declarations at module scope. A conscious tradeoff for the zero-build setup.

---

## 11. Deliberate non-goals

Conscious choices, not oversights — not worth "fixing":

- **No frontend framework / no ORM / no Redis / no Postgres.** Direct SQLite
  with hand-tuned queries and an in-process cache is simpler and faster to
  iterate on for a single-user, single-writer tool.
- **No auth beyond the LAN + optional PIN** — the network is the boundary.
- **No CI pipeline** — a solo tool; the ingest unit tests (`pytest tests/`) are
  the safety net that matters, run locally.

---

## 12. Repo layout

```
social-climber/
├── social_climber/           ← server + web client
│   ├── server.py             ← FastAPI routes + cache logic
│   ├── ingest.py             ← export → snapshot pipeline
│   ├── queries.py            ← read-side SQL, rename + re-engagement detection
│   ├── diffs.py              ← pure snapshot-diff math
│   ├── alerts.py             ← diff/state alert computation
│   ├── tags.py               ← profile_tags helpers
│   ├── db.py                 ← schema + idempotent migrations + content hash
│   ├── applock.py            ← server-enforced PIN gate
│   └── static/               ← index.html, app.js (SPA), mobile.html, styles.css
├── extension/chrome/         ← Manifest V3 extension
├── tests/                    ← pytest ingest/backup suite
└── scripts/                  ← cert generation, DB reset, export auditing
```

The database and any local data live under a git-ignored `data/` directory and
are never committed.
