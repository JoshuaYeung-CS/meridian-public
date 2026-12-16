// Stealth-mode toggle for the tracker UI. When enabled, every page in
// /static/ renders as a blank white page with a blank tab title — what
// someone glancing at your laptop sees is "you opened a tab to a local
// dev URL and there's nothing on it". Type the passphrase anywhere on the
// blank page to reveal the real site (page reloads on reveal).
//
// Trust model: casual onlooker. The real HTML is still served by the
// server and exists in the DOM — anyone with view-source can read it.
// This isn't authentication; it's a curtain. The threat model is "someone
// walked over while I had this tab open" not "someone forensically wants
// my data".
//
// Activation:
//   • Cmd/Ctrl + Shift + L from anywhere on a tracker page.
//   • Click the 🔒 button in the header where present (currently
//     index.html only — sub-pages stay reachable via the shortcut).
//   • First lock prompts for an unlock passphrase, stored in
//     localStorage["stealthPassphrase"].
//   • Shift-click the 🔒 button to reset the passphrase and re-lock with
//     a fresh prompt.
//
// Reveal:
//   • Type the passphrase anywhere on the blank page. A rolling 64-char
//     buffer captures the last keys; on suffix match → location.reload().
//
// Included as the FIRST script in every static page's <head> so it can
// hide the body before paint — no flash of the real UI on refresh while
// stealth is enabled.

(function () {
  const KEY_ENABLED = "stealthEnabled";
  const KEY_PASS = "stealthPassphrase";

  function ensureStealthStyles() {
    if (document.getElementById("__stealth_style__")) return;
    const s = document.createElement("style");
    s.id = "__stealth_style__";
    // Cover the page with an opaque white fill via :after on <body>, AND
    // explicitly hide every direct child of body. The :after handles the
    // case where body itself hasn't been parsed yet at this point — once
    // body exists, the fixed-position pseudo-element drops over everything.
    s.textContent = `
      html[data-stealth="1"], html[data-stealth="1"] body {
        background: #fff !important; color: #000 !important;
      }
      html[data-stealth="1"] body > * { display: none !important; }
      html[data-stealth="1"] body::after {
        content: ""; display: block;
        position: fixed; top: 0; left: 0; right: 0; bottom: 0;
        background: #fff; z-index: 2147483647;
      }
    `;
    (document.head || document.documentElement).appendChild(s);
  }

  function applyStealth() {
    document.documentElement.dataset.stealth = "1";
    ensureStealthStyles();
    try { document.title = ""; } catch (_) {}
  }

  function reveal() {
    localStorage.setItem(KEY_ENABLED, "0");
    // Full reload so any state the page set up (DOM listeners,
    // appended children, etc.) starts fresh — simpler than trying to
    // surgically remove the stealth layer.
    location.reload();
  }

  function lock() {
    let pass = localStorage.getItem(KEY_PASS);
    if (!pass) {
      pass = window.prompt(
        "Set an unlock passphrase. Type it on the blank page to reveal the site."
      );
      if (!pass || !pass.trim()) return false;
      localStorage.setItem(KEY_PASS, pass.trim());
    }
    localStorage.setItem(KEY_ENABLED, "1");
    applyStealth();
    return true;
  }

  // Apply IMMEDIATELY (synchronously) if stealth is on, so the real UI
  // never paints. Body hasn't been parsed yet but the CSS will apply as
  // soon as it is — no flash.
  if (localStorage.getItem(KEY_ENABLED) === "1") {
    applyStealth();
  }

  // Hooks for any page-level UI that wants to drive these.
  window.__stealthLock = lock;
  window.__stealthIsOn = function () {
    return localStorage.getItem(KEY_ENABLED) === "1";
  };

  // Global keydown — captures the lock shortcut AND, when stealthed,
  // the passphrase typed anywhere on the blank page.
  let buf = "";
  const MAX = 64;
  window.addEventListener(
    "keydown",
    function (e) {
      // Lock shortcut from anywhere (only when NOT already stealthed,
      // so a stray Cmd+Shift+L while typing the passphrase doesn't
      // immediately re-lock).
      if (
        (e.metaKey || e.ctrlKey) &&
        e.shiftKey &&
        e.key &&
        e.key.toLowerCase() === "l"
      ) {
        if (localStorage.getItem(KEY_ENABLED) !== "1") {
          e.preventDefault();
          lock();
        }
        return;
      }
      // When stealthed: roll the buffer and reveal on suffix match.
      if (localStorage.getItem(KEY_ENABLED) === "1") {
        if (e.key && e.key.length === 1) {
          buf = (buf + e.key.toLowerCase()).slice(-MAX);
          const pass = (localStorage.getItem(KEY_PASS) || "").toLowerCase();
          if (pass && buf.endsWith(pass)) {
            reveal();
          }
        }
      }
    },
    true
  );

  // After the DOM lands: wire the optional lock button (where present)
  // and re-blank the title in case the page's own scripts set it.
  function onReady() {
    if (localStorage.getItem(KEY_ENABLED) === "1") {
      try { document.title = ""; } catch (_) {}
    }
    const btn = document.getElementById("stealth-lock-btn");
    if (btn) {
      btn.addEventListener("click", function (e) {
        if (e.shiftKey) {
          if (window.confirm("Reset the unlock passphrase, then re-lock?")) {
            localStorage.removeItem(KEY_PASS);
            lock();
          }
          return;
        }
        lock();
      });
    }
  }
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", onReady);
  } else {
    onReady();
  }
})();
