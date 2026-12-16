/* App lock — web client.
 *
 * Loaded BEFORE app.js on every page. Two jobs:
 *   1. If a PIN is configured and this (remote) client isn't unlocked,
 *      throw up a full-screen PIN overlay so nothing behind it shows.
 *      Data calls are already gated server-side (401), this is the UX.
 *   2. On the trusted laptop (localhost) inject a small "🔒" admin panel
 *      to set/change the PIN, reset a lockout, or disable the lock.
 *
 * The server is the source of truth (see applock.py); this file only
 * renders state and posts to /api/lock/*.
 */
(function () {
  "use strict";

  function el(tag, attrs, ...kids) {
    const e = document.createElement(tag);
    if (attrs) for (const k in attrs) {
      if (k === "style") e.style.cssText = attrs[k];
      else if (k.startsWith("on")) e.addEventListener(k.slice(2), attrs[k]);
      else e.setAttribute(k, attrs[k]);
    }
    for (const kid of kids) e.append(kid);
    return e;
  }

  async function status() {
    const r = await fetch("/api/lock/status", { credentials: "same-origin", cache: "no-store" });
    return r.json();
  }

  // ── Full-screen unlock overlay (remote clients) ───────────────────────
  function showOverlay(initial) {
    if (document.getElementById("applock-overlay")) return;
    const msg = el("div", { style: "min-height:20px;color:#f88;font-size:14px;margin-top:10px;text-align:center;" });
    const input = el("input", {
      type: "tel", inputmode: "numeric", autocomplete: "off",
      placeholder: "PIN",
      style: "font-size:28px;letter-spacing:8px;text-align:center;padding:14px 16px;width:200px;border-radius:12px;border:1px solid #444;background:#1a1a1a;color:#fff;outline:none;",
    });
    const btn = el("button", {
      style: "margin-top:16px;font-size:16px;padding:12px 28px;border-radius:12px;border:none;background:#4a8cff;color:#fff;font-weight:600;cursor:pointer;",
    }, "Unlock");

    let cooldownTimer = null;
    function setCooldown(secs) {
      input.disabled = true; btn.disabled = true;
      input.style.opacity = "0.4"; btn.style.opacity = "0.4";
      function tick() {
        if (secs <= 0) {
          clearInterval(cooldownTimer);
          input.disabled = false; btn.disabled = false;
          input.style.opacity = "1"; btn.style.opacity = "1";
          msg.textContent = ""; input.focus();
          return;
        }
        const m = Math.floor(secs / 60), s = secs % 60;
        msg.textContent = `Locked — try again in ${m}:${String(s).padStart(2, "0")} (or unlock from your laptop)`;
        secs--;
      }
      tick();
      cooldownTimer = setInterval(tick, 1000);
    }

    async function submit() {
      const pin = input.value.trim();
      if (!pin) return;
      btn.disabled = true;
      try {
        const r = await fetch("/api/lock/unlock", {
          method: "POST", credentials: "same-origin",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ pin }),
        });
        const data = await r.json().catch(() => ({}));
        if (r.ok && data.ok) { location.reload(); return; }
        input.value = "";
        if (data.locked) setCooldown(data.cooldown_remaining || 900);
        else {
          msg.textContent = data.attempts_left != null
            ? `Wrong PIN — ${data.attempts_left} attempt${data.attempts_left === 1 ? "" : "s"} left`
            : "Wrong PIN";
          btn.disabled = false; input.focus();
        }
      } catch (e) {
        msg.textContent = "Can't reach the server.";
        btn.disabled = false;
      }
    }
    btn.addEventListener("click", submit);
    input.addEventListener("keydown", (e) => { if (e.key === "Enter") submit(); });

    const card = el("div", {
      style: "display:flex;flex-direction:column;align-items:center;",
    },
      el("div", { style: "font-size:40px;margin-bottom:6px;" }, "🔒"),
      el("div", { style: "color:#fff;font-size:18px;font-weight:600;margin-bottom:18px;" }, "Social Climber is locked"),
      input, msg, btn);

    const overlay = el("div", {
      id: "applock-overlay",
      style: "position:fixed;inset:0;z-index:2147483647;background:#0c0c0c;display:flex;align-items:center;justify-content:center;",
    }, card);
    document.documentElement.append(overlay);
    if (initial && initial.locked) setCooldown(initial.cooldown_remaining || 900);
    else setTimeout(() => input.focus(), 50);
  }

  // ── Laptop-only admin panel ───────────────────────────────────────────
  function showAdmin(st) {
    if (document.getElementById("applock-admin-btn")) return;
    const fab = el("button", {
      id: "applock-admin-btn",
      title: "App lock settings",
      style: "position:fixed;bottom:14px;left:14px;z-index:2147483000;width:40px;height:40px;border-radius:20px;border:1px solid #444;background:#1a1a1a;color:#fff;font-size:18px;cursor:pointer;opacity:0.7;",
    }, st.configured ? "🔒" : "🔓");

    fab.addEventListener("click", () => {
      const existing = document.getElementById("applock-admin-panel");
      if (existing) { existing.remove(); return; }
      const note = el("div", { style: "font-size:12px;color:#888;margin:6px 0 10px;" },
        st.configured ? "A PIN is set. Remote clients (phone, off-LAN web) must enter it."
                      : "No PIN set — the app is open to anything on your tailnet.");
      const pinInput = el("input", {
        type: "tel", inputmode: "numeric", placeholder: st.configured ? "New PIN (min 4)" : "Choose a PIN (min 4)",
        style: "width:100%;box-sizing:border-box;padding:9px;border-radius:8px;border:1px solid #444;background:#111;color:#fff;margin-bottom:8px;",
      });
      const out = el("div", { style: "font-size:12px;min-height:16px;margin-top:8px;" });
      async function post(path, body) {
        const r = await fetch(path, {
          method: "POST", credentials: "same-origin",
          headers: { "Content-Type": "application/json" },
          body: body ? JSON.stringify(body) : undefined,
        });
        return { ok: r.ok, data: await r.json().catch(() => ({})) };
      }
      const saveBtn = el("button", {
        style: "width:100%;padding:9px;border-radius:8px;border:none;background:#4a8cff;color:#fff;font-weight:600;cursor:pointer;",
        onclick: async () => {
          const { ok, data } = await post("/api/lock/set-pin", { pin: pinInput.value.trim() });
          out.style.color = ok ? "#6c6" : "#f88";
          out.textContent = ok ? "Saved. Remote clients will need this PIN." : (data.detail || "Failed.");
          if (ok) setTimeout(() => location.reload(), 700);
        },
      }, st.configured ? "Change PIN" : "Set PIN");

      const kids = [
        el("div", { style: "font-weight:600;margin-bottom:4px;color:#fff;" }, "🔒 App Lock"),
        note, pinInput, saveBtn, out,
      ];
      if (st.configured) {
        kids.push(el("button", {
          style: "width:100%;padding:8px;margin-top:8px;border-radius:8px;border:1px solid #555;background:transparent;color:#ddd;cursor:pointer;",
          onclick: async () => {
            const { ok } = await post("/api/lock/reset");
            out.style.color = "#6c6"; out.textContent = ok ? "Lockout cleared." : "Failed.";
          },
        }, "Reset lockout"));
        kids.push(el("button", {
          style: "width:100%;padding:8px;margin-top:8px;border-radius:8px;border:1px solid #733;background:transparent;color:#f99;cursor:pointer;",
          onclick: async () => {
            if (!confirm("Turn the lock OFF and remove the PIN?")) return;
            const { ok } = await post("/api/lock/disable");
            if (ok) location.reload();
          },
        }, "Disable lock"));
      }
      const panel = el("div", {
        id: "applock-admin-panel",
        style: "position:fixed;bottom:62px;left:14px;z-index:2147483000;width:240px;padding:14px;border-radius:12px;border:1px solid #444;background:#161616;box-shadow:0 8px 28px rgba(0,0,0,0.5);",
      }, ...kids);
      document.documentElement.append(panel);
      setTimeout(() => pinInput.focus(), 50);
    });
    document.documentElement.append(fab);
  }

  async function init() {
    let st;
    try { st = await status(); } catch (e) { return; }  // server unreachable — don't block
    if (st.configured && !st.unlocked) showOverlay(st);
    if (st.is_localhost) showAdmin(st);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
