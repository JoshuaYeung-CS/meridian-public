// ⌘K command bar — a typed front door onto machinery the app already has.
//
// Grammar (compiled entirely client-side):
//   @handle              → open the account dossier
//   <list words>         → fuzzy-jump to a list (matches label or kind key)
//   a ∩ b   (also & / " and ")   → primary list a intersected with b
//   a − b   (also - / " not " / " minus ")  → primary a excluding b
//   operators chain: a ∩ b − c ∩ d
//
// This is the discoverable face of the pill set-ops (cmd-click intersect /
// alt-click exclude): it compiles into the same _intersectKinds/_excludeKinds
// sets and one loadLists render. Loads after app.js as a classic script, so
// it shares that script's top-level bindings (LIST_KINDS, goToList, …).
(function () {
  "use strict";

  const root = document.getElementById("cmdk");
  const input = document.getElementById("cmdk-input");
  const resultsEl = document.getElementById("cmdk-results");
  if (!root || !input || !resultsEl) return;

  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));

  // ---- kind index -------------------------------------------------------
  // LIST_KINDS is [[kind, label], …] from app.js. Strip decorative icons so
  // "favorites" matches "★ Favorites".
  const KINDS = LIST_KINDS.map(([kind, label]) => ({
    kind,
    label: label.replace(/^[^\w@#]+\s*/, ""),
  }));

  function matchKind(term) {
    const q = term.trim().toLowerCase().replace(/[_-]+/g, " ");
    if (!q) return [];
    const scored = [];
    for (const k of KINDS) {
      const label = k.label.toLowerCase();
      const key = k.kind.replace(/_/g, " ");
      let score = 0;
      if (key === q || label === q) score = 100;
      else if (label.startsWith(q) || key.startsWith(q)) score = 60;
      else if (label.includes(q) || key.includes(q)) score = 40;
      else {
        // all query words present somewhere (any order)
        const words = q.split(/\s+/).filter(Boolean);
        if (words.length && words.every((w) => label.includes(w) || key.includes(w))) score = 25;
      }
      if (score) scored.push({ ...k, score });
    }
    scored.sort((a, b) => b.score - a.score || a.label.length - b.label.length);
    return scored;
  }

  // ---- query compiler ---------------------------------------------------
  // Split on operators, keeping the operator with the following term.
  const OP_SPLIT = /\s*(∩|&|\band\b|−|\bnot\b|\bminus\b|\s-\s)\s*/i;
  function parse(qRaw) {
    const q = qRaw.trim();
    if (!q) return { kind: "empty" };
    if (q.startsWith("@") && !OP_SPLIT.test(q)) {
      const handle = q.slice(1).trim();
      return handle ? { kind: "handle", handle } : { kind: "empty" };
    }
    // Tokenise into [term, op, term, op, term …]
    const parts = q.split(OP_SPLIT).map((p) => (p || "").trim()).filter((p) => p.length);
    const terms = [];
    let pendingOp = null;
    let carry = "";  // leading operator words belong to the term ("not following you back")
    for (const p of parts) {
      const isAnd = /^(∩|&|and)$/i.test(p);
      const isNot = /^(−|-|not|minus)$/i.test(p);
      if ((isAnd || isNot) && terms.length && !carry) {
        pendingOp = isNot ? "exclude" : "intersect";
        continue;
      }
      if (isAnd || isNot) {
        carry = carry ? carry + " " + p : p;
        continue;
      }
      const text = carry ? carry + " " + p : p;
      carry = "";
      terms.push({ text, op: pendingOp || (terms.length ? "intersect" : "primary") });
      pendingOp = null;
    }
    if (carry) terms.push({ text: carry, op: pendingOp || (terms.length ? "intersect" : "primary") });
    if (!terms.length) return { kind: "empty" };
    if (terms.length === 1) return { kind: "jump", term: terms[0].text };
    return { kind: "setop", terms };
  }

  // A list jump while the account dossier is open would switch the view
  // underneath it AND overwrite the history entry carrying the modal key —
  // a later Back could then resurrect the dossier out of sync. Close it
  // (animated, no history.back() race) and strip the modal key in place.
  function closeDossierForJump() {
    if (typeof modal === "undefined" || !modal || modal.hidden) return;
    if (typeof hideAccountModal === "function") hideAccountModal();
    const st = history.state || {};
    if (st.modal) {
      const rest = { ...st };
      delete rest.modal;
      history.replaceState(rest, "", location.href);
    }
  }

  // ---- results ----------------------------------------------------------
  let items = [];      // [{title, sub, run}]
  let selected = 0;

  function render() {
    resultsEl.innerHTML = items.map((it, i) => `
      <div class="cmdk-item${i === selected ? " sel" : ""}" data-i="${i}" role="option" aria-selected="${i === selected}">
        <span class="cmdk-item-title">${it.title}</span>
        ${it.sub ? `<span class="cmdk-item-sub">${it.sub}</span>` : ""}
      </div>`).join("");
    resultsEl.querySelectorAll(".cmdk-item").forEach((el) => {
      el.addEventListener("click", () => { selected = +el.dataset.i; run(); });
      el.addEventListener("mousemove", () => {
        const i = +el.dataset.i;
        if (i !== selected) { selected = i; render(); }
      });
    });
  }

  function compute() {
    const p = parse(input.value);
    items = [];
    selected = 0;
    if (p.kind === "empty") {
      items = [
        { title: `<span class="cmdk-muted">Type a list name — or</span> @handle <span class="cmdk-muted">· combine with</span> ∩ <span class="cmdk-muted">and</span> − <span class="cmdk-muted">like</span> one-sided ∩ favorites − deactivated`, sub: "", run: null },
      ];
    } else if (p.kind === "handle") {
      items = [{
        title: `Open dossier · <span class="cmdk-mono">@${esc(p.handle)}</span>`,
        sub: "account",
        run: () => openAccountModal(p.handle),
      }];
    } else if (p.kind === "jump") {
      items = matchKind(p.term).slice(0, 8).map((m) => ({
        title: esc(m.label),
        sub: "list",
        run: () => {
          closeDossierForJump();
          _intersectKinds.clear(); _excludeKinds.clear();
          goToList(m.kind);
        },
      }));
      if (!items.length && p.term.length >= 2) {
        items = [{
          title: `Open dossier · <span class="cmdk-mono">@${esc(p.term)}</span>`,
          sub: "account",
          run: () => openAccountModal(p.term),
        }];
      }
    } else if (p.kind === "setop") {
      const resolved = p.terms.map((t) => ({ ...t, match: matchKind(t.text)[0] || null }));
      const missing = resolved.filter((r) => !r.match);
      if (missing.length) {
        items = [{
          title: `<span class="cmdk-muted">No list matches</span> “${esc(missing[0].text)}”`,
          sub: "", run: null,
        }];
      } else {
        const [primary, ...rest] = resolved;
        const label = (r) => esc(r.match.label);
        const title = [
          label(primary),
          ...rest.map((r) => `<span class="cmdk-op">${r.op === "exclude" ? "−" : "∩"}</span> ${label(r)}`),
        ].join(" ");
        items = [{
          title,
          sub: "combined list",
          run: () => {
            closeDossierForJump();
            _intersectKinds.clear(); _excludeKinds.clear();
            for (const r of rest) {
              if (r.match.kind === primary.match.kind) continue;
              (r.op === "exclude" ? _excludeKinds : _intersectKinds).add(r.match.kind);
            }
            goToList(primary.match.kind);
            if (typeof refreshActivePill === "function") refreshActivePill();
          },
        }];
      }
    }
    render();
  }

  function run() {
    const it = items[selected];
    if (!it || !it.run) return;
    close();
    it.run();
  }

  // ---- open / close -----------------------------------------------------
  function open() {
    root.hidden = false;
    input.value = "";
    compute();
    requestAnimationFrame(() => input.focus());
  }
  function close() {
    root.hidden = true;
    input.blur();
  }
  window.addEventListener("keydown", (e) => {
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
      e.preventDefault();
      root.hidden ? open() : close();
      return;
    }
    if (root.hidden) return;
    if (e.key === "Escape") { e.preventDefault(); close(); }
    else if (e.key === "ArrowDown") { e.preventDefault(); selected = Math.min(selected + 1, items.length - 1); render(); }
    else if (e.key === "ArrowUp") { e.preventDefault(); selected = Math.max(selected - 1, 0); render(); }
    else if (e.key === "Enter") { e.preventDefault(); run(); }
  });
  input.addEventListener("input", compute);
  root.querySelector("[data-cmdk-close]")?.addEventListener("click", close);
  document.getElementById("cmdk-open")?.addEventListener("click", open);
})();
