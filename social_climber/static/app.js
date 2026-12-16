"use strict";

// ---------- tiny helpers ----------

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

// Hard timeout + AbortController on every fetch so a server restart
// or transient network blip can't leave a request pending forever
// (was actually happening — kickstarting the server mid-flight left
// the browser in zombie state, ui stuck on 'loading…' indefinitely).
// Default 20s is generous for cold-cache /api/lists; everything else
// returns in <1s.
const API_TIMEOUT_MS = 20_000;

async function _fetchWithTimeout(path, init = {}, timeoutMs = API_TIMEOUT_MS) {
  const ctrl = new AbortController();
  const t = setTimeout(() => ctrl.abort(new Error("client timeout")), timeoutMs);
  try {
    return await fetch(path, { ...init, signal: ctrl.signal });
  } finally {
    clearTimeout(t);
  }
}

// Long-timeout endpoints. Reset wipes + re-imports every Drive folder
// (can take 5+ minutes for hundreds of imports). Force-rescan likewise.
// Scheduled poll-scans hit /api/scan but those use the SW with its own
// timeout, so this only matters for user-triggered reset/rescan from
// the home page.
const _LONG_TIMEOUT_PATHS = new Set([
  "/api/reset-snapshots",
  "/api/scan",
  // /api/lists does the heavy cross-snapshot cumulative compute.
  // Cold-cache hits can take 30-60s once the snapshot table grows
  // past a few thousand rows. The cached path is sub-second so this
  // long timeout only matters on the first request after a server
  // restart or a snapshot import.
  "/api/lists",
  "/api/home",
  // /api/activity-log iterates every snapshot transition to build
  // per-event rows; same cold-cache shape.
  "/api/activity-log",
]);
function _timeoutFor(path) {
  for (const p of _LONG_TIMEOUT_PATHS) {
    if (path.startsWith(p)) return 10 * 60_000;  // 10 min
  }
  return API_TIMEOUT_MS;
}

const api = {
  async get(path) {
    const r = await _fetchWithTimeout(path, undefined, _timeoutFor(path));
    if (!r.ok) {
      let msg = r.statusText;
      try { msg = (await r.json()).detail || msg; } catch (_) { /* non-JSON */ }
      throw new Error(msg);
    }
    return r.json();
  },
  async post(path, body) {
    const r = await _fetchWithTimeout(path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    }, _timeoutFor(path));
    if (!r.ok) {
      let msg = r.statusText;
      try { msg = (await r.json()).detail || msg; } catch (_) { /* non-JSON */ }
      throw new Error(msg);
    }
    return r.json();
  },
  async del(path) {
    const r = await fetch(path, { method: "DELETE" });
    if (!r.ok) throw new Error((await r.json()).detail || r.statusText);
    return r.json();
  },
  async upload(file) {
    const fd = new FormData();
    fd.append("file", file);
    const r = await fetch("/api/import", { method: "POST", body: fd });
    if (!r.ok) throw new Error((await r.json()).detail || r.statusText);
    return r.json();
  },
};

function toast(msg, ms = 2400) {
  const el = $("#toast");
  el.textContent = msg;
  el.hidden = false;
  clearTimeout(toast._t);
  toast._t = setTimeout(() => (el.hidden = true), ms);
}

function instagramUrl(username) {
  return `https://www.instagram.com/${encodeURIComponent(username)}/`;
}

/// "📱 iPhone activity" mirror card. Polls /api/recent-iphone-views
/// every 4 seconds while the Home view is the active SPA route and
/// the browser tab is in focus. Suspends when the tab is hidden /
/// the user navigates elsewhere to keep idle traffic at zero.
///
/// Tiles are rendered as buttons that open the same account modal
/// the rest of the site uses — so an iOS user can tap a profile,
/// then within seconds the Mac shows that account name and
/// the user can pull up the full Mac modal with one click.
let _iphoneMirrorPollHandle = null;
let _iphoneMirrorLastSig = "";

function _iphoneMirrorActive() {
  const onHome = (document.location.hash || "#home").startsWith("#home")
              || (document.location.hash || "") === "";
  return onHome && document.visibilityState === "visible";
}

async function refreshIphoneMirror() {
  const card = document.getElementById("iphone-mirror-card");
  const list = document.getElementById("iphone-mirror-list");
  const status = document.getElementById("iphone-mirror-status");
  if (!card || !list) return;
  try {
    const data = await api.get("/api/recent-iphone-views?limit=10");
    const views = data.views || [];
    // Signature dedup: only re-paint when the list actually changed.
    // Prevents a flicker every 4 seconds when nothing happens on
    // the phone.
    const sig = views.map(v => `${v.username}:${v.ts}`).join("|");
    if (sig === _iphoneMirrorLastSig) {
      // Update only the "X seconds ago" labels in place — those drift.
      list.querySelectorAll(".iphone-tile-ago").forEach((el) => {
        const ts = parseFloat(el.dataset.ts);
        if (Number.isFinite(ts)) el.textContent = _fmtRelativeFromUnix(ts) || "just now";
      });
      return;
    }
    _iphoneMirrorLastSig = sig;
    if (!views.length) {
      card.hidden = true;
      return;
    }
    card.hidden = false;
    if (status) status.textContent = `${views.length} recent`;
    list.innerHTML = views.map((v) => `
      <button class="iphone-tile" data-username="${escapeAttr(v.username)}" type="button" title="@${escapeAttr(v.username)}">
        <span class="iphone-tile-handle">@${escapeHtml(v.username)}</span>
        <span class="iphone-tile-ago" data-ts="${v.ts}">${escapeHtml(_fmtRelativeFromUnix(v.ts) || "just now")}</span>
      </button>
    `).join("");
    list.querySelectorAll(".iphone-tile").forEach((btn) => {
      btn.addEventListener("click", () => openAccountModal(btn.dataset.username));
    });
  } catch (e) {
    // Quietly absorb — the polling loop will retry on the next tick,
    // and a one-off 5xx during a server restart shouldn't crash the
    // home view.
  }
}

function startIphoneMirrorPolling() {
  if (_iphoneMirrorPollHandle != null) return;
  // Fire once immediately so the card populates without waiting a
  // full poll tick, then on a 4-second cadence.
  refreshIphoneMirror();
  _iphoneMirrorPollHandle = setInterval(() => {
    if (_iphoneMirrorActive()) refreshIphoneMirror();
  }, 4000);
  // Wire the Clear button once. The button lives inside the card
  // header, which is in the DOM from page load (the card itself
  // toggles hidden). Idempotent — re-entries are guarded by the
  // dataset.wired flag.
  const clearBtn = document.getElementById("iphone-mirror-clear");
  if (clearBtn && !clearBtn.dataset.wired) {
    clearBtn.dataset.wired = "1";
    clearBtn.addEventListener("click", async () => {
      clearBtn.disabled = true;
      try {
        await api.post("/api/recent-iphone-views/clear", {});
        _iphoneMirrorLastSig = "";   // force a repaint
        await refreshIphoneMirror();
      } catch (e) {
        toast(`Clear failed: ${e.message}`);
      } finally {
        clearBtn.disabled = false;
      }
    });
  }
}

function stopIphoneMirrorPolling() {
  if (_iphoneMirrorPollHandle != null) {
    clearInterval(_iphoneMirrorPollHandle);
    _iphoneMirrorPollHandle = null;
  }
}

// Pause the poll when the tab is backgrounded — saves a useless
// network hit every 4 seconds when nobody's looking, and avoids
// servers waking from idle on the user's behalf. Resumes on focus
// with an immediate fetch so the card is fresh when the tab is
// brought back.
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "visible" && _iphoneMirrorActive()) {
    refreshIphoneMirror();
  }
});

/// Render the public-follow-back card with sort chips + a wait-time
/// delta pill on every row. The original rendering only showed two
/// raw timestamps and was sorted only by "they followed you" date —
/// which buried "you followed @x recently, and they followed back
/// instantly" into the same blob as "you followed them weeks ago and
/// they finally followed back".
///
/// `entries` is the `public_followed_back` payload from
/// /api/home — each item has `username`, `ts` (they-followed-you,
/// unix seconds), `ts2` (you-followed-them, unix seconds).
function renderPublicFollowbacks(entries) {
  const card = document.getElementById("public-followback-card");
  const listEl = document.getElementById("public-followback-users");
  const countEl = document.getElementById("count-public_followed_back");
  const caption = document.getElementById("public-followback-caption");
  if (countEl) countEl.textContent = entries.length || 0;
  if (!entries.length) { if (card) card.hidden = true; return; }
  if (card) card.hidden = false;
  if (!listEl) return;

  const sort = window._publicFollowbackSort || "theirs";
  const captions = {
    theirs: "Sorted by when they followed back — newest first. The delta pill is the wait between your follow and their follow-back.",
    yours:  "Sorted by when YOU followed them — newest first. Use this to scan your recent follows and spot which ones reciprocated.",
    delta:  "Sorted by fastest reciprocation. Top entries are the ones who followed back most quickly after your follow.",
  };
  if (caption) caption.textContent = captions[sort] || captions.theirs;

  // Sort copy of the list so we don't mutate the home payload.
  const sorted = entries.slice();
  if (sort === "yours") {
    // Newest "you followed them" first; null ts2 falls to the bottom.
    sorted.sort((a, b) => (b.ts2 || 0) - (a.ts2 || 0));
  } else if (sort === "delta") {
    // Smallest delta (fastest reciprocation) first. Missing ts/ts2
    // can't compute a delta — push those to the bottom.
    const delta = (e) => {
      if (!e.ts || !e.ts2) return Infinity;
      return Math.max(0, e.ts - e.ts2);
    };
    sorted.sort((a, b) => delta(a) - delta(b));
  } else {
    // Default: newest "they followed you" first.
    sorted.sort((a, b) => (b.ts || 0) - (a.ts || 0));
  }

  listEl.innerHTML = sorted.map((entry) => {
    const u = entry.username;
    const parts = [];
    if (entry.ts)  parts.push(`they followed you ${escapeHtml(fmtDateTime(entry.ts))}`);
    if (entry.ts2) parts.push(`you followed them ${escapeHtml(fmtDateTime(entry.ts2))}`);
    const deltaHtml = renderFollowbackDelta(entry);
    const tsHtml = parts.length
      ? `<span class="muted small">${parts.join(" · ")}</span>`
      : "";
    return `<a class="notes-user" data-username="${escapeAttr(u)}" href="${escapeAttr(instagramUrl(u))}" target="_blank" rel="noopener">@${escapeHtml(u)}${deltaHtml}${tsHtml ? " " + tsHtml : ""}</a>`;
  }).join("");
  $$(".notes-user", listEl).forEach((el) =>
    el.addEventListener("click", (e) => {
      if (e.metaKey || e.ctrlKey || e.shiftKey || e.button !== 0) return;
      e.preventDefault();
      openAccountModal(el.dataset.username);
    })
  );

  // Wire (once) the sort chip row. Re-binding on every render would
  // accumulate listeners — guard with a data-attr.
  const controls = document.getElementById("public-followback-controls");
  if (controls && !controls.dataset.wired) {
    controls.dataset.wired = "1";
    $$(".chip-btn", controls).forEach((btn) =>
      btn.addEventListener("click", () => {
        window._publicFollowbackSort = btn.dataset.sort;
        $$(".chip-btn", controls).forEach((b) =>
          b.classList.toggle("chip-active", b.dataset.sort === btn.dataset.sort)
        );
        renderPublicFollowbacks(entries);
      })
    );
  }
  // Refresh the active-chip highlight every render in case the user
  // navigated away + back and the data-attr-wired guard skipped the
  // listeners block.
  if (controls) {
    $$(".chip-btn", controls).forEach((b) =>
      b.classList.toggle("chip-active", b.dataset.sort === sort)
    );
  }
}

/// Compute the wait-time pill for a single public-followback entry.
/// Returns inline HTML (empty string if either timestamp is missing
/// so older entries from before timestamps were tracked render
/// cleanly).
function renderFollowbackDelta(entry) {
  if (!entry.ts || !entry.ts2) return "";
  const deltaSec = Math.max(0, entry.ts - entry.ts2);
  let label;
  // Tier the pill by the kind of wait so colour-coding tracks
  // "instant / same-day / multi-day / week+".
  let cls;
  if (deltaSec < 60 * 60) {
    label = deltaSec < 60 ? "instant" : `${Math.round(deltaSec / 60)}m wait`;
    cls = "delta-fast";
  } else if (deltaSec < 24 * 3600) {
    label = `${Math.round(deltaSec / 3600)}h wait`;
    cls = "delta-fast";
  } else if (deltaSec < 7 * 86400) {
    label = `${Math.round(deltaSec / 86400)}d wait`;
    cls = "delta-medium";
  } else {
    label = `${Math.round(deltaSec / 86400)}d wait`;
    cls = "delta-slow";
  }
  return ` <span class="followback-delta ${cls}">${escapeHtml(label)}</span>`;
}

/// Distribution + percentile analysis of how long public accounts
/// took to reciprocate. Renders into the #followback-wait container
/// in the Activity view.
///
/// Why this exists: the user asked "how long should I wait before
/// unfollowing public accounts that haven't reciprocated?" The
/// answer depends on their own data — if 90% of public follow-backs
/// happen within 5 days, then waiting 14 days is wasted patience;
/// if some legitimate ones take 3 weeks, unfollowing at 7 days is
/// premature. This card lets them set the threshold by inspection.
function renderFollowbackWaitStats() {
  const wrap = document.getElementById("followback-wait");
  if (!wrap) return;
  const entries = (window._publicFollowbacks || [])
    .filter(e => e && e.ts && e.ts2 && e.ts >= e.ts2);
  if (!entries.length) {
    wrap.innerHTML = `<div class="muted">No public follow-back history yet — once at least one public account follows you back, this card populates.</div>`;
    window._publicWaitRecommendation = null;
    return;
  }
  // Compute waits (in seconds). Skip "they-followed-first" cases
  // (ts < ts2) — those would distort a "how long to wait" answer.
  const waits = entries.map(e => ({
    username: e.username,
    sec: e.ts - e.ts2,
    yourFollow: e.ts2,
    theirFollow: e.ts,
  })).sort((a, b) => a.sec - b.sec);
  const rec = renderWaitStatsInto(wrap, waits, {
    sampleLabel: "public follow-backs",
    recCopy: "Unfollowing public accounts that haven't reciprocated after",
  });
  // Stash the recommended threshold (seconds) so the Past-threshold
  // card downstream can filter to "your follow > X days ago".
  window._publicWaitRecommendation = rec;
}

/// Private-account version. Mines `_activityData` to pair, per user,
/// the earliest `you_requested` (you sent the follow request) event
/// with the earliest subsequent `new_follower` (they followed back)
/// event. Wait time = follower - request.
///
/// Why activity-log instead of /api/home: home only ships per-user
/// timestamps for *non*-reciprocating private accounts in
/// `private_accepted_no_follow_back`. The ones who DID follow back
/// are just regular mutuals and aren't broken out by privacy there
/// — the activity log is the cleanest existing source for the pair.
function renderPrivateFollowbackWaitStats() {
  const wrap = document.getElementById("private-wait");
  if (!wrap) return;
  if (!window._activityData && (!_activityData || !_activityData.length)) {
    wrap.innerHTML = `<div class="muted">Activity log not loaded yet.</div>`;
    return;
  }
  const events = (typeof _activityData !== "undefined" && _activityData) || window._activityData || [];
  // Per-username: track earliest you_requested + earliest new_follower
  // event timestamps. Iterate once for O(events) cost.
  const reqTs = new Map();
  const newTs = new Map();
  for (const e of events) {
    if (!e || !e.username) continue;
    const u = e.username;
    const ts = Math.floor(Date.parse(e.timestamp || "") / 1000);
    if (!Number.isFinite(ts)) continue;
    if (e.kind === "you_requested") {
      if (!reqTs.has(u) || ts < reqTs.get(u)) reqTs.set(u, ts);
    } else if (e.kind === "new_follower") {
      if (!newTs.has(u) || ts < newTs.get(u)) newTs.set(u, ts);
    }
  }
  const waits = [];
  for (const [u, rTs] of reqTs) {
    const fTs = newTs.get(u);
    // Both events must exist AND follow-back must happen after the
    // request — otherwise we're pairing unrelated events (e.g.
    // they followed you long before you sent a request — public
    // account, not the cohort we want).
    if (!fTs || fTs < rTs) continue;
    waits.push({
      username: u,
      sec: fTs - rTs,
      yourFollow: rTs,
      theirFollow: fTs,
    });
  }
  if (!waits.length) {
    wrap.innerHTML = `<div class="muted">No private follow-back cycles yet — once a private account you requested both accepts and follows you back, this card populates.</div>`;
    return;
  }
  waits.sort((a, b) => a.sec - b.sec);
  renderWaitStatsInto(wrap, waits, {
    sampleLabel: "private follow-back cycles",
    recCopy: "After this threshold, withdrawing a pending request to a private account would only cost the slowest 10% of",
    fastLabel: "fastest you-requested → they-followed-back cycle",
    slowLabel: "slowest you-requested → they-followed-back cycle",
  });
}

/// Shared rendering for both the public and private wait-stats cards.
/// `waits` is the sorted-ascending list of {username, sec, yourFollow,
/// theirFollow}. Returns the seconds threshold (90th percentile rounded
/// up to a whole day) so callers can stash it for downstream cards.
function renderWaitStatsInto(wrap, waits, opts) {
  const seconds = waits.map(w => w.sec);
  const n = seconds.length;
  const sum = seconds.reduce((s, v) => s + v, 0);
  const mean = sum / n;
  const pct = (p) => {
    const idx = (n - 1) * p;
    const lo = Math.floor(idx), hi = Math.ceil(idx);
    if (lo === hi) return seconds[lo];
    return seconds[lo] + (seconds[hi] - seconds[lo]) * (idx - lo);
  };
  const p50 = pct(0.50);
  const p75 = pct(0.75);
  const p90 = pct(0.90);
  const p95 = pct(0.95);
  const maxWait = seconds[seconds.length - 1];
  const buckets = [
    { label: "Under 1 hour",   max: 3600,             tier: "fast" },
    { label: "1–24 hours",     max: 86400,            tier: "fast" },
    { label: "1–3 days",       max: 3 * 86400,        tier: "medium" },
    { label: "3–7 days",       max: 7 * 86400,        tier: "medium" },
    { label: "1–2 weeks",      max: 14 * 86400,       tier: "slow" },
    { label: "2–4 weeks",      max: 28 * 86400,       tier: "slow" },
    { label: "4+ weeks",       max: Infinity,         tier: "slow" },
  ];
  const counts = new Array(buckets.length).fill(0);
  for (const sec of seconds) {
    for (let i = 0; i < buckets.length; i++) {
      if (sec < buckets[i].max) { counts[i] += 1; break; }
    }
  }
  const maxCount = Math.max(1, ...counts);
  const slowest = waits.slice(-5).reverse();
  const fastest = waits.slice(0, 5);
  const recDays = Math.max(1, Math.ceil(p90 / 86400));
  const recSeconds = recDays * 86400;

  wrap.innerHTML = `
    <div class="followback-wait-rec">
      <div class="rec-headline">
        <span class="rec-emoji">⏱</span>
        <div class="rec-text">
          <div class="rec-line">
            <strong>${recDays} day${recDays === 1 ? "" : "s"}</strong>
            covers <strong>90%</strong> of your ${escapeHtml(opts.sampleLabel)}.
          </div>
          <div class="muted small">
            ${escapeHtml(opts.recCopy)} ~${recDays} day${recDays === 1 ? "" : "s"} would only cost the slowest ~10% of ${escapeHtml(opts.sampleLabel)}.
            Sample size: <strong>${n.toLocaleString()}</strong>.
          </div>
        </div>
      </div>
    </div>
    <div class="followback-wait-grid">
      <div class="followback-wait-card">
        <div class="stats-card-h">Distribution</div>
        ${buckets.map((b, i) => {
          const c = counts[i];
          const pctOfTotal = (c / n) * 100;
          const barW = (c / maxCount) * 100;
          return `
            <div class="dist-row">
              <span class="dist-label">${escapeHtml(b.label)}</span>
              <div class="dist-bar-wrap">
                <div class="dist-bar dist-${b.tier}" style="width:${barW.toFixed(1)}%"></div>
              </div>
              <span class="dist-count">${c}</span>
              <span class="dist-pct muted small">${pctOfTotal.toFixed(0)}%</span>
            </div>
          `;
        }).join("")}
      </div>
      <div class="followback-wait-card">
        <div class="stats-card-h">Percentiles</div>
        <div class="stats-row"><span>Median (50%)</span><strong>${fmtWait(p50)}</strong></div>
        <div class="stats-row"><span>75th percentile</span><strong>${fmtWait(p75)}</strong></div>
        <div class="stats-row stats-row-emph"><span>90th percentile</span><strong>${fmtWait(p90)}</strong></div>
        <div class="stats-row"><span>95th percentile</span><strong>${fmtWait(p95)}</strong></div>
        <div class="stats-row"><span>Slowest seen</span><strong>${fmtWait(maxWait)}</strong></div>
        <div class="stats-row"><span>Mean (average)</span><strong>${fmtWait(mean)}</strong></div>
      </div>
      <div class="followback-wait-card">
        <div class="stats-card-h">⏳ Slowest 5</div>
        ${slowest.map(w => `
          <div class="example-row">
            <a class="notes-user" data-username="${escapeAttr(w.username)}" href="${escapeAttr(instagramUrl(w.username))}" target="_blank" rel="noopener">@${escapeHtml(w.username)}</a>
            <span class="followback-delta delta-slow">${escapeHtml(fmtWait(w.sec))}</span>
            <span class="muted small">followed back ${escapeHtml(fmtDateTime(w.theirFollow))}</span>
          </div>
        `).join("")}
      </div>
      <div class="followback-wait-card">
        <div class="stats-card-h">⚡ Fastest 5</div>
        ${fastest.map(w => `
          <div class="example-row">
            <a class="notes-user" data-username="${escapeAttr(w.username)}" href="${escapeAttr(instagramUrl(w.username))}" target="_blank" rel="noopener">@${escapeHtml(w.username)}</a>
            <span class="followback-delta delta-fast">${escapeHtml(fmtWait(w.sec))}</span>
            <span class="muted small">followed back ${escapeHtml(fmtDateTime(w.theirFollow))}</span>
          </div>
        `).join("")}
      </div>
    </div>
  `;
  $$(".notes-user", wrap).forEach((el) =>
    el.addEventListener("click", (e) => {
      if (e.metaKey || e.ctrlKey || e.shiftKey || e.button !== 0) return;
      e.preventDefault();
      openAccountModal(el.dataset.username);
    })
  );
  return { recSeconds, recDays, sampleSize: n };
}

/// Past-threshold actionable cleanup list. Pulls the public accounts
/// you follow who haven't followed you back, filters to those where
/// (now - yourFollowTs) > the 90th-percentile recommendation, sorts
/// oldest-follow first (you waited the longest on these), and renders
/// each with a one-tap "↗ Instagram" link so the user can unfollow
/// without bouncing through the profile sheet.
///
/// Data source: /api/lists?kind=not_following_you_back fetched on
/// demand; cached in `window._notFollowingBack` so re-renders are
/// instant. The "Refresh" button in the card header bypasses the
/// cache and re-fetches.
const _PAST_THRESHOLD_CLEARED_KEY = "past_threshold_cleared_v1";

/// localStorage-backed set of usernames the user has marked as
/// "cleaned" from the past-threshold list. Survives reloads so a
/// grind-through-the-list cleanup session feels like progress
/// instead of resetting every visit. Cleared automatically when
/// the account stops being non-reciprocating (we no longer see them
/// in the rows) — see [[renderPastThresholdList]].
function _loadClearedSet() {
  try {
    const raw = localStorage.getItem(_PAST_THRESHOLD_CLEARED_KEY);
    if (!raw) return new Set();
    return new Set(JSON.parse(raw));
  } catch { return new Set(); }
}
function _saveClearedSet(s) {
  try {
    localStorage.setItem(_PAST_THRESHOLD_CLEARED_KEY, JSON.stringify([...s]));
  } catch { /* QuotaExceeded etc — silent fallback, in-memory only */ }
}

async function renderPastThresholdList(force = false) {
  const wrap = document.getElementById("past-threshold");
  if (!wrap) return;
  const rec = window._publicWaitRecommendation;
  if (!rec) {
    wrap.innerHTML = `<div class="muted">Waiting for the public-wait card to compute a threshold…</div>`;
    return;
  }
  wrap.innerHTML = `<div class="muted">Loading not-following-you-back list…</div>`;
  let rows;
  try {
    if (force || !window._notFollowingBack) {
      const resp = await api.get("/api/lists?kind=not_following_you_back&minimal=1");
      window._notFollowingBack = (resp.sections && resp.sections.not_following_you_back) || [];
    }
    rows = window._notFollowingBack;
  } catch (e) {
    wrap.innerHTML = `<div class="err">Couldn't load: ${escapeHtml(e.message)}</div>`;
    return;
  }

  const nowSec = Math.floor(Date.now() / 1000);
  const followTs = (r) => r.following_ts || r.followingTs || r.ts || r.follow_ts || null;
  const isPrivate = (r) => (r.privacy === "likely_private") || (r.is_private === true);
  const overdue = rows
    .filter(r => !isPrivate(r))
    .map(r => ({ ...r, _followTs: followTs(r) }))
    .filter(r => r._followTs && (nowSec - r._followTs) > rec.recSeconds)
    .sort((a, b) => (a._followTs || 0) - (b._followTs || 0));

  // Cleared-set hygiene: drop usernames the user marked cleaned but
  // who are no longer in the overdue set (they followed back, you
  // unfollowed, account vanished, etc.). Otherwise the cleared set
  // would grow unbounded.
  const cleared = _loadClearedSet();
  const overdueNames = new Set(overdue.map(r => r.username));
  let prunedAny = false;
  for (const u of [...cleared]) {
    if (!overdueNames.has(u)) { cleared.delete(u); prunedAny = true; }
  }
  if (prunedAny) _saveClearedSet(cleared);

  const visible = overdue.filter(r => !cleared.has(r.username));
  if (!overdue.length) {
    wrap.innerHTML = `<div class="muted">🎉 No public accounts past your ${rec.recDays}-day threshold. (Of ${rows.length} non-reciprocating accounts, none are public + overdue.)</div>`;
    return;
  }
  wrap.innerHTML = `
    <div class="muted small" style="margin-bottom:8px;">
      ${visible.length.toLocaleString()} public account${visible.length === 1 ? "" : "s"} past your <strong>${rec.recDays}-day</strong> threshold, oldest follow first.
      ${cleared.size ? ` <a href="#" id="past-threshold-undo-all">↩ Restore ${cleared.size.toLocaleString()} cleaned</a>` : ""}
    </div>
    <div class="past-threshold-list">
      ${visible.slice(0, 250).map(r => {
        const wait = nowSec - r._followTs;
        return `
          <div class="past-threshold-row" data-username="${escapeAttr(r.username)}">
            <a class="notes-user" data-username="${escapeAttr(r.username)}" href="#">@${escapeHtml(r.username)}</a>
            <span class="followback-delta delta-slow">${escapeHtml(fmtWait(wait))} since follow</span>
            <span class="muted small">you followed ${escapeHtml(fmtDateTime(r._followTs))}</span>
            <a class="past-threshold-open" href="${escapeAttr(instagramUrl(r.username))}" target="_blank" rel="noopener" title="Open Instagram in a new tab">↗</a>
            <button class="past-threshold-clear" data-username="${escapeAttr(r.username)}" title="Mark as cleaned — hides this row across reloads until the account stops being overdue">✓</button>
          </div>
        `;
      }).join("")}
    </div>
    ${visible.length > 250 ? `<div class="muted small" style="margin-top:6px;">Showing first 250 of ${visible.length.toLocaleString()}.</div>` : ""}
  `;
  $$(".notes-user", wrap).forEach((el) =>
    el.addEventListener("click", (e) => {
      e.preventDefault();
      openAccountModal(el.dataset.username);
    })
  );
  // Wire the per-row "✓ mark cleaned" button. Optimistically removes
  // the row + persists. No undo for the single-row action — the
  // header offers a bulk "Restore N cleaned" instead, which is the
  // recovery path that matters in practice.
  $$(".past-threshold-clear", wrap).forEach((btn) =>
    btn.addEventListener("click", (e) => {
      e.preventDefault();
      const u = btn.dataset.username;
      const c = _loadClearedSet();
      c.add(u);
      _saveClearedSet(c);
      // Remove the row from the DOM right away — re-rendering the
      // whole card would flicker on a long list.
      btn.closest(".past-threshold-row")?.remove();
    })
  );
  const undoAll = document.getElementById("past-threshold-undo-all");
  if (undoAll) {
    undoAll.addEventListener("click", (e) => {
      e.preventDefault();
      _saveClearedSet(new Set());
      renderPastThresholdList(false);
    });
  }
}

/// Best-time-to-follow analytics. For each `you_followed` event in
/// the activity log, check whether the same username later fired a
/// `new_follower` event — that's a successful follow-back. Bucket by
/// the hour-of-day and day-of-week of YOUR follow event, in the
/// user's local timezone (Date#getHours respects browser locale).
///
/// Min-sample guard: hours/days with <5 attempts render dimmed so a
/// 100% rate on N=1 doesn't seduce the user into following only at
/// 3am Tuesday.
function renderBestTimeToFollow() {
  const wrap = document.getElementById("best-time");
  if (!wrap) return;
  const events = (typeof _activityData !== "undefined" && _activityData) || [];
  if (!events.length) {
    wrap.innerHTML = `<div class="muted">Activity log not loaded yet.</div>`;
    return;
  }
  // Per-username: collect every you_followed timestamp and every
  // new_follower timestamp. A follow attempt counts as "converted"
  // if any new_follower event for that username happens at or after
  // the you_followed event (re-follows after a break still count as
  // a fresh conversion attempt because the user could have given up
  // and refollowed; we want the best-time view of attempts that
  // ultimately reciprocated).
  const followedByUser = new Map();   // username -> [ts, ts, ...]
  const followerByUser = new Map();
  for (const e of events) {
    if (!e || !e.username) continue;
    const ts = Math.floor(Date.parse(e.timestamp || "") / 1000);
    if (!Number.isFinite(ts)) continue;
    if (e.kind === "you_followed") {
      if (!followedByUser.has(e.username)) followedByUser.set(e.username, []);
      followedByUser.get(e.username).push(ts);
    } else if (e.kind === "new_follower") {
      if (!followerByUser.has(e.username)) followerByUser.set(e.username, []);
      followerByUser.get(e.username).push(ts);
    }
  }
  // For every you_followed event, determine whether ANY new_follower
  // event for the same user happens later.
  const hourAttempts = new Array(24).fill(0);
  const hourSuccesses = new Array(24).fill(0);
  const dowAttempts = new Array(7).fill(0);    // 0 = Sunday
  const dowSuccesses = new Array(7).fill(0);
  let totalAttempts = 0, totalSuccesses = 0;
  for (const [u, attemptTs] of followedByUser) {
    const followBacks = followerByUser.get(u) || [];
    for (const t of attemptTs) {
      const d = new Date(t * 1000);
      const h = d.getHours();
      const dow = d.getDay();
      hourAttempts[h] += 1;
      dowAttempts[dow] += 1;
      totalAttempts += 1;
      // A success is ANY new_follower event timestamped >= this attempt.
      const success = followBacks.some(ft => ft >= t);
      if (success) {
        hourSuccesses[h] += 1;
        dowSuccesses[dow] += 1;
        totalSuccesses += 1;
      }
    }
  }
  if (!totalAttempts) {
    wrap.innerHTML = `<div class="muted">No you_followed events in your activity log yet. Once you've followed a few accounts, this card populates.</div>`;
    return;
  }
  const baselineRate = totalSuccesses / totalAttempts;

  // Cell renderer: bar height scaled to the maximum rate across the
  // axis, but capped so low-sample cells don't visually disappear.
  // `dim` (low sample) cells render at 0.35 opacity.
  const renderBars = (attempts, successes, labelFn) => {
    const rates = attempts.map((a, i) => a > 0 ? successes[i] / a : 0);
    const maxRate = Math.max(0.01, ...rates);
    return attempts.map((a, i) => {
      const rate = rates[i];
      const dim = a < 5;
      const barH = Math.round((rate / maxRate) * 60);
      const ratePct = a > 0 ? `${Math.round(rate * 100)}%` : "—";
      const tier = rate >= baselineRate * 1.15 ? "fast"
                 : rate <= baselineRate * 0.7  ? "slow"
                 : "medium";
      return `
        <div class="best-time-col${dim ? " best-time-dim" : ""}"
             title="${escapeAttr(labelFn(i))}: ${ratePct} follow-back rate · ${a} attempts, ${successes[i]} reciprocated">
          <div class="best-time-bar-wrap">
            <div class="best-time-bar dist-${tier}" style="height:${Math.max(2, barH)}px"></div>
          </div>
          <div class="best-time-rate">${escapeHtml(ratePct)}</div>
          <div class="best-time-label">${escapeHtml(labelFn(i))}</div>
          <div class="best-time-n muted small">n=${a}</div>
        </div>
      `;
    }).join("");
  };

  const hourLabel = (h) => {
    if (h === 0) return "12a";
    if (h < 12) return `${h}a`;
    if (h === 12) return "12p";
    return `${h - 12}p`;
  };
  const dowLabel = (d) => ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"][d];

  wrap.innerHTML = `
    <div class="followback-wait-rec">
      <div class="rec-headline">
        <span class="rec-emoji">🎯</span>
        <div class="rec-text">
          <div class="rec-line">
            Baseline follow-back rate: <strong>${(baselineRate * 100).toFixed(1)}%</strong>
            across <strong>${totalAttempts.toLocaleString()}</strong> attempts.
          </div>
          <div class="muted small">
            Greener bars = above-baseline conversion. Dim bars = fewer than 5 attempts — rate isn't trustworthy yet.
          </div>
        </div>
      </div>
    </div>
    <div class="followback-wait-grid">
      <div class="followback-wait-card best-time-wide">
        <div class="stats-card-h">Hour of day</div>
        <div class="best-time-row">
          ${renderBars(hourAttempts, hourSuccesses, hourLabel)}
        </div>
      </div>
      <div class="followback-wait-card best-time-wide">
        <div class="stats-card-h">Day of week</div>
        <div class="best-time-row">
          ${renderBars(dowAttempts, dowSuccesses, dowLabel)}
        </div>
      </div>
    </div>
  `;
}

/// Mutual longevity stats — mines the activity log for "you_followed
/// or new_follower → then later unfollow event" sequences and reports
/// the lifespan distribution.
///
/// Buckets the lifespans by who broke the mutual:
///   - "they-broke" → unfollowed_you / removed_you fired after both
///     sides had aligned
///   - "you-broke"  → you_unfollowed fired after alignment
///
/// Skips relationships that started before our snapshot history
/// began (we can't see the start, so the lifespan would be a
/// lower-bound only and would distort the average).
function renderMutualLongevity() {
  const wrap = document.getElementById("mutual-longevity");
  if (!wrap) return;
  const events = (typeof _activityData !== "undefined" && _activityData) || [];
  if (!events.length) {
    wrap.innerHTML = `<div class="muted">Activity log not loaded yet.</div>`;
    return;
  }
  // Per-username chronological event list. Activity log is already
  // sorted newest-first; reverse to oldest-first for state-machine
  // walking. Sort by parsed ts in case of mixed orders.
  const byUser = new Map();
  for (const e of events) {
    if (!e || !e.username) continue;
    const ts = Math.floor(Date.parse(e.timestamp || "") / 1000);
    if (!Number.isFinite(ts)) continue;
    if (!byUser.has(e.username)) byUser.set(e.username, []);
    byUser.get(e.username).push({ kind: e.kind, ts });
  }
  // Each user → walk events oldest-first; track whether mutual is
  // currently active. When breakage happens, record the lifespan.
  const lifespans = [];   // { username, sec, who: "you" | "them" }
  for (const [u, list] of byUser) {
    list.sort((a, b) => a.ts - b.ts);
    let alignedSince = null;     // ts when both sides last aligned
    let theyFollow = false;
    let youFollow = false;
    for (const ev of list) {
      switch (ev.kind) {
        case "new_follower":     theyFollow = true; break;
        case "unfollowed_you":
        case "removed_you":
          if (alignedSince && youFollow && theyFollow) {
            lifespans.push({ username: u, sec: ev.ts - alignedSince, who: "them", endTs: ev.ts });
          }
          theyFollow = false;
          alignedSince = null;
          break;
        case "you_followed":     youFollow = true; break;
        case "you_unfollowed":
          if (alignedSince && youFollow && theyFollow) {
            lifespans.push({ username: u, sec: ev.ts - alignedSince, who: "you", endTs: ev.ts });
          }
          youFollow = false;
          alignedSince = null;
          break;
      }
      // Mutual transition detected — record the start moment.
      if (alignedSince == null && youFollow && theyFollow) {
        alignedSince = ev.ts;
      }
    }
  }
  if (!lifespans.length) {
    wrap.innerHTML = `<div class="muted">No mutual-end events in your activity log yet — once a mutual breaks (you unfollow them, or they unfollow you), this card populates.</div>`;
    return;
  }
  const them = lifespans.filter(l => l.who === "them").map(l => l.sec).sort((a, b) => a - b);
  const you = lifespans.filter(l => l.who === "you").map(l => l.sec).sort((a, b) => a - b);
  const median = (arr) => {
    if (!arr.length) return null;
    const m = Math.floor(arr.length / 2);
    return arr.length % 2 ? arr[m] : (arr[m - 1] + arr[m]) / 2;
  };
  const mean = (arr) => arr.length ? arr.reduce((s, v) => s + v, 0) / arr.length : null;
  const stat = (arr) => ({
    n: arr.length,
    median: median(arr),
    mean: mean(arr),
    max: arr[arr.length - 1] || 0,
    min: arr[0] || 0,
  });
  const themStat = stat(them);
  const youStat = stat(you);

  // Top 5 longest-lived mutuals on each side. Sorted desc by sec.
  const topLongest = lifespans.slice().sort((a, b) => b.sec - a.sec).slice(0, 5);
  // Top 5 shortest-lived mutuals (quickest breakages — often
  // follow-then-immediate-unfollow growth-hack patterns).
  const topShortest = lifespans.slice().sort((a, b) => a.sec - b.sec).slice(0, 5);

  wrap.innerHTML = `
    <div class="followback-wait-grid">
      <div class="followback-wait-card">
        <div class="stats-card-h">📊 By who broke it</div>
        <div class="stats-row"><span>They unfollowed you</span><strong>${themStat.n.toLocaleString()}</strong></div>
        <div class="stats-row"><span>You unfollowed them</span><strong>${youStat.n.toLocaleString()}</strong></div>
        <div class="stats-row stats-row-emph"><span>Total broken mutuals</span><strong>${lifespans.length.toLocaleString()}</strong></div>
      </div>
      <div class="followback-wait-card">
        <div class="stats-card-h">⏳ When THEY break it</div>
        <div class="stats-row"><span>Median lifespan</span><strong>${fmtWait(themStat.median)}</strong></div>
        <div class="stats-row"><span>Mean lifespan</span><strong>${fmtWait(themStat.mean)}</strong></div>
        <div class="stats-row"><span>Longest</span><strong>${fmtWait(themStat.max)}</strong></div>
        <div class="stats-row"><span>Shortest</span><strong>${fmtWait(themStat.min)}</strong></div>
      </div>
      <div class="followback-wait-card">
        <div class="stats-card-h">⏳ When YOU break it</div>
        <div class="stats-row"><span>Median lifespan</span><strong>${fmtWait(youStat.median)}</strong></div>
        <div class="stats-row"><span>Mean lifespan</span><strong>${fmtWait(youStat.mean)}</strong></div>
        <div class="stats-row"><span>Longest</span><strong>${fmtWait(youStat.max)}</strong></div>
        <div class="stats-row"><span>Shortest</span><strong>${fmtWait(youStat.min)}</strong></div>
      </div>
      <div class="followback-wait-card">
        <div class="stats-card-h">🏆 Longest-lived mutuals that ended</div>
        ${topLongest.map(l => `
          <div class="example-row">
            <a class="notes-user" data-username="${escapeAttr(l.username)}" href="${escapeAttr(instagramUrl(l.username))}" target="_blank" rel="noopener">@${escapeHtml(l.username)}</a>
            <span class="followback-delta delta-medium">${escapeHtml(fmtWait(l.sec))}</span>
            <span class="muted small">${l.who === "them" ? "they unfollowed" : "you unfollowed"} ${escapeHtml(fmtDateTime(l.endTs))}</span>
          </div>
        `).join("")}
      </div>
      <div class="followback-wait-card">
        <div class="stats-card-h">💨 Quickest breakages</div>
        ${topShortest.map(l => `
          <div class="example-row">
            <a class="notes-user" data-username="${escapeAttr(l.username)}" href="${escapeAttr(instagramUrl(l.username))}" target="_blank" rel="noopener">@${escapeHtml(l.username)}</a>
            <span class="followback-delta delta-fast">${escapeHtml(fmtWait(l.sec))}</span>
            <span class="muted small">${l.who === "them" ? "they unfollowed" : "you unfollowed"} ${escapeHtml(fmtDateTime(l.endTs))}</span>
          </div>
        `).join("")}
      </div>
    </div>
  `;
  $$(".notes-user", wrap).forEach((el) =>
    el.addEventListener("click", (e) => {
      if (e.metaKey || e.ctrlKey || e.shiftKey || e.button !== 0) return;
      e.preventDefault();
      openAccountModal(el.dataset.username);
    })
  );
}

/// Format a wait duration (seconds) in human form. Mirrors
/// renderFollowbackDelta's labels but for arbitrary durations rather
/// than just per-entry deltas.
function fmtWait(sec) {
  if (sec == null || !Number.isFinite(sec)) return "—";
  if (sec < 60) return "instant";
  if (sec < 3600) return `${Math.round(sec / 60)} min`;
  if (sec < 86400) return `${Math.round(sec / 3600)} h`;
  const days = sec / 86400;
  if (days < 7) return `${days.toFixed(days < 2 ? 1 : 0)} d`;
  return `${Math.round(days)} d`;
}

/// Renders a small green banner above the Alerts feed showing the
/// single most-recent public follow-back, so the user notices the
/// event without scrolling the dedicated section. Hides itself if
/// there are no entries or if no entry has a `ts` we can show.
function renderLatestFollowbackBanner(entries) {
  const slot = document.getElementById("latest-followback-slot");
  if (!slot) return;
  if (!entries.length) { slot.innerHTML = ""; return; }
  // Latest by "they followed you" — the event we're announcing.
  const latest = entries.slice().sort((a, b) => (b.ts || 0) - (a.ts || 0))[0];
  if (!latest || !latest.ts) { slot.innerHTML = ""; return; }
  const u = latest.username;
  const when = fmtDateTime(latest.ts);
  const rel = _fmtRelativeFromUnix(latest.ts);
  const deltaHtml = renderFollowbackDelta(latest);
  slot.innerHTML = `
    <div class="latest-followback-banner" role="status">
      <span class="icon">🌐</span>
      <span>Latest public follow-back: <a class="notes-user" data-username="${escapeAttr(u)}" href="${escapeAttr(instagramUrl(u))}" target="_blank" rel="noopener">@${escapeHtml(u)}</a>${deltaHtml}</span>
      <span class="muted">${escapeHtml(rel || when)}</span>
    </div>
  `;
  $$(".notes-user", slot).forEach((el) =>
    el.addEventListener("click", (e) => {
      if (e.metaKey || e.ctrlKey || e.shiftKey || e.button !== 0) return;
      e.preventDefault();
      openAccountModal(el.dataset.username);
    })
  );
}

// Compact relative-time formatter: "5m ago", "3h ago", "2d ago".
// Input is unix-seconds (server gives mtimes as floats). Returns
// empty string for invalid / zero input so callers can chain into a
// truthy check.
function _fmtRelativeFromUnix(unixSec) {
  if (!unixSec || !Number.isFinite(unixSec)) return "";
  const sec = Math.max(0, Math.floor(Date.now() / 1000 - unixSec));
  if (sec < 60) return "just now";
  if (sec < 3600) return `${Math.floor(sec / 60)}m ago`;
  if (sec < 86400) return `${Math.floor(sec / 3600)}h ago`;
  if (sec < 86400 * 14) return `${Math.floor(sec / 86400)}d ago`;
  if (sec < 86400 * 60) return `${Math.floor(sec / (86400 * 7))}w ago`;
  return `${Math.floor(sec / (86400 * 30))}mo ago`;
}

function fmtRelativeDate(iso) {
  if (!iso) return "—";
  try {
    const d = new Date(iso);
    return d.toLocaleString();
  } catch {
    return iso;
  }
}

// ---------- scroll persistence per route ----------
//
// Persist window.scrollY per URL hash to localStorage so reload AND
// Cmd+Shift+T (reopen closed tab — sessionStorage would be cleared
// across that gesture) both land back where the user was. Browser
// default scrollRestoration would jump to top after our SPA rebuild
// swaps in fresh DOM, so we manage it manually. Local-only app on a
// single browser profile — cross-tab interference isn't a real risk
// (and even when two tabs are on the same route, last-write-wins is
// fine for this UX).
if ("scrollRestoration" in history) {
  history.scrollRestoration = "manual";
}
const _SCROLL_KEY_PREFIX = "ig-tracker:scroll:";
function _scrollRouteKey() {
  return location.hash.replace(/^#/, "") || "home";
}
function _saveScrollNow() {
  try {
    const y = window.scrollY;
    if (y <= 0) localStorage.removeItem(_SCROLL_KEY_PREFIX + _scrollRouteKey());
    else localStorage.setItem(_SCROLL_KEY_PREFIX + _scrollRouteKey(), String(y));
  } catch {}
}
let _scrollSaveTimer = null;
window.addEventListener("scroll", () => {
  if (_scrollSaveTimer) return;
  _scrollSaveTimer = setTimeout(() => {
    _scrollSaveTimer = null;
    _saveScrollNow();
  }, 150);
}, { passive: true });
window.addEventListener("beforeunload", _saveScrollNow);
window.addEventListener("pagehide", _saveScrollNow);  // Safari/iOS

// Pending Y to restore. Set during bootstrap (page reload) and during
// popstate (back/forward), cleared once the page is tall enough to
// reach the target OR the user starts scrolling on their own.
let _pendingScrollRestoreY = null;
function _markScrollRestorePending() {
  try {
    const v = localStorage.getItem(_SCROLL_KEY_PREFIX + _scrollRouteKey());
    const y = Number(v);
    if (Number.isFinite(y) && y > 0) _pendingScrollRestoreY = y;
  } catch {}
}
function _tryRestoreScroll() {
  if (_pendingScrollRestoreY == null) return;
  const target = _pendingScrollRestoreY;
  const max = document.documentElement.scrollHeight - window.innerHeight;
  if (max <= 0) return;
  window.scrollTo(0, Math.min(target, Math.max(0, max)));
  // Once the document is tall enough to reach the saved position, the
  // restore is complete — drop the pending flag so the user's own
  // scrolls aren't fought by subsequent chunked-render paints.
  if (max >= target) _pendingScrollRestoreY = null;
}
// User-initiated input cancels any pending restore so we don't yank
// the page out from under them mid-scroll.
const _cancelPendingScrollRestore = () => { _pendingScrollRestoreY = null; };
window.addEventListener("wheel", _cancelPendingScrollRestore, { passive: true, once: false });
window.addEventListener("touchstart", _cancelPendingScrollRestore, { passive: true });
window.addEventListener("keydown", (e) => {
  if (["PageDown", "PageUp", "ArrowDown", "ArrowUp", "Home", "End", " "].includes(e.key)) {
    _cancelPendingScrollRestore();
  }
});

// ---------- view switching ----------

function showView(name, push = true) {
  // "snapshots" used to be its own view but moved to a home card.
  // Redirect any lingering links / bookmarks to home so the imports
  // list still surfaces (now on home as #imports-card).
  if (name === "snapshots") name = "home";
  // Tab-click navigation: save the origin view's scroll offset under its
  // route key while the hash still points at the origin (the debounced
  // scroll listener may not have fired since the last movement).
  if (push) _saveScrollNow();
  $$(".tab").forEach((t) => t.classList.toggle("active", t.dataset.view === name));
  $$(".view").forEach((v) => v.classList.toggle("active", v.dataset.view === name));
  if (name === "lists") loadLists();
  if (name === "check") loadQueue();
  if (name === "history") loadHistory();
  if (name === "activity") loadActivityLog();
  // iPhone-mirror polling — only burn the request cycle while the
  // user is actually on the Home view. The poll itself further
  // gates on tab visibility, so the only network-active state is
  // "home tab + browser tab focused".
  if (name === "home") startIphoneMirrorPolling();
  else stopIphoneMirrorPolling();
  if (push) {
    const state = history.state || {};
    if (state.view !== name || state.listKind) {
      history.pushState({ view: name }, "", `#${name}`);
    }
    // Land the destination like a native tab bar: restore its saved offset
    // if it has one, otherwise start at the top. (Previously the old view's
    // scroll position just carried over mid-page.) Clear any stale pending
    // restore from another route first so it can't apply cross-view.
    _pendingScrollRestoreY = null;
    _markScrollRestorePending();
    if (_pendingScrollRestoreY == null) window.scrollTo(0, 0);
    else _tryRestoreScroll();
  }
  _renderedView = name;
  if (name !== "lists") _renderedListKind = null;
}

// Tabs are anchors so the browser handles cmd/ctrl/shift-click and
// middle-click natively (opens a new tab pointing at #<view> — the
// receiving tab's bootstrapHistory routes to that view on load).
$$(".tab").forEach((t) =>
  t.addEventListener("click", (e) => {
    if (e.metaKey || e.ctrlKey || e.shiftKey || e.button === 1) return;
    if (!t.dataset.view) return;  // real navigation; let browser handle it
    e.preventDefault();
    showView(t.dataset.view);
  })
);

// ---------- home ----------

// Human-friendly "how stale is the latest snapshot" label from the server's
// data_age_hours. Surfaced in the header pill so it's obvious at a glance when
// the data is old and worth re-importing — the whole tool runs on periodic
// exports, so staleness is meaningful state.
function fmtDataAge(hours) {
  if (hours == null || !isFinite(hours)) return "";
  if (hours < 1) return "fresh";
  if (hours < 24) return `${Math.round(hours)}h old`;
  return `${Math.round(hours / 24)}d old`;
}

// Observatory theme: map an alert to a diff *tone* — sage for returns (follow-backs,
// new followers, accepted requests), amber for drift (unfollows, overdue
// waits). The server's severity (high/normal) is loss-oriented, so we detect
// the positive types here and colour them as returns instead.
const _RETURN_ALERT = /follows?_back|followed_back|follows_you_back|new_(public_)?follower|accepted|reciprocat/i;
function _alertTone(a) {
  if (a.severity === "good") return "good";
  const type = String(a.type || a.kind || "");
  const msg = String(a.message || "");
  if (_RETURN_ALERT.test(type) ||
      /follows you back|now follows you|new follower|followed you back/i.test(msg)) {
    return "good";
  }
  return a.severity || "normal";
}

// Observatory theme: a diff sign per alert — "+" a return, "−" a real loss, "·" a
// standing / waiting state.
function _alertSign(a, tone) {
  if (tone === "good") return "+";
  const k = String(a.kind || a.type || "");
  if (/unfollow|removed|rejected|dropped|kick/i.test(k)) return "−";
  return "·";
}
// Compact relative age from a unix timestamp: today / 3d / 2w / 5mo / 1y.
function fmtRelTime(ts) {
  if (!ts) return "";
  const d = Math.max(0, Date.now() / 1000 - ts) / 86400;
  if (d < 1) return "today";
  if (d < 7) return Math.round(d) + "d";
  if (d < 30) return Math.round(d / 7) + "w";
  if (d < 365) return Math.round(d / 30) + "mo";
  return Math.round(d / 365) + "y";
}
// Wrap the first occurrence of the handle in an (already-escaped) message in
// a mono span so handles lock into a scannable column.
function _monoHandle(escMsg, username) {
  if (!username) return escMsg;
  const u = escapeHtml(username);
  return escMsg.replace(u, `<span class="mono handle">${u}</span>`);
}

function changeGroup(alert) {
  const kind = alert.kind || alert.type || "";
  if (kind.endsWith("unfollowed_you")) return "lost";
  if (kind === "favorite_removed_you" || kind === "they_removed_you_as_follower") return "removed";
  if (kind.endsWith("now_follows_back")) return "back";
  if (kind.includes("request")) return "requests";
  return "other";
}

function refreshChangeList() {
  const group = $("#change-type").value;
  const rows = $("#alerts-list").children;
  let visible = 0;
  for (const row of rows) {
    row.hidden = group !== "all" && row.dataset.group !== group;
    if (!row.hidden) visible++;
  }
  $("#change-controls").hidden = !rows.length;
  $("#change-count").textContent = visible ? visible + " of " + rows.length : "No matching updates";
}
$("#change-type").addEventListener("change", refreshChangeList);
$("#full-log").addEventListener("click", ev => {
  if (ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.altKey) return;
  const types = { lost: ["unfollowed_you"], removed: ["removed_you"] };
  ev.preventDefault();
  resetLogFilters(types[$("#change-type").value] || []);
  showView("activity");
  $("#activity-filter").focus();
});

async function loadHome() {
  // Initial home load — surface a spinner in the snapshot pill so the
  // header doesn't sit blank during the fetch. Trigger the swap on
  // ANY initial state (the default HTML text is "no data", but we
  // also overwrite if the pill is empty / loading from a previous
  // call — e.g. fresh new-tab opens of /#lists/X where the pill
  // never got updated yet).
  const pillEl = $("#snapshot-pill");
  if (pillEl && (pillEl.textContent === "no data" || !pillEl.querySelector(".spinner"))) {
    if (!pillEl.textContent.startsWith("snapshot ")) {
      pillEl.innerHTML = `<span class="spinner" style="margin-right:4px"></span>loading…`;
    }
  }
  try {
    const data = await api.get("/api/home");
    const pill = $("#snapshot-pill");
    if (data.summary) {
      const age = fmtDataAge(data.data_age_hours);
      pill.textContent = age
        ? `snapshot #${data.summary.snapshot_id} · ${age}`
        : `snapshot #${data.summary.snapshot_id}`;
    } else {
      pill.textContent = "no data";
    }

    const summaryCard = $("#summary-card");
    const grid = $("#summary-grid");
    if (data.summary) {
      summaryCard.hidden = false;
      const s = data.summary;
      grid.innerHTML = "";
      const stats = [
        ["Followers", s.followers, "all_followers"],
        ["Following", s.following, "all_following"],
        ["Mutuals", s.mutuals, "mutuals"],
        ["Don't follow back", s.not_following_you_back, "not_following_you_back"],
        ["Feeders", s.feeder_accounts, "feeder_accounts"],
        ["Pending", s.pending, "pending"],
        ["Ever unfollowed you", s.ever_unfollowed_you ?? 0, "ever_unfollowed_you"],
        ["🐀 Rats", s.rats ?? 0, "rats"],
        ["Mutual · you unfollowed first", s.mutual_break_you_first ?? 0, "mutual_break_you_first"],
        ["Mutual · they unfollowed first", s.mutual_break_they_first ?? 0, "mutual_break_they_first"],
        ["Ever removed you as follower", s.ever_removed_you_as_follower ?? 0, "ever_removed_you_as_follower"],
        ["You ever unfollowed", s.ever_you_unfollowed ?? 0, "you_unfollowed_ever"],
        ["You still follow them after they unfollowed you", s.still_follow_after_drop ?? 0, "still_follow_after_drop"],
        ["Requests to follow you", s.incoming_requests ?? 0, "incoming_requests"],
        ["Ever requested to follow you", s.ever_incoming_requests ?? 0, "ever_incoming_requests"],
        ["Removed their follow request", s.incoming_request_dropped ?? 0, "incoming_request_dropped"],
        ["Ever requested to follow", s.ever_requested_outgoing ?? 0, "ever_requested_outgoing"],
        ["My follow request rejected", s.request_dropped ?? 0, "request_dropped"],
        ["⚠ Tagged deactivated", s.deactivated_tagged ?? 0, "deactivated"],
        ["✕ Tagged unavailable", s.unavailable_tagged ?? 0, "unavailable"],
        ["🎲 Tagged random requests", s.random_request_tagged ?? 0, "random_request"],
        ["👤 To follow", s.to_follow_tagged ?? 0, "to_follow"],
        ["⭐ Stars", s.star_tagged ?? 0, "star"],
      ];
      for (const [label, value, listKind] of stats) {
        // Render as an <a> with a real hash href so cmd/ctrl/shift-
        // click and middle-click open the list in a new tab via the
        // browser's default anchor behavior. Plain left-click is
        // intercepted to do SPA navigation (no full reload).
        const a = document.createElement("a");
        a.className = "stat clickable";
        a.dataset.listKind = listKind;
        a.href = `#lists/${listKind}`;
        a.innerHTML = `<div class="label">${label}</div><div class="value">${value}</div>`;
        a.addEventListener("click", (ev) => {
          if (ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.button !== 0) return;
          ev.preventDefault();
          goToList(listKind);
        });
        grid.appendChild(a);
      }
    } else {
      summaryCard.hidden = true;
    }

    const alertsCard = $("#alerts-card");
    const alertsList = $("#alerts-list");
    const all = [...(data.alerts.diff || []), ...(data.alerts.stateful || [])];
    // Sort: new alerts first (so the user sees what changed since
    // last export at the top of the scrollable list), then by
    // severity within each group.
    all.sort((a, b) => {
      const an = a.is_new ? 0 : 1;
      const bn = b.is_new ? 0 : 1;
      if (an !== bn) return an - bn;
      return 0;  // preserve server's secondary order (severity-then-ts)
    });
    const newCount = all.filter((a) => a.is_new).length;
    const clearedCount = data.alerts.cleared_count || 0;
    if (all.length === 0 && clearedCount === 0) {
      alertsCard.hidden = true;
    } else {
      alertsCard.hidden = false;
      alertsList.innerHTML = "";

      // Observatory --stat line: what changed since the last import.
      const _diff = data.alerts.diff || [];
      let _drifted = 0, _returned = 0;
      for (const _a of _diff) { if (_alertTone(_a) === "good") _returned++; else _drifted++; }
      const _statline = $("#home-statline");
      const _statbar = $("#home-statbar");
      if (_statline) {
        const _parts = [];
        if (_drifted)  _parts.push(`<span class="amb">${_drifted} drifted</span>`);
        if (_returned) _parts.push(`<span class="sg">${_returned} returned</span>`);
        if (clearedCount) _parts.push(`<span class="mut">${clearedCount} resolved</span>`);
        const _prev = data.alerts.previous_snapshot_id, _latest = data.alerts.latest_snapshot_id;
        if (_prev != null && _latest != null && _prev !== _latest) {
          _parts.push(`<span class="mut">· snapshot #${_prev} → #${_latest}</span>`);
        }
        _statline.innerHTML = _parts.join(" ");
        _statline.hidden = _parts.length === 0;
      }
      if (_statbar) {
        const _tot = _drifted + _returned;
        if (_tot > 0) {
          const _ap = Math.round((_drifted / _tot) * 100);
          _statbar.innerHTML = `<i style="width:${_ap}%;background:var(--amber)"></i><i style="width:${100 - _ap}%;background:var(--sage)"></i>`;
          _statbar.hidden = false;
        } else { _statbar.hidden = true; }
      }
      // Diff summary above the list — only shown when there's
      // actually something new or cleared since the last snapshot.
      // First-ever load shows nothing here (no baseline to diff).
      const summary = $("#alerts-diff-summary");
      if (summary) {
        const parts = [];
        if (newCount > 0)     parts.push(`<span class="alert-diff-new">🆕 ${newCount} new</span>`);
        if (clearedCount > 0) parts.push(`<span class="alert-diff-cleared">✓ ${clearedCount} resolved since last ack</span>`);
        if (parts.length) {
          parts.push(`<a href="#" class="alert-ack-link" id="alert-ack-link">mark read</a>`);
        }
        summary.innerHTML = parts.join(" · ");
        summary.hidden = parts.length === 0;
        const ackLink = $("#alert-ack-link");
        if (ackLink) {
          ackLink.addEventListener("click", async (ev) => {
            ev.preventDefault();
            ackLink.textContent = "marking…";
            try {
              await api.post("/api/alerts/ack", {});
              await loadHome();
            } catch (e) {
              ackLink.textContent = "failed";
              setTimeout(() => { ackLink.textContent = "mark read"; }, 1500);
            }
          });
        }
      }
      for (const a of all) {
        const li = document.createElement("li");
        li.dataset.group = changeGroup(a);
        li.className = _alertTone(a) + (a.is_new ? " is-new" : "");
        const igHref = `https://www.instagram.com/${encodeURIComponent(a.username || "")}/`;
        // Add a 🆕 badge inline in the message for new alerts.
        const newBadge = a.is_new ? `<span class="alert-new-badge" title="New since last export">🆕</span> ` : "";
        const _tone = _alertTone(a);
        const _sign = _alertSign(a, _tone);
        const _when = fmtRelTime(a.ts);
        li.innerHTML =
          `<span class="drow-sign">${_sign}</span>` +
          `<span class="drow-body">${newBadge}${_monoHandle(escapeHtml(a.message), a.username)}</span>` +
          (_when ? `<span class="drow-when">${_when}</span>` : "");
        // Direct IG link, then "Details" for the modal — gives one tap to
        // jump to the profile without going through the detail view first.
        const linkBtn = document.createElement("a");
        linkBtn.className = "open-btn open-link";
        linkBtn.href = igHref;
        linkBtn.target = "_blank";
        linkBtn.rel = "noopener";
        linkBtn.textContent = "↗";
        linkBtn.title = "Open on Instagram";
        const detailBtn = document.createElement("button");
        detailBtn.className = "open-btn";
        detailBtn.textContent = "Details";
        detailBtn.addEventListener("click", () => openAccountModal(a.username));
        li.appendChild(linkBtn);
        li.appendChild(detailBtn);
        alertsList.appendChild(li);
      }
      refreshChangeList();
    }

    // On a fresh DB (no snapshot yet) there are no counts to show — hide the
    // tag-bucket grid so the first-run home screen is just the import
    // drop-zone instead of a wall of zeros. Shown again once data exists.
    $("#buckets-card").hidden = !data.summary;
    $("#count-favorite").textContent = data.bucket_counts.favorites;
    $("#count-star").textContent = data.bucket_counts.star ?? 0;
    $("#count-want_remove").textContent = data.bucket_counts.want_remove;
    $("#count-watchlist").textContent = data.bucket_counts.watchlist;
    $("#count-to_follow").textContent = data.bucket_counts.to_follow ?? 0;
    $("#count-deactivated").textContent = data.bucket_counts.deactivated ?? 0;
    $("#count-unavailable").textContent = data.bucket_counts.unavailable ?? 0;
    $("#count-random_request").textContent = data.bucket_counts.random_request ?? 0;
    $("#count-now_public").textContent = data.bucket_counts.now_public ?? 0;
    const notesCount = data.bucket_counts.with_notes ?? 0;
    $("#count-with_notes").textContent = notesCount;
    $("#notes-card").hidden = notesCount === 0;
    const notesUsersEl = $("#notes-users");
    if (notesUsersEl) {
      const noted = data.noted_users || [];
      notesUsersEl.innerHTML = noted.map((n) => {
        const snippet = String(n.note || "").trim();
        const truncated = snippet.length > 80 ? snippet.slice(0, 77) + "…" : snippet;
        return `<a class="notes-user" data-username="${escapeAttr(n.username)}" href="${escapeAttr(instagramUrl(n.username))}" target="_blank" rel="noopener" title="${escapeAttr(snippet)}">@${escapeHtml(n.username)} <span class="muted small">${escapeHtml(truncated)}</span></a>`;
      }).join("");
      $$(".notes-user", notesUsersEl).forEach((el) =>
        // Plain click → open modal. Cmd/ctrl/shift-click and
        // middle-click fall through to the <a>'s default behavior
        // (open Instagram profile in new tab) since target=_blank.
        el.addEventListener("click", (e) => {
          if (e.metaKey || e.ctrlKey || e.shiftKey || e.button !== 0) return;
          e.preventDefault();
          openAccountModal(el.dataset.username);
        })
      );
    }

    // Public follow-backs / private accept-no-follow-back / Follow
    // Request Rejected cards. Hidden when empty; otherwise shows the
    // count + clickable usernames that open the per-account modal.
    // `tsConfigs` is an array of `{key, label, format}` describing
    // timestamps to render — one bullet-separated chip per entry.
    //   key: property on the entry object (e.g. "ts", "ts2", "ts2_iso")
    //   label: leading text ("you requested", "they accepted", "rejected ~")
    //   format: "datetime" (default, fmtDateTime on int/iso) or "iso" (ISO string passthrough)
    const renderUserCard = (cardId, listEl, countId, users, tsConfigs = []) => {
      const card = $(`#${cardId}`);
      const countEl = $(`#${countId}`);
      if (countEl) countEl.textContent = (users && users.length) || 0;
      if (!users || users.length === 0) { if (card) card.hidden = true; return; }
      if (card) card.hidden = false;
      if (!listEl) return;
      listEl.innerHTML = users.map((entry) => {
        const u = typeof entry === "string" ? entry : entry.username;
        const tsParts = [];
        if (typeof entry === "object") {
          for (const cfg of tsConfigs) {
            const v = entry[cfg.key];
            if (v == null || v === "") continue;
            let formatted;
            if (cfg.format === "iso") {
              // ISO string from server (taken_at). Convert to epoch
              // seconds so fmtDateTime can render consistently.
              const ms = Date.parse(v);
              if (Number.isNaN(ms)) continue;
              formatted = fmtDateTime(Math.floor(ms / 1000));
            } else {
              formatted = fmtDateTime(v);
            }
            tsParts.push(`${escapeHtml(cfg.label)} ${escapeHtml(formatted)}`);
          }
        }
        const tsHtml = tsParts.length
          ? `<span class="muted small">${tsParts.join(" · ")}</span>`
          : "";
        return `<a class="notes-user" data-username="${escapeAttr(u)}" href="${escapeAttr(instagramUrl(u))}" target="_blank" rel="noopener">@${escapeHtml(u)}${tsHtml ? " " + tsHtml : ""}</a>`;
      }).join("");
      $$(".notes-user", listEl).forEach((el) =>
        // Plain click → modal. Modifier / middle clicks → browser
        // default (new tab to instagram.com/<u>/).
        el.addEventListener("click", (e) => {
          if (e.metaKey || e.ctrlKey || e.shiftKey || e.button !== 0) return;
          e.preventDefault();
          openAccountModal(el.dataset.username);
        })
      );
    };
    // Persistent sort choice for the public-followbacks chip row.
    // Stored on window so the closure inside renderPublicFollowbacks
    // can read + mutate without re-bind ceremony, and survives a
    // hash-route re-render of the home view.
    if (window._publicFollowbackSort == null) {
      window._publicFollowbackSort = "theirs";
    }
    renderPublicFollowbacks(data.public_followed_back || []);
    // Surface the most recent reciprocation as a banner above the
    // Alerts feed — see [[renderLatestFollowbackBanner]].
    renderLatestFollowbackBanner(data.public_followed_back || []);
    // Stash so the Activity tab's wait-time stats card can render
    // without re-fetching /api/home. Re-renders the card if Activity
    // is the current view (loadActivityLog wires this).
    window._publicFollowbacks = data.public_followed_back || [];
    if (typeof renderFollowbackWaitStats === "function") {
      renderFollowbackWaitStats();
    }
    renderUserCard(
      "incoming-pending-card",
      $("#incoming-pending-users"),
      "count-incoming_pending",
      data.incoming_pending || [],
      [
        { key: "ts", label: "they requested" },
      ]
    );
    renderUserCard(
      "private-accepted-card",
      $("#private-accepted-users"),
      "count-private_accepted_no_follow_back",
      data.private_accepted_no_follow_back || [],
      [
        { key: "ts",  label: "you requested" },
        { key: "ts2", label: "they accepted" },
      ]
    );
    renderUserCard(
      "request-rejected-card",
      $("#request-rejected-users"),
      "count-request_dropped",
      data.request_dropped || [],
      [
        { key: "ts",      label: "you requested" },
        // ts2_iso is a snapshot taken_at string (ISO). Fall back to
        // "rejected ~" prefix since this is an ESTIMATE: rejection
        // happened sometime after the last snapshot we observed
        // them in pending.
        { key: "ts2_iso", label: "rejected ~", format: "iso" },
      ]
    );

    loadSnapshots();
    _tryRestoreScroll();
  } catch (e) {
    console.error("loadHome failed:", e);
    // Reset the pill so it doesn't sit stuck on the spinner. Show a
    // clickable retry — clicking re-runs loadHome.
    const pill = $("#snapshot-pill");
    if (pill) {
      pill.innerHTML = "";
      const btn = document.createElement("button");
      btn.style.cssText = "background:transparent;border:1px solid currentColor;color:inherit;padding:2px 8px;border-radius:6px;cursor:pointer;font:inherit;";
      btn.textContent = `error · retry (${e.message || "unknown"})`;
      btn.onclick = () => { pill.textContent = "no data"; loadHome(); };
      pill.appendChild(btn);
    }
    toast(`Couldn't load home: ${e.message}`);
  }
}

document.addEventListener("DOMContentLoaded", () => {
  // TZ pill in the topbar. Surfaces the browser's local timezone +
  // current UTC offset so the user can sanity-check that the
  // "May 17, 1:37 AM" labels match what they expect (every shown
  // timestamp comes from `new Date(epoch * 1000).toLocaleString()`,
  // so the pill is authoritative for what every other time on the
  // page is anchored to).
  const tzEl = $("#tz-pill");
  if (tzEl) {
    try {
      const tz = Intl.DateTimeFormat().resolvedOptions().timeZone || "local";
      const offsetMin = -new Date().getTimezoneOffset();   // east-of-UTC positive
      const sign = offsetMin >= 0 ? "+" : "-";
      const abs = Math.abs(offsetMin);
      const h = String(Math.floor(abs / 60)).padStart(2, "0");
      const m = String(abs % 60).padStart(2, "0");
      // Short abbreviation if the runtime exposes one (Chrome does
      // via formatToParts.timeZoneName=short); fall back to the
      // IANA name otherwise.
      let short = tz;
      try {
        const parts = new Intl.DateTimeFormat(undefined, { timeZoneName: "short" }).formatToParts(new Date());
        const tzPart = parts.find((p) => p.type === "timeZoneName");
        if (tzPart && tzPart.value) short = tzPart.value;
      } catch { /* keep IANA fallback */ }
      tzEl.textContent = `${short} · UTC${sign}${h}:${m}`;
      tzEl.title = `Times shown in ${tz} (${short}, UTC${sign}${h}:${m}). ` + tzEl.title;
    } catch {
      tzEl.textContent = "local time";
    }
  }
});

// Calibration banner — top-right sticky notification that surfaces
// post-import "calibrating data..." → "✓ snapshot calibrated" so the
// user knows exactly when their imports have been fully incorporated
// into the cached views (instead of guessing whether the SWR reprewarm
// has finished). Persistent until manually dismissed; survives tab
// navigation and page reloads via localStorage of the last-shown
// completed_id (so the user only ever sees each calibration once).
const CAL_LS_LAST_ACKED = "igtracker:calibration:lastAcked";
const CAL_LS_LAST_DISPLAYED_DONE = "igtracker:calibration:lastDisplayedDone";
let _calibrationPollTimer = null;
let _calibrationLastState = null;

function _calLoadAcked() {
  try { return parseInt(localStorage.getItem(CAL_LS_LAST_ACKED) || "0", 10) || 0; }
  catch { return 0; }
}
function _calSaveAcked(id) {
  try { localStorage.setItem(CAL_LS_LAST_ACKED, String(id)); } catch {}
}

function _calRender(state) {
  const banner = document.getElementById("calibration-banner");
  if (!banner) return;
  const acked = _calLoadAcked();
  const pendingId = state?.pending_id || 0;
  const completedId = state?.completed_id || 0;
  const isPending = pendingId > completedId;
  const isUnackedDone = !isPending && completedId > 0 && completedId > acked;
  const isDegraded = !!state?.degraded;

  // Degraded (a warm step has failed >=2 consecutive background passes)
  // takes priority and is PERSISTENT: a static amber warning chip, visually
  // distinct from the transient "incorporating" spinner. No close button —
  // it stays until the background warm actually recovers, because SWR would
  // otherwise keep serving stale data with no signal. Shown even when idle.
  if (isDegraded) {
    banner.hidden = false;
    banner.className = "cal-degraded";
    banner.innerHTML = `
      <span class="cal-warn-icon" aria-hidden="true">!</span>
      <span class="cal-text">Background refresh failing — cached views may be stale. Check the server logs.</span>
    `;
    return;
  }

  if (!isPending && !isUnackedDone) {
    banner.hidden = true;
    banner.className = "";
    banner.innerHTML = "";
    return;
  }
  banner.hidden = false;
  if (isPending) {
    banner.className = "cal-pending";
    // Liveness readout: which warm step is running and for how long, so
    // "is it actually still working?" is answerable at a glance. The
    // elapsed count ticks locally (see _calTickElapsed); a fresh render
    // only happens when the step itself changes.
    const warm = state?.warm || {};
    const stepNames = { lookup_globals: "profile lookups", home: "home",
                        lists: "lists", activity_log: "activity",
                        timeline: "timeline", checkpoint: "tidying up" };
    let detail;
    if (warm.running && warm.step) {
      const stepNo = (warm.steps_done?.length || 0) + 1;
      detail = `${stepNames[warm.step] || warm.step} · step ${stepNo}/6 · <span id="cal-elapsed"></span>`;
      banner.dataset.stepStartedAt = warm.step_started_at || "";
    } else {
      detail = "queued…";
      banner.dataset.stepStartedAt = "";
    }
    banner.innerHTML = `
      <span class="cal-spinner" aria-hidden="true"></span>
      <span class="cal-text">Incorporating snapshot data… cached views still show the previous snapshot until this finishes. <span class="cal-step">(${detail})</span></span>
    `;
    _calTickElapsed();
  } else {
    const snapId = state?.snapshot_id;
    const label = snapId ? `Snapshot #${snapId} fully calibrated` : "Snapshot data fully calibrated";
    banner.className = "cal-done";
    banner.innerHTML = `
      <span aria-hidden="true">✓</span>
      <span class="cal-text">${escapeHtml(label)} — your views now reflect the latest import.</span>
      <button class="cal-close" type="button" aria-label="Dismiss" data-cal-completed="${completedId}">×</button>
    `;
    const closeBtn = banner.querySelector(".cal-close");
    if (closeBtn) {
      closeBtn.addEventListener("click", () => {
        const id = parseInt(closeBtn.dataset.calCompleted || "0", 10);
        if (id > 0) _calSaveAcked(id);
        banner.hidden = true;
        banner.className = "";
        banner.innerHTML = "";
      });
    }
  }
}

// Local 1s ticker for the banner's elapsed readout — renders "47s" /
// "3m 12s" from the server-reported step start, and flips amber with a
// reassurance note when one step runs unusually long. Skew-tolerant:
// clamps to ≥0 and only trusts second-granularity.
let _calElapsedTimer = null;
function _calTickElapsed() {
  const banner = document.getElementById("calibration-banner");
  const el = document.getElementById("cal-elapsed");
  if (!banner || !el) { clearInterval(_calElapsedTimer); _calElapsedTimer = null; return; }
  const paint = () => {
    const started = parseFloat(banner.dataset.stepStartedAt || "");
    const span = document.getElementById("cal-elapsed");
    if (!span || !Number.isFinite(started)) return false;
    const s = Math.max(0, Math.floor(Date.now() / 1000 - started));
    span.textContent = s < 60 ? `${s}s` : `${Math.floor(s / 60)}m ${s % 60}s`;
    span.classList.toggle("cal-long", s > 300);
    span.title = s > 300 ? "Still running — large histories take a few minutes. If this step exceeds ~10 minutes something is stuck." : "";
    return true;
  };
  paint();
  if (_calElapsedTimer) clearInterval(_calElapsedTimer);
  _calElapsedTimer = setInterval(() => { if (!paint()) { clearInterval(_calElapsedTimer); _calElapsedTimer = null; } }, 1000);
}

async function _calPoll() {
  try {
    const r = await fetch("/api/calibration-status");
    if (!r.ok) return;
    const state = await r.json();
    // Skip re-render if nothing meaningful changed — avoids re-binding
    // the close handler every poll while the banner is in "done" state.
    // The warm step is part of the signature so the readout advances as
    // the warm moves; per-second elapsed comes from the local ticker.
    const sig = `${state.pending_id}:${state.completed_id}:${state.snapshot_id || ""}:${state.warm?.running ? state.warm?.step || "?" : ""}:${state.degraded ? "d" : ""}`;
    if (sig === _calibrationLastState) return;
    _calibrationLastState = sig;
    _calRender(state);
  } catch {
    /* ignore — not critical */
  }
}

function _startCalibrationPolling() {
  if (_calibrationPollTimer) return;
  // First call right away so the banner renders before the first
  // tick lands; subsequent ticks every 2.5s. 2.5s feels live without
  // hammering the endpoint — reprewarm is debounced + 10-15s long, so
  // we'll hit it ~5 times before completion.
  _calPoll();
  _calibrationPollTimer = setInterval(_calPoll, 2500);
}
_startCalibrationPolling();

let _liveRefreshTimer = null;
function _startLiveRefresh() {
  if (_liveRefreshTimer) return;
  _liveRefreshTimer = setInterval(async () => {
    if (document.hidden) return;
    if (_renderedView !== "home") return;
    try {
      // Refresh just the imports card — cheap, no scroll impact.
      await loadSnapshots();
      // Also refresh the home summary's bucket counts (notes count
      // changes when you add/edit notes from the modal). Skip the
      // top-of-card spinner so the UI doesn't flash.
      const r = await fetch("/api/home");
      if (!r.ok) return;
      const data = await r.json();
      if (data.bucket_counts) {
        const bc = data.bucket_counts;
        const setIfChanged = (id, val) => {
          const el = $(`#${id}`);
          if (el && el.textContent !== String(val)) el.textContent = String(val);
        };
        setIfChanged("count-favorite", bc.favorites);
        setIfChanged("count-want_remove", bc.want_remove);
        setIfChanged("count-watchlist", bc.watchlist);
        setIfChanged("count-deactivated", bc.deactivated ?? 0);
        setIfChanged("count-unavailable", bc.unavailable ?? 0);
        setIfChanged("count-random_request", bc.random_request ?? 0);
        setIfChanged("count-now_public", bc.now_public ?? 0);
        const noteCard = $("#notes-card");
        const noteCount = bc.with_notes ?? 0;
        if (noteCard) noteCard.hidden = noteCount === 0;
        setIfChanged("count-with_notes", noteCount);
      }
    } catch {
      /* network blip — try again next tick */
    }
  }, 15000);
}
_startLiveRefresh();

// ---------- import ----------

const fileInput = $("#file-input");
const dropCard = $("#drop-card");

$("#pick-file").addEventListener("click", () => fileInput.click());
fileInput.addEventListener("change", (e) => {
  const file = e.target.files?.[0];
  if (file) doImport(file);
  fileInput.value = "";
});

// Drop a .zip ANYWHERE on the page — not just on the card. The whole window
// becomes the import target with a full-screen overlay, so importing a freshly
// downloaded export is as easy as dragging it onto the tab and letting go.
(function enableWindowDrop() {
  const overlay = document.createElement("div");
  overlay.id = "drop-overlay";
  overlay.innerHTML =
    `<div class="drop-overlay-inner"><div class="drop-overlay-icon">⤓</div>` +
    `Drop your Instagram export` +
    `<span class="drop-overlay-sub">.zip — the app finds followers_and_following for you</span></div>`;
  document.body.appendChild(overlay);
  const hasFiles = (e) => Array.from(e.dataTransfer?.types || []).includes("Files");
  let depth = 0;  // dragenter/leave fire per nested element; count to know when we truly leave
  window.addEventListener("dragenter", (e) => {
    if (!hasFiles(e)) return;
    e.preventDefault();
    depth++;
    document.body.classList.add("dropping");
  });
  window.addEventListener("dragover", (e) => { if (hasFiles(e)) e.preventDefault(); });
  window.addEventListener("dragleave", (e) => {
    if (!hasFiles(e)) return;
    depth = Math.max(0, depth - 1);
    if (depth === 0) document.body.classList.remove("dropping");
  });
  window.addEventListener("drop", (e) => {
    if (!hasFiles(e)) return;
    e.preventDefault();
    depth = 0;
    document.body.classList.remove("dropping");
    const file = e.dataTransfer?.files?.[0];
    if (file) doImport(file);
  });
})();

// Manual Drive-folder scan button. Shows up only if the server has
// IG_WATCH_FOLDER configured. Click it to import any new Meta exports
// sitting in your Drive sync folder right now — costs nothing in the
// background, but a single recursive scan of a large Drive root can
// take a minute or two on first click.
async function refreshScanButton() {
  try {
    const data = await api.get("/api/scan-status");
    const btn = $("#scan-drive-btn");
    const forceBtn = $("#scan-drive-force-btn");
    const resetBtn = $("#reset-snapshots-btn");
    const hint = $("#scan-folder-hint");
    const toggleRow = $("#auto-import-toggle-row");
    const toggleEl = $("#auto-import-toggle");
    const folderRow = $("#watch-folder-row");
    const folderInput = $("#watch-folder-input");
    if (data.watch_folder) {
      const enabled = data.auto_import_enabled !== false;
      btn.hidden = !enabled;
      if (forceBtn) forceBtn.hidden = !enabled;
      if (resetBtn) resetBtn.hidden = !enabled;
      hint.hidden = false;
      hint.textContent = enabled
        ? `Watching: ${data.watch_folder}`
        : `Watching paused — drag-drop zips below to import. (Configured folder: ${data.watch_folder})`;
      if (toggleRow) toggleRow.hidden = false;
      if (toggleEl) toggleEl.checked = enabled;
      if (folderRow) folderRow.hidden = false;
      if (folderInput && document.activeElement !== folderInput) folderInput.value = data.watch_folder;
    } else {
      btn.hidden = true;
      if (forceBtn) forceBtn.hidden = true;
      if (resetBtn) resetBtn.hidden = true;
      hint.hidden = true;
      if (toggleRow) toggleRow.hidden = true;
      if (folderRow) folderRow.hidden = false;  // keep visible so user can SET one
    }
  } catch (e) { /* server not ready, ignore */ }
}
refreshScanButton();

// Auto-import on/off toggle. Disabling stops the minute-by-minute
// extension scan from spamming the audit log AND silences the
// Drive-Desktop EDEADLK / ghost-rglob noise that comes from a
// flaky File Provider. The home page's file picker / drag-drop
// remains the manual escape hatch and is unaffected.
$("#auto-import-toggle")?.addEventListener("change", async (e) => {
  const enabled = e.target.checked;
  try {
    await api.post("/api/watcher", { enabled });
  } catch (err) {
    toast(`Couldn't toggle auto-import: ${err.message}`);
    e.target.checked = !enabled;  // revert on failure
    return;
  }
  await refreshScanButton();
});

async function _saveWatchFolder(folder) {
  const btn = $("#watch-folder-save");
  if (btn) { btn.disabled = true; btn.textContent = "Saving…"; }
  try {
    const result = await api.post("/api/watcher", { watch_folder: folder });
    if (!result.watch_folder && folder) {
      toast(`Path doesn't exist or isn't a directory: ${folder}`);
    } else {
      toast(folder ? `Watching: ${result.watch_folder}` : "Cleared override — using IG_WATCH_FOLDER env var");
    }
  } catch (err) {
    toast(`Couldn't update watch folder: ${err.message}`);
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = "Save"; }
    await refreshScanButton();
  }
}

$("#watch-folder-save")?.addEventListener("click", async () => {
  const v = ($("#watch-folder-input")?.value || "").trim();
  await _saveWatchFolder(v);
});

$("#watch-folder-downloads")?.addEventListener("click", async () => {
  // Resolve to user's actual Downloads via the server (it expands ~).
  const path = "~/Downloads";
  const input = $("#watch-folder-input");
  if (input) input.value = path;
  await _saveWatchFolder(path);
});

// Reset snapshots + auto re-import. Confirms first since this wipes
// all derived snapshot tables. Tags and notes are
// preserved server-side. The result panel shows the same per-file
// detail view as a normal scan, so the 2 errors (or whatever's left)
// are visible inline.
async function runReset() {
  const ok = window.confirm(
    "This will wipe all snapshot data (followers / following / pending / etc.) and re-import every export from Drive.\n\n" +
    "Tags, notes and follow-ups are kept.\n\n" +
    "Continue?"
  );
  if (!ok) return;
  const btn = $("#reset-snapshots-btn");
  const status = $("#scan-status");
  const original = btn?.textContent;
  if (btn) { btn.disabled = true; btn.textContent = "Resetting + re-importing… (can take a few minutes)"; }
  status.innerHTML = `<div class="loading-card"><span class="spinner"></span>Wiping snapshots and re-importing every Drive export. Don't navigate away.</div>`;
  try {
    const result = await api.post("/api/reset-snapshots?rescan=true");
    const scan = result.scan || {};
    const seen = scan.already_seen ?? 0;
    const errors = (scan.details || []).filter((d) => d.outcome === "error").length;
    const wipedSummary = Object.entries(result.wiped || {})
      .map(([t, n]) => `${t}: ${n}`).join(", ");
    const deferred = scan.deferred ?? (scan.details || []).filter((d) => d.outcome === "deferred").length;
    const deferredHtml = deferred ? ` · <span class="muted">${deferred} waiting on Drive sync</span>` : "";
    const summary = `<div class="ok">✓ Reset complete · wiped {${escapeHtml(wipedSummary)}} · ${scan.imported || 0} re-imported · ${scan.skipped || 0} skipped/backfilled${errors ? ` · <span class="err">${errors} errors</span>` : ""}${deferredHtml}</div>`;
    let detailHtml = "";
    if ((scan.details || []).length > 0) {
      const items = scan.details.map((d) => {
        const cls = d.outcome === "imported" || d.outcome === "backfilled" ? "ok"
          : d.outcome === "error" ? "err" : "muted";
        const verb = d.outcome === "imported" ? `+${d.snapshot_id}`
          : d.outcome === "backfilled" ? "↺"
          : d.outcome === "duplicate" ? "↩"
          : d.outcome === "out_of_order" ? "⏪"
          : d.outcome === "error" ? "✗" : d.outcome;
        const msg = (d.message || "").trim();
        const msgHtml = msg ? ` <span class="muted small">— ${escapeHtml(msg.length > 200 ? msg.slice(0, 197) + "…" : msg)}</span>` : "";
        return `<div class="scan-item ${cls}"><span class="scan-verb">${escapeHtml(verb)}</span> <code>${escapeHtml(d.file)}</code>${msgHtml}</div>`;
      }).join("");
      detailHtml = `<details class="scan-details" open><summary class="muted small">${scan.details.length} status rows</summary><div class="scan-detail-list">${items}</div></details>`;
    }
    status.innerHTML = summary + detailHtml;
    invalidatePostImportCache();
    await loadHome();
    await loadAuditLog();
  } catch (e) {
    status.innerHTML = `<div class="err">✗ Reset failed: ${escapeHtml(e.message)}</div>`;
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = original; }
  }
}
$("#reset-snapshots-btn")?.addEventListener("click", runReset);

// Pull the audit log. Render newest-first as one row per entry with
// op + target + a one-line detail summary. Auto-loads when the
// "View activity log" disclosure is opened.
async function loadAuditLog() {
  const el = $("#audit-log");
  if (!el) return;
  try {
    const data = await api.get("/api/audit-log?limit=200");
    const entries = data.entries || [];
    if (entries.length === 0) {
      el.innerHTML = `<div class="muted small">No activity recorded yet. Operations like scans, imports, errors, and resets will appear here.</div>`;
      return;
    }
    el.innerHTML = entries.map((e) => {
      const cls = !e.ok ? "err" : (e.op.includes("error") ? "err" : "muted");
      const det = e.details
        ? Object.entries(e.details).map(([k, v]) => `${k}=${typeof v === "object" ? JSON.stringify(v) : v}`).join(" · ")
        : "";
      const tgt = e.target ? `<code class="audit-target">${escapeHtml(e.target.length > 80 ? "…" + e.target.slice(-77) : e.target)}</code>` : "";
      return `<div class="audit-row ${cls}">
        <span class="audit-ts muted small">${escapeHtml(e.ts)}</span>
        <span class="audit-op">${escapeHtml(e.op)}</span>
        ${tgt}
        ${det ? `<span class="audit-det muted small">${escapeHtml(det)}</span>` : ""}
      </div>`;
    }).join("");
  } catch (err) {
    el.innerHTML = `<div class="err">Couldn't load audit log: ${escapeHtml(err.message)}</div>`;
  }
}
// Lazy-load on first open of the disclosure; refresh on each open
// thereafter (cheap — capped at 200 rows).
const auditDetails = document.querySelector(".audit-details");
if (auditDetails) {
  auditDetails.addEventListener("toggle", () => {
    if (auditDetails.open) loadAuditLog();
  });
}

// Toggles a "has-overflow" / "scrolled-end" class on a scrollable list so
// the bottom-fade-mask (CSS) only shows when there's actually content
// beyond the visible area. Run after rendering the details, then on scroll.
function manageOverflowFade(el) {
  if (!el) return;
  const sync = () => {
    const overflows = el.scrollHeight > el.clientHeight + 2;
    el.classList.toggle("has-overflow", overflows);
    const atBottom = overflows && (el.scrollTop + el.clientHeight >= el.scrollHeight - 4);
    el.classList.toggle("scrolled-end", atBottom);
  };
  sync();
  el.addEventListener("scroll", sync, { passive: true });
}

async function runScan({ force }) {
  const btn = $("#scan-drive-btn");
  const forceBtn = $("#scan-drive-force-btn");
  const status = $("#scan-status");
  if (btn) btn.disabled = true;
  if (forceBtn) forceBtn.disabled = true;
  const originalLabel = btn?.textContent;
  const originalForceLabel = forceBtn?.textContent;
  if (btn) btn.textContent = force ? "Force re-scanning…" : "Scanning… (Drive listing can take a minute)";
  if (forceBtn && force) forceBtn.textContent = "Re-extracting every file…";
  status.innerHTML = `<div class="loading-card"><span class="spinner"></span>${
    force
      ? "Force re-scan in progress. Re-extracting every file regardless of fingerprint cache. This is slower but thorough — please wait."
      : "Scanning Drive folder…"
  }</div>`;
  try {
    const result = await api.post(`/api/scan${force ? "?force=true" : ""}`);
    if (!result.ok) {
      status.innerHTML = `<div class="warn-box">⚠ ${escapeHtml(result.message)}</div>`;
    } else {
      const seen = result.already_seen ?? 0;
      const newCount = result.scanned - seen;
      const errors = (result.details || []).filter((d) => d.outcome === "error").length;
      const deferred = (result.deferred ?? (result.details || []).filter((d) => d.outcome === "deferred").length);
      // Concise summary line; full per-file details collapsed under a toggle.
      const deferredHtml = deferred ? ` · <span class="muted">${deferred} waiting on Drive sync</span>` : "";
      const summary = `<div class="ok">✓ ${result.imported} imported · ${result.skipped} skipped/backfilled · ${seen} already known${errors ? ` · <span class="err">${errors} errors</span>` : ""}${deferredHtml}</div>`;
      let detailHtml = "";
      if ((result.details || []).length > 0) {
        const items = result.details.map((d) => {
          const cls = d.outcome === "imported" || d.outcome === "backfilled" ? "ok"
            : d.outcome === "error" ? "err" : "muted";
          const verb = d.outcome === "imported" ? `+${d.snapshot_id}`
            : d.outcome === "backfilled" ? "↺"
            : d.outcome === "duplicate" ? "↩"
            : d.outcome === "out_of_order" ? "⏪"
            : d.outcome === "error" ? "✗" : d.outcome;
          // Surface the error / skip reason inline (truncated). Without
          // this, errors and skip outcomes were just an icon — you had
          // to dig through the API response to see why.
          const msg = (d.message || "").trim();
          const msgHtml = msg ? ` <span class="muted small">— ${escapeHtml(msg.length > 200 ? msg.slice(0, 197) + "…" : msg)}</span>` : "";
          return `<div class="scan-item ${cls}"><span class="scan-verb">${escapeHtml(verb)}</span> <code>${escapeHtml(d.file)}</code>${msgHtml}</div>`;
        }).join("");
        detailHtml = `<details class="scan-details"><summary class="muted small">Show ${result.details.length} status row${result.details.length === 1 ? "" : "s"}</summary><div class="scan-detail-list">${items}</div></details>`;
      }
      status.innerHTML = summary + detailHtml;
      // Initialise the fade-mask on first expand AND on subsequent expands
      // (re-rendering the innerHTML wipes prior listeners).
      const detailsEl = status.querySelector(".scan-details");
      const listEl = status.querySelector(".scan-detail-list");
      if (detailsEl && listEl) {
        detailsEl.addEventListener("toggle", () => {
          if (detailsEl.open) manageOverflowFade(listEl);
        });
      }
    }
    invalidatePostImportCache();
    await loadHome();
  } catch (e) {
    status.innerHTML = `<div class="err">✗ ${escapeHtml(e.message)}</div>`;
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = originalLabel; }
    if (forceBtn) { forceBtn.disabled = false; forceBtn.textContent = originalForceLabel; }
  }
}
$("#scan-drive-btn")?.addEventListener("click", () => runScan({ force: false }));
$("#scan-drive-force-btn")?.addEventListener("click", () => {
  if (!confirm("Force re-scan re-extracts every file in your Drive folder. " +
               "This can take several minutes for many snapshots. Continue?")) return;
  runScan({ force: true });
});

async function doImport(file) {
  const status = $("#import-status");
  status.innerHTML = `<span class="pending"><span class="spinner"></span>Importing ${escapeHtml(file.name)}…</span>`;
  try {
    const result = await api.upload(file);
    const skipped = (result.skipped || []);
    const imported = result.imports.length;
    const backfilledCount = skipped.filter((s) => s.reason === "backfilled").length;
    const trueSkippedCount = skipped.length - backfilledCount;
    const missingFiles = result.imports.some((r) => r.missing_files && r.missing_files.length);

    const summary = `<div class="ok">✓ ${imported} imported · ${backfilledCount} backfilled · ${trueSkippedCount} skipped${missingFiles ? ` · <button type="button" class="warn-box warn-box-btn" id="missing-files-btn">some IG files missing <span class="warn-box-caret">ⓘ</span></button>` : ""}</div>`;

    // Per-entry details, collapsed under a click-to-expand toggle.
    const items = [];
    for (const r of result.imports) {
      items.push(`<div class="scan-item ok"><span class="scan-verb">+${r.snapshot_id}</span> <code>${escapeHtml(cleanLabel(r.label))}</code> — ${r.counts.followers}F/${r.counts.following}G</div>`);
      if (r.missing_files && r.missing_files.length) {
        items.push(`<div class="scan-item muted">  ⚠ missing files: ${r.missing_files.map((f) => escapeHtml(f)).join(", ")}</div>`);
      }
    }
    for (const s of skipped) {
      const verb = s.reason === "backfilled" ? "↺" : (s.reason === "duplicate" ? "↩" : "⚠");
      const cls = s.reason === "backfilled" ? "ok" : "muted";
      items.push(`<div class="scan-item ${cls}"><span class="scan-verb">${verb}</span> <code>${escapeHtml(cleanLabel(s.label))}</code> — ${escapeHtml(s.message.slice(0, 100))}</div>`);
    }
    // Detail-row count is (imports + missing-files notes per import +
    // skipped/backfilled rows) — so it can exceed the import count.
    // The previous label "N per-file details" misled the user into
    // expecting one-row-per-imported-zip; renamed to be clear that
    // these are status rows, including supplementary missing-files
    // notes nested under each import.
    const detailHtml = items.length
      ? `<details class="scan-details"><summary class="muted small">Show ${items.length} status row${items.length === 1 ? "" : "s"} (imports + missing-files notes)</summary><div class="scan-detail-list">${items.join("")}</div></details>`
      : "";
    status.innerHTML = summary + detailHtml;
    const detailsEl = status.querySelector(".scan-details");
    const listEl = status.querySelector(".scan-detail-list");
    if (detailsEl && listEl) {
      detailsEl.addEventListener("toggle", () => {
        if (detailsEl.open) manageOverflowFade(listEl);
      });
    }
    // Click the "some IG files missing" badge → modal listing which
    // files were absent, per import.
    const mfBtn = status.querySelector("#missing-files-btn");
    if (mfBtn) {
      mfBtn.addEventListener("click", () => openMissingFilesModal(result.imports));
    }
    _historyData = null;  // invalidate so the next History view refetches
    invalidatePostImportCache();
    await loadHome();
    if (imported === 0 && skipped.length > 0) {
      if (backfilledCount > 0 && trueSkippedCount === 0) {
        toast(`Backfilled ${backfilledCount} snapshot${backfilledCount === 1 ? "" : "s"}`);
      } else {
        const r = skipped[0].reason;
        const reasonLabel = r === "duplicate"
          ? "duplicate"
          : r === "missing_files"
            ? "missing critical files (partial export)"
            : r === "placeholder_partial"
              ? "Drive sync incomplete"
              : "older than existing snapshots";
        toast(`Skipped — ${reasonLabel}`);
      }
    } else {
      const parts = [];
      if (imported) parts.push(`Imported ${imported} snapshot${imported === 1 ? "" : "s"}`);
      if (backfilledCount) parts.push(`backfilled ${backfilledCount}`);
      if (trueSkippedCount) parts.push(`${trueSkippedCount} skipped`);
      const msg = parts.join(", ") || "Done";
      toast(missingFiles ? `${msg} (some IG files missing)` : msg);
    }
  } catch (e) {
    status.innerHTML = `<div class="err">✗ ${escapeHtml(e.message)}</div>`;
  }
}

// ---------- lookup ----------

// Two flows: pure lookup (no side effects) vs add-to-queue (current behaviour).
// The user gets to decide which by which button they hit.
function bindCheckFlow({ inputId, buttonId, resultId, saveToQueue }) {
  const input = $(`#${inputId}`);
  const button = $(`#${buttonId}`);
  if (!input || !button) return;
  button.addEventListener("click", () => runCheck({ inputId, resultId, saveToQueue }));
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey && input.value.split(/\n/).filter((l) => l.trim()).length <= 1) {
      e.preventDefault();
      runCheck({ inputId, resultId, saveToQueue });
    }
  });
}

bindCheckFlow({ inputId: "lookup-input", buttonId: "lookup-go", resultId: "lookup-result", saveToQueue: false });

// ---------- recent lookups history ----------
//
// Every successful single-account lookup appends the canonical username
// to a localStorage list (newest first, deduped, capped at RECENT_CAP).
// Rendered as a strip of chips under the Look-up card; click a chip to
// re-run the lookup. Persists across reloads + reopened tabs because
// localStorage survives both. Per-account dedup keeps the list a true
// "recently checked" rather than a "every keystroke" log.
const RECENT_LOOKUPS_KEY = "ig-tracker:recent-lookups";
const RECENT_LOOKUPS_CAP = 30;

function _loadRecentLookups() {
  try {
    const raw = localStorage.getItem(RECENT_LOOKUPS_KEY);
    if (!raw) return [];
    const parsed = JSON.parse(raw);
    return Array.isArray(parsed) ? parsed.filter((u) => typeof u === "string" && u) : [];
  } catch { return []; }
}
function _saveRecentLookups(list) {
  try { localStorage.setItem(RECENT_LOOKUPS_KEY, JSON.stringify(list)); } catch {}
}
function _recordRecentLookup(username) {
  const u = String(username || "").trim();
  if (!u) return;
  const list = _loadRecentLookups();
  const idx = list.indexOf(u);
  if (idx !== -1) list.splice(idx, 1);  // dedupe — move to front
  list.unshift(u);
  if (list.length > RECENT_LOOKUPS_CAP) list.length = RECENT_LOOKUPS_CAP;
  _saveRecentLookups(list);
  _renderRecentLookups();
}
function _renderRecentLookups() {
  const wrap = $("#recent-lookups");
  if (!wrap) return;
  const list = _loadRecentLookups();
  if (!list.length) { wrap.hidden = true; wrap.innerHTML = ""; return; }
  wrap.hidden = false;
  const chips = list
    .map((u) => `<button type="button" class="recent-lookup-chip" data-username="${escapeAttr(u)}" title="Re-look up @${escapeAttr(u)}">${escapeHtml(u)}</button>`)
    .join("");
  wrap.innerHTML = `
    <div class="recent-lookups-head">
      <span class="muted small">Recent lookups (${list.length})</span>
      <button type="button" class="ghost-btn recent-lookups-clear" title="Clear lookup history">Clear</button>
    </div>
    <div class="recent-lookups-chips">${chips}</div>
  `;
  $$(".recent-lookup-chip", wrap).forEach((btn) =>
    btn.addEventListener("click", (e) => {
      const u = btn.dataset.username;
      // Cmd/Ctrl-click → open the IG profile in a new tab; plain click
      // re-runs the lookup in place. Mirrors the modifier-click pattern
      // already used on list rows.
      if (e.metaKey || e.ctrlKey || e.shiftKey) {
        window.open(instagramUrl(u), "_blank", "noopener");
        return;
      }
      const input = $("#lookup-input");
      if (input) input.value = u;
      openAccount(u, { resultId: "lookup-result", saveToQueue: false });
    })
  );
  const clearBtn = wrap.querySelector(".recent-lookups-clear");
  if (clearBtn) clearBtn.addEventListener("click", () => {
    if (!confirm("Clear all recent lookups?")) return;
    _saveRecentLookups([]);
    _renderRecentLookups();
  });
}
// First-paint render: surface anything saved from prior sessions.
_renderRecentLookups();
bindCheckFlow({ inputId: "queue-input",  buttonId: "queue-go",  resultId: "queue-result",  saveToQueue: true  });

// One-click clear: empties the textarea + result panel and refocuses the
// input. Always visible so the affordance is discoverable; just disabled
// when there's nothing to clear, so the user can still see it exists.
function bindClearButton({ inputId, clearId, resultId }) {
  const input = $(`#${inputId}`);
  const btn = $(`#${clearId}`);
  const result = $(`#${resultId}`);
  if (!input || !btn) return;
  const sync = () => {
    const hasContent = input.value || (result && result.innerHTML.trim());
    btn.disabled = !hasContent;
  };
  btn.addEventListener("click", () => {
    if (btn.disabled) return;
    input.value = "";
    if (result) result.innerHTML = "";
    sync();
    input.focus();
  });
  input.addEventListener("input", sync);
  sync();
}
bindClearButton({ inputId: "lookup-input", clearId: "lookup-clear",       resultId: "lookup-result" });
bindClearButton({ inputId: "queue-input",  clearId: "queue-input-clear",  resultId: "queue-result"  });

// Paste button: pulls clipboard text and appends to the textarea (with a
// newline separator if there's existing content). Uses the async Clipboard
// API which works on Chrome/Edge/Firefox over localhost or HTTPS, and on
// Safari (Mac + iOS 13.4+) inside a user-gesture handler. If the API is
// blocked or unavailable, falls back to focusing the input so the user
// can paste manually with Cmd+V / long-press.
function bindPasteButton({ inputId, pasteId, runAfter }) {
  const input = $(`#${inputId}`);
  const btn = $(`#${pasteId}`);
  if (!input || !btn) return;

  // iOS Safari over plain HTTP (i.e. the phone hitting the Mac's LAN IP,
  // not localhost) blocks navigator.clipboard entirely. Detect this up
  // front so the toast can explain *why* the Paste button can't directly
  // paste, instead of saying something generic.
  const insecureLocal = location.protocol === "http:" &&
    !["localhost", "127.0.0.1"].includes(location.hostname);

  // Focus + place caret at end so the iOS keyboard appears with its
  // clipboard suggestion strip. The user can then one-tap the suggestion
  // OR long-press → Paste in the textarea — both faster than typing.
  const focusForManualPaste = () => {
    input.focus();
    input.setSelectionRange(input.value.length, input.value.length);
  };

  btn.addEventListener("click", async () => {
    if (!navigator.clipboard || !navigator.clipboard.readText) {
      focusForManualPaste();
      if (insecureLocal) {
        toast("iOS blocks clipboard reads over LAN HTTP. Tap the suggestion above the keyboard, or long-press → Paste.", 4500);
      } else {
        toast("Clipboard API unavailable here. Long-press the box → Paste.");
      }
      return;
    }
    try {
      const text = await navigator.clipboard.readText();
      if (!text) {
        focusForManualPaste();
        toast("Clipboard is empty.");
        return;
      }
      // Replace, don't append: each paste-and-action click is a fresh
      // operation. The previous textarea content + result panel are
      // cleared first so the next lookup/queue is unambiguous, not a
      // pile-up of past clipboards.
      const result = $(`#${inputId.replace("-input", "-result")}`);
      input.value = text;
      if (result) result.innerHTML = "";
      // Notify the bound clear-button (and any other listeners) that the
      // input changed, so disabled-state updates immediately.
      input.dispatchEvent(new Event("input", { bubbles: true }));
      focusForManualPaste();
      // Auto-run the card's primary action right after paste (look up /
      // add to queue), so a single tap finishes the whole flow.
      if (typeof runAfter === "function") {
        runAfter();
      }
    } catch (e) {
      // Most common failure: Safari blocks clipboard read outside a recent
      // user gesture, or the user denied the prompt.
      focusForManualPaste();
      toast("Couldn't read clipboard — tap the keyboard's paste suggestion or long-press → Paste.", 4500);
    }
  });
}
bindPasteButton({
  inputId: "lookup-input",
  pasteId: "lookup-paste",
  runAfter: () => runCheck({ inputId: "lookup-input", resultId: "lookup-result", saveToQueue: false }),
});
bindPasteButton({
  inputId: "queue-input",
  pasteId: "queue-input-paste",
  runAfter: () => runCheck({ inputId: "queue-input", resultId: "queue-result", saveToQueue: true }),
});

async function runCheck({ inputId, resultId, saveToQueue }) {
  const text = $(`#${inputId}`).value;
  const lines = text.split(/\n/).map((l) => l.trim()).filter((l) => l && !l.startsWith("#"));
  if (lines.length === 0) return;

  const out = $(`#${resultId}`);
  if (lines.length === 1) {
    await openAccount(lines[0], { resultId, saveToQueue });
  } else {
    try {
      const data = await api.post("/api/filter-list", { text, save_to_queue: saveToQueue });
      out.innerHTML = renderBulkResult(data);
      if (data.queue_added) {
        toast(`Added ${data.queue_added} to follow queue (${data.queue_total} total)`);
        loadQueue();
      }
      $$(".clickable-name", out).forEach((el) =>
        // Plain click → modal. Modifier-click → open IG profile in new tab.
        el.addEventListener("click", (e) => {
          if (e.metaKey || e.ctrlKey || e.shiftKey) {
            window.open(instagramUrl(el.dataset.username), "_blank", "noopener");
            return;
          }
          openAccountModal(el.dataset.username);
        })
      );
      const copyBtn = out.querySelector("#copy-pruned");
      if (copyBtn) {
        copyBtn.addEventListener("click", async () => {
          try {
            await navigator.clipboard.writeText(data.pruned_text);
            toast("Copied to clipboard");
          } catch {
            toast("Clipboard not available");
          }
        });
      }
    } catch (e) {
      toast(`Check failed: ${e.message}`);
    }
  }
}

function renderBulkResult(data) {
  // Group by status_kind so the most actionable shows first.
  const order = ["good", "warn", "info", "muted"];
  const groupedSeen = data.seen.slice().sort((a, b) => {
    const ai = order.indexOf(a.status_kind);
    const bi = order.indexOf(b.status_kind);
    return (ai < 0 ? 99 : ai) - (bi < 0 ? 99 : bi) || a.username.localeCompare(b.username);
  });

  const seenRow = (s) => `
    <div class="item bulk-row">
      <span class="clickable-name" data-username="${escapeAttr(s.username)}" title="Show history">${escapeHtml(s.username)}</span>
      <a class="ig-link" href="${escapeAttr(instagramUrl(s.username))}" target="_blank" rel="noopener" title="Open on Instagram">↗</a>
      <span class="status-pill status-${s.status_kind}">${escapeHtml(s.status)}</span>
    </div>`;

  const newRow = (n) => `
    <div class="item bulk-row">
      <a class="bulk-name-link" href="${escapeAttr(instagramUrl(n.username))}" target="_blank" rel="noopener">${escapeHtml(n.username)}</a>
      <a class="ig-link" href="${escapeAttr(instagramUrl(n.username))}" target="_blank" rel="noopener" title="Open on Instagram">↗</a>
    </div>`;

  const viewedRow = (v) => `
    <div class="item bulk-row">
      <span class="clickable-name" data-username="${escapeAttr(v.username)}" title="Show history">${escapeHtml(v.username)}</span>
      <a class="ig-link" href="${escapeAttr(instagramUrl(v.username))}" target="_blank" rel="noopener" title="Open on Instagram">↗</a>
      <span class="status-pill status-muted">👀 viewed${v.observed_at ? ` ${_fmtRelative(v.observed_at)}` : ""}</span>
    </div>`;

  const viewedList = data.viewed || [];

  return `
    <div class="result-section">
      <h3>Already seen (${data.seen.length})</h3>
      <p class="muted small">Tap name for history · arrow opens Instagram.</p>
      <div class="result-list">${
        groupedSeen.map(seenRow).join("") || "<div class=\"item muted\">(none)</div>"
      }</div>
    </div>
    <div class="result-section">
      <h3>👀 Viewed before, no interaction (${viewedList.length})</h3>
      <p class="muted small">You've opened their profile via the extension overlay before, but never followed or requested. Worth a second look before re-adding.</p>
      <div class="result-list">${
        viewedList.map(viewedRow).join("") || "<div class=\"item muted\">(none)</div>"
      }</div>
    </div>
    <div class="result-section">
      <h3>New to you (${data.new.length})</h3>
      <p class="muted small">Never followed, never requested, never viewed via the extension. Safe to follow fresh.</p>
      <div class="result-list">${
        data.new.map(newRow).join("") || "<div class=\"item muted\">(none)</div>"
      }</div>
    </div>
    ${data.invalid.length ? `<div class="result-section"><h3>Couldn't parse (${data.invalid.length})</h3><div class="result-list">${data.invalid.map((i) => `<div class="item">${escapeHtml(i.input)} — ${escapeHtml(i.error)}</div>`).join("")}</div></div>` : ""}
    ${data.new.length ? `<button class="primary" id="copy-pruned">Copy new-only list to clipboard</button>` : ""}
  `;
}

// Format an ISO timestamp as "5h ago" / "3 days ago" for compact
// display next to the viewed-before pill. Returns "" if the
// timestamp is unparseable.
function _fmtRelative(isoStr) {
  if (!isoStr) return "";
  try {
    const t = new Date(isoStr).getTime();
    if (!t) return "";
    const ms = Date.now() - t;
    if (ms < 0) return "just now";
    const s = Math.floor(ms / 1000);
    if (s < 60) return `${s}s ago`;
    const m = Math.floor(s / 60);
    if (m < 60) return `${m}m ago`;
    const h = Math.floor(m / 60);
    if (h < 24) return `${h}h ago`;
    const d = Math.floor(h / 24);
    if (d < 30) return `${d}d ago`;
    const mo = Math.floor(d / 30);
    return `${mo}mo ago`;
  } catch { return ""; }
}

async function openAccount(account, { resultId = "lookup-result", saveToQueue = false } = {}) {
  try {
    const data = await api.get(`/api/lookup?account=${encodeURIComponent(account)}`);
    const result = $(`#${resultId}`);
    result.innerHTML = renderLookup(data);
    loadAccountNote(data.username);
    bindTagToggles(result, data.username, data.tags);
    // Record on every successful lookup so the user can scroll back
    // through accounts they've checked. Uses the resolved canonical
    // username (data.username) rather than the raw input — handles
    // pasted profile URLs, alias chains, and raw @-handles uniformly.
    if (data.username) _recordRecentLookup(data.username);

    if (saveToQueue && data.found === false) {
      try {
        const r = await api.post("/api/followup/add", {
          username: data.username,
          profile_url: data.profile_url,
          input: account,
        });
        if (r.added) {
          toast(`Added ${data.username} to follow queue (${r.total} total)`);
          loadQueue();
        }
      } catch (e) {
        console.warn("Couldn't add to queue:", e);
      }
    }
  } catch (e) {
    toast(`Lookup failed: ${e.message}`);
  }
}

/// Wait-time callout shown on the account-detail modal when:
///   - you currently follow them
///   - they don't currently follow you back
///   - the account is public-or-confirmed-public (private-pending is
///     a separate workflow — the Pending list handles those)
///
/// Uses `first_followed_snapshot.created_at` as the "you followed them"
/// anchor (snapshot-day resolution, close enough for a days-ago display).
/// Cross-references the cached 90th-percentile recommendation from the
/// Activity tab's public wait-times card; tints orange when past-threshold.
function renderWaitCallout(data) {
  if (!data || !data.currently_following) return "";
  if (data.currently_follower) return "";
  // Private accounts: skip unless the user has confirmed now_public.
  // A private-pending or private-accepted-but-not-following-back is
  // a different workflow (withdraw request via the Pending list).
  const obs = data.observation;
  const isPrivate = (data.privacy === "likely_private") || (obs?.is_private === true);
  if (isPrivate && !data.tags?.now_public) return "";
  const since = data.first_followed_snapshot?.created_at;
  if (!since) return "";
  const sinceTs = Math.floor(Date.parse(since) / 1000);
  if (!Number.isFinite(sinceTs)) return "";
  const wait = Math.floor(Date.now() / 1000) - sinceTs;
  if (wait <= 0) return "";
  const rec = window._publicWaitRecommendation;
  const past = !!(rec && wait > rec.recSeconds);
  const emoji = past ? "⚠" : "⏱";
  const tail = rec
    ? ` ${past ? "Past your" : "Within your"} ${rec.recDays}-day threshold (90% of public follow-backs).`
    : " Open the Activity tab once to compute a recommended threshold.";
  return `
    <div class="wait-callout ${past ? "wait-callout-past" : ""}">
      <span class="wait-emoji">${emoji}</span>
      <span>You've been following without a follow-back for <strong>${escapeHtml(fmtWait(wait))}</strong>.${tail}</span>
    </div>
  `;
}

function renderLookup(data) {
  const url = instagramUrl(data.username);
  if (!data.found) {
    return `
      <div class="account-detail">
        <h3>${escapeHtml(data.username)}</h3>
        <div class="url"><a href="${escapeAttr(url)}" target="_blank" rel="noopener">${escapeHtml(url)}</a></div>
        <p class="muted">Never seen in any snapshot.</p>
        ${renderTagToggles(data.tags)}
        <div class="account-note-block" data-username="${escapeAttr(data.username)}">
          <h4 class="account-note-h">Notes</h4>
          <textarea class="account-note-input" data-username="${escapeAttr(data.username)}" placeholder="Where you met, why you tagged them, etc."></textarea>
          <div class="account-note-actions">
            <button class="account-note-save" data-action="save-note" data-username="${escapeAttr(data.username)}">Save</button>
            <span class="account-note-status" data-username="${escapeAttr(data.username)}"></span>
          </div>
        </div>
      </div>
    `;
  }
  // Live profile facts captured by the browser extension when the user
  // last visited this account on instagram.com. Optional — empty if the
  // extension hasn't observed this profile yet.
  const obs = data.observation;
  const obsBlock = obs ? `
    <div class="obs-block">
      <div class="obs-head">
        <span class="obs-label">Live page facts</span>
        <span class="muted small">observed ${escapeHtml(fmtDate(obs.observed_at?.slice(0, 10)) || "")}</span>
      </div>
      ${obs.display_name ? `<div class="obs-name">${escapeHtml(obs.display_name)}${obs.verified ? ' <span class="obs-check">✓</span>' : ""}</div>` : (obs.verified ? `<div class="obs-name"><span class="obs-check">✓ verified</span></div>` : "")}
      ${(obs.post_count != null || obs.follower_count != null || obs.following_count != null) ? `<div class="obs-counts">${[
        obs.post_count != null ? `<strong>${obs.post_count.toLocaleString()}</strong> posts` : "",
        obs.follower_count != null ? `<strong>${obs.follower_count.toLocaleString()}</strong> followers` : "",
        obs.following_count != null ? `<strong>${obs.following_count.toLocaleString()}</strong> following` : "",
      ].filter(Boolean).join(" · ")}</div>` : ""}
      ${obs.bio ? `<div class="obs-bio">${escapeHtml(obs.bio)}</div>` : ""}
      ${obs.external_link ? `<div class="obs-link"><a href="${escapeAttr(obs.external_link)}" target="_blank" rel="noopener">${escapeHtml(obs.external_link)}</a></div>` : ""}
      ${obs.is_private === true ? `<div class="obs-private">🔒 private</div>` : ""}
      ${(() => {
        const s = obs.follow_button_state;
        if (!s) return "";
        const labels = {
          requested:               "🔵 you sent a follow request (button: Requested)",
          following:               "🟢 you currently follow them (button: Following)",
          not_following:           "⚪ you don't follow them yet (button: Follow)",
          follow_back_available:   "🟡 they follow you, you don't yet (button: Follow back)",
        };
        const label = labels[s] || `button: ${s}`;
        const when = obs.follow_state_changed_at
          ? ` · changed ${escapeHtml(fmtDate(obs.follow_state_changed_at.slice(0, 10)) || "")}`
          : "";
        return `<div class="obs-button-state">${label}${when}</div>`;
      })()}
    </div>
  ` : "";

  // One-line relationship status — the dossier's headline. Built from the
  // payload's currently_* booleans; tone follows the two-signal budget
  // (sage = mutual, amber = one-sided drift-in-waiting).
  const statusLine = (() => {
    const f = data.currently_following, r = data.currently_follower;
    const p = data.currently_pending, i = data.currently_incoming_request;
    let text, tone = "";
    if (f && r) { text = "Mutual — you follow each other"; tone = "sage"; }
    else if (r && p) { text = "Follows you · your request pending"; }
    else if (f) { text = "You follow · no follow-back"; tone = "amber"; }
    else if (p) { text = "Request pending"; }
    else if (r) { text = "Follows you · you don't follow"; }
    else if (i) { text = "Wants to follow you"; }
    else { text = "No current relationship"; }
    // "since <date>" only when this is the one-and-only follow run — on
    // re-follows the first-run date would mislead. Prefer IG's own follow
    // timestamp over the snapshot ingest date.
    let since = "";
    if (f && data.follow_runs_count === 1) {
      const ts = data.you_first_ts
        ? new Date(data.you_first_ts * 1000)
        : (data.first_followed_snapshot?.created_at ? new Date(data.first_followed_snapshot.created_at) : null);
      if (ts && !isNaN(ts)) {
        since = ` · since ${ts.toLocaleDateString("en-US", { month: "short", day: "numeric", year: "numeric" })}`;
      }
    }
    return `<div class="dossier-status ${tone}">${escapeHtml(text)}${escapeHtml(since)}</div>`;
  })();

  // "Who moved first" verdict — /api/lookup has carried first_mover +
  // you_first_ts/them_first_ts for the extension overlay and the iOS strip;
  // the web dossier finally renders its own headline field.
  const firstMover = (() => {
    if (!data.first_mover) return "";
    const fmt = (ts) => new Date(ts * 1000).toLocaleDateString("en-US", { month: "short", day: "numeric", year: "numeric" });
    const verb = (k) => (k === "request" ? "requested" : "followed");
    let line;
    if (data.first_mover === "tie") {
      line = `Same moment — both ${verb(data.you_first_kind)} ${fmt(data.you_first_ts)}`;
    } else if (data.first_mover === "you") {
      line = `You moved first — ${verb(data.you_first_kind)} ${fmt(data.you_first_ts)}`
           + (data.them_first_ts ? ` · they ${verb(data.them_first_kind)} ${fmt(data.them_first_ts)}` : "");
    } else {
      line = `They moved first — ${verb(data.them_first_kind)} ${fmt(data.them_first_ts)}`
           + (data.you_first_ts ? ` · you ${verb(data.you_first_kind)} ${fmt(data.you_first_ts)}` : "");
    }
    return `<div class="first-mover${data.first_mover === "them" ? " sage" : ""}">${escapeHtml(line)}</div>`;
  })();

  return `
    <div class="account-detail">
      <div class="dossier-id">
        <div class="dossier-id-txt">
          <h3>${escapeHtml(data.username)}</h3>
          <div class="url"><a href="${escapeAttr(url)}" target="_blank" rel="noopener">${escapeHtml(url)}</a></div>
        </div>
      </div>
      ${statusLine}
      ${renderTagToggles(data.tags)}
      <div class="account-note-block" data-username="${escapeAttr(data.username)}">
        <h4 class="account-note-h">Notes</h4>
        <textarea class="account-note-input" data-username="${escapeAttr(data.username)}" placeholder="Where you met, why you tagged them, etc."></textarea>
        <div class="account-note-actions">
          <button class="account-note-save" data-action="save-note" data-username="${escapeAttr(data.username)}">Save</button>
          <span class="account-note-status" data-username="${escapeAttr(data.username)}"></span>
        </div>
      </div>
      ${renderWaitCallout(data)}
      ${firstMover}
      <div class="journey-block" data-username="${escapeAttr(data.username)}" data-aliases="${escapeAttr((data.aliases || []).join(","))}"></div>
      ${data.aliases && data.aliases.length > 1 ? `<div class="warn-banner info-banner">↪ This account has been renamed. Aliases (oldest → newest): ${data.aliases.map((a) => a === data.username ? `<strong>${escapeHtml(a)}</strong>` : `<a href="#" class="alias-link" data-username="${escapeAttr(a)}">${escapeHtml(a)}</a>`).join(" → ")}</div>` : ""}
      ${data.follow_runs_count > 1 ? `<div class="warn-banner">⚠ You've followed this person <strong>${data.follow_runs_count} separate times</strong> across history.</div>` : ""}
      ${data.follower_runs_count > 1 ? `<div class="warn-banner">⚠ They've followed you <strong>${data.follower_runs_count} separate times</strong> across history.</div>` : ""}
      <div class="facts">
        ${(() => {
          const confirmed = data.observation?.is_private === true;
          // Privacy rule:
          //  now_public tagged → "🌐 public (you confirmed)" — user verified
          //  banner / pending  → "🔒 private" (100% certain)
          //  ever-pending      → "🔒 private" (un-hedged; flip handled by tag)
          //  likely_public     → "🌐 likely public" (always hedged)
          if (data.tags?.now_public) return `<div class="row"><span class="key">Privacy</span><span>🌐 public (you confirmed)</span></div>`;
          if (confirmed) return `<div class="row"><span class="key">Privacy</span><span>🔒 private</span></div>`;
          if (data.privacy === "likely_private") return `<div class="row"><span class="key">Privacy</span><span>🔒 private</span></div>`;
          if (data.privacy === "likely_public") return `<div class="row"><span class="key">Privacy</span><span>🌐 likely public</span></div>`;
          return "";
        })()}
        <div class="row"><span class="key">Ever followed</span><span>${data.ever_followed ? `yes (${data.follow_runs_count}× run${data.follow_runs_count === 1 ? "" : "s"})` : "no"}</span></div>
        <div class="row"><span class="key">Ever requested</span><span>${data.ever_requested ? "yes" : "no"}</span></div>
        <div class="row"><span class="key">Ever followed you</span><span>${data.ever_was_follower ? `yes (${data.follower_runs_count}× run${data.follower_runs_count === 1 ? "" : "s"})` : "no"}</span></div>
        ${data.first_followed_snapshot ? `<div class="row"><span class="key">First in following</span><span>#${data.first_followed_snapshot.snapshot_id} ${escapeHtml(cleanLabel(data.first_followed_snapshot.label))}</span></div>` : ""}
        ${data.last_followed_snapshot ? `<div class="row"><span class="key">Last in following</span><span>#${data.last_followed_snapshot.snapshot_id} ${escapeHtml(cleanLabel(data.last_followed_snapshot.label))}</span></div>` : ""}
        ${data.first_requested_snapshot ? `<div class="row"><span class="key">First requested</span><span>#${data.first_requested_snapshot.snapshot_id} ${escapeHtml(cleanLabel(data.first_requested_snapshot.label))}</span></div>` : ""}
        ${data.last_requested_snapshot ? `<div class="row"><span class="key">Last requested</span><span>#${data.last_requested_snapshot.snapshot_id} ${escapeHtml(cleanLabel(data.last_requested_snapshot.label))}</span></div>` : ""}
      </div>
      ${obsBlock}
      <button class="primary" data-action="show-history" data-username="${escapeAttr(data.username)}">Show full history</button>
    </div>
  `;
}

function cssEscape(s) {
  if (typeof CSS !== "undefined" && CSS.escape) return CSS.escape(s);
  return String(s).replace(/[^a-zA-Z0-9_-]/g, "\\$&");
}

// Per-account follow journey: finds every activity-log event for the
// account (including its prior aliases if it was renamed) and renders a
// compact chronological strip in the modal. Sources from `_activityData`
// when it's already loaded; lazy-loads /api/activity-log otherwise so
// modals opened from the home/lists tabs don't fail. Cached SWR — the
// first call is the only slow one.
async function renderJourneyForModal(username, aliases) {
  const block = document.querySelector(
    `.journey-block[data-username="${cssEscape(username)}"]`
  );
  if (!block) return;
  // Match any of the alias chain — events emitted under prior usernames
  // belong to the same person and should appear in the same journey.
  const names = new Set([username, ...(aliases || [])]);
  const ticket = activityRequest;
  let events = _activityData;
  if (!events) {
    try {
      const data = await api.get("/api/activity-log");
      if (ticket !== activityRequest) return;
      if (!Array.isArray(data?.events)) throw new Error("Activity unavailable");
      _activityData = data.events;
      events = _activityData;
    } catch {
      return;
    }
  }
  // Sanity: if the modal closed or moved on while we were loading,
  // bail rather than render into a stale node.
  if (!block.isConnected) return;
  const mine = events.filter((e) => names.has(e.username));
  if (!mine.length) return;
  const cap = 30;
  const shown = mine.slice(0, cap);
  const rows = shown.map((e) => {
    const meta = ACTIVITY_KIND_META[e.kind] || { label: e.kind, cls: "muted" };
    const detail = activityTimeDetail(e);
    const t = detail || (e.timestamp || "").slice(0, 16).replace("T", " ");
    return `
      <div class="journey-step">
        <span class="al-kind-pill al-${meta.cls}">${escapeHtml(meta.label)}</span>
        <span class="muted small">${escapeHtml(t)}</span>
      </div>
    `;
  }).join("");
  const more = mine.length > cap
    ? `<div class="muted small journey-more">+${mine.length - cap} earlier events — see Activity log</div>`
    : "";
  block.innerHTML = `
    <h4 class="journey-h">📜 Journey (${mine.length} event${mine.length === 1 ? "" : "s"})</h4>
    <div class="journey-list">${rows}${more}</div>
  `;
}

// Free-form per-account note. Loaded async after the modal renders so
// we don't block paint while we hit the DB. Empty notes leave the
// textarea blank but the block still shows so the user can add one.
async function loadAccountNote(username) {
  const ta = document.querySelector(`.account-note-input[data-username="${cssEscape(username)}"]`);
  if (!ta) return;
  try {
    const r = await fetch(`/api/note/${encodeURIComponent(username)}`);
    if (!r.ok) return;
    const data = await r.json();
    ta.value = data.note || "";
  } catch {
    /* leave blank — note is non-critical */
  }
}


// One delegated handler at document level so both openAccount and
// openAccountModal paths get save behavior without manual binding.
// renderLookup may also be re-run on tag toggles, which would discard
// any direct addEventListener — delegation is the only pattern that
// survives that.
document.addEventListener("click", async (e) => {
  const btn = e.target.closest('button[data-action="save-note"]');
  if (!btn) return;
  const username = btn.dataset.username;
  if (!username) return;
  const ta = document.querySelector(
    `.account-note-input[data-username="${cssEscape(username)}"]`
  );
  const status = document.querySelector(
    `.account-note-status[data-username="${cssEscape(username)}"]`
  );
  if (!ta) return;
  btn.disabled = true;
  if (status) status.textContent = "Saving…";
  try {
    const r = await fetch("/api/note", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ username, note: ta.value }),
    });
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    if (status) {
      status.textContent = "Saved ✓";
      setTimeout(() => { if (status) status.textContent = ""; }, 1500);
    }
  } catch (err) {
    if (status) status.textContent = `Failed: ${err.message}`;
  } finally {
    btn.disabled = false;
  }
});

function renderTagToggles(tags) {
  return `
    <div class="tag-toggles">
      <button class="tag-toggle ${tags.favorite ? "active" : ""}" data-flag="favorite">★ Favorite</button>
      <button class="tag-toggle ${tags.star ? "active" : ""}" data-flag="star">⭐ Star</button>
      <button class="tag-toggle ${tags.want_remove ? "active" : ""}" data-flag="want_remove">✦ Want-remove</button>
      <button class="tag-toggle ${tags.watchlist ? "active" : ""}" data-flag="watchlist">↺ Wait-back</button>
      <button class="tag-toggle ${tags.to_follow ? "active" : ""}" data-flag="to_follow">👤 To follow</button>
      <button class="tag-toggle ${tags.deactivated ? "active" : ""}" data-flag="deactivated">⚠ Deactivated</button>
      <button class="tag-toggle ${tags.unavailable ? "active" : ""}" data-flag="unavailable">✕ Unavailable</button>
      <button class="tag-toggle ${tags.random_request ? "active" : ""}" data-flag="random_request">🎲 Random request</button>
      <button class="tag-toggle ${tags.now_public ? "active" : ""}" data-flag="now_public">🌐 Now public</button>
    </div>
  `;
}

let modalTaggedDirty = false;
function bindTagToggles(root, username, currentTags) {
  $$(".tag-toggle", root).forEach((btn) => {
    btn.addEventListener("click", async () => {
      const flag = btn.dataset.flag;
      const willBe = !btn.classList.contains("active");
      try {
        const result = await api.post("/api/tags", { account: username, flag, value: willBe });
        btn.classList.toggle("active", result[flag]);
        toast(`${flag} ${result[flag] ? "added" : "removed"}`);
        modalTaggedDirty = true;
        // Don't reload home synchronously — bucket counts on the home tab
        // aren't visible from inside the modal, and reloading mid-toggle
        // adds a noticeable delay. closeModal handles the refresh on exit.
      } catch (e) {
        toast(`Failed: ${e.message}`);
      }
    });
  });
  const histBtn = root.querySelector('[data-action="show-history"]');
  if (histBtn) histBtn.addEventListener("click", () => showHistory(histBtn.dataset.username));

  // Click on any past alias in the rename banner to navigate to that account.
  $$(".alias-link", root).forEach((el) =>
    el.addEventListener("click", (e) => {
      e.preventDefault();
      e.stopPropagation();
      openAccountModal(el.dataset.username);
    })
  );
}

// ---------- account modal (used from list/alert clicks) ----------

const modal = $("#account-modal");
let _modalReturnFocus = null;  // element to refocus when the modal closes (a11y)
// Animated hide for the dossier side-peek/sheet: play the 170ms exit
// animation, then actually hide. Every close path funnels through here so
// the exit always animates; re-opening mid-animation cancels the timer.
let _modalCloseTimer = null;
let profileRequest = 0;
function hideAccountModal() {
  ++profileRequest;
  if (modal.hidden) return;
  clearTimeout(_modalCloseTimer);
  modal.classList.add("closing");
  _modalCloseTimer = setTimeout(() => {
    modal.classList.remove("closing");
    modal.hidden = true;
    document.documentElement.style.overflow = "";  // release the scroll lock
  }, 170);
}
function closeModal() {
  if (modal.classList.contains("closing")) return;  // exit already in flight
  // Restore focus to whatever opened the modal (keyboard a11y) regardless of
  // which close path runs below.
  if (_modalReturnFocus && _modalReturnFocus.focus) { _modalReturnFocus.focus(); _modalReturnFocus = null; }
  // If a history entry was pushed when the modal opened, calling
  // history.back() lets the popstate handler hide the modal and decide
  // whether a data refresh is warranted. Otherwise just hide directly.
  if (history.state?.modal) {
    history.back();
    return;  // popstate handler will run; don't double-handle here
  }
  hideAccountModal();
  if (modalTaggedDirty) {
    modalTaggedDirty = false;
    const view = history.state?.view || "lists";
    if (view === "lists") loadLists();
    else if (view === "home") loadHome();
  }
}
$$("[data-close]").forEach((el) => el.addEventListener("click", closeModal));
// Escape closes the account modal (keyboard a11y); the missing-files modal has
// its own Escape handler, and both are guarded on their own visibility.
// Escape while typing in a field only blurs it — closing would silently
// discard an unsaved note. Tab is trapped inside the open dialog.
window.addEventListener("keydown", (e) => {
  if (!modal || modal.hidden) return;
  if (e.key === "Escape") {
    const ae = document.activeElement;
    if (ae && modal.contains(ae) && (ae.tagName === "TEXTAREA" || ae.tagName === "INPUT")) {
      ae.blur();
      return;
    }
    closeModal();
    return;
  }
  if (e.key === "Tab" && !modal.classList.contains("closing")) {
    const els = [...modal.querySelectorAll('button, a[href], input, select, textarea, [tabindex]:not([tabindex="-1"])')]
      .filter((el) => !el.disabled && el.offsetParent !== null);
    if (!els.length) return;
    const first = els[0], last = els[els.length - 1];
    const inside = modal.contains(document.activeElement);
    if (e.shiftKey && (!inside || document.activeElement === first)) {
      e.preventDefault(); last.focus();
    } else if (!e.shiftKey && (!inside || document.activeElement === last)) {
      e.preventDefault(); first.focus();
    }
  }
});

// ── Missing-IG-files modal ────────────────────────────────────────────
// Self-contained (its own data-mf-close attr + handlers) so it doesn't
// get entangled with the account modal's history/pushState logic.
function openMissingFilesModal(imports) {
  const withMissing = (imports || []).filter(
    (r) => r.missing_files && r.missing_files.length
  );
  const blocks = withMissing.map((r) => `
    <div class="mf-import">
      <div class="mf-import-head">Snapshot #${r.snapshot_id} · <code>${escapeHtml(cleanLabel(r.label))}</code></div>
      <ul class="mf-list">
        ${r.missing_files.map((f) => `<li>${escapeHtml(f)}</li>`).join("")}
      </ul>
    </div>
  `).join("");
  const content = $("#missing-files-content");
  if (content) {
    content.innerHTML = `
      <h3 class="mf-title">⚠ Missing Instagram files</h3>
      <p class="mf-note">Instagram left these files out of the export, so the
      related lists may be incomplete. It usually means that list was empty
      Instagram-side, or the export was partial — re-exporting later normally
      fills them back in.</p>
      ${blocks}
    `;
  }
  const m = $("#missing-files-modal");
  if (m) m.hidden = false;
}
function closeMissingFilesModal() {
  const m = $("#missing-files-modal");
  if (m) m.hidden = true;
}
$$("[data-mf-close]").forEach((el) =>
  el.addEventListener("click", closeMissingFilesModal)
);
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") {
    const m = $("#missing-files-modal");
    if (m && !m.hidden) closeMissingFilesModal();
  }
});

// Track which view + list-kind is currently rendered, so popstate can
// distinguish "user closed a modal back to the same list" from "user
// actually navigated to a different view." Updated by showView() and
// loadLists() at the end of each render.
let _renderedView = "home";
let _renderedListKind = null;

// Browser back/forward integration.
window.addEventListener("popstate", (e) => {
  const state = e.state || {};
  const goingToView = state.view || "home";
  const goingToListKind = state.listKind || null;
  console.debug("[IGT] popstate", {
    state, goingToView, goingToListKind,
    modalHidden: modal.hidden,
    rendered: { view: _renderedView, listKind: _renderedListKind },
    dirty: modalTaggedDirty,
  });

  // Case 1: popping out of a modal back to the same view+list.
  // Just hide the modal — DO NOT re-render the underlying view, since
  // re-rendering destroys scroll position and shows a loading spinner
  // for no benefit. This is the main fix for "page reloads when I
  // close a modal." Only refresh when a tag was actually changed
  // inside the modal (modalTaggedDirty).
  if (!modal.hidden && !state.modal
      && goingToView === _renderedView
      && goingToListKind === _renderedListKind) {
    hideAccountModal();
    if (modalTaggedDirty) {
      modalTaggedDirty = false;
      if (goingToView === "lists") loadLists();
      else if (goingToView === "home") loadHome();
    }
    console.debug("[IGT] popstate → modal-only close, no reload");
    return;
  }
  console.debug("[IGT] popstate → falling through to view re-render");

  // Case 2: popping forward into a modal that was closed earlier.
  if (modal.hidden && state.modal) {
    openAccountModal(state.modal, false);
    return;
  }

  // Case 3: any actual view / list change — re-render appropriately.
  // Arm scroll-restore for the destination route so back/forward
  // returns the user to where they were on that route.
  _markScrollRestorePending();
  if (!modal.hidden && !state.modal) hideAccountModal();
  $$(".tab").forEach((t) => t.classList.toggle("active", t.dataset.view === goingToView));
  $$(".view").forEach((v) => v.classList.toggle("active", v.dataset.view === goingToView));
  if (goingToView === "lists") {
    if (goingToListKind && [...select.options].some((o) => o.value === goingToListKind)) {
      select.value = goingToListKind;
    }
    loadLists();
  } else if (goingToView === "check") loadQueue();
  else if (goingToView === "activity") loadActivityLog();
  else if (goingToView === "history") loadHistory();
  else if (goingToView === "home" || goingToView === "snapshots") loadHome();
  modalTaggedDirty = false;
});

// Bootstrap initial state from URL hash. NOTE: must run AFTER all the
// `const select = ...` etc. declarations later in this file have been
// initialized — `goToList` references `select`, which is in the
// temporal dead zone if we run the bootstrap inline here. Called from
// the boot section at the bottom of the file.
// Returns the view name we resolved to ("home" / "lists" / etc.) so the
// caller can skip loadHome() when we landed somewhere else. Without this
// return, page reload + Cmd+Shift+T (reopen closed tab) used to bounce
// the user back to Home: history.state was restored by the browser,
// the if-no-state branch was skipped, and the default DOM .active
// class on the home view stuck — so even though state said "lists",
// nothing in the DOM updated.
function bootstrapHistory() {
  _markScrollRestorePending();
  // Reload / restore-tab case: history.state survives across reloads,
  // so honor it. Drives showView so the DOM reflects what state says.
  if (history.state && history.state.view) {
    const view = history.state.view;
    const kind = history.state.listKind;
    if (view === "lists" && kind) {
      goToList(kind, false);
      return view;
    }
    showView(view, false);
    return view;
  }
  // Fresh tab / no state — fall back to the URL hash.
  const hash = location.hash.slice(1);
  if (hash) {
    const [view, kind] = hash.split("/");
    if (view) {
      if (view === "lists" && kind) {
        history.replaceState({ view: "lists", listKind: kind }, "", `#lists/${kind}`);
        // Use goToList — it handles dropdown population via
        // buildListKindOptions() when the option isn't there yet,
        // sets the right sort default per bucket-vs-non-bucket
        // kind, and calls loadLists. The previous inline path
        // skipped buildListKindOptions, so on a fresh tab the
        // select had no options → select.value never got set →
        // loadLists ran with no kind → "Loading list…" forever.
        goToList(kind, false);
        return view;
      }
      history.replaceState({ view }, "", `#${view}`);
      showView(view, false);
      return view;
    }
  }
  history.replaceState({ view: "home" }, "", "");
  return "home";
}

async function openAccountModal(username, push = true) {
  const ticket = ++profileRequest;
  // Open the modal immediately with a spinner — feedback that the click
  // registered. The first lookup is sometimes uncached (1+ seconds for
  // accounts with many snapshots) so a blank modal would feel broken.
  $("#account-detail").innerHTML =
    `<div class="loading-card"><span class="spinner"></span>Loading ${escapeHtml(username)}…</div>`;
  armLoadingElapsed($("#account-detail"));
  // Cancel any in-flight exit animation (e.g. back→forward through history)
  // so a re-open never inherits a pending hide.
  clearTimeout(_modalCloseTimer);
  modal.classList.remove("closing");
  modal.hidden = false;
  // Lock the page behind the dossier (wheel over the backdrop was scrolling
  // the list underneath) and start account→account navigation at the top
  // instead of inheriting the previous account's scroll offset.
  document.documentElement.style.overflow = "hidden";
  const _mBody = modal.querySelector(".modal-body");
  if (_mBody) _mBody.scrollTop = 0;
  _modalReturnFocus = document.activeElement;
  requestAnimationFrame(() => modal.querySelector(".modal-close")?.focus());
  if (push) {
    history.pushState({ modal: username, view: history.state?.view, listKind: history.state?.listKind }, "", "");
  }
  try {
    const data = await api.get(`/api/lookup?account=${encodeURIComponent(username)}`);
    if (ticket !== profileRequest) return;
    $("#account-detail").innerHTML = renderLookup(data);
    bindTagToggles($("#account-detail"), data.username, data.tags);
    loadAccountNote(data.username);
    renderJourneyForModal(data.username, data.aliases || []);
  } catch (e) {
    if (ticket !== profileRequest) return;
    $("#account-detail").innerHTML =
      `<div class="warn-banner">Couldn't load ${escapeHtml(username)}: ${escapeHtml(e.message)}</div>`;
  }
}

async function showHistory(username) {
  // Never rebuild #account-detail's innerHTML here: reassigning it recreates
  // every node and silently kills all bound listeners (tag toggles, alias
  // links, this very button). Render into a reused child instead.
  const detail = $("#account-detail");
  const btn = detail.querySelector('[data-action="show-history"]');
  if (btn) { btn.disabled = true; btn.textContent = "Loading…"; }
  try {
    const data = await api.get(`/api/history?username=${encodeURIComponent(username)}`);
    let list = detail.querySelector(".history-list");
    if (!list) {
      list = document.createElement("div");
      list.className = "history-list";
      detail.appendChild(list);
    }
    list.innerHTML = `<h3>History</h3>` + data.history
      .map(
        (h) => `<div class="row"><span>#${h.snapshot_id} ${escapeHtml(cleanLabel(h.label))}</span><span class="statuses">${escapeHtml(h.statuses.join(", "))}</span></div>`
      )
      .join("");
  } catch (e) {
    toast(`History failed: ${e.message}`);
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = "Show full history"; }
  }
}

// ---------- lists ----------

// Per-list description shown above the search bar when a list is open.
// Keep each one short — one or two sentences max — so it explains the
// definition without becoming a wall of text.
const LIST_DESCRIPTIONS = {
  everyone:                     "Every account that has appeared in any of your IG export tables across all imported snapshots — followers, following, pending, recently_unfollowed, or incoming follow requests. The widest possible 'have I ever interacted with this account?' set.",
  all_followers:                "Accounts currently following you, per the latest snapshot. Excludes accounts you've tagged deactivated / unavailable / random_request.",
  all_following:                "Accounts you currently follow, per the latest snapshot, plus extension-confirmed follows that haven't been ingested into a snapshot yet.",
  mutuals:                      "Accounts that follow you AND that you follow.",
  public_mutuals:               "Mutuals whose privacy is public — either inferred 'likely public' from snapshot history or manually flipped via the now_public tag. Use this list to spot the public accounts that have followed you back (no request gate). New entries also fire a 🌐 follow-back alert.",
  private_following:            "Accounts you currently follow that are private. Inferred from snapshot history — accounts that required a request before becoming visible. Manual now_public tag overrides toward Public following.",
  public_following:             "Accounts you currently follow that are public (or manually flipped via now_public). These are accounts you could follow instantly without a request.",
  they_followed_first:          "Mutuals where THEY followed YOU first — IG's per-row export_timestamp on their follow of you predates your follow of them. Useful for spotting who's been actively engaging vs. who you initiated. Skips users with missing timestamps on either side (older imports may lack the data).",
  you_followed_first:           "Mutuals where YOU followed THEM first — your follow timestamp predates theirs. The complement of 'they followed first'. Skips users with missing timestamps.",
  not_following_you_back:       "Accounts you follow but who don't follow you back. Excludes accounts who've sent you an incoming request you haven't acted on (those are 'requesting to follow back', not 'doesn't follow back').",
  feeder_accounts:              "Accounts that follow you but you don't follow them. The opposite side of 'Don't follow you back'.",
  pending:                      "Outbound follow requests you've sent that haven't been accepted yet, including extension-confirmed pending requests not yet visible in the IG export.",
  incoming_requests:            "Inbound follow requests you haven't approved or rejected yet. Pulled directly from the latest IG export.",
  renamed:                      "Accounts whose username changed across snapshots. Detected by sharing the same IG follow timestamp across non-overlapping snapshot ranges (IG preserves the timestamp through renames).",
  ever_unfollowed_you:          "Broad event log: every account that has ever stopped following you, regardless of who initiated, whether you reciprocated, or any tags. Includes pure inbound unfollows + both halves of every mutual break, including spam-tagged accounts. The noise-filtered, opinionated version is 🐀 Rats below. Accounts that re-followed later still appear here — check the 'current relation' label on each row.",
  rats:                         "🐀 The opinionated 'people who unfollowed me first' list. Includes pure inbound unfollows AND mutual breaks where THEY unfollowed first (you may or may not have unfollowed back later). Excludes mutual breaks where you initiated, accounts tagged 🎲 random_request, and accounts tagged ✕ unavailable (page-not-found — you can't act on them anymore). Doesn't filter on whether you currently follow them or not — the historical event is the point.",
  mutual_break_you_first:       "Mutual unfollows where you initiated: your unfollow timestamp is strictly before the last snapshot they appeared as a follower. They were still following you at the moment you unfollowed; they likely unfollowed back later.",
  mutual_break_they_first:      "Mutual unfollows where they likely initiated, OR the events fell within the same snapshot window and we can't distinguish precisely. Catch-all for everything that isn't clearly 'you-first'.",
  ever_removed_you_as_follower: "Accounts that left your following list without you actively unfollowing them. Most often: account blocked you, deactivated, or was made unreachable.",
  you_unfollowed_ever:          "Every account you've ever unfollowed across all snapshots. Pulled from IG's recently_unfollowed log (which retains a few weeks per export, so this accumulates as snapshots are ingested).",
  still_follow_after_drop:      "Accounts who unfollowed you (or were ever in 'Ever unfollowed you') that you still currently follow. Useful for spotting one-sided relationships you might want to clean up.",
  ever_incoming_requests:       "Every account ever observed in your incoming-requests AND every account that has ever appeared in your followers (each follow implies a request happened — IG only retains the request log a few weeks but the resulting follow is permanent).",
  real_requests:                "Cumulative incoming requests, with random_request-tagged accounts excluded. The 'genuinely worth triaging' subset.",
  incoming_request_dropped:     "Accounts that requested to follow you but the request disappeared without becoming a follow. Either they withdrew their request, or you rejected/ignored it. From the snapshot data alone we can't tell which — both look the same.",
  ever_requested_outgoing:      "Every account you've ever sent a follow request to (pending) plus every account you've ever followed (each follow implied a request).",
  request_dropped:              "Your outbound follow requests that never made it into your following list — they declined, expired, or you cancelled. From snapshot data alone we can't tell which.",
  favorite:                     "Accounts you've manually starred. Manual labels — the tag persists across snapshots.",
  want_remove:                  "Accounts you've manually flagged for unfollowing later. Manual labels.",
  watchlist:                    "Accounts you're waiting on for a follow-back. Each row shows one of: 'request pending' (you sent a follow request, they haven't accepted), 'no follow back yet' (they accepted or it's public, but haven't followed you back), 'now follows back ✓' (mutual), or 'you've unfollowed' (you withdrew). Alerts fire after 7 days of waiting; favorites get higher priority.",
  to_follow:                    "👤 Accounts you've bookmarked to follow later. Use this for profiles you want to revisit before sending a request — e.g. private accounts you want to wait to follow strategically, or new finds you want to confirm before requesting. Auto-marks 'now following ✓' or 'request sent ✓' when the bookmark is fulfilled, so the list trims itself as you act on it.",
  star:                         "⭐ Stars — models, celebrities, creators, public figures. Distinct from ★ Favorite (which is for everyday people you actually know). Lets you bucket the two populations separately so 'favorite unfollowed you' alerts and similar don't conflate someone you met with a creator you fan-follow.",
  deactivated:                  "Accounts you've manually marked as gone (deactivated, deleted, blocked you). Auto-clears if they reappear in your followers (proof of life). Excluded from non-bucket lists.",
  unavailable:                  "Accounts where the extension landed on Instagram's 'Sorry, this page isn't available' state. Auto-clears if they reappear in your followers. Excluded from non-bucket lists.",
  random_request:               "Manual flag for incoming requests that look like spam / bots / random users. Excluded from 'real_requests' and other non-bucket lists.",
  now_public:                   "Accounts you've personally verified flipped from private to public. The historical pending evidence in your DB still says 'likely private', but you've checked their profile and confirmed they're now public. This tag overrides the privacy display to '🌐 public (you confirmed)' for those accounts. Use it for the rare flip case the inference can't detect on its own.",
  with_notes:                   "Every account you've saved a note on (Where you met, why you tagged them, etc.). Sourced directly from profile_tags.notes — does NOT require the account to currently follow you or be in your following list, so notes for accounts you've unfollowed (or who unfollowed you) stay discoverable. Disabled / unavailable / random_request tags don't filter this list either.",
};

const LIST_KINDS = [
  ["everyone", "Everyone you've ever interacted with"],
  ["all_followers", "All followers"],
  ["all_following", "All following"],
  ["mutuals", "Mutuals"],
  ["public_mutuals", "🌐 Public mutuals (followed back)"],
  ["public_following", "🌐 Public following"],
  ["private_following", "🔒 Private following"],
  ["they_followed_first", "🪄 They followed you first"],
  ["you_followed_first", "🪄 You followed them first"],
  ["private_accepted_no_follow_back", "🔒 Private accepted, no follow-back"],
  ["not_following_you_back", "Don't follow you back"],
  ["feeder_accounts", "Feeder accounts (follow you, you don't)"],
  ["pending", "Pending requests you sent"],
  ["incoming_requests", "Requests to follow you"],
  ["ever_incoming_requests", "Ever requested to follow you"],
  ["real_requests", "✓ Real requests (excl. random)"],
  ["incoming_request_dropped", "Removed their follow request"],
  ["ever_requested_outgoing", "Ever requested to follow"],
  ["request_dropped", "My follow request rejected"],
  ["ever_unfollowed_you", "Ever unfollowed you"],
  ["rats", "🐀 Rats"],
  ["mutual_break_you_first", "Mutual · you unfollowed first"],
  ["mutual_break_they_first", "Mutual · they unfollowed first"],
  ["ever_removed_you_as_follower", "Ever removed you as a follower"],
  ["you_unfollowed_ever", "You ever unfollowed"],
  ["still_follow_after_drop", "You still follow people who unfollowed you"],
  ["renamed", "Renamed accounts"],
  ["favorite", "★ Favorites"],
  ["star", "⭐ Stars (creators/celebs)"],
  ["want_remove", "✦ Want to remove"],
  ["watchlist", "↺ Wait-back"],
  ["to_follow", "👤 To follow"],
  ["deactivated", "⚠ Deactivated"],
  ["unavailable", "✕ Unavailable (page not found)"],
  ["random_request", "🎲 Random requests"],
  ["now_public", "🌐 Was private, now public"],
  ["with_notes", "📝 Has notes"],
];

const select = $("#list-kind");
function buildListKindOptions() {
  select.innerHTML = "";
  LIST_KINDS.forEach(([k, label]) => {
    const o = document.createElement("option");
    o.value = k;
    o.textContent = label;
    select.appendChild(o);
  });
  buildListKindPills();
}

// Visible list picker. Group the 19+ kinds so the user can scan them
// fast instead of opening a long dropdown. Each pill gets a count
// once loadLists has data.
const LIST_GROUPS = [
  { label: "Current",  kinds: ["everyone", "all_followers", "all_following", "mutuals", "public_mutuals", "public_following", "private_following", "they_followed_first", "you_followed_first", "private_accepted_no_follow_back", "not_following_you_back", "feeder_accounts", "pending", "incoming_requests", "renamed"] },
  { label: "History",  kinds: ["ever_unfollowed_you", "rats", "mutual_break_you_first", "mutual_break_they_first", "ever_removed_you_as_follower", "you_unfollowed_ever", "still_follow_after_drop"] },
  { label: "Requests", kinds: ["ever_incoming_requests", "real_requests", "incoming_request_dropped", "ever_requested_outgoing", "request_dropped"] },
  { label: "Tags",     kinds: ["favorite", "star", "want_remove", "watchlist", "to_follow", "deactivated", "unavailable", "random_request", "now_public", "with_notes"] },
];

// Cross-list intersection: cmd/ctrl+click (or long-press on touch) a pill
// to add it to the active set. The list view then shows accounts present
// in ALL selected lists. Plain click resets to single-list mode.
const _intersectKinds = new Set();
// Cross-list EXCLUDE (the complement of intersect): alt/option+click on
// desktop, or a second long-press on touch (cycles off → intersect →
// exclude → off). The list view then SUBTRACTS usernames present in any
// excluded list — answers questions like "to_follow that I don't currently
// follow yet" by primary=to_follow with exclude=all_following.
// Intersect + exclude on the same pill are mutually exclusive — moving a
// pill into one removes it from the other.
const _excludeKinds = new Set();

function buildListKindPills() {
  const wrap = $("#list-pills");
  if (!wrap) return;
  const labelOf = (k) => {
    const ent = LIST_KINDS.find(([key]) => key === k);
    return ent ? ent[1] : k;
  };
  // Strip leading icon from "★ Favorites" etc. for a cleaner pill — the
  // group already says "Tags" — and short-trim long labels.
  const display = (l) => {
    const stripped = l.replace(/^[★✦↺⚠✕]\s*/, "");
    return stripped;
  };
  const html = LIST_GROUPS.map((g) => {
    const pills = g.kinds
      .filter((k) => LIST_KINDS.some(([key]) => key === k))
      .map((k) => `<button type="button" class="kind-pill" data-kind="${k}">
        <span class="kind-name">${escapeHtml(display(labelOf(k)))}</span>
        <span class="kind-count" data-pill-count="${k}"></span>
      </button>`).join("");
    return `<div class="kind-group">
      <div class="kind-group-label">${escapeHtml(g.label)}</div>
      <div class="kind-group-pills">${pills}</div>
    </div>`;
  }).join("");
  wrap.innerHTML = html;
  $$(".kind-pill", wrap).forEach((btn) => {
    let touchTimer = null;

    const togglePillInIntersection = (k) => {
      if (k === select.value) return;        // self-combining is meaningless
      _excludeKinds.delete(k);               // mutually exclusive with exclude
      if (_intersectKinds.has(k)) _intersectKinds.delete(k);
      else _intersectKinds.add(k);
      refreshActivePill();
      loadLists();
    };

    const togglePillInExclude = (k) => {
      if (k === select.value) return;        // can't subtract the primary from itself
      _intersectKinds.delete(k);             // mutually exclusive with intersect
      if (_excludeKinds.has(k)) _excludeKinds.delete(k);
      else _excludeKinds.add(k);
      refreshActivePill();
      loadLists();
    };

    // Touch tri-state cycler: off → intersect → exclude → off. This is the
    // mobile parity for cmd-click (intersect) and alt-click (exclude); on a
    // phone we can't reliably express "two different modifiers" so we cycle
    // the pill's state on each long-press instead.
    const cyclePillTouchState = (k) => {
      if (k === select.value) return;
      if (_intersectKinds.has(k)) {
        _intersectKinds.delete(k);
        _excludeKinds.add(k);
      } else if (_excludeKinds.has(k)) {
        _excludeKinds.delete(k);
      } else {
        _intersectKinds.add(k);
      }
      refreshActivePill();
      loadLists();
    };

    btn.addEventListener("click", (e) => {
      const k = btn.dataset.kind;
      // Alt/Option+click → add/remove from exclude set (subtraction).
      if (e.altKey) {
        e.preventDefault();
        togglePillInExclude(k);
        return;
      }
      // Cmd/Ctrl+click → add/remove from intersection set (don't change primary).
      if (e.metaKey || e.ctrlKey) {
        e.preventDefault();
        togglePillInIntersection(k);
        return;
      }
      // Plain click → reset to single-list mode for this kind.
      _intersectKinds.clear();
      _excludeKinds.clear();
      if (select.value === k) {
        // Already primary AND no intersection — nothing changed visually.
        refreshActivePill();
        return;
      }
      select.value = k;
      // Programmatic value sets don't fire 'change' — dispatch manually
      // so the existing wiring (search reset, select-mode exit, loadLists)
      // runs the same way it would for a dropdown change.
      select.dispatchEvent(new Event("change"));
    });

    // Long-press on touch (~280ms) cycles the pill's state: off → intersect
    // → exclude → off. Replaces the desktop cmd/alt distinction we can't
    // express through a touch screen.
    btn.addEventListener("touchstart", (e) => {
      const k = btn.dataset.kind;
      touchTimer = setTimeout(() => {
        touchTimer = null;
        e.preventDefault();
        // Haptic feedback on iOS where supported.
        if (navigator.vibrate) navigator.vibrate(15);
        cyclePillTouchState(k);
      }, 280);
    }, { passive: true });
    const cancelTouch = () => {
      if (touchTimer) { clearTimeout(touchTimer); touchTimer = null; }
    };
    btn.addEventListener("touchend", cancelTouch);
    btn.addEventListener("touchmove", cancelTouch);
    btn.addEventListener("touchcancel", cancelTouch);
  });
  refreshActivePill();
}

function refreshActivePill() {
  const active = select.value;
  $$(".kind-pill").forEach((btn) => {
    const k = btn.dataset.kind;
    btn.classList.toggle("active", k === active);
    btn.classList.toggle("intersect", _intersectKinds.has(k));
    btn.classList.toggle("exclude", _excludeKinds.has(k));
  });
}

buildListKindOptions();
select.addEventListener("change", () => {
  // Reset the search when switching lists — different lists, different content.
  searchInput.value = "";
  searchClear.hidden = true;
  // Clear selection so actions cannot carry over to a different list.
  if (typeof setSelectMode === "function") setSelectMode(false);
  loadLists();
});

const sortSelect = $("#list-sort");
sortSelect.addEventListener("change", loadLists);

const _listExportBtn = $("#list-export-csv");
let _currentListExportItems = [];
let _currentListExportKind = "everyone";

// Per-list search bar. Filters DOM rows in place (no server roundtrip), matches
// case-insensitive substring against username AND any past aliases (so a renamed
// account is findable by its old handle). Esc clears.
const searchInput = $("#list-search");
const searchClear = $("#list-search-clear");
const searchCount = $("#search-count");

function applyListSearch() {
  const q = (searchInput.value || "").toLowerCase().trim();
  searchClear.hidden = q === "";
  const out = $("#list-output");
  const rows = $$(".list-row", out);
  const sections = $$(".list-section", out);
  if (rows.length === 0) {
    searchCount.hidden = true;
    if (typeof updateFilterCounts === "function") updateFilterCounts(rows);
    return;
  }
  // Active privacy filters: which dataset.privacy values are allowed.
  const allowedPrivacy = new Set();
  $$(".filter-chip.active").forEach((c) => {
    const m = (c.dataset.filter || "").match(/^privacy:(.+)$/);
    if (m) allowedPrivacy.add(m[1]);
  });
  // If every filter is on (or none are), treat as "show everything" so
  // the user never lands on an empty filtered list. Match the count of
  // visible chips.
  const totalChips = $$(".filter-chip").length;
  const filterOn = allowedPrivacy.size > 0 && allowedPrivacy.size < totalChips;

  let visible = 0;
  for (const row of rows) {
    const hay = row.dataset.search || (row.dataset.username || "").toLowerCase();
    const matchesQuery = q === "" || hay.includes(q);
    const matchesPrivacy = !filterOn || allowedPrivacy.has(row.dataset.privacy || "unknown");
    const show = matchesQuery && matchesPrivacy;
    row.style.display = show ? "" : "none";
    if (show) visible++;
  }
  // Hide any section header whose entire group filtered out.
  for (const sec of sections) {
    let next = sec.nextElementSibling;
    let anyVisible = false;
    while (next && !next.classList.contains("list-section")) {
      if (next.classList.contains("list-row") && next.style.display !== "none") {
        anyVisible = true;
        break;
      }
      next = next.nextElementSibling;
    }
    sec.style.display = anyVisible ? "" : "none";
  }
  // Counts on the privacy filter chips (always reflect the unfiltered set
  // so the user sees the totals available, not what's currently shown).
  if (typeof updateFilterCounts === "function") updateFilterCounts(rows);

  if (q === "" && !filterOn) {
    searchCount.hidden = true;
  } else {
    searchCount.hidden = false;
    searchCount.textContent = visible === rows.length
      ? `${rows.length} matches`
      : `Showing ${visible} of ${rows.length}`;
  }
  updateListExportButton();
}

function listLabel(kind) {
  return (LIST_KINDS.find(([key]) => key === kind) || [, kind])[1];
}

function currentPrivacyFilter() {
  const allowedPrivacy = new Set();
  $$(".filter-chip.active").forEach((c) => {
    const m = (c.dataset.filter || "").match(/^privacy:(.+)$/);
    if (m) allowedPrivacy.add(m[1]);
  });
  const totalChips = $$(".filter-chip").length;
  return allowedPrivacy.size > 0 && allowedPrivacy.size < totalChips
    ? allowedPrivacy
    : null;
}

function itemPrivacyKind(item) {
  if (item.now_public) return "public";
  if (item.privacy_confirmed_private || item.privacy === "likely_private") return "private";
  if (item.privacy === "likely_public") return "likely_public";
  return "unknown";
}

function currentListFilteredItems() {
  const q = (searchInput?.value || "").toLowerCase().trim();
  const privacyFilter = currentPrivacyFilter();
  return (_currentListExportItems || []).filter((item) => {
    const aliases = (item.aliases && item.aliases.length > 0) ? item.aliases : [item.username];
    const hay = aliases.map((a) => String(a).toLowerCase()).join("|");
    if (q && !hay.includes(q)) return false;
    if (privacyFilter && !privacyFilter.has(itemPrivacyKind(item))) return false;
    return true;
  });
}

function updateListExportButton() {
  if (!_listExportBtn) return;
  const n = currentListFilteredItems().length;
  _listExportBtn.disabled = n === 0;
  _listExportBtn.textContent = n > 0 ? `Export CSV (${n})` : "Export CSV";
}

function csvCell(value) {
  if (value == null) return "";
  const s = Array.isArray(value) ? value.join(" | ") : String(value);
  return /[",\n\r]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s;
}

function csvDateTimeFromUnix(ts) {
  if (typeof ts !== "number") return "";
  const d = new Date(ts * 1000);
  return isNaN(d) ? "" : d.toISOString();
}

function exportCurrentListCsv() {
  const items = currentListFilteredItems();
  if (!items.length) {
    toast("No rows to export");
    updateListExportButton();
    return;
  }
  const kind = _currentListExportKind || select.value || "everyone";
  const activeIntersections = [..._intersectKinds].map(listLabel).join(" + ");
  const activeExclusions = [..._excludeKinds].map(listLabel).join(" + ");
  const headers = [
    "username", "instagram_url", "list_kind", "list_label", "intersections", "exclusions",
    "relationship", "bucket_status", "privacy", "aliases", "note",
    "favorite", "star", "want_remove", "watchlist", "to_follow",
    "deactivated", "unavailable", "random_request", "now_public",
    "followed_at", "they_followed_at", "requested_at", "incoming_requested_at",
    "you_unfollowed_at", "last_seen_as_follower_at",
  ];
  const rows = items.map((item) => ({
    username: item.username,
    instagram_url: instagramUrl(item.username),
    list_kind: kind,
    list_label: listLabel(kind),
    intersections: activeIntersections,
    exclusions: activeExclusions,
    relationship: item.relationship || "",
    bucket_status: item.bucket_status || "",
    privacy: itemPrivacyKind(item),
    aliases: item.aliases || "",
    note: item.note || "",
    favorite: item.favorite ? "1" : "",
    star: item.star ? "1" : "",
    want_remove: item.want_remove ? "1" : "",
    watchlist: item.watchlist ? "1" : "",
    to_follow: item.to_follow ? "1" : "",
    deactivated: item.deactivated ? "1" : "",
    unavailable: item.unavailable ? "1" : "",
    random_request: item.random_request ? "1" : "",
    now_public: item.now_public ? "1" : "",
    followed_at: csvDateTimeFromUnix(item.followed_ts) || item.followed_at || "",
    they_followed_at: csvDateTimeFromUnix(item.followers_ts) || item.first_followed_you_at || "",
    requested_at: csvDateTimeFromUnix(item.pending_ts) || item.pending_since_at || "",
    incoming_requested_at: csvDateTimeFromUnix(item.incoming_ts),
    you_unfollowed_at: csvDateTimeFromUnix(item.unfollowed_ts || item.unfollowed_by_you_ts) || item.unfollowed_by_you_at || "",
    last_seen_as_follower_at: csvDateTimeFromUnix(item.last_followed_you_ts) || item.last_followed_you_at || "",
  }));
  const csv = [headers.join(",")]
    .concat(rows.map((row) => headers.map((h) => csvCell(row[h])).join(",")))
    .join("\n") + "\n";
  const blob = new Blob([csv], { type: "text/csv;charset=utf-8" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  const date = new Date().toISOString().slice(0, 10);
  const suffix = (_intersectKinds.size || _excludeKinds.size)
    ? "-" + ([_intersectKinds.size ? "intersection" : "", _excludeKinds.size ? "exclusion" : ""].filter(Boolean).join("-"))
    : "";
  a.href = url;
  a.download = `social-climber-${kind}${suffix}-${date}.csv`;
  document.body.appendChild(a);
  a.click();
  a.remove();
  URL.revokeObjectURL(url);
  toast(`Exported ${items.length} row${items.length === 1 ? "" : "s"}`);
}

if (_listExportBtn) {
  _listExportBtn.addEventListener("click", exportCurrentListCsv);
}

// Debounced: each keystroke was running three full passes over the list
// data; 110ms batches fast typing while feeling instant. (Escape/clear
// paths call applyListSearch directly, so they stay immediate.)
let _listSearchTimer = null;
searchInput.addEventListener("input", () => {
  clearTimeout(_listSearchTimer);
  _listSearchTimer = setTimeout(applyListSearch, 110);
});

// Delegated click handler for list rows. Bound ONCE here so rows that the
// chunked renderer (renderRowsChunked) appends asynchronously after the
// first 120-row sync paint still respond to clicks. The previous per-row
// .addEventListener loop ran immediately after the sync paint, so any row
// painted in a later requestAnimationFrame batch never got handlers and
// the user could only tag the first batch (the visible "newest" rows).
// Keyboard parity for the rows above: Enter/Space activates the row, and
// the existing delegated click handler below does the actual routing.
$("#list-output")?.addEventListener("keydown", (e) => {
  if (e.key !== "Enter" && e.key !== " ") return;
  const row = e.target?.closest?.(".list-row");
  if (!row) return;
  e.preventDefault();
  row.click();
});
$("#list-output")?.addEventListener("click", async (e) => {
  const row = e.target.closest(".list-row");
  if (!row) return;

  // External-link icon: let the browser handle navigation, just stop the
  // click from also bubbling up to the row (which would open the modal).
  if (e.target.closest(".row-open")) {
    e.stopPropagation();
    return;
  }

  // Modifier-click on the row anywhere → open the Instagram profile in
  // a new tab instead of opening the modal. Covers cmd-click (Mac),
  // ctrl-click (Windows/Linux), and shift-click (new window). Tag
  // buttons handle their own stopPropagation above so we don't trigger
  // this from a tag-button click.
  if (e.metaKey || e.ctrlKey || e.shiftKey) {
    if (e.target.closest(".row-tag")) return;  // tag button has its own handling
    e.preventDefault();
    e.stopPropagation();
    window.open(instagramUrl(row.dataset.username), "_blank", "noopener");
    return;
  }

  // Tag button: toggle the flag via API, then update local row state.
  const tagBtn = e.target.closest(".row-tag");
  if (tagBtn) {
    e.stopPropagation();
    const flag = tagBtn.dataset.rowFlag;
    const willBe = !tagBtn.classList.contains("on");
    try {
      const result = await api.post("/api/tags", { account: row.dataset.username, flag, value: willBe });
      tagBtn.classList.toggle("on", !!result[flag]);
      toast(`${flag.replace("_", " ")} ${result[flag] ? "added" : "removed"}`);
      const currentKind = select.value;
      const BUCKETS = ["favorite", "want_remove", "watchlist", "deactivated", "unavailable", "random_request"];
      // Removed from the bucket we're viewing → drop the row.
      if (!result[flag] && currentKind === flag) row.remove();
      // Tagged suppressed flag ON while viewing a non-bucket list → drop
      // (server excludes these from non-bucket lists, so the local view
      // would be inconsistent with the server's next render).
      if ((flag === "deactivated" || flag === "unavailable" || flag === "random_request")
          && result[flag] && !BUCKETS.includes(currentKind)) {
        row.remove();
      }
    } catch (err) {
      toast(`Failed: ${err.message}`);
    }
    return;
  }

  // Bare row click — select-mode toggle or open modal.
  if (_selectMode) {
    const u = row.dataset.username;
    if (_selectedUsernames.has(u)) {
      _selectedUsernames.delete(u);
      row.removeAttribute("aria-selected");
    } else {
      _selectedUsernames.add(u);
      row.setAttribute("aria-selected", "true");
    }
    renderBulkToolbar();
  } else {
    openAccountModal(row.dataset.username);
  }
});

// Privacy filter chips. Each chip toggles its own state; the filter
// applies after all chips are evaluated. "Clear filters" reactivates
// all chips so everything shows.
function updateFilterCounts(rows) {
  const counts = { private: 0, public: 0, likely_public: 0, unknown: 0 };
  rows.forEach((r) => {
    const p = r.dataset.privacy || "unknown";
    counts[p] = (counts[p] || 0) + 1;
  });
  $$("[data-filter-count]").forEach((el) => {
    const m = (el.dataset.filterCount || "").match(/^privacy:(.+)$/);
    if (m) el.textContent = (counts[m[1]] || 0).toString();
  });
  // Show "Clear filters" when at least one chip is off.
  const allOn = $$(".filter-chip").every((c) => c.classList.contains("active"));
  const clear = $("#filter-clear");
  if (clear) clear.hidden = allOn;
}

$$(".filter-chip").forEach((chip) =>
  chip.addEventListener("click", () => {
    chip.classList.toggle("active");
    applyListSearch();
  })
);
const _filterClearBtn = $("#filter-clear");
if (_filterClearBtn) {
  _filterClearBtn.addEventListener("click", () => {
    $$(".filter-chip").forEach((c) => c.classList.add("active"));
    applyListSearch();
  });
}
searchInput.addEventListener("keydown", (e) => {
  if (e.key === "Escape") {
    clearTimeout(_listSearchTimer);
    searchInput.value = "";
    applyListSearch();
    searchInput.blur();
  }
});
searchClear.addEventListener("click", (e) => {
  e.stopPropagation();
  clearTimeout(_listSearchTimer);
  searchInput.value = "";
  applyListSearch();
  searchInput.focus();
});

// ---------- multi-select for bulk actions ----------
const _selectedUsernames = new Set();
let _selectMode = false;
const _selectToggleBtn = $("#list-select-toggle");
const _bulkToolbar = $("#bulk-toolbar");

function setSelectMode(on) {
  _selectMode = !!on;
  const out = $("#list-output");
  if (out) out.classList.toggle("select-mode", _selectMode);
  if (_selectToggleBtn) {
    _selectToggleBtn.classList.toggle("active", _selectMode);
    _selectToggleBtn.textContent = _selectMode ? "Done" : "Select";
  }
  if (!_selectMode) {
    _selectedUsernames.clear();
    if (out) $$(".list-row[aria-selected='true']", out).forEach((r) => r.removeAttribute("aria-selected"));
  }
  renderBulkToolbar();
}

function renderBulkToolbar() {
  if (!_bulkToolbar) return;
  if (!_selectMode || _selectedUsernames.size === 0) {
    _bulkToolbar.hidden = true;
    _bulkToolbar.innerHTML = "";
    return;
  }
  const n = _selectedUsernames.size;
  const tagBtn = (flag, sym, label) =>
    `<button type="button" class="bulk-btn" data-bulk="${flag}" title="${label}">${sym} ${label}</button>`;
  _bulkToolbar.hidden = false;
  _bulkToolbar.innerHTML = `
    <span class="bulk-count">${n} selected</span>
    ${tagBtn("favorite", "★", "Favorite")}
    ${tagBtn("want_remove", "✦", "Want to remove")}
    ${tagBtn("watchlist", "↺", "Wait-back")}
    ${tagBtn("deactivated", "⚠", "Disabled")}
    ${tagBtn("unavailable", "✕", "Unavailable")}
    ${tagBtn("random_request", "🎲", "Random request")}
    ${tagBtn("now_public", "🌐", "Now public")}
    <button type="button" class="bulk-btn" data-bulk="open">Open all in tabs</button>
    <button type="button" class="bulk-btn" data-bulk="queue">Add to follow queue</button>
    <button type="button" class="bulk-btn" data-bulk="note">📝 Note all</button>
    <button type="button" class="bulk-btn bulk-cancel" data-bulk="cancel">Cancel</button>
  `;
  $$(".bulk-btn", _bulkToolbar).forEach((btn) =>
    btn.addEventListener("click", () => runBulkAction(btn.dataset.bulk))
  );
}

async function runBulkAction(action) {
  const usernames = Array.from(_selectedUsernames);
  if (action === "cancel") { setSelectMode(false); return; }
  if (action === "open") {
    // Browsers block popup spam after a few — open the first 5 with a
    // brief gap, then warn for any beyond that.
    const limit = 5;
    const opened = usernames.slice(0, limit);
    opened.forEach((u, i) => setTimeout(() => window.open(`https://www.instagram.com/${encodeURIComponent(u)}/`, "_blank"), i * 50));
    if (usernames.length > limit) {
      toast(`Opened first ${limit}. Browser blocks bulk popups beyond that.`);
    } else {
      toast(`Opened ${opened.length} tab${opened.length === 1 ? "" : "s"}`);
    }
    return;
  }
  if (action === "queue") {
    try {
      await Promise.all(usernames.map((u) =>
        api.post("/api/followup/add", { account: u })
      ));
      toast(`Added ${usernames.length} to follow queue`);
    } catch (e) {
      toast(`Failed: ${e.message}`);
    }
    return;
  }
  if (action === "note") {
    await openBulkNoteEditor(usernames);
    return;
  }
  // Tag bulk apply: POST /api/tags for each, in parallel.
  const flag = action;
  toast(`Applying ${flag} to ${usernames.length}…`);
  try {
    await Promise.all(usernames.map((u) =>
      api.post("/api/tags", { account: u, flag, value: true })
    ));
    toast(`Applied ${flag} to ${usernames.length} account${usernames.length === 1 ? "" : "s"}`);
    // Exit select mode and refresh the current list so any newly-tagged
    // rows that should now be filtered out (deactivated / unavailable
    // exclude from non-bucket lists) actually drop.
    setSelectMode(false);
    loadLists();
  } catch (e) {
    toast(`Some applies failed: ${e.message}`);
  }
}

if (_selectToggleBtn) {
  _selectToggleBtn.addEventListener("click", () => setSelectMode(!_selectMode));
}

// Lightweight inline editor for bulk-note. Builds a small overlay with
// a textarea + replace/append toggle + Save. Posts to /api/note/bulk so
// it's one tag-version bump for the whole batch (single reprewarm) —
// looping the per-account /api/note POST would fire 50 bumps and stall
// the server while reprewarms thrashed.
async function openBulkNoteEditor(usernames) {
  if (!usernames.length) return;
  const existing = document.getElementById("bulk-note-overlay");
  if (existing) existing.remove();
  const overlay = document.createElement("div");
  overlay.id = "bulk-note-overlay";
  overlay.className = "modal-overlay";
  const sample = usernames.slice(0, 6).join(", ") + (usernames.length > 6 ? `, … +${usernames.length - 6} more` : "");
  overlay.innerHTML = `
    <div class="modal-card bulk-note-card">
      <h3 class="bulk-note-title">📝 Add note to ${usernames.length} account${usernames.length === 1 ? "" : "s"}</h3>
      <div class="muted small bulk-note-targets">${escapeHtml(sample)}</div>
      <textarea id="bulk-note-text" placeholder="e.g. met at SF meetup, do not unfollow until June"></textarea>
      <div class="bulk-note-mode">
        <label><input type="radio" name="bulk-note-mode" value="append" checked /> Append (preserve existing notes)</label>
        <label><input type="radio" name="bulk-note-mode" value="replace" /> Replace existing notes</label>
      </div>
      <div class="bulk-note-actions">
        <button type="button" class="ghost-btn" id="bulk-note-cancel">Cancel</button>
        <button type="button" class="primary" id="bulk-note-save">Save</button>
      </div>
    </div>
  `;
  document.body.appendChild(overlay);
  const ta = overlay.querySelector("#bulk-note-text");
  ta?.focus();
  const save = async () => {
    const note = (ta?.value || "").trim();
    const mode = overlay.querySelector('input[name="bulk-note-mode"]:checked')?.value || "append";
    if (!note) { toast("Note is empty — nothing to save"); return; }
    try {
      const r = await api.post("/api/note/bulk", { accounts: usernames, note, mode });
      toast(`Saved note on ${r.updated} account${r.updated === 1 ? "" : "s"} (${mode})`);
      close();
      setSelectMode(false);
      loadLists();
    } catch (e) {
      toast(`Bulk note failed: ${e.message}`);
    }
  };
  // Esc to dismiss, Cmd/Ctrl+Enter to save — common keyboard shortcuts
  // for modal-like editors. Listener is attached to overlay so it
  // dies when the overlay is removed.
  const onKey = (e) => {
    if (e.key === "Escape") { e.preventDefault(); close(); }
    else if ((e.metaKey || e.ctrlKey) && e.key === "Enter") { e.preventDefault(); save(); }
  };
  const close = () => {
    document.removeEventListener("keydown", onKey);
    overlay.remove();
  };
  document.addEventListener("keydown", onKey);
  overlay.querySelector("#bulk-note-cancel").addEventListener("click", close);
  overlay.addEventListener("click", (e) => { if (e.target === overlay) close(); });
  overlay.querySelector("#bulk-note-save").addEventListener("click", save);
}

function goToList(kind, push = true) {
  // Set the select/sort state BEFORE switching views: showView("lists")
  // unconditionally fires loadLists(), and doing this in the old order
  // (view first, state after, then a second loadLists) double-fetched the
  // app's heaviest endpoint and raced — the first response, keyed to the
  // stale kind, rendered a bogus "(none — list is empty)" flash.
  if (![...select.options].some((o) => o.value === kind)) {
    buildListKindOptions();
  }
  select.value = kind;
  // Default to newest-first across the board; bucket lists default alphabetical
  // so favorites/want-remove/etc. read like a roster.
  const BUCKET_KINDS = new Set(["favorite", "want_remove", "watchlist", "deactivated", "unavailable"]);
  sortSelect.value = BUCKET_KINDS.has(kind) ? "alphabetical" : "reverse_chronological";
  showView("lists", false);  // fires the single loadLists() with the right state
  if (push) {
    history.pushState({ view: "lists", listKind: kind }, "", `#lists/${kind}`);
  }
}

// Pick the "when did this happen" instant for a row, used for chronological
// sorts. Returns milliseconds since epoch (numeric) so same-day events sort
// by exact second rather than collapsing to date precision. Server populates
// per-row exact timestamps (*_ts, unix seconds) where IG provides them; fall
// back to ISO date strings (snapshot-label precision) when not.
function rowDateKey(r) {
  // Bucket-list rows (To-follow, Watchlist, Want-remove, etc.) carry a
  // tag_added_at populated by the server — that's the "when did I tag
  // this?" instant the user wants to sort by, so prefer it over any
  // observation timestamps that also happen to be on the same row.
  if (r.tag_added_at) {
    const d = new Date(r.tag_added_at);
    if (!isNaN(d)) return d.getTime();
  }
  const exact = r.unfollowed_by_you_ts ?? r.last_followed_you_ts ??
                r.followed_ts ?? r.first_followed_you_ts ??
                r.pending_ts ?? r.incoming_ts ?? r.unfollowed_ts ??
                r.followers_ts;
  if (typeof exact === "number") return exact * 1000;
  const iso = r.unfollowed_by_you_at || r.removed_you_at || r.last_followed_you_at ||
              r.mutual_since_at || r.followed_at || r.first_followed_you_at ||
              r.pending_since_at;
  if (!iso) return null;
  const d = new Date(iso + (iso.length === 10 ? "T12:00:00Z" : ""));
  return isNaN(d) ? null : d.getTime();
}

// Each list has its own "what date is sorting by?" — surfaced as a small
// caption next to the Sort label so the user knows which event the
// chronological options refer to. The dropdown options themselves stay
// uniform (Newest first / Oldest first / A → Z), which earlier feedback
// found easier to scan than per-list verbs.
// Event-log lists: cumulative history where accounts may have come back.
// We render came-back-as-mutual entries at the bottom in a dimmed section
// so the "actually gone" rows aren't visually buried underneath them.
const EVENT_HISTORY_KINDS = new Set([
  "ever_unfollowed_you",
  "rats",
  "mutual_break_you_first",
  "mutual_break_they_first",
  "ever_removed_you_as_follower",
  "you_unfollowed_ever",
]);

const SORT_DATE_HINT = {
  all_following:                "by when you followed them",
  still_follow_after_drop:      "by when you followed them",
  mutuals:                      "by when you became mutual",
  not_following_you_back:       "by when they last followed you",
  ever_unfollowed_you:          "by when they last followed you",
  rats:                         "by when they last followed you",
  mutual_break_you_first:       "by when they last followed you",
  mutual_break_they_first:      "by when they last followed you",
  ever_removed_you_as_follower: "by when they last appeared in your following",
  you_unfollowed_ever:          "by when you unfollowed them",
  recently_unfollowed:          "by when you unfollowed them",
  all_followers:                "by when they first followed you",
  feeder_accounts:              "by when they first followed you",
  pending:                      "by when you sent the request",
  recent_follow_requests:       "by when you sent the request",
  incoming_requests:             "by when they requested",
  ever_incoming_requests:        "by when they requested",
  incoming_request_dropped:      "by when they requested",
  ever_requested_outgoing:       "by when you started following them",
  // Tag bucket lists — sort by when the user added the tag.
  favorite:                      "by when you tagged them",
  want_remove:                   "by when you tagged them",
  watchlist:                     "by when you tagged them",
  deactivated:                   "by when you tagged them",
  unavailable:                   "by when you tagged them",
  random_request:                "by when you tagged them",
  now_public:                    "by when you tagged them",
  to_follow:                     "by when you added them",
  star:                          "by when you tagged them",
};

function refreshSortLabels(kind) {
  // Uniform option text — easy to scan.
  const opts = sortSelect.options;
  for (const opt of opts) {
    if (opt.value === "reverse_chronological") opt.textContent = "Newest first";
    else if (opt.value === "chronological")    opt.textContent = "Oldest first";
    else if (opt.value === "alphabetical")     opt.textContent = "A → Z";
  }
  // Caption next to "Sort:" tells you what the chronological options key off.
  const caption = $("#sort-caption");
  if (caption) {
    const hint = SORT_DATE_HINT[kind];
    caption.textContent = hint ? `(${hint})` : "";
  }
}

function applySort(items, mode) {
  const arr = items.slice();
  if (mode === "alphabetical") {
    arr.sort((a, b) => a.username.localeCompare(b.username));
    return arr;
  }
  // chronological = oldest first; reverse_chronological = newest first.
  // Rows with no date fall to the end (alphabetized among themselves).
  const reverse = mode === "reverse_chronological";
  arr.sort((a, b) => {
    const ad = rowDateKey(a);
    const bd = rowDateKey(b);
    if (ad == null && bd == null) return a.username.localeCompare(b.username);
    if (ad == null) return 1;
    if (bd == null) return -1;
    const cmp = reverse ? bd - ad : ad - bd;
    return cmp || a.username.localeCompare(b.username);
  });
  return arr;
}

// Chunked-rendering helper for very long lists (e.g. all_followers, ~1400
// rows). Single innerHTML assignment for that many DOM nodes blocks the
// main thread for 800-1500ms. Chunking lets the browser paint the first
// screen of rows in <100ms, then progressively appends the rest while
// the user can already start scrolling / interacting.
//
// Search/select/sort handlers re-fire after each chunk via the input
// event the calling code dispatches; they read data-search attributes
// off rendered rows, so a row that's been painted is searchable even
// while later chunks are still being added.
const _RENDER_FIRST = 120;     // visible above-the-fold first paint
const _RENDER_CHUNK = 300;     // subsequent batch size
let _renderToken = 0;          // bumps on each new render — old chunks abort

function renderRowsChunked(out, items, renderFn) {
  _renderToken += 1;
  const myToken = _renderToken;

  // First chunk: render synchronously so the user sees rows immediately.
  // Append a loading-more footer if there are more rows to come, so the
  // user knows they're not seeing the full list yet.
  const firstChunk = items.slice(0, _RENDER_FIRST).map(renderFn).join("");
  const hasMore = items.length > _RENDER_FIRST;
  out.innerHTML = firstChunk +
    (hasMore ? `<div class="loading-more" id="list-loading-more"><span class="spinner"></span>Loading ${items.length - _RENDER_FIRST} more…</div>` : "");
  // Try a scroll-restore as soon as the first chunk is in the DOM —
  // for short lists the saved position may be reachable already.
  _tryRestoreScroll();
  if (!hasMore) return;

  // Remaining chunks: append progressively. Yield to the browser between
  // each so the layout/paint cost is spread out, not bunched.
  let idx = _RENDER_FIRST;
  function paint() {
    // If a different render started while we were waiting (user clicked
    // another pill, navigated away, etc.), abandon — don't paint stale
    // rows into the wrong list.
    if (myToken !== _renderToken) return;
    if (idx >= items.length) return;
    const slice = items.slice(idx, idx + _RENDER_CHUNK);
    const frag = document.createRange().createContextualFragment(
      slice.map(renderFn).join("")
    );
    // Insert before the loading-more footer so it stays at the bottom.
    const moreFooter = out.querySelector("#list-loading-more");
    if (moreFooter) {
      moreFooter.parentNode.insertBefore(frag, moreFooter);
      // Update the count in the footer so progress feels live.
      const remaining = items.length - idx - _RENDER_CHUNK;
      if (remaining > 0) {
        moreFooter.innerHTML = `<span class="spinner"></span>Loading ${remaining} more…`;
      }
    } else {
      out.appendChild(frag);
    }
    idx += _RENDER_CHUNK;
    // Each chunk grows the page; retry the scroll-restore so a deep
    // saved position eventually lands once enough rows are appended.
    _tryRestoreScroll();
    if (idx < items.length) {
      requestAnimationFrame(paint);
    } else {
      // Final chunk done — remove the loading-more footer + re-run search.
      out.querySelector("#list-loading-more")?.remove();
      applyListSearch();
      _tryRestoreScroll();
    }
  }
  requestAnimationFrame(paint);
}

function renderListRow(item) {
  // Build the small grey sub-line and the right-side chip.
  let sub = "";
  let chip = "";
  let chipClass = "timing";
  let rowClass = "";
  // Visual flag for "they have a pending request to follow you back".
  // Unfollowing one of these would cancel a budding mutual, so we tint
  // the row purple and float it to the bottom of any list it appears
  // in (see the loadLists default branch — it splits items into
  // non-requesting + requesting groups before chunked-rendering).
  if (item.relationship === "requesting to follow back") {
    rowClass += (rowClass ? " " : "") + "is-requesting-back";
  }
  // Visual flag for "already unfollowed ✓" rows on bucket lists like
  // ✦ Want to remove. The action is done; the row is just history,
  // so dim with a transparent red tint and float to the bottom so the
  // user focuses on the still-following entries that need action.
  if (item.bucket_status === "already unfollowed ✓") {
    rowClass += (rowClass ? " " : "") + "is-already-unfollowed";
  }

  // Build sub-line: chronological story of the relationship. Prefer the
  // exact unix-second timestamp (*_ts) IG provides; fall back to the
  // date-precision ISO string when only a snapshot label is available.
  const parts = [];

  // Privacy bucket for filter chips:
  //   "public"        — user-tagged now_public (manual verification).
  //   "private"       — banner observed OR ever-pending evidence
  //                     (private accounts only; flip case handled by
  //                     the now_public tag).
  //   "likely_public" — likely_public inference, always hedged (brief
  //                     pending phase can escape between snapshots).
  //   "unknown"       — no signal.
  let privacy = "unknown";
  if (item.now_public) {
    privacy = "public";
  } else if (item.privacy_confirmed_private || item.privacy === "likely_private") {
    privacy = "private";
  } else if (item.privacy === "likely_public") {
    privacy = "likely_public";
  }

  if (item.followed_ts) parts.push(`you followed ${escapeHtml(fmtDateTime(item.followed_ts))}`);
  else if (item.followed_at) parts.push(`you followed ${escapeHtml(fmtDate(item.followed_at))}`);
  if (item.followers_ts) parts.push(`they followed you ${escapeHtml(fmtDateTime(item.followers_ts))}`);
  // Reciprocity gap: when both timestamps exist, render the time delta
  // between you-follow and them-follow with a bucketed pill (instant /
  // fast / slow / late). Surfaces follow-back speed on every mutual list
  // without needing a dedicated tab.
  const gap = reciprocityGapPill(item.followed_ts, item.followers_ts);
  if (gap) parts.push(gap);
  if (item.pending_ts) parts.push(`you requested ${escapeHtml(fmtDateTime(item.pending_ts))}`);
  else if (item.pending_since_at && !item.pending_ts) parts.push(`requested ${escapeHtml(fmtDate(item.pending_since_at))}`);
  if (item.incoming_ts) parts.push(`they requested ${escapeHtml(fmtDateTime(item.incoming_ts))}`);
  if (item.unfollowed_ts) parts.push(`you unfollowed ${escapeHtml(fmtDateTime(item.unfollowed_ts))}`);
  if (item.pending_via_extension) parts.push(`<span class="info-tag">via extension — not yet in export</span>`);
  if (item.following_via_extension) parts.push(`<span class="info-tag">via extension — not yet in export</span>`);
  if (item.mutual_since_at) parts.push(`mutual since ${escapeHtml(fmtDate(item.mutual_since_at))}`);
  if (item.history_status === "re-engaged") parts.push(`<span class="info-tag">re-engaged</span>`);
  // "📌 added Xd ago" — only present when we're in a bucket list view
  // (server fills tag_added_at based on the row's kind). Lets the user
  // see how long an account has been sitting in their To-follow /
  // Wait-back / Want-remove / etc. queue.
  if (item.tag_added_at) {
    const ms = Date.parse(item.tag_added_at);
    if (Number.isFinite(ms)) {
      const ago = _fmtRelativeFromUnix(Math.floor(ms / 1000));
      if (ago) parts.push(`📌 added ${ago}`);
    }
  }
  // Privacy display:
  //   "🌐 public (you confirmed)" — user-tagged now_public.
  //   "🔒 private"                — banner OR ever-pending evidence.
  //   "🌐 likely public"          — inference only.
  if (privacy === "public") {
    parts.push(`<span class="privacy-tag privacy-public">🌐 public (you confirmed)</span>`);
  } else if (privacy === "private") {
    parts.push(`<span class="privacy-tag privacy-private">🔒 private</span>`);
  } else if (privacy === "likely_public") {
    parts.push(`<span class="privacy-tag privacy-public">🌐 likely public</span>`);
  }
  if (item.aliases && item.aliases.length > 1) parts.push(`<span class="info-tag">renamed: ${escapeHtml(item.aliases.join(' → '))}</span>`);
  if (item.note) {
    const trimmed = String(item.note).trim();
    const snippet = trimmed.length > 120 ? trimmed.slice(0, 117) + "…" : trimmed;
    parts.push(`<span class="note-tag" title="${escapeAttr(trimmed)}">📝 ${escapeHtml(snippet)}</span>`);
  }
  if (item.ever_followed_you === false) parts.push(`<span class="never">never followed back</span>`);
  else if (item.ever_followed_you === true) {
    // started_following_you_ts is IG's exact moment they began following you
    // (preserved across snapshots). last_followed_you_ts is the snapshot
    // taken_at of the LAST snapshot we observed them as a follower — the
    // unfollow itself happened sometime after that, but we don't know
    // exactly when (only as precise as our snapshot cadence).
    if (item.started_following_you_ts) {
      parts.push(`they followed you on ${escapeHtml(fmtDateTime(item.started_following_you_ts))}`);
    }
    if (item.last_followed_you_ts) {
      parts.push(`last seen as follower around ${escapeHtml(fmtDateTime(item.last_followed_you_ts))}`);
    } else if (item.last_followed_you_at) {
      parts.push(`last seen as follower around ${escapeHtml(fmtDate(item.last_followed_you_at))}`);
    }
  }
  sub = parts.join(" · ");

  // Right-side chip: unified status pill from the relationship field.
  if (item.relationship) {
    chip = escapeHtml(item.relationship);
    chipClass = `timing chip-rel-${item.relationship_kind || "muted"}`;
  }
  if (item.ever_followed_you === false) {
    chip = `never · ${escapeHtml(fmtDuration(item.days_since))}`;
    chipClass = "timing chip-never";
    if ((item.days_since ?? 0) >= 365) rowClass = "stale";
  } else if (item.ever_followed_you === true) {
    chip = item.last_followed_you_days_ago != null
      ? `stopped ${escapeHtml(fmtAgo(item.last_followed_you_days_ago))}`
      : chip;
    chipClass = "timing chip-stopped";
  }

  // Bucket lists: show actionability chip instead.
  if (item.bucket_status) {
    chip = escapeHtml(item.bucket_status);
    chipClass = `timing chip-bucket-${item.bucket_status_kind || "default"}`;
  }

  const tagBtn = (flag, sym, on) =>
    `<button class="row-tag${on ? " on" : ""}" data-row-flag="${flag}" title="${flag}">${sym}</button>`;
  const tagButtons = `
    ${tagBtn("favorite", "★", item.favorite)}
    ${tagBtn("want_remove", "✦", item.want_remove)}
    ${tagBtn("watchlist", "↺", item.watchlist)}
    ${tagBtn("deactivated", "⚠", item.deactivated)}
    ${tagBtn("unavailable", "✕", item.unavailable)}
    ${tagBtn("random_request", "🎲", item.random_request)}
    ${tagBtn("now_public", "🌐", item.now_public)}
  `;

  // Searchable haystack: current username + any past aliases (rename chain),
  // lowercased and pipe-joined. Lets the per-list search match a renamed
  // account by its old handle.
  const aliasList = (item.aliases && item.aliases.length > 0) ? item.aliases : [item.username];
  const haystack = aliasList.map((a) => String(a).toLowerCase()).join("|");

  // Direct-open link to the IG profile so the user doesn't have to go
  // row -> modal -> link. Stops propagation so it doesn't also fire the
  // row-click that opens the modal.
  const igUrl = `https://www.instagram.com/${encodeURIComponent(item.username)}/`;
  const openLink = `<a class="row-open" href="${igUrl}" target="_blank" rel="noopener" title="Open ${escapeAttr(item.username)} on Instagram">↗</a>`;

  // Color stripe + subtle background tint based on relationship state.
  // bucket_status_kind takes precedence (we're inside a bucket list view),
  // otherwise the row's current relationship kind.
  const rel = item.bucket_status_kind || item.relationship_kind || "muted";
  // Selection support for multi-select mode (handled by CSS when the parent
  // .list-output is in select-mode and this row has aria-selected="true").
  const checkbox = `<span class="row-check" aria-hidden="true"></span>`;

  return `
    <div class="list-row${rowClass ? " " + rowClass : ""}" tabindex="0" role="button" data-username="${escapeAttr(item.username)}" data-search="${escapeAttr(haystack)}" data-rel="${escapeAttr(rel)}" data-privacy="${escapeAttr(privacy)}">
      ${checkbox}
      <div class="username-block">
        <span class="username">${escapeHtml(item.username)}</span>
        ${sub ? `<span class="sub">${sub}</span>` : ""}
      </div>
      ${chip ? `<span class="${chipClass}">${chip}</span>` : ""}
      ${openLink}
      <span class="row-tags">${tagButtons}</span>
    </div>`;
}

function fmtDuration(days) {
  if (days == null) return "";
  if (days === 0) return "today";
  if (days < 30) return `${days}d`;
  if (days < 365) return `${Math.round(days / 30)} mo`;
  return `${Math.round(days / 365 * 10) / 10} yr`;
}

// Reciprocity gap: time between when YOU followed THEM and when THEY
// followed YOU (mutuals only). Returns a pre-escaped HTML pill or "" if
// either timestamp is missing. Buckets:
//   instant <1h, fast <24h, slow 1-7d, late >7d.
// Direction is named by who acted first ("you-first" / "they-first").
// Same-second case → "instant ↔ same time".
function reciprocityGapPill(youTs, theyTs) {
  if (!youTs || !theyTs) return "";
  const a = Number(youTs), b = Number(theyTs);
  if (!isFinite(a) || !isFinite(b)) return "";
  const diff = Math.abs(a - b);  // seconds
  let bucket, label;
  if (diff < 60) { bucket = "instant"; label = "↔ within a minute"; }
  else if (diff < 3600) { bucket = "instant"; label = `↔ ${Math.round(diff / 60)}m`; }
  else if (diff < 86400) { bucket = "fast"; label = `${Math.round(diff / 3600)}h`; }
  else if (diff < 7 * 86400) { bucket = "slow"; label = `${Math.round(diff / 86400)}d`; }
  else { bucket = "late"; label = `${Math.round(diff / 86400)}d`; }
  let dirLabel = "";
  if (diff >= 60) {
    dirLabel = a < b ? "you-first by " : "they-first by ";
  }
  const text = `gap: ${dirLabel}${label}`;
  return `<span class="recip-gap recip-${bucket}" title="you followed ${fmtDateTime(youTs)} · they followed ${fmtDateTime(theyTs)}">${escapeHtml(text)}</span>`;
}

function fmtAgo(days) {
  if (days == null) return "";
  if (days === 0) return "today";
  if (days === 1) return "yesterday";
  if (days < 30) return `${days} days ago`;
  if (days < 365) return `${Math.round(days / 30)} mo ago`;
  return `${Math.round(days / 365 * 10) / 10} yr ago`;
}

// Friendly relative time for an absolute mtime (seconds since epoch).
function fmtMtimeAgo(secs) {
  if (!secs) return "";
  const diffSec = Math.max(0, Date.now() / 1000 - secs);
  if (diffSec < 60) return "just now";
  if (diffSec < 3600) return `${Math.round(diffSec / 60)}m ago`;
  if (diffSec < 86400) return `${Math.round(diffSec / 3600)}h ago`;
  const days = Math.round(diffSec / 86400);
  if (days === 1) return "yesterday";
  if (days < 30) return `${days}d ago`;
  if (days < 365) return `${Math.round(days / 30)} mo ago`;
  return `${Math.round(days / 365 * 10) / 10} yr ago`;
}

function cleanLabel(label) {
  if (!label) return "";
  let s = String(label);
  s = s.replace(/\.zip$/i, "");
  s = s.replace(/-\d{8}T\d{6}Z-\d+-\d+$/, "");
  // meta-2026-Apr-28-15-50-49 → 2026-04-28 15:50:49
  const months = { jan:"01", feb:"02", mar:"03", apr:"04", may:"05", jun:"06", jul:"07", aug:"08", sep:"09", oct:"10", nov:"11", dec:"12" };
  let m = s.match(/(\d{4})-([A-Za-z]{3})-(\d{2})-(\d{2})-(\d{2})-(\d{2})/);
  if (m) {
    const mo = months[m[2].toLowerCase()];
    if (mo) return `${m[1]}-${mo}-${m[3]} ${m[4]}:${m[5]}:${m[6]}`;
  }
  // 2026-04-28_12-49-14 → 2026-04-28 12:49:14
  m = s.match(/^(\d{4})-(\d{2})-(\d{2})_(\d{2})-(\d{2})-(\d{2})$/);
  if (m) return `${m[1]}-${m[2]}-${m[3]} ${m[4]}:${m[5]}:${m[6]}`;
  return s;
}

function fmtDate(iso) {
  if (!iso) return "";
  const d = new Date(iso + (iso.length === 10 ? "T12:00:00Z" : ""));
  if (isNaN(d)) return iso;
  const sameYear = d.getUTCFullYear() === new Date().getUTCFullYear();
  return d.toLocaleDateString("en-US", sameYear
    ? { month: "short", day: "numeric", timeZone: "UTC" }
    : { month: "short", day: "numeric", year: "numeric", timeZone: "UTC" });
}

// Render an exact unix timestamp (seconds) as "May 2, 4:21 PM" — local
// timezone. Falls back gracefully when ts is missing or invalid.
function fmtDateTime(ts) {
  if (ts == null) return "";
  const d = new Date(ts * 1000);
  if (isNaN(d)) return "";
  const sameYear = d.getFullYear() === new Date().getFullYear();
  return d.toLocaleString("en-US", sameYear
    ? { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" }
    : { month: "short", day: "numeric", year: "numeric", hour: "numeric", minute: "2-digit" });
}

// kept for backward compat where called from older code paths
const fmtDaysSince = fmtDuration;

// Upgrade a just-rendered .loading-card with a liveness counter: after 2s
// it appends "· 3s", "· 4s", … so a stuck request is visibly different
// from a working one. Self-cleaning — the interval stops the moment the
// card leaves the DOM (innerHTML swap on data arrival).
function armLoadingElapsed(scope) {
  const card = (scope || document).querySelector?.(".loading-card");
  if (!card || card.querySelector(".loading-elapsed")) return;
  const span = document.createElement("span");
  span.className = "loading-elapsed";
  card.appendChild(span);
  const t0 = Date.now();
  const iv = setInterval(() => {
    if (!card.isConnected) { clearInterval(iv); return; }
    const s = Math.floor((Date.now() - t0) / 1000);
    if (s >= 2) span.textContent = ` · ${s}s`;
  }, 1000);
}

// Monotonic sequence for list loads: a fetch that gets superseded (rapid
// pill/dropdown/tab switches while a slow ?kind request is in flight) must
// never paint its stale payload over the newer render.
let _listLoadSeq = 0;
async function loadLists() {
  // Show a spinner immediately so the user knows the click registered.
  // Replaced as soon as the API returns + first chunk paints.
  const out = $("#list-output");
  if (out) {
    out.innerHTML = `<div class="loading-card"><span class="spinner"></span>Loading list…</div>`;
    armLoadingElapsed(out);
  }
  const myLoad = ++_listLoadSeq;
  try {
    // Pass ?kind=X so the server only returns the section we need.
    // Cuts the response from ~18MB to <2MB. Pill counts come back as
    // a separate lightweight `pill_counts` map so the picker still
    // shows the live counts without the full payload. When the user
    // has intersect/exclude pills active, the set-ops below need
    // sections_full for the primary kind PLUS every active pill —
    // request just those via ?kinds=CSV rather than falling back to
    // the entire unfiltered payload just to get a handful of sections
    // (used to ship the whole unfiltered response for this case).
    const kindHint = select.value || "everyone";
    let url;
    if (_intersectKinds.size || _excludeKinds.size) {
      const kindsNeeded = new Set([kindHint, ..._intersectKinds, ..._excludeKinds]);
      url = `/api/lists?kinds=${encodeURIComponent([...kindsNeeded].join(","))}`;
    } else {
      url = `/api/lists?kind=${encodeURIComponent(kindHint)}`;
    }
    const data = await api.get(url);
    if (myLoad !== _listLoadSeq) return;  // superseded — a newer load owns the view
    const sections = data.sections || {};
    const pillCounts = data.pill_counts || {};
    // Counts on the (hidden) select for fallback consumers.
    [...select.options].forEach((opt) => {
      const base = LIST_KINDS.find(([k]) => k === opt.value);
      if (base) {
        const count = pillCounts[opt.value] != null ? pillCounts[opt.value] : (sections[opt.value] || []).length;
        opt.textContent = `${base[1]} (${count})`;
      }
    });
    // Counts on the visible pills.
    $$("[data-pill-count]").forEach((el) => {
      const k = el.dataset.pillCount;
      const count = pillCounts[k] != null ? pillCounts[k] : (sections[k] || []).length;
      el.textContent = count.toString();
    });
    refreshActivePill();
    const kind = select.value || "everyone";
    refreshSortLabels(kind);
    const descEl = $("#list-description");
    if (descEl) {
      const desc = LIST_DESCRIPTIONS[kind];
      if (desc) {
        descEl.textContent = desc;
        descEl.hidden = false;
      } else {
        descEl.textContent = "";
        descEl.hidden = true;
      }
    }
    const out = $("#list-output");
    out.dataset.listKind = kind;
    _renderedView = "lists";
    _renderedListKind = kind;
    // For intersection, prefer the unsuppressed sections_full so that
    // suppressed-tagged users (deactivated / unavailable / random_request) can
    // legitimately match a bucket pill. Without this, "all_following ∩
    // unavailable" would always be empty because all_following has those
    // users stripped out.
    const fullSections = data.sections_full || sections;
    const baseSections = (_intersectKinds.size || _excludeKinds.size) ? fullSections : sections;
    let items = baseSections[kind] || [];

    // Apply the cross-list intersection: keep only rows whose username
    // is present in EVERY pill the user combined in. Username sets always
    // come from the unsuppressed full view so bucket-pill matches surface
    // even when the primary list normally filters them out.
    const secondaryUsernameSets = [..._intersectKinds]
      .filter((k) => k !== kind && Array.isArray(fullSections[k]))
      .map((k) => new Set(fullSections[k].map((r) => r.username)));
    if (secondaryUsernameSets.length) {
      items = items.filter((r) => secondaryUsernameSets.every((s) => s.has(r.username)));
    }

    // Apply exclude: SUBTRACT usernames present in any excluded list. Union
    // the exclude sets up front so each row's membership is a single .has
    // check rather than one per exclude pill.
    if (_excludeKinds.size) {
      const excluded = new Set();
      for (const k of _excludeKinds) {
        if (k === kind) continue;             // pointless self-subtract
        const sec = fullSections[k];
        if (Array.isArray(sec)) for (const r of sec) excluded.add(r.username);
      }
      if (excluded.size) items = items.filter((r) => !excluded.has(r.username));
    }

    // Surface intersect + exclude in the sort caption so the count makes sense.
    const captionEl = $("#sort-caption");
    if (captionEl) {
      const baseCaption = SORT_DATE_HINT[kind] ? `(${SORT_DATE_HINT[kind]})` : "";
      const labelOf = (k) => (LIST_KINDS.find(([key]) => key === k) || [, k])[1];
      const parts = [];
      if (_intersectKinds.size) {
        parts.push(`∩ ${[..._intersectKinds].map(labelOf).join(" + ")}`);
      }
      if (_excludeKinds.size) {
        parts.push(`∖ ${[..._excludeKinds].map(labelOf).join(" + ")}`);
      }
      if (parts.length) {
        captionEl.textContent = `${baseCaption} · ${parts.join(" · ")} (${items.length})`.trim();
      } else {
        captionEl.textContent = baseCaption;
      }
    }

    if (items.length === 0) {
      _currentListExportKind = kind;
      _currentListExportItems = [];
      updateListExportButton();
      // Distinguish "no intersection match" from "empty list" — the
      // old hardcoded message was misleading for plain single-list
      // views where there's no intersection in play. Helps the user
      // see whether they triggered an unintended intersection vs the
      // list is genuinely empty.
      const hasIntersect = _intersectKinds.size > 0;
      const hasExclude = _excludeKinds.size > 0;
      const baseLen = (sections[kind] || []).length;
      const fullLen = (fullSections[kind] || []).length;
      let msg;
      if (hasIntersect && hasExclude) {
        msg = `(none — 0 after intersection ∩ and exclusion ∖)`;
      } else if (hasIntersect) {
        msg = `(none — 0 in intersection)`;
      } else if (hasExclude) {
        msg = `(none — every row was excluded)`;
      } else if (baseLen === 0 && fullLen === 0) {
        msg = `(none — list is empty)`;
      } else {
        // Server returned rows but client filtered them out — this
        // usually means a stale app.js cache. Surface the diagnostic
        // counts so the user can see what's going on.
        msg = `(empty render but server has ${baseLen} item(s) — try Cmd+Shift+R to clear cache)`;
        console.warn(`[IGT] lists: kind=${kind} sections=${baseLen} sections_full=${fullLen} _intersectKinds=`, [..._intersectKinds], "_excludeKinds=", [..._excludeKinds]);
      }
      out.innerHTML = `<div class="muted">${msg}</div>`;
      searchCount.hidden = true;
      return;
    }

    sortSelect.parentElement.style.display = "";
    items = applySort(items, sortSelect.value);
    let exportItems = items;

    // For "still follow after drop", group visually so the surprising "we're
    // mutual again" cases don't get lost in the longer "still doesn't follow
    // back" list.
    if (kind === "still_follow_after_drop") {
      const notBack = items.filter((i) => i.relationship_kind !== "good");
      const mutual = items.filter((i) => i.relationship_kind === "good");
      exportItems = notBack.concat(mutual);
      const html = [];
      if (notBack.length) {
        html.push(`<div class="list-section">Still doesn't follow back (${notBack.length})</div>`);
        html.push(notBack.map(renderListRow).join(""));
      }
      if (mutual.length) {
        html.push(`<div class="list-section">Now mutual again (${mutual.length})</div>`);
        html.push(mutual.map(renderListRow).join(""));
      }
      out.innerHTML = html.join("");
    } else if (EVENT_HISTORY_KINDS.has(kind)) {
      // For event-log lists (ever_unfollowed_you, ever_removed_you...)
      // accounts that came back as mutuals are still real history but
      // shouldn't visually compete with truly-gone accounts. Sort them
      // to the bottom and dim them via the .is-came-back CSS class.
      const stillGone = items.filter((i) => i.relationship_kind !== "good");
      const cameBack = items.filter((i) => i.relationship_kind === "good");
      exportItems = stillGone.concat(cameBack);
      const html = [];
      if (stillGone.length) {
        html.push(stillGone.map(renderListRow).join(""));
      }
      if (cameBack.length) {
        html.push(`<div class="list-section came-back-section">Came back as mutual (${cameBack.length})</div>`);
        html.push(cameBack.map((i) => renderListRow(i).replace('class="list-row', 'class="list-row is-came-back')).join(""));
      }
      out.innerHTML = html.join("");
    } else {
      // Two visual-priority demotions, both move rows to the bottom of
      // the list while preserving the user's chosen sort within each
      // group:
      //
      // - "requesting to follow back" → transparent purple, the user
      //   doesn't want to unfollow someone with a pending request to
      //   them (CSS .is-requesting-back).
      // - "already unfollowed ✓" → transparent red, the action is done
      //   so the row is just history; the user wants to focus on the
      //   entries that still need action (CSS .is-already-unfollowed).
      //
      // Order: active rows → requesting-back → already-unfollowed.
      // Already-unfollowed sinks lowest because there's nothing to do
      // with those rows; requesting-back sits above them so the
      // pending-mutual cases stay visible without scrolling all the
      // way to the bottom.
      const isRequesting = (i) => i.relationship === "requesting to follow back";
      const isDone = (i) => i.bucket_status === "already unfollowed ✓";
      const active = items.filter((i) => !isRequesting(i) && !isDone(i));
      const requesting = items.filter((i) => isRequesting(i) && !isDone(i));
      const done = items.filter(isDone);
      const reordered = (requesting.length || done.length)
        ? active.concat(requesting, done)
        : items;
      exportItems = reordered;
      // Chunked render: paint first ~120 rows synchronously so the user
      // sees something immediately, then append the rest in 300-row
      // batches via requestAnimationFrame so the browser can layout +
      // paint between chunks. For short lists this is identical to the
      // single-pass render; only kicks in past the threshold.
      renderRowsChunked(out, reordered, renderListRow);
    }
    _currentListExportKind = kind;
    _currentListExportItems = exportItems;
    updateListExportButton();
    // Re-apply any active search after rendering so a sort change (which
    // re-renders the rows) keeps the filter live.
    applyListSearch();
    // Restore scroll position if a reload/back-forward set one. No-op
    // if no pending restore, or if the document isn't yet tall enough
    // (chunked renderer will retry on each chunk).
    _tryRestoreScroll();
    // Restore select-mode visual state after a re-render.
    if (_selectMode) {
      out.classList.add("select-mode");
      $$(".list-row", out).forEach((row) => {
        if (_selectedUsernames.has(row.dataset.username)) {
          row.setAttribute("aria-selected", "true");
        }
      });
    }
    // Per-row click handlers are bound once at module init via delegation
    // on #list-output, so rows added later by the chunked renderer still
    // respond. See the listOutput.addEventListener call near loadLists.
  } catch (e) {
    if (myLoad !== _listLoadSeq) return;  // superseded request failing is not news
    toast(`Lists failed: ${e.message}`);
  }
}

// ---------- bucket buttons ----------

// Bucket buttons are now anchors with href="#lists/<flag>", so cmd/ctrl-
// click and middle-click open a new tab natively via the browser. For
// plain clicks we suppress the navigation and SPA-route in place.
$$(".bucket-btn").forEach((btn) =>
  btn.addEventListener("click", (e) => {
    if (e.metaKey || e.ctrlKey || e.shiftKey || e.button === 1) return;
    e.preventDefault();
    goToList(btn.dataset.flag);
  })
);

// Notes card heading on the home page: same SPA-routing behavior as
// bucket pills. Clicks on the per-account links inside the card open
// the modal directly (handled in loadHome).
const notesCardLinkEl = $("#notes-card-link");
if (notesCardLinkEl) {
  notesCardLinkEl.addEventListener("click", (e) => {
    if (e.metaKey || e.ctrlKey || e.shiftKey || e.button === 1) return;
    e.preventDefault();
    goToList("with_notes");
  });
}

// ---------- follow queue ----------

async function loadQueue() {
  try {
    const data = await api.get("/api/followup");
    renderQueue(data.items || []);
    _tryRestoreScroll();
  } catch (e) {
    console.error(e);
  }
}

function renderQueue(items) {
  const card = $("#queue-card");
  const list = $("#queue-list");
  const count = $("#queue-count");
  count.textContent = items.length;
  if (items.length === 0) {
    card.hidden = true;
    list.innerHTML = "";
    return;
  }
  card.hidden = false;
  list.innerHTML = items
    .map(
      (it) => `
        <div class="item bulk-row queue-item" data-username="${escapeAttr(it.username)}">
          <a class="bulk-name-link" href="${escapeAttr(instagramUrl(it.username))}" target="_blank" rel="noopener" data-action="open-and-remove">${escapeHtml(it.username)}</a>
          <button class="ghost-btn small" data-action="remove" title="Remove without opening">×</button>
        </div>`
    )
    .join("");
  $$(".queue-item", list).forEach((row) => {
    const username = row.dataset.username;
    const link = row.querySelector('[data-action="open-and-remove"]');
    if (link) {
      link.addEventListener("click", () => {
        // Let the link open Instagram; remove from queue right after.
        markQueueDone(username, row);
      });
    }
    const removeBtn = row.querySelector('[data-action="remove"]');
    if (removeBtn) {
      removeBtn.addEventListener("click", (e) => {
        e.preventDefault();
        e.stopPropagation();
        markQueueDone(username, row);
      });
    }
  });
}

async function markQueueDone(username, rowEl) {
  try {
    await api.post("/api/followup/done", { username });
    if (rowEl) rowEl.remove();
    const remaining = $$(".queue-item").length;
    $("#queue-count").textContent = remaining;
    if (remaining === 0) $("#queue-card").hidden = true;
  } catch (e) {
    toast(`Failed: ${e.message}`);
  }
}

$("#queue-clear").addEventListener("click", async () => {
  if (!confirm("Clear the entire follow queue?")) return;
  try {
    await api.del("/api/followup");
    renderQueue([]);
    toast("Queue cleared");
  } catch (e) {
    toast(e.message);
  }
});

// Re-check queue: re-evaluate each queued account against the current
// snapshot, group by "you already followed / they accepted / still
// pending / still net-new". Surfaces all the queue entries that have
// since resolved so the user can bulk-prune in one click instead of
// scanning 200 names by eye after coming back from a few days away.
$("#queue-recheck").addEventListener("click", async () => {
  const btn = $("#queue-recheck");
  const out = $("#queue-recheck-result");
  const orig = btn.textContent;
  btn.disabled = true;
  btn.textContent = "Checking…";
  out.hidden = false;
  out.innerHTML = `<div class="muted small"><span class="spinner"></span>Re-checking ${$$(".queue-item").length} entries…</div>`;
  try {
    const d = await api.post("/api/followup/recheck", {});
    const resolved = d.resolved || [];
    const historyOnly = d.history_only || [];
    const viewed = d.viewed || [];
    const stillNew = d.still_new || [];

    // Group resolved entries by status for clearer reporting.
    const byStatus = { mutual: [], following: [], follower: [], pending: [] };
    for (const r of resolved) {
      if (r.currently_following && r.currently_follower) byStatus.mutual.push(r);
      else if (r.currently_following)                    byStatus.following.push(r);
      else if (r.currently_follower)                     byStatus.follower.push(r);
      else if (r.currently_pending)                      byStatus.pending.push(r);
    }
    const usernameLink = (u) =>
      `<a href="${escapeAttr(instagramUrl(u))}" target="_blank" rel="noopener" class="diff-name">${escapeHtml(u)}</a>`;
    const groupBlock = (label, list, kind) => {
      if (!list.length) return "";
      return `<div class="recheck-group recheck-${kind}">
        <strong>${escapeHtml(label)}</strong> <span class="muted small">(${list.length})</span>
        <div>${list.map((r) => usernameLink(r.username)).join(" ")}</div>
      </div>`;
    };
    const resolvedHtml =
      groupBlock("Now mutual", byStatus.mutual, "good") +
      groupBlock("You currently follow them", byStatus.following, "good") +
      groupBlock("They follow you (no follow-back yet)", byStatus.follower, "info") +
      groupBlock("Request pending", byStatus.pending, "info");

    const resolvedUsernames = resolved.map((r) => r.username);
    const removeBtn = resolvedUsernames.length > 0
      ? `<div class="recheck-actions">
           <button class="primary" id="queue-recheck-remove">Remove ${resolvedUsernames.length} resolved from queue</button>
           <button class="ghost-btn" id="queue-recheck-dismiss">Dismiss</button>
         </div>`
      : `<div class="recheck-actions">
           <button class="ghost-btn" id="queue-recheck-dismiss">Dismiss</button>
         </div>`;

    out.innerHTML = `
      <div class="recheck-summary">
        <strong>Re-check of ${d.queue_size}</strong>
        <span class="muted small">
          · ${resolved.length} resolved
          · ${historyOnly.length} history only
          · ${viewed.length} viewed
          · ${stillNew.length} net-new
        </span>
      </div>
      ${resolved.length === 0
        ? `<div class="muted small">No queue entries have moved to followers / following / pending since you added them. Nothing to bulk-remove.</div>`
        : resolvedHtml + `<p class="muted small">These ${resolvedUsernames.length} accounts moved out of "to-follow" since you queued them — removing them from the queue won't unfollow / unrequest anything on Instagram. It just cleans up your local list.</p>`
      }
      ${historyOnly.length > 0
        ? `<details class="recheck-history">
             <summary class="muted small">${historyOnly.length} have prior history but aren't current — review case-by-case</summary>
             <div class="recheck-history-body">
               ${historyOnly.map((r) => `<div><a href="${escapeAttr(instagramUrl(r.username))}" target="_blank" rel="noopener">${escapeHtml(r.username)}</a> <span class="muted small">— ${escapeHtml(r.status)}</span></div>`).join("")}
             </div>
           </details>`
        : ""
      }
      ${removeBtn}
    `;

    const removeAction = $("#queue-recheck-remove");
    if (removeAction) {
      removeAction.addEventListener("click", async () => {
        removeAction.disabled = true;
        removeAction.textContent = "Removing…";
        try {
          const r = await api.post("/api/followup/remove-bulk", { usernames: resolvedUsernames });
          out.hidden = true;
          out.innerHTML = "";
          await loadQueue();
          toast(`Removed ${r.removed} — queue now ${r.total}`);
        } catch (e) {
          removeAction.disabled = false;
          removeAction.textContent = `Failed: ${e.message}`;
        }
      });
    }
    $("#queue-recheck-dismiss")?.addEventListener("click", () => {
      out.hidden = true;
      out.innerHTML = "";
    });
  } catch (e) {
    out.innerHTML = `<div class="err">Re-check failed: ${escapeHtml(e.message)}</div>`;
  } finally {
    btn.disabled = false;
    btn.textContent = orig;
  }
});

// ---------- history ----------

let _historyData = null;

async function loadHistory(force = false) {
  const chartEl = $("#history-chart");
  try {
    // Start the activity-log fetch chain immediately so its round-trip
    // (and the /api/home round-trip nested inside it, see loadActivityLog)
    // overlaps with the timeline fetch below instead of only starting
    // once timeline resolves — was a fully serialized 2-3 request
    // waterfall. loadActivityLog manages its own loading/error UI in
    // #activity-log and never rejects, so firing it here doesn't affect
    // this function's try/catch.
    loadActivityLog(force);
    if (!_historyData || force) {
      if (chartEl) {
        chartEl.innerHTML = `<div class="loading-card"><span class="spinner"></span>Loading timeline…</div>`;
      }
      const data = await api.get("/api/timeline");
      _historyData = data.snapshots || [];
    }
    renderHistory();
    _tryRestoreScroll();
  } catch (e) {
    if (chartEl) chartEl.innerHTML = `<div class="err">${escapeHtml(e.message)}</div>`;
  }
}

let _activityData = null;

/// Centralised cache-bust for module-scope caches that go stale when
/// a fresh import lands. Activity log, public follow-backs payload,
/// and the cached not-following-you-back list are all snapshot-
/// derived, so a new snapshot can change every one of them. Call
/// this BEFORE loadHome() in the import-complete path so the
/// re-render reads fresh data instead of recycling pre-import
/// values.
function invalidatePostImportCache() {
  ++activityRequest;
  _activityData = null;
  window._publicFollowbacks = null;
  window._notFollowingBack = null;
  window._publicWaitRecommendation = null;
}

let activityRequest = 0;
async function loadActivityLog(force = false) {
  const ticket = ++activityRequest;
  const out = $("#activity-log");
  if (!out) return;
  try {
    // renderFollowbackWaitStats() (below) needs the home payload's
    // public_followed_back cache; if Home hasn't loaded yet (e.g. user
    // deep-linked to #activity, or History is prewarming this tab via
    // loadHistory), start that fetch now, in parallel with the
    // activity-log fetch just below, instead of only starting it after
    // activity-log resolves.
    const needHome = !window._publicFollowbacks;
    const homePromise = needHome ? api.get("/api/home").catch(() => null) : null;
    if (!_activityData || force) {
      out.innerHTML = `<div class="loading-card"><span class="spinner"></span>Loading activity log…</div>`;
      const data = await api.get("/api/activity-log");
      if (ticket !== activityRequest) return;
      if (!Array.isArray(data?.events)) throw new Error("Activity unavailable");
      _activityData = data.events;
    }
    renderActivityLog();
    renderActivityStats();
    // Public follow-back wait-time analysis. Await the fetch kicked off
    // above (already in flight, or already settled) rather than
    // starting it serially here; on failure it resolves to null and
    // public_followed_back is left undefined so the renderer shows its
    // empty-state, same as before.
    if (homePromise) {
      const home = await homePromise;
      if (ticket !== activityRequest) return;
      if (home) window._publicFollowbacks = home.public_followed_back || [];
    }
    renderFollowbackWaitStats();
    // Private mirror, sourced from the activity log we just loaded.
    renderPrivateFollowbackWaitStats();
    // Actionable cleanup list. Renders after wait stats so the 90th-
    // percentile threshold computed above is available.
    renderPastThresholdList();
    // Mutual longevity / churn stats — pure derive off _activityData.
    renderMutualLongevity();
    // Best-hour / best-day analysis — same source as longevity but
    // bucketed on your you_followed timestamps + downstream conversion.
    renderBestTimeToFollow();
    _tryRestoreScroll();
  } catch (e) {
    if (ticket !== activityRequest) return;
    const note = document.createElement("p");
    note.setAttribute("role", "alert");
    note.textContent = "Couldn’t load activity. ";
    const retry = document.createElement("button");
    retry.type = "button";
    retry.className = "ghost-btn";
    retry.textContent = "Retry";
    retry.addEventListener("click", () => loadActivityLog(true));
    note.append(retry);
    out.replaceChildren(note);
  }
}

// Activity analytics — pure client-side reduction of _activityData.
// Conversion funnels and follow-back ratios are computed by joining
// events at the username level: each unique username's set of event
// kinds tells us whether a request became a follow, whether they
// followed back, etc. No new server endpoint needed in v1.
function renderActivityStats() {
  const wrap = $("#activity-stats");
  if (!wrap || !_activityData) return;
  const events = _activityData;
  if (!events.length) {
    wrap.innerHTML = `<div class="muted">No events yet. Import a few snapshots to populate analytics.</div>`;
    return;
  }
  // Per-username kind set: { username -> Set<kind> }. Lets us answer
  // "did THIS user ever transition X → Y?" without a SQL pass.
  const userKinds = new Map();
  const kindCounts = {};
  for (const e of events) {
    if (!e || !e.username) continue;
    if (!userKinds.has(e.username)) userKinds.set(e.username, new Set());
    userKinds.get(e.username).add(e.kind);
    kindCounts[e.kind] = (kindCounts[e.kind] || 0) + 1;
  }
  const has = (u, k) => userKinds.get(u)?.has(k);

  // Outbound funnel: you sent a request (= private account, since
  // public profiles auto-accept without a request gate). Resolution
  // is one of:
  //   - they_accepted → they approved; you're now following them
  //   - pending_withdrawn → request disappeared without becoming a
  //     follow (rejected / expired / you cancelled — IG doesn't tell
  //     us which)
  //   - still pending → request hasn't resolved yet
  // The kind names here MUST match server.py:_activity_log_compute's
  // emit() call sites — using the wrong names gave us 0% rejected
  // even though pending_withdrawn fires 50+ times per import.
  let req_sent = 0, req_accepted = 0, req_rejected = 0, req_still_pending = 0;
  // Of the accepted ones, how many followed back?
  let accepted_back = 0;
  // Direct follow (public → no request gate, you just follow).
  let direct_follow = 0, direct_follow_back = 0;
  for (const [u, kinds] of userKinds) {
    if (kinds.has("you_requested")) {
      req_sent += 1;
      const resolved_accepted = kinds.has("they_accepted") || kinds.has("you_followed");
      const resolved_rejected = kinds.has("pending_withdrawn");
      if (resolved_accepted) {
        req_accepted += 1;
        if (kinds.has("new_follower")) accepted_back += 1;
      } else if (resolved_rejected) {
        req_rejected += 1;
      } else {
        req_still_pending += 1;
      }
    } else if (kinds.has("you_followed")) {
      // Followed without a request event = public-account direct follow.
      direct_follow += 1;
      if (kinds.has("new_follower")) direct_follow_back += 1;
    }
  }
  // "Interacted" = requests that finished one way or the other.
  // Excludes still-pending so percentages reflect actual outcomes
  // rather than being diluted by limbo cases.
  const req_interacted = req_accepted + req_rejected;

  // Inbound funnel: they sent YOU a request (which means YOU are
  // private — the request gate fires on the receiver's side). Same
  // resolution shape as outbound, mirrored.
  let inbound_received = 0, inbound_accepted = 0, inbound_dropped = 0, inbound_pending = 0;
  // Of those you accepted, how many did you follow back?
  let inbound_followed_back = 0;
  for (const [u, kinds] of userKinds) {
    if (kinds.has("new_incoming_request")) {
      inbound_received += 1;
      const resolved_accepted = kinds.has("you_accepted") || kinds.has("new_follower");
      const resolved_dropped = kinds.has("incoming_withdrawn");
      if (resolved_accepted) {
        inbound_accepted += 1;
        if (kinds.has("you_followed")) inbound_followed_back += 1;
      } else if (resolved_dropped) {
        inbound_dropped += 1;
      } else {
        inbound_pending += 1;
      }
    }
  }
  const inbound_interacted = inbound_accepted + inbound_dropped;

  // Reciprocity: total mutuals seen, partitioned by who acted first.
  // Without per-user timestamps, we approximate by checking whether
  // new_follower's earliest event predates you_followed's earliest.
  let mutuals_total = 0, you_first = 0, they_first = 0;
  for (const [u, kinds] of userKinds) {
    if (kinds.has("new_follower") && kinds.has("you_followed")) {
      mutuals_total += 1;
      // Find earliest timestamp for each side
      let theirTs = null, yourTs = null;
      for (const e of events) {
        if (e.username !== u) continue;
        if (e.kind === "new_follower" && (!theirTs || e.timestamp < theirTs)) theirTs = e.timestamp;
        if (e.kind === "you_followed" && (!yourTs || e.timestamp < yourTs)) yourTs = e.timestamp;
      }
      if (theirTs && yourTs) {
        if (theirTs < yourTs) they_first += 1;
        else if (yourTs < theirTs) you_first += 1;
      }
    }
  }

  // Net follower change. Kind names per server.py:_activity_log_compute:
  //   new_follower    — they followed you
  //   unfollowed_you  — they unfollowed
  //   removed_you     — they removed you as a follower (left following too)
  const new_followers = kindCounts.new_follower || 0;
  const lost_followers = (kindCounts.unfollowed_you || 0)
                       + (kindCounts.removed_you || 0);
  const net = new_followers - lost_followers;

  // Activity volume: events per day, last 30 days.
  const dayCounts = new Map();
  const today = new Date();
  const oldest = new Date(today.getTime() - 30 * 86400 * 1000);
  for (const e of events) {
    const day = (e.timestamp || "").slice(0, 10);
    if (!day) continue;
    if (new Date(day) < oldest) continue;
    dayCounts.set(day, (dayCounts.get(day) || 0) + 1);
  }
  const days = [...dayCounts.entries()].sort((a, b) => a[0].localeCompare(b[0]));
  const maxDay = Math.max(1, ...days.map((d) => d[1]));

  const pct = (num, den) => den ? `${Math.round((num / den) * 100)}%` : "—";

  wrap.innerHTML = `
    <div class="stats-grid">
      <div class="stats-card">
        <div class="stats-card-h">🔒 Private requests (you sent)</div>
        <div class="stats-row"><span>Total sent</span><strong>${req_sent.toLocaleString()}</strong></div>
        <div class="stats-row"><span>Still pending</span><strong>${req_still_pending.toLocaleString()} <span class="stats-pct">${pct(req_still_pending, req_sent)}</span></strong></div>
        <div class="stats-row"><span>Interacted (resolved)</span><strong>${req_interacted.toLocaleString()} <span class="stats-pct">${pct(req_interacted, req_sent)}</span></strong></div>
        <div class="stats-row"><span>Accepted</span><strong>${req_accepted.toLocaleString()} <span class="stats-pct">${pct(req_accepted, req_interacted)} of interacted</span></strong></div>
        <div class="stats-row"><span>Rejected / withdrew</span><strong>${req_rejected.toLocaleString()} <span class="stats-pct">${pct(req_rejected, req_interacted)} of interacted</span></strong></div>
        <div class="stats-row"><span>Of accepted, followed back</span><strong>${accepted_back.toLocaleString()} <span class="stats-pct">${pct(accepted_back, req_accepted)}</span></strong></div>
        <div class="stats-row"><span>Of interacted, followed back</span><strong>${accepted_back.toLocaleString()} <span class="stats-pct">${pct(accepted_back, req_interacted)} of interacted</span></strong></div>
        <div class="stats-row stats-row-emph"><span>End-to-end mutual rate</span><strong>${accepted_back.toLocaleString()} <span class="stats-pct">${pct(accepted_back, req_sent)} of all sent</span></strong></div>
      </div>

      <div class="stats-card">
        <div class="stats-card-h">🌐 Public direct-follows</div>
        <div class="stats-row"><span>You followed (no request)</span><strong>${direct_follow.toLocaleString()}</strong></div>
        <div class="stats-row stats-row-emph"><span>Followed you back</span><strong>${direct_follow_back.toLocaleString()} <span class="stats-pct">${pct(direct_follow_back, direct_follow)}</span></strong></div>
      </div>

      <div class="stats-card">
        <div class="stats-card-h">📥 Inbound requests (they sent)</div>
        <div class="stats-row"><span>Total received</span><strong>${inbound_received.toLocaleString()}</strong></div>
        <div class="stats-row"><span>Still pending</span><strong>${inbound_pending.toLocaleString()} <span class="stats-pct">${pct(inbound_pending, inbound_received)}</span></strong></div>
        <div class="stats-row"><span>Interacted (resolved)</span><strong>${inbound_interacted.toLocaleString()} <span class="stats-pct">${pct(inbound_interacted, inbound_received)}</span></strong></div>
        <div class="stats-row"><span>You accepted</span><strong>${inbound_accepted.toLocaleString()} <span class="stats-pct">${pct(inbound_accepted, inbound_interacted)} of interacted</span></strong></div>
        <div class="stats-row"><span>Dropped / withdrawn</span><strong>${inbound_dropped.toLocaleString()} <span class="stats-pct">${pct(inbound_dropped, inbound_interacted)} of interacted</span></strong></div>
        <div class="stats-row"><span>Of accepted, you followed back</span><strong>${inbound_followed_back.toLocaleString()} <span class="stats-pct">${pct(inbound_followed_back, inbound_accepted)}</span></strong></div>
        <div class="stats-row stats-row-emph"><span>Of interacted, mutual</span><strong>${inbound_followed_back.toLocaleString()} <span class="stats-pct">${pct(inbound_followed_back, inbound_interacted)} of interacted</span></strong></div>
      </div>

      <div class="stats-card">
        <div class="stats-card-h">🤝 Mutual reciprocity</div>
        <div class="stats-row"><span>Mutuals seen (lifetime)</span><strong>${mutuals_total.toLocaleString()}</strong></div>
        <div class="stats-row"><span>🪄 They followed first</span><strong>${they_first.toLocaleString()} <span class="stats-pct">${pct(they_first, mutuals_total)}</span></strong></div>
        <div class="stats-row"><span>🪄 You followed first</span><strong>${you_first.toLocaleString()} <span class="stats-pct">${pct(you_first, mutuals_total)}</span></strong></div>
      </div>

      <div class="stats-card">
        <div class="stats-card-h">📈 Follower change</div>
        <div class="stats-row"><span>New followers (lifetime)</span><strong>${new_followers.toLocaleString()}</strong></div>
        <div class="stats-row"><span>Lost followers</span><strong>${lost_followers.toLocaleString()}</strong></div>
        <div class="stats-row stats-row-emph"><span>Net</span><strong class="${net >= 0 ? 'stats-good' : 'stats-bad'}">${net >= 0 ? '+' : ''}${net.toLocaleString()}</strong></div>
      </div>

      <div class="stats-card stats-card-wide">
        <div class="stats-card-h">📅 Last 30 days · events / day</div>
        <div class="stats-spark">
          ${days.length ? days.map(([d, c]) => `
            <div class="spark-col" title="${escapeAttr(d)}: ${c} events">
              <div class="spark-bar" style="height: ${Math.max(2, Math.round((c / maxDay) * 80))}px"></div>
              <div class="spark-label">${escapeHtml(d.slice(5))}</div>
            </div>
          `).join("") : `<div class="muted small">No events in the last 30 days.</div>`}
        </div>
      </div>
    </div>
  `;
}

// Per-kind label and color for the flat activity feed.
//
// Naming conventions:
//   "you …" / "they …" prefix makes the actor unambiguous at a glance.
//   "→" separates a request from its outcome; "·" separates clarifying
//   facts on the same step.
//   "rejected/expired/cancelled" — when IG just removes a request
//   without it becoming a follow, snapshot data alone can't tell us
//   which of the three it was. Labelling with all three is more honest
//   than "rejected" (the prior label, which was overconfident).
const ACTIVITY_KIND_META = {
  new_follower:         { label: "they followed you",                          cls: "good"  },
  unfollowed_you:       { label: "they unfollowed you",                        cls: "bad"   },
  you_followed:         { label: "you followed them",                          cls: "good"  },
  you_unfollowed:       { label: "you unfollowed them",                        cls: "muted" },
  removed_you:          { label: "they removed you as a follower",             cls: "bad"   },
  you_requested:        { label: "you requested → them",                       cls: "info"  },
  they_accepted:        { label: "they accepted your request",                 cls: "good"  },
  pending_withdrawn:    { label: "your request didn't go through (rejected/expired/cancelled)", cls: "muted" },
  new_incoming_request: { label: "they requested → you",                       cls: "info"  },
  you_accepted:         { label: "you accepted their request",                 cls: "good"  },
  incoming_withdrawn:   { label: "their request to you didn't go through (withdrawn/rejected/expired)", cls: "muted" },
};

// "Significant" is a meta-filter — clicking it activates the set of kinds
// that represent things that happened TO the user (unfollows, removals).
// Useful when scrolling the activity log to find what changed without
// being drowned in your own outbound actions.
const SIGNIFICANT_KINDS = new Set(["unfollowed_you", "removed_you"]);

const ACTIVITY_KIND_FILTERS = [
  "all", "significant",
  "new_follower", "unfollowed_you", "you_followed", "you_unfollowed",
  "removed_you", "you_requested", "they_accepted", "pending_withdrawn",
  "new_incoming_request", "you_accepted", "incoming_withdrawn",
];

const ACTIVITY_PSEUDO_LABELS = {
  all:         { label: "All",         cls: "muted" },
  significant: { label: "⚠ Significant (unfollowers)", cls: "bad" },
};

// Multi-select kind filter. Empty Set means "show all kinds" (the All chip
// is the implicit catch-all). Otherwise show only events whose kind is in
// the set.
let _activityKindFilter = new Set();
let _activityVisibleCap = 500;  // soft cap for initial paint; auto-extended on scroll
const _ACTIVITY_PAGE_SIZE = 500;
let _activityScrollObserver = null;

function parseActivityIso(iso) {
  if (!iso) return null;
  const m = String(iso).match(/^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})(?::(\d{2}))?/);
  if (m) {
    return new Date(
      Number(m[1]),
      Number(m[2]) - 1,
      Number(m[3]),
      Number(m[4]),
      Number(m[5]),
      Number(m[6] || 0)
    );
  }
  const d = new Date(iso);
  return isNaN(d) ? null : d;
}

function fmtActivityDateTime(iso, { timeOnly = false } = {}) {
  const d = parseActivityIso(iso);
  if (!d) return (iso || "").slice(0, 16).replace("T", " ");
  const sameYear = d.getFullYear() === new Date().getFullYear();
  if (timeOnly) {
    return d.toLocaleTimeString("en-US", { hour: "numeric", minute: "2-digit" });
  }
  return d.toLocaleString("en-US", sameYear
    ? { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" }
    : { month: "short", day: "numeric", year: "numeric", hour: "numeric", minute: "2-digit" });
}

function activityTimeDetail(e) {
  if (e.time_precision !== "bounded" || !e.time_lower_bound || !e.time_upper_bound) {
    return "";
  }
  const lo = parseActivityIso(e.time_lower_bound);
  const hi = parseActivityIso(e.time_upper_bound);
  if (!lo || !hi) {
    return `between ${fmtActivityDateTime(e.time_lower_bound)} and ${fmtActivityDateTime(e.time_upper_bound)}`;
  }
  const tFmt = (d) => d.toLocaleTimeString("en-US", { hour: "numeric", minute: "2-digit" });
  const sameDay = lo.toDateString() === hi.toDateString();
  if (sameDay) {
    const today = new Date();
    const yest = new Date(today.getTime() - 86400 * 1000);
    if (lo.toDateString() === today.toDateString()) {
      return `between ${tFmt(lo)} and ${tFmt(hi)} today`;
    }
    if (lo.toDateString() === yest.toDateString()) {
      return `between ${tFmt(lo)} and ${tFmt(hi)} yesterday`;
    }
    const dayStr = lo.toLocaleDateString("en-US",
      lo.getFullYear() === today.getFullYear()
        ? { month: "short", day: "numeric" }
        : { month: "short", day: "numeric", year: "numeric" });
    return `between ${tFmt(lo)} and ${tFmt(hi)} on ${dayStr}`;
  }
  return `between ${fmtActivityDateTime(e.time_lower_bound)} and ${fmtActivityDateTime(e.time_upper_bound)}`;
}

// ---- activity feed helpers (shared by full render + incremental extend) ----
// Incremental-extend bookkeeping: how many filtered rows are currently in the
// DOM and which day header was last emitted, so the next page can append
// without re-rendering (re-parsing 3k+ rows per scroll page caused a visible
// hitch right while the user was mid-scroll).
let _activityRenderedCount = 0;
let _activityLastDay = "";

// Signature of the filter state the activity DOM was last fully rendered
// under. extendActivityLog compares against the LIVE value: a keystroke
// inside the 120ms filter debounce racing the auto-load sentinel would
// otherwise splice new-filter rows at old-filter offsets.
let _activityRenderedFilterKey = "";
function _activityFilterKey() {
  const nameFilter = ($("#activity-filter")?.value || "").toLowerCase().trim();
  return JSON.stringify([nameFilter, [..._activityKindFilter].sort(),
    $("#activity-range").value, $("#activity-order").value]);
}

function _activityFilterEvents() {
  const nameFilter = ($("#activity-filter")?.value || "").toLowerCase().trim();
  const kindFilter = _activityKindFilter;
  const noneSelected = kindFilter.size === 0;
  const days = Number($("#activity-range").value);
  const floor = new Date();
  floor.setHours(0, 0, 0, 0);
  floor.setDate(floor.getDate() - days + 1);
  const query = nameFilter.replace(/^@/, "");
  const events = _activityData.filter(e => {
    if (!noneSelected && !kindFilter.has(e.kind)) return false;
    if (days && !(parseActivityIso(e.timestamp) >= floor)) return false;
    return !query || [e.username, e.renamed_from].some(u => u?.toLowerCase().includes(query));
  });
  return $("#activity-order").value === "old" ? events.reverse() : events;
}

// Group by date for visual breaks (Today / Yesterday / older days), plus a
// per-day tally so headers can show "Today · 4" without recounting per row.
// Counts the FILTERED set so the totals match what the user actually sees.
function _activityDayTools(filtered) {
  const today = new Date();
  const todayStr = today.toISOString().slice(0, 10);
  const yest = new Date(today.getTime() - 86400 * 1000);
  const yestStr = yest.toISOString().slice(0, 10);
  const dayLabel = (iso) => {
    if (!iso) return "?";
    const d = iso.slice(0, 10);
    if (d === todayStr) return "Today";
    if (d === yestStr) return "Yesterday";
    const dt = new Date(d + "T12:00:00Z");
    if (isNaN(dt)) return d;
    const sameYear = dt.getUTCFullYear() === today.getUTCFullYear();
    return dt.toLocaleDateString("en-US", sameYear
      ? { weekday: "short", month: "short", day: "numeric", timeZone: "UTC" }
      : { month: "short", day: "numeric", year: "numeric", timeZone: "UTC" });
  };
  const dayCounts = new Map();
  for (const e of filtered) {
    const d = (e.timestamp || "").slice(0, 10);
    if (!d) continue;
    dayCounts.set(d, (dayCounts.get(d) || 0) + 1);
  }
  return { dayLabel, dayCounts };
}

function _activityRowHtml(e, state, dayLabel, dayCounts) {
  const meta = ACTIVITY_KIND_META[e.kind] || { label: e.kind, cls: "muted" };
  const t = (e.timestamp || "").slice(0, 19);
  const day = t.slice(0, 10);
  const time = t.slice(11, 16) || "—";
  const detail = activityTimeDetail(e);
  let header = "";
  if (day !== state.lastDay) {
    state.lastDay = day;
    const count = dayCounts.get(day) || 0;
    const countLabel = count === 1 ? "1 event" : `${count.toLocaleString()} events`;
    header = `<div class="al-day"><span>${escapeHtml(dayLabel(t))}</span><span class="al-day-count">${escapeHtml(countLabel)}</span></div>`;
  }
  return header + `
    <div class="al-row clickable" data-username="${escapeAttr(e.username)}" title="Click for full account history">
      <span class="al-time-cell">${escapeHtml(time)}</span>
      <span class="al-kind-pill al-${meta.cls}">${escapeHtml(meta.label)}</span>
      <span class="al-name">${escapeHtml(e.username)}</span>
      ${detail ? `<span class="al-detail">${escapeHtml(detail)}</span>` : ""}
      <a class="al-open" href="https://www.instagram.com/${encodeURIComponent(e.username)}/" target="_blank" rel="noopener" title="Open on Instagram" onclick="event.stopPropagation()">↗</a>
    </div>
  `;
}

// Append the next page of rows in place — no full re-render, no listener
// rebinding (row clicks are delegated), no scroll-anchor jump.
function extendActivityLog() {
  const out = $("#activity-log");
  if (!out || !_activityData) return;
  if (_activityFilterKey() !== _activityRenderedFilterKey) {
    // Filter changed since the DOM was rendered — offsets don't line up.
    renderActivityLog();
    return;
  }
  const filtered = _activityFilterEvents();
  const { dayLabel, dayCounts } = _activityDayTools(filtered);
  const newLimit = Math.min(filtered.length, _activityVisibleCap);
  if (newLimit <= _activityRenderedCount) return;
  const state = { lastDay: _activityLastDay };
  const html = filtered.slice(_activityRenderedCount, newLimit)
    .map((e) => _activityRowHtml(e, state, dayLabel, dayCounts)).join("");
  const moreBtn = out.querySelector(".al-more");
  const frag = document.createRange().createContextualFragment(html);
  if (moreBtn) moreBtn.before(frag);
  else out.appendChild(frag);
  _activityRenderedCount = newLimit;
  _activityLastDay = state.lastDay;
  // Refresh or retire the sentinel button + observer.
  if (_activityScrollObserver) {
    _activityScrollObserver.disconnect();
    _activityScrollObserver = null;
  }
  if (moreBtn) {
    const remaining = filtered.length - newLimit;
    if (remaining <= 0) {
      moreBtn.remove();
    } else {
      moreBtn.textContent = `Show ${Math.min(_ACTIVITY_PAGE_SIZE, remaining)} more (${remaining} remaining)`;
      _wireActivityMore(out, moreBtn);
    }
  }
}

function _wireActivityMore(out, moreBtn) {
  const extend = () => {
    _activityVisibleCap += _ACTIVITY_PAGE_SIZE;
    extendActivityLog();
  };
  moreBtn.addEventListener("click", extend);
  // Auto-load when the sentinel is ~200px from entering the viewport.
  if (typeof IntersectionObserver !== "undefined") {
    _activityScrollObserver = new IntersectionObserver((entries) => {
      for (const en of entries) {
        if (en.isIntersecting) {
          _activityScrollObserver.disconnect();
          _activityScrollObserver = null;
          extend();
          break;
        }
      }
    }, { rootMargin: "200px" });
    _activityScrollObserver.observe(moreBtn);
  }
}

function renderActivityLog() {
  const out = $("#activity-log");
  if (!out || !_activityData) return;
  const nameFilter = ($("#activity-filter")?.value || "").toLowerCase().trim();
  const kindFilter = _activityKindFilter;

  // Toolbar: chips for kind filter + total count. Multi-select — tapping
  // a kind chip toggles it; tapping All clears every kind back to the
  // unfiltered view. The All chip lights up only when no kinds are picked.
  const totalAll = _activityData.length;
  const noneSelected = kindFilter.size === 0;
  // "Significant" chip is active when the current kind filter is exactly
  // SIGNIFICANT_KINDS — same set, same size. Otherwise it's just a button.
  const significantActive = kindFilter.size === SIGNIFICANT_KINDS.size
    && [...SIGNIFICANT_KINDS].every((k) => kindFilter.has(k));
  const chips = ACTIVITY_KIND_FILTERS.map((k) => {
    const m = ACTIVITY_PSEUDO_LABELS[k] || ACTIVITY_KIND_META[k];
    let active;
    if (k === "all")              active = noneSelected;
    else if (k === "significant") active = significantActive;
    else                          active = kindFilter.has(k);
    return `<button type="button" aria-pressed="${active}" class="al-chip al-${m.cls}${active ? " active" : ""}" data-kind="${k}">${escapeHtml(m.label)}</button>`;
  }).join("");

  // Filter events (shared with the incremental extend path).
  const filtered = _activityFilterEvents();

  const { dayLabel, dayCounts } = _activityDayTools(filtered);

  const limit = Math.min(filtered.length, _activityVisibleCap);
  const slice = filtered.slice(0, limit);

  const _rowState = { lastDay: "" };
  const rowHtml = slice.map((e) => _activityRowHtml(e, _rowState, dayLabel, dayCounts)).join("");

  // Sentinel for auto-loading: when this element scrolls into view, we
  // bump the cap by another page. The button is still clickable as a
  // manual fallback for users who scroll past it before the observer
  // fires (or for whom IntersectionObserver is unavailable).
  const more = filtered.length > limit
    ? `<button type="button" class="ghost-btn al-more">Show ${Math.min(_ACTIVITY_PAGE_SIZE, filtered.length - limit)} more (${filtered.length - limit} remaining)</button>`
    : "";

  // Unique-accounts list: when exactly one kind is selected, show a
  // deduplicated summary above the chronological feed so the user can
  // see "the 30 distinct people who unfollowed me" at a glance instead
  // of scrolling through every per-event row. Hidden for All / multi-
  // selects / Significant preset (where the per-event view is the
  // natural primary view).
  const isExactlyOneKind = kindFilter.size === 1 && !significantActive;
  let uniqueListHtml = "";
  if (isExactlyOneKind) {
    const onlyKind = [...kindFilter][0];
    const onlyMeta = ACTIVITY_KIND_META[onlyKind] || { label: onlyKind, cls: "muted" };
    // Collapse to one row per username, keeping the newest event's
    // timestamp (events are already newest-first in _activityData).
    const seenUsers = new Set();
    const unique = [];
    for (const e of filtered) {
      if (seenUsers.has(e.username)) continue;
      seenUsers.add(e.username);
      unique.push(e);
    }
    const uniqueRows = unique.map((e) => {
      const t = activityTimeDetail(e) || (e.timestamp || "").slice(0, 16).replace("T", " ");
      return `
        <div class="al-unique-row clickable" data-username="${escapeAttr(e.username)}" title="Click for full account history">
          <span class="al-name">${escapeHtml(e.username)}</span>
          <span class="muted small">${escapeHtml(t)}</span>
          <a class="al-open" href="https://www.instagram.com/${encodeURIComponent(e.username)}/" target="_blank" rel="noopener" title="Open on Instagram" onclick="event.stopPropagation()">↗</a>
        </div>
      `;
    }).join("");
    uniqueListHtml = `
      <div class="al-unique-block">
        <div class="al-unique-head">
          <span class="al-kind-pill al-${onlyMeta.cls}">${escapeHtml(onlyMeta.label)}</span>
          <span>${unique.length} unique account${unique.length === 1 ? "" : "s"}</span>
          <span class="muted small">·  ${filtered.length} event${filtered.length === 1 ? "" : "s"} total</span>
        </div>
        <div class="al-unique-list">${uniqueRows || `<div class="muted">No matches.</div>`}</div>
      </div>
    `;
  }

  out.innerHTML = `
    <div class="al-toolbar">${chips}</div>
    <div class="muted small al-meta">${filtered.length === totalAll
      ? `${totalAll} events`
      : `${filtered.length} of ${totalAll} events`}</div>
    ${uniqueListHtml}
    ${rowHtml || `<div class="muted">No events match.</div>`}
    ${more}
  `;

  $$(".al-chip", out).forEach((el) =>
    el.addEventListener("click", () => {
      const k = el.dataset.kind;
      if (k === "all") {
        _activityKindFilter.clear();
      } else if (k === "significant") {
        // Toggle the significant-kinds preset. If currently active
        // (exact match), clear back to All. Otherwise replace the
        // filter with just SIGNIFICANT_KINDS.
        const isActive = _activityKindFilter.size === SIGNIFICANT_KINDS.size
          && [...SIGNIFICANT_KINDS].every((sk) => _activityKindFilter.has(sk));
        _activityKindFilter.clear();
        if (!isActive) SIGNIFICANT_KINDS.forEach((sk) => _activityKindFilter.add(sk));
      } else if (_activityKindFilter.has(k)) {
        _activityKindFilter.delete(k);
      } else {
        _activityKindFilter.add(k);
      }
      _activityVisibleCap = 500;
      renderActivityLog();
    })
  );
  // Whole row is clickable to open the account-detail modal. Delegated once
  // on the container so appended pages (extendActivityLog) work without any
  // per-row rebinding — rebinding thousands of listeners per scroll page was
  // a real part of the extend hitch.
  if (!out._alClicksDelegated) {
    out._alClicksDelegated = true;
    out.addEventListener("click", (e) => {
      const row = e.target.closest(".al-row.clickable, .al-unique-row.clickable");
      if (!row || !out.contains(row)) return;
      // Don't fire when the user clicked the ↗ Open-on-Instagram link.
      if (e.target.closest(".al-open")) return;
      openAccountModal(row.dataset.username);
    });
  }
  // Incremental-extend bookkeeping for this full render.
  _activityRenderedCount = limit;
  _activityLastDay = _rowState.lastDay;
  _activityRenderedFilterKey = _activityFilterKey();
  // Disconnect any prior observer before rewiring — `out.innerHTML = ...`
  // above replaced the sentinel node, so the old observer is targeting a
  // detached element and would never fire again anyway, but explicit
  // cleanup avoids leaks.
  if (_activityScrollObserver) {
    _activityScrollObserver.disconnect();
    _activityScrollObserver = null;
  }
  const moreBtn = out.querySelector(".al-more");
  if (moreBtn) _wireActivityMore(out, moreBtn);
}

// Username filter typeahead. Debounced so each keystroke doesn't trigger
// a full re-render of ~9k events; 120ms feels live but coalesces fast
// typing into one render. Cap reset belongs in the same handler — when
// the filter narrows, the previous cap is meaningless.
function rerenderLog() {
  clearTimeout(_activityFilterTimer);
  _activityVisibleCap = 500;
  renderActivityLog();
}
function resetLogFilters(kinds = []) {
  _activityKindFilter = new Set(kinds);
  $("#activity-range").value = "0";
  $("#activity-order").value = "new";
  $("#activity-filter").value = "";
  rerenderLog();
}
$("#activity-range").addEventListener("change", rerenderLog);
$("#activity-order").addEventListener("change", rerenderLog);
$("#activity-clear").addEventListener("click", () => resetLogFilters());

let _activityFilterTimer = null;
$("#activity-filter")?.addEventListener("input", () => {
  if (_activityFilterTimer) clearTimeout(_activityFilterTimer);
  _activityFilterTimer = setTimeout(() => {
    _activityFilterTimer = null;
    _activityVisibleCap = 500;
    renderActivityLog();
  }, 120);
});

// Series available in the chart. Sticky checkbox state persists across renders.
// Observatory-harmonised chart palette: the two primary counts read indigo
// (followers) and amber (following), mutuals sage; the rest are desaturated
// family tones instead of bright primaries, so the chart stays calm even with
// several series overlaid. Losses lean rose/amber, gains lean sage.
const HISTORY_SERIES = [
  { key: "followers",              label: "Followers",                color: "#7C8CFF", on: true  },
  { key: "following",              label: "Following",                color: "#E8A24C", on: true  },
  { key: "mutuals",                label: "Mutuals",                  color: "#6FC7B0", on: false },
  { key: "pending",                label: "Pending (you sent)",       color: "#8891B8", on: false },
  { key: "incoming",               label: "Pending (they sent)",      color: "#B589A8", on: false },
  { key: "cumulative_unfollowers",   label: "Unfollowers (cumulative)",       color: "#E0788A", on: false },
  // Diff-filter-only chip: governs the History detail panel's
  // "You unfollowed" and "They removed you as a follower" blocks. No
  // chart line (the timeline API doesn't carry a cumulative
  // self-unfollow count); drawHistoryChart skips it automatically
  // since the data isn't on the snapshot rows.
  { key: "cumulative_you_unfollowed", label: "You unfollowed (cumulative)",     color: "#C9A06B", on: false },
  // Per-snapshot deltas — count of NEW entries since previous snapshot.
  // Off by default to keep the initial chart clean; tick the boxes to
  // overlay them. Useful for spotting follow-burst days vs. quiet ones,
  // and the gap between "you requested" and "they accepted" cohorts.
  { key: "new_outgoing_requests",  label: "Δ You requested",          color: "#9C8FD6", on: false },
  { key: "new_follows",            label: "Δ You followed (accepted)", color: "#86C98C", on: false },
  { key: "new_incoming_requests",  label: "Δ They requested back",    color: "#D48AB0", on: false },
  { key: "new_followers",          label: "Δ They followed back",     color: "#7FD0A0", on: false },
];
let _historyZoom = null;  // { fromIdx, toIdx } in the (range-filtered) snaps array

function buildSeriesCheckboxes() {
  const wrap = $("#history-series");
  if (!wrap) return;
  wrap.innerHTML = HISTORY_SERIES.map((s) =>
    `<button type="button" class="series-chip" data-series="${s.key}" data-on="${s.on}" aria-pressed="${s.on}" style="--chip-color:${s.color}">
       <span class="series-chip-dot" aria-hidden="true"></span>
       <span class="series-chip-label">${escapeHtml(s.label)}</span>
     </button>`
  ).join("");
  $$("button.series-chip", wrap).forEach((el) =>
    el.addEventListener("click", () => {
      const s = HISTORY_SERIES.find((x) => x.key === el.dataset.series);
      if (!s) return;
      s.on = !s.on;
      el.dataset.on = String(s.on);
      el.setAttribute("aria-pressed", String(s.on));
      renderHistory();
      // Selection filters the detail panel — re-render in place so a
      // chip toggle updates the visible blocks immediately. Route to
      // the right mode (point vs. range) based on whatever's currently
      // on screen.
      if (_lastHistoryDetail?.mode === "range") {
        showHistoryRangeDetail(
          _lastHistoryDetail.fromIdx,
          _lastHistoryDetail.toIdx,
          _lastHistoryDetail.snaps,
        );
      } else if (_lastHistoryDetail?.mode === "point") {
        showHistoryDetail(_lastHistoryDetail.idx, _lastHistoryDetail.snaps);
      }
    })
  );
}
buildSeriesCheckboxes();

$("#history-range")?.addEventListener("change", () => {
  _historyZoom = null;
  _lastHistoryDetail = null;
  $("#history-detail").innerHTML = "";
  $("#history-zoom-reset").hidden = true;
  renderHistory();
});
$("#history-zoom-reset")?.addEventListener("click", () => {
  _historyZoom = null;
  _lastHistoryDetail = null;
  $("#history-detail").innerHTML = "";
  $("#history-zoom-reset").hidden = true;
  renderHistory();
});

function renderHistory() {
  if (!_historyData) return;
  const range = $("#history-range").value;
  // Filter by range (anchored on taken_at so out-of-order imports still respect "last 30 days").
  let snaps = _historyData;
  if (range !== "all") {
    const cutoff = Date.now() - parseInt(range, 10) * 86400 * 1000;
    snaps = snaps.filter((s) => Date.parse(s.taken_at || s.created_at) >= cutoff);
  }
  // Apply zoom (drag-selected sub-range) on top of the date range filter.
  if (_historyZoom && snaps.length > 0) {
    const a = Math.max(0, Math.min(_historyZoom.fromIdx, snaps.length - 1));
    const b = Math.max(0, Math.min(_historyZoom.toIdx, snaps.length - 1));
    snaps = snaps.slice(Math.min(a, b), Math.max(a, b) + 1);
  }
  if (snaps.length === 0) {
    $("#history-chart").innerHTML = `<div class="muted">No snapshots in this range.</div>`;
    $("#history-detail").innerHTML = "";
    return;
  }
  drawHistoryChart(snaps);
}

function drawHistoryChart(snaps) {
  const W = 760, H = 280, PAD_L = 50, PAD_R = 16, PAD_T = 16, PAD_B = 40;
  const innerW = W - PAD_L - PAD_R, innerH = H - PAD_T - PAD_B;

  // Diff-filter-only chips (no per-snapshot data column) get excluded
  // from the chart but still apply to the detail panel below.
  const visible = HISTORY_SERIES.filter((s) => s.on && (snaps.length === 0 || snaps[0][s.key] != null));
  if (visible.length === 0) {
    const anyOn = HISTORY_SERIES.some((s) => s.on);
    $("#history-chart").innerHTML = anyOn
      ? `<div class="muted">No chart line for the selected chips. The detail panel below still filters to your selection.</div>`
      : `<div class="muted">Pick at least one chip above.</div>`;
    return;
  }

  const allYs = visible.flatMap((s) => snaps.map((p) => p[s.key]));
  const yMin = Math.min(...allYs);
  const yMax = Math.max(...allYs);
  const yPad = Math.max(1, Math.round((yMax - yMin) * 0.08));
  const yLo = Math.max(0, yMin - yPad);
  const yHi = yMax + yPad;

  const xScale = (i) => PAD_L + (snaps.length === 1 ? innerW / 2 : (i / (snaps.length - 1)) * innerW);
  const yScale = (v) => PAD_T + innerH - ((v - yLo) / (yHi - yLo || 1)) * innerH;

  const yTicks = [];
  for (let t = 0; t <= 4; t++) {
    const v = yLo + (t / 4) * (yHi - yLo);
    yTicks.push({ v: Math.round(v), y: yScale(v) });
  }

  const xLabelCount = Math.min(6, snaps.length);
  const xLabels = [];
  for (let i = 0; i < xLabelCount; i++) {
    const idx = Math.round((i / (xLabelCount - 1 || 1)) * (snaps.length - 1));
    const s = snaps[idx];
    xLabels.push({ x: xScale(idx), label: shortDate(s.taken_at || s.label || s.created_at) });
  }

  const linesSvg = visible.map((s) => {
    const d = snaps.map((p, i) =>
      `${i === 0 ? "M" : "L"} ${xScale(i).toFixed(1)} ${yScale(p[s.key]).toFixed(1)}`
    ).join(" ");
    return `<path d="${d}" fill="none" stroke="${s.color}" stroke-width="2" />`;
  }).join("");

  // One small dot per data point per visible series.
  const dotsSvg = snaps.map((p, i) =>
    visible.map((s) =>
      `<circle cx="${xScale(i).toFixed(1)}" cy="${yScale(p[s.key]).toFixed(1)}" r="2.5" fill="${s.color}" />`
    ).join("")
  ).join("");

  const yTicksSvg = yTicks.map((t) =>
    `<g><line x1="${PAD_L}" y1="${t.y}" x2="${W - PAD_R}" y2="${t.y}" stroke="var(--border)" stroke-width="1" />
     <text x="${PAD_L - 6}" y="${t.y + 4}" text-anchor="end" font-size="11" fill="var(--muted)">${t.v}</text></g>`
  ).join("");

  const xLabelsSvg = xLabels.map((l) =>
    `<text x="${l.x}" y="${H - 14}" text-anchor="middle" font-size="11" fill="var(--muted)">${escapeHtml(l.label)}</text>`
  ).join("");

  $("#history-chart").innerHTML = `
    <svg viewBox="0 0 ${W} ${H}" class="history-svg" preserveAspectRatio="xMidYMid meet">
      <rect class="brush-bg" x="${PAD_L}" y="${PAD_T}" width="${innerW}" height="${innerH}" fill="transparent" />
      ${yTicksSvg}
      ${linesSvg}
      ${dotsSvg}
      ${xLabelsSvg}
      <line class="hover-line" x1="0" y1="${PAD_T}" x2="0" y2="${PAD_T + innerH}" stroke="var(--accent)" stroke-width="1" stroke-dasharray="3 3" opacity="0" pointer-events="none"/>
      <rect class="brush-rect" x="0" y="${PAD_T}" width="0" height="${innerH}" fill="var(--accent)" fill-opacity="0.15" stroke="var(--accent)" stroke-width="1" stroke-dasharray="2 2" pointer-events="none" />
    </svg>
    <div class="hover-tooltip" hidden></div>
  `;

  // Tap a data point: show that snapshot's diff in the existing detail card.
  // Brushing (drag) zooms instead of selecting a point — small drags (<6px)
  // are treated as taps so single clicks still work.
  attachChartInteractions($("#history-chart"), snaps, visible, {
    PAD_L, PAD_R, PAD_T, PAD_B, W, H, innerW, innerH, xScale, yScale,
  });
}

function attachChartInteractions(container, snaps, visible, geom) {
  const svg = container.querySelector("svg");
  const hoverLine = svg.querySelector(".hover-line");
  const brushRect = svg.querySelector(".brush-rect");
  const tooltip = container.querySelector(".hover-tooltip");
  let dragStart = null;  // { svgX, screenX }

  const indexAtSvgX = (svgX) => {
    const innerX = svgX - geom.PAD_L;
    const i = Math.round((innerX / geom.innerW) * (snaps.length - 1));
    return Math.max(0, Math.min(snaps.length - 1, i));
  };

  const eventToSvgX = (ev) => {
    const pt = svg.createSVGPoint();
    pt.x = ev.clientX;
    pt.y = ev.clientY;
    const ctm = svg.getScreenCTM();
    if (!ctm) return null;
    const inv = ctm.inverse();
    return pt.matrixTransform(inv).x;
  };

  const showTooltip = (i, clientX, clientY) => {
    const s = snaps[i];
    const lines = visible.map((sr) =>
      `<div><span class="swatch" style="background:${sr.color}"></span>${escapeHtml(sr.label)} <strong>${s[sr.key]}</strong></div>`
    ).join("");
    tooltip.innerHTML = `
      <div class="tt-time">${escapeHtml((s.taken_at || s.label || "").replace("T", " ").slice(0, 19))}</div>
      ${lines}
    `;
    tooltip.hidden = false;
    // Position relative to the chart container so it follows the cursor.
    const rect = container.getBoundingClientRect();
    const tw = tooltip.offsetWidth;
    let left = clientX - rect.left + 10;
    if (left + tw > rect.width - 4) left = clientX - rect.left - tw - 10;
    tooltip.style.left = `${left}px`;
    tooltip.style.top = `${clientY - rect.top - tooltip.offsetHeight - 8}px`;
    // Position the dotted vertical line at the hovered x.
    const x = geom.xScale(i);
    hoverLine.setAttribute("x1", x);
    hoverLine.setAttribute("x2", x);
    hoverLine.setAttribute("opacity", "1");
  };

  const hideTooltip = () => {
    tooltip.hidden = true;
    hoverLine.setAttribute("opacity", "0");
  };

  svg.addEventListener("mousemove", (ev) => {
    const svgX = eventToSvgX(ev);
    if (svgX === null) return;
    const i = indexAtSvgX(svgX);
    showTooltip(i, ev.clientX, ev.clientY);
    if (dragStart !== null) {
      // Update brush rectangle while dragging.
      const a = Math.min(dragStart.svgX, svgX);
      const b = Math.max(dragStart.svgX, svgX);
      brushRect.setAttribute("x", Math.max(geom.PAD_L, a));
      brushRect.setAttribute("width", Math.min(geom.W - geom.PAD_R, b) - Math.max(geom.PAD_L, a));
    }
  });
  svg.addEventListener("mouseleave", hideTooltip);

  svg.addEventListener("mousedown", (ev) => {
    const svgX = eventToSvgX(ev);
    if (svgX === null) return;
    dragStart = { svgX, screenX: ev.clientX };
    brushRect.setAttribute("x", svgX);
    brushRect.setAttribute("width", 0);
  });

  const finishDrag = (ev) => {
    if (dragStart === null) return;
    const svgX = eventToSvgX(ev);
    const dx = svgX === null ? 0 : Math.abs(svgX - dragStart.svgX);
    if (svgX !== null && dx >= 6) {
      // Treat as a drag-select: zoom the chart AND surface the
      // aggregated range diff below. `snaps` here is the pre-zoom
      // (already date-range-filtered) array, so the index pair is
      // valid against it.
      const a = indexAtSvgX(Math.min(dragStart.svgX, svgX));
      const b = indexAtSvgX(Math.max(dragStart.svgX, svgX));
      const rangeSnaps = snaps;
      _historyZoom = { fromIdx: a, toIdx: b };
      $("#history-zoom-reset").hidden = false;
      dragStart = null;
      brushRect.setAttribute("width", 0);
      renderHistory();
      showHistoryRangeDetail(a, b, rangeSnaps);
      return;
    }
    // Otherwise treat as a tap on the closest point.
    if (svgX !== null) {
      showHistoryDetail(indexAtSvgX(svgX), snaps);
    }
    dragStart = null;
    brushRect.setAttribute("width", 0);
  };
  svg.addEventListener("mouseup", finishDrag);
  // If the user drags off the SVG and releases, still finish.
  document.addEventListener("mouseup", (ev) => {
    if (dragStart !== null) finishDrag(ev);
  }, { once: false });

  // Touch support: treat single-tap as point-detail; drag as zoom.
  let touchStart = null;
  svg.addEventListener("touchstart", (ev) => {
    if (ev.touches.length !== 1) return;
    const t = ev.touches[0];
    const fakeEv = { clientX: t.clientX, clientY: t.clientY };
    const svgX = eventToSvgX(fakeEv);
    if (svgX === null) return;
    touchStart = { svgX, x: t.clientX };
    brushRect.setAttribute("x", svgX);
    brushRect.setAttribute("width", 0);
  });
  svg.addEventListener("touchmove", (ev) => {
    if (!touchStart || ev.touches.length !== 1) return;
    const t = ev.touches[0];
    const svgX = eventToSvgX({ clientX: t.clientX, clientY: t.clientY });
    if (svgX === null) return;
    const a = Math.min(touchStart.svgX, svgX);
    const b = Math.max(touchStart.svgX, svgX);
    brushRect.setAttribute("x", Math.max(geom.PAD_L, a));
    brushRect.setAttribute("width", Math.min(geom.W - geom.PAD_R, b) - Math.max(geom.PAD_L, a));
    showTooltip(indexAtSvgX(svgX), t.clientX, t.clientY);
  }, { passive: true });
  svg.addEventListener("touchend", (ev) => {
    if (!touchStart) return;
    const t = ev.changedTouches[0];
    const svgX = eventToSvgX({ clientX: t.clientX, clientY: t.clientY });
    const dx = svgX === null ? 0 : Math.abs(svgX - touchStart.svgX);
    if (svgX !== null && dx >= 12) {
      const a = indexAtSvgX(Math.min(touchStart.svgX, svgX));
      const b = indexAtSvgX(Math.max(touchStart.svgX, svgX));
      const rangeSnaps = snaps;
      _historyZoom = { fromIdx: a, toIdx: b };
      $("#history-zoom-reset").hidden = false;
      touchStart = null;
      brushRect.setAttribute("width", 0);
      renderHistory();
      hideTooltip();
      showHistoryRangeDetail(a, b, rangeSnaps);
      return;
    }
    if (svgX !== null) showHistoryDetail(indexAtSvgX(svgX), snaps);
    touchStart = null;
    brushRect.setAttribute("width", 0);
    hideTooltip();
  });
}

function shortDate(s) {
  if (!s) return "";
  const m = String(s).match(/^(\d{4})-(\d{2})-(\d{2})/);
  if (!m) return String(s).slice(0, 10);
  const [_, y, mo, d] = m;
  const months = ["Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"];
  return `${months[parseInt(mo, 10) - 1]} ${parseInt(d, 10)}`;
}

// Series-checkbox state filters the detail panel: blocks and count
// cards only render when at least one of their related series is
// visible. Lets the user focus on "just unfollowers" or "just pending
// activity" without scanning past unrelated blocks.
//
// The Followers and Following chips are "superset" chips — they
// govern EVERY event that moves the corresponding count, in either
// direction, so ticking Followers explains the full net change rather
// than only the gains. The cumulative chips remain available for
// users who want to focus on just the losses.
//   Followers chip                       → ↑↓ followers (new_followers + they_unfollowed_you + you_removed_as_follower)
//   Unfollowers (cumulative) chip        → ↓ followers only (they unfollowed + you removed)
//   Following chip                       → ↑↓ following (new_following + you_unfollowed + they_removed_you_as_follower)
//   You unfollowed (cumulative) chip     → ↓ following only (you unfollowed + they removed you)
//   Pending (you sent) chip              → both directions of pending
// Mutuals / Pending (they sent) / all Δ chips are chart-only — they
// have no mapping here, so they don't add or hide diff blocks.
const HISTORY_DETAIL_BLOCK_TO_SERIES = {
  new_followers:                ["followers"],
  they_unfollowed_you:          ["cumulative_unfollowers", "followers"],
  you_removed_as_follower:      ["cumulative_unfollowers", "followers"],
  new_following:                ["following"],
  you_unfollowed:               ["cumulative_you_unfollowed", "following"],
  they_removed_you_as_follower: ["cumulative_you_unfollowed", "following"],
  new_pending:                  ["pending"],
  resolved_pending:             ["pending"],
};
// Count cards follow the same strict rule: each card only shows when
// its corresponding level chip is on.
const HISTORY_DETAIL_COUNT_TO_SERIES = {
  followers: ["followers"],
  following: ["following"],
  mutuals:   ["mutuals"],
  pending:   ["pending"],
};
function _historyVisibleSeriesKeys() {
  const on = HISTORY_SERIES.filter((s) => s.on).map((s) => s.key);
  // Empty selection treated as "show everything" so a fresh click never
  // produces a blank detail panel.
  return on.length ? new Set(on) : null;
}
function _detailBlockShouldShow(blockKey, visible) {
  if (!visible) return true;
  const m = HISTORY_DETAIL_BLOCK_TO_SERIES[blockKey];
  // Strict: unmapped kinds are HIDDEN. Every legitimate kind needs an
  // explicit entry in HISTORY_DETAIL_BLOCK_TO_SERIES above. Previously
  // unmapped kinds fell through to "show," which leaked categories like
  // new_recently_unfollowed into a Followers-only selection.
  if (!m) return false;
  return m.some((k) => visible.has(k));
}
function _detailCountShouldShow(countKey, visible) {
  if (!visible) return true;
  const m = HISTORY_DETAIL_COUNT_TO_SERIES[countKey];
  if (!m) return false;
  return m.some((k) => visible.has(k));
}

// Display labels for the eight diff kinds the History detail panel
// surfaces. Bonus diff-only kinds (unfollowers_you_still_follow,
// new_recent_requests, new_recently_unfollowed) are intentionally
// excluded — they never appear in the main blocks, so they shouldn't
// appear in the suppressed footer either.
const HISTORY_DETAIL_SUPP_LABELS = {
  new_followers: "New followers",
  they_unfollowed_you: "They unfollowed you",
  you_removed_as_follower: "You removed them as a follower",
  new_following: "New following (you followed)",
  you_unfollowed: "You unfollowed",
  they_removed_you_as_follower: "They removed you as a follower",
  new_pending: "New pending requests",
  resolved_pending: "Resolved pending",
};

// Render the "tagged unavailable/deactivated/random" suppressed footer as
// a single collapsed <details> block. Keeps the focused view clean but
// preserves accountability — user can expand to reconcile the count
// cards with named people. Series filter still applies.
function _renderSuppressedFooter(suppressed, visible) {
  if (!suppressed) return "";
  const entries = Object.entries(suppressed).filter(
    ([kind, users]) =>
      users && users.length &&
      HISTORY_DETAIL_SUPP_LABELS[kind] &&
      _detailBlockShouldShow(kind, visible),
  );
  if (!entries.length) return "";
  const totalHidden = entries.reduce((n, [, users]) => n + users.length, 0);
  const body = entries.map(([kind, users]) => {
    const names = users.map((u) =>
      `<span class="diff-name" data-username="${escapeAttr(u)}">${escapeHtml(u)}<a class="diff-link" href="https://www.instagram.com/${encodeURIComponent(u)}/" target="_blank" rel="noopener" title="Open on Instagram">↗</a></span>`
    ).join(" ");
    const label = HISTORY_DETAIL_SUPP_LABELS[kind];
    return `<div class="diff-block muted"><strong>${escapeHtml(label)}</strong> <span class="muted small">— ${users.length}</span><div>${names}</div></div>`;
  }).join("");
  return (
    `<details class="suppressed-footer">` +
    `<summary class="muted small">${totalHidden} hidden ` +
    `(tagged unavailable / deactivated / random) — click to show</summary>` +
    `<div class="suppressed-footer-body">${body}</div>` +
    `</details>`
  );
}

// Tracks the most-recently-rendered detail panel so a series-checkbox
// toggle (or any re-render trigger) can refresh it in place. The mode
// distinguishes a single-snapshot click ("point") from a drag-selected
// window ("range").
let _lastHistoryDetail = null;

async function showHistoryDetail(idx, snaps) {
  _lastHistoryDetail = { mode: "point", idx, snaps };
  const curr = snaps[idx];
  const prev = idx > 0 ? snaps[idx - 1] : null;
  const dF = prev ? curr.followers - prev.followers : 0;
  const dG = prev ? curr.following - prev.following : 0;
  const dM = prev ? curr.mutuals  - prev.mutuals  : 0;
  const dP = prev ? curr.pending  - prev.pending  : 0;
  const arrow = (n) => n > 0 ? `<span class="up">+${n}</span>` : n < 0 ? `<span class="down">${n}</span>` : `<span class="muted">±0</span>`;

  const visible = _historyVisibleSeriesKeys();

  let diffHtml = "";
  let totalChanges = 0;
  let hiddenByFilter = 0;
  if (prev) {
    try {
      const d = await api.get(`/api/diff?old=${prev.snapshot_id}&new=${curr.snapshot_id}`);
      const sec = d.sections || {};
      const block = (kind, title, list, max = 8) => {
        if (!list || !list.length) return "";
        totalChanges += list.length;
        if (!_detailBlockShouldShow(kind, visible)) {
          hiddenByFilter += list.length;
          return "";
        }
        const shown = list.slice(0, max);
        const more = list.length > max ? ` <span class="muted">+${list.length - max} more</span>` : "";
        return `<div class="diff-block"><strong>${title}</strong> (${list.length})<div>${shown.map((u) => `<span class="diff-name" data-username="${escapeAttr(u)}">${escapeHtml(u)}<a class="diff-link" href="https://www.instagram.com/${encodeURIComponent(u)}/" target="_blank" rel="noopener" title="Open on Instagram">↗</a></span>`).join(" ")}${more}</div></div>`;
      };
      diffHtml = `
        ${block("new_followers", "New followers", sec.new_followers)}
        ${block("they_unfollowed_you", "They unfollowed you", sec.they_unfollowed_you)}
        ${block("you_removed_as_follower", "You removed them as a follower", sec.you_removed_as_follower)}
        ${block("new_following", "New following (you followed)", sec.new_following)}
        ${block("you_unfollowed", "You unfollowed", sec.you_unfollowed)}
        ${block("they_removed_you_as_follower", "They removed you as a follower", sec.they_removed_you_as_follower)}
        ${block("new_pending", "New pending requests", sec.new_pending)}
        ${block("resolved_pending", "Resolved pending", sec.resolved_pending)}
      `;
      // "Suppressed" section: transitions that happened at this snapshot
      // but were filtered out of the main blocks because the username is
      // tagged unavailable / deactivated / random. Collapsed by default so
      // the focused view stays clean; user can expand to reconcile the
      // count cards with named people. Restricted to the same eight
      // kinds the main blocks use so bonus diff-only categories never
      // leak in.
      diffHtml += _renderSuppressedFooter(d.suppressed_sections, visible);
      if (!diffHtml.trim()) {
        if (totalChanges > 0 && hiddenByFilter === totalChanges) {
          diffHtml = `<div class="muted">${totalChanges} change${totalChanges === 1 ? "" : "s"} happened at this snapshot but none match your selected series. Tick more chips above to see other categories.</div>`;
        } else {
          diffHtml = `<div class="muted">No follower/following/pending changes between #${prev.snapshot_id} and #${curr.snapshot_id}.</div>`;
        }
      }
    } catch (e) {
      diffHtml = `<div class="muted">Diff unavailable: ${escapeHtml(e.message)}</div>`;
    }
  } else {
    diffHtml = `<div class="muted">First snapshot in range — nothing to diff against.</div>`;
  }

  // Count cards filter by the same series rule so a focused single-series
  // view stays clean (e.g. only "Followers" ticked → only the Followers
  // count card + Followers-related diff blocks render).
  const countCard = (key, label, value, delta) => {
    if (!_detailCountShouldShow(key, visible)) return "";
    return `<div>${label} <strong>${value}</strong> ${prev ? arrow(delta) : ""}</div>`;
  };
  const countsHtml = `
    ${countCard("followers", "Followers", curr.followers, dF)}
    ${countCard("following", "Following", curr.following, dG)}
    ${countCard("mutuals", "Mutuals", curr.mutuals, dM)}
    ${countCard("pending", "Pending", curr.pending, dP)}
  `;

  $("#history-detail").innerHTML = `
    <div class="history-snapshot">
      <h3>#${curr.snapshot_id} · ${escapeHtml(cleanLabel(curr.label) || curr.created_at)}</h3>
      <div class="history-counts">${countsHtml}</div>
      ${diffHtml}
    </div>
  `;
}

// Range-mode detail. Drag-select on the chart fires this with the
// pre-zoom index bounds. Aggregates pairwise diffs across every
// chronological transition inside the window, then renders the same
// kind of block / count-card layout as a point click — just with
// "Net" deltas across the whole window and "start → end" counts.
async function showHistoryRangeDetail(fromIdx, toIdx, snaps) {
  _lastHistoryDetail = { mode: "range", fromIdx, toIdx, snaps };
  const a = Math.max(0, Math.min(fromIdx, toIdx, snaps.length - 1));
  const b = Math.min(snaps.length - 1, Math.max(fromIdx, toIdx, 0));
  if (a === b) {
    // Degenerate range (one point) — fall back to point detail.
    return showHistoryDetail(a, snaps);
  }
  const first = snaps[a];
  const last = snaps[b];
  const idsParam = snaps.slice(a, b + 1).map((s) => s.snapshot_id).join(",");
  const dF = last.followers - first.followers;
  const dG = last.following - first.following;
  const dM = last.mutuals  - first.mutuals;
  const dP = last.pending  - first.pending;
  const arrow = (n) => n > 0 ? `<span class="up">+${n}</span>` : n < 0 ? `<span class="down">${n}</span>` : `<span class="muted">±0</span>`;
  const visible = _historyVisibleSeriesKeys();

  $("#history-detail").innerHTML = `
    <div class="history-snapshot">
      <h3>Range · #${first.snapshot_id} → #${last.snapshot_id} <span class="muted small">(${b - a} transition${b - a === 1 ? "" : "s"} across ${b - a + 1} snapshots)</span></h3>
      <div class="muted small">Loading aggregated changes…</div>
    </div>
  `;

  let diffHtml = "";
  let totalChanges = 0;
  let hiddenByFilter = 0;
  try {
    const d = await api.get(`/api/diff-range?ids=${encodeURIComponent(idsParam)}`);
    // Stale-response guard: if the user clicked away (or did another
    // drag) while this request was in flight, don't clobber the newer
    // detail panel with our old result.
    const cur = _lastHistoryDetail;
    if (!cur || cur.mode !== "range" || cur.fromIdx !== fromIdx || cur.toIdx !== toIdx) return;

    const sec = d.sections || {};
    const block = (kind, title, list, max = 12) => {
      if (!list || !list.length) return "";
      totalChanges += list.length;
      if (!_detailBlockShouldShow(kind, visible)) {
        hiddenByFilter += list.length;
        return "";
      }
      const shown = list.slice(0, max);
      const more = list.length > max ? ` <span class="muted">+${list.length - max} more</span>` : "";
      return `<div class="diff-block"><strong>${title}</strong> (${list.length})<div>${shown.map((u) => `<span class="diff-name" data-username="${escapeAttr(u)}">${escapeHtml(u)}<a class="diff-link" href="https://www.instagram.com/${encodeURIComponent(u)}/" target="_blank" rel="noopener" title="Open on Instagram">↗</a></span>`).join(" ")}${more}</div></div>`;
    };
    diffHtml = `
      ${block("new_followers", "New followers", sec.new_followers)}
      ${block("they_unfollowed_you", "They unfollowed you", sec.they_unfollowed_you)}
      ${block("you_removed_as_follower", "You removed them as a follower", sec.you_removed_as_follower)}
      ${block("new_following", "New following (you followed)", sec.new_following)}
      ${block("you_unfollowed", "You unfollowed", sec.you_unfollowed)}
      ${block("they_removed_you_as_follower", "They removed you as a follower", sec.they_removed_you_as_follower)}
      ${block("new_pending", "New pending requests", sec.new_pending)}
      ${block("resolved_pending", "Resolved pending", sec.resolved_pending)}
    `;
    diffHtml += _renderSuppressedFooter(d.suppressed_sections, visible);
    if (!diffHtml.trim()) {
      if (totalChanges > 0 && hiddenByFilter === totalChanges) {
        diffHtml = `<div class="muted">${totalChanges} change${totalChanges === 1 ? "" : "s"} across this range but none match your selected series. Tick more chips above to see other categories.</div>`;
      } else {
        diffHtml = `<div class="muted">No follower/following/pending changes across #${first.snapshot_id} → #${last.snapshot_id}.</div>`;
      }
    }
  } catch (e) {
    diffHtml = `<div class="muted">Range diff unavailable: ${escapeHtml(e.message)}</div>`;
  }

  // Net count cards for the range: start → end with the net delta.
  // Same series filter as point mode.
  const rangeCard = (key, label, startV, endV, delta) => {
    if (!_detailCountShouldShow(key, visible)) return "";
    return `<div>${label} <strong>${startV} → ${endV}</strong> ${arrow(delta)}</div>`;
  };
  const countsHtml = `
    ${rangeCard("followers", "Followers", first.followers, last.followers, dF)}
    ${rangeCard("following", "Following", first.following, last.following, dG)}
    ${rangeCard("mutuals", "Mutuals", first.mutuals, last.mutuals, dM)}
    ${rangeCard("pending", "Pending", first.pending, last.pending, dP)}
  `;

  $("#history-detail").innerHTML = `
    <div class="history-snapshot">
      <h3>Range · #${first.snapshot_id} → #${last.snapshot_id} <span class="muted small">(${b - a} transition${b - a === 1 ? "" : "s"} across ${b - a + 1} snapshots)</span></h3>
      <div class="history-counts">${countsHtml}</div>
      ${diffHtml}
    </div>
  `;
}

// ---------- snapshots ----------

async function loadSnapshots() {
  try {
    const list = await api.get("/api/snapshots");
    const ul = $("#snapshot-list");
    const card = $("#imports-card");
    const countPill = $("#imports-count");
    if (!ul) return;
    if (countPill) countPill.textContent = String(list.length);
    if (card) card.hidden = list.length === 0;
    if (list.length === 0) {
      ul.innerHTML = `<li class="muted">No imports yet.</li>`;
      return;
    }
    ul.innerHTML = list
      .slice()
      .reverse()
      .map(
        (s) => `
          <li>
            <div class="meta">
              <div class="label">#${s.id} ${escapeHtml(cleanLabel(s.label) || "(no label)")}</div>
              <div class="ts">${escapeHtml(fmtRelativeDate(s.created_at))}</div>
            </div>
            <button class="delete-btn" data-id="${s.id}">Delete</button>
          </li>`
      )
      .join("");
    $$(".delete-btn", ul).forEach((btn) =>
      btn.addEventListener("click", async () => {
        if (!confirm(`Delete snapshot #${btn.dataset.id}? This can't be undone.`)) return;
        try {
          await api.del(`/api/snapshots/${btn.dataset.id}`);
          toast(`Deleted #${btn.dataset.id}`);
          await loadSnapshots();
          await loadHome();
        } catch (e) {
          toast(e.message);
        }
      })
    );
  } catch (e) {
    toast(`Snapshots failed: ${e.message}`);
  }
}

// ---------- escaping ----------

function escapeHtml(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}
function escapeAttr(s) {
  return escapeHtml(s);
}

// ---------- boot ----------

// Resolve URL-hash / saved-state routing FIRST so that on a fresh
// new-tab open of /#lists/<kind> OR a reload while on a non-home view,
// we navigate there directly instead of painting Home underneath. If
// bootstrap landed us on Home, kick off the home fetch; otherwise the
// destination view's loader (loadLists / loadHistory / etc.) is
// already firing inside showView/goToList. bootstrapHistory may call
// goToList (which uses const-declared `select` etc.), so it has to
// run after all the declarations above have initialized.
const _bootView = bootstrapHistory();
if (_bootView === "home") {
  loadHome();
  // Kick the iPhone-mirror poll on initial home boot — showView()
  // only runs when the user navigates, so without this the mirror
  // card would stay dormant until the user touched any tab.
  startIphoneMirrorPolling();
}
// We still want home data warm for the snapshot pill etc., even when
// the user lands on lists/history. Fetch it lazily so the visible view
// gets the network slot first.
else setTimeout(loadHome, 250);

// Allow ?lookup=<username|url> to auto-open a lookup. Used by iOS Shortcuts and bookmarklets.
(function autoLookupFromUrl() {
  const params = new URLSearchParams(window.location.search);
  const target = params.get("lookup") || params.get("check") || params.get("u");
  if (!target) return;
  window.history.replaceState({}, "", window.location.pathname);
  showView("check");
  $("#lookup-input").value = target;
  openAccount(target, { resultId: "lookup-result", saveToQueue: false });
})();
