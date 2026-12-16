"""App lock — a server-enforced PIN gate for every client.

The phone app and the remote web UI all get their data from this server,
so the lock lives here: one PIN, one lockout state, enforced in middleware.
That's what makes "recover from the laptop" possible — the master switch
is server-side, not stuck on the phone.

Three safety nets guarantee you can never be *permanently* locked out:
  1. localhost always bypasses the gate (the Mac itself + terminal always
     work), and only localhost may set/reset/disable the PIN.
  2. After MAX_ATTEMPTS wrong tries the lock is a *cooldown*, not a wall —
     it auto-clears after COOLDOWN_SECONDS even with no laptop around.
  3. Instant recovery from the laptop: POST /api/lock/reset (web button or
     `curl -X POST localhost:8000/api/lock/reset`).

State is a small JSON file next to the DB (chmod 600). PIN is stored as a
PBKDF2-HMAC-SHA256 hash + per-PIN salt — never plaintext. No new deps.
"""

import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from pathlib import Path

from .config import DB_PATH

_STATE_PATH = DB_PATH.parent / ".applock.json"
_LOCK = threading.Lock()

MAX_ATTEMPTS = 3
COOLDOWN_SECONDS = 15 * 60          # auto-clears 15 min after lockout
SESSION_TTL_SECONDS = 30 * 24 * 3600  # a client stays unlocked ~30 days
_PBKDF2_ROUNDS = 200_000


def _now() -> int:
    return int(time.time())


def _empty_state() -> dict:
    return {
        "pin_hash": None,      # hex PBKDF2 digest
        "pin_salt": None,      # hex salt
        "failed_attempts": 0,
        "locked_until": 0,     # epoch; >now means in cooldown
        "sessions": {},        # token -> expiry epoch
    }


def _load() -> dict:
    try:
        with open(_STATE_PATH, "r") as f:
            state = json.load(f)
    except (OSError, ValueError):
        return _empty_state()
    # Backfill any missing keys so older/partial files don't KeyError.
    base = _empty_state()
    base.update({k: state.get(k, base[k]) for k in base})
    # Prune expired sessions on every load so the file doesn't grow.
    now = _now()
    base["sessions"] = {
        t: exp for t, exp in (base.get("sessions") or {}).items()
        if isinstance(exp, int) and exp > now
    }
    return base


def _save(state: dict) -> None:
    tmp = _STATE_PATH.with_suffix(".json.tmp")
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.replace(tmp, _STATE_PATH)
    try:
        os.chmod(_STATE_PATH, 0o600)
    except OSError:
        pass


def _hash_pin(pin: str, salt_hex: str) -> str:
    salt = bytes.fromhex(salt_hex)
    dk = hashlib.pbkdf2_hmac("sha256", pin.encode("utf-8"), salt, _PBKDF2_ROUNDS)
    return dk.hex()


# ── public API ──────────────────────────────────────────────────────────

def is_configured() -> bool:
    """True once a PIN has been set. While False the gate is fully OFF —
    the server behaves exactly as before, no lock screen anywhere."""
    with _LOCK:
        return bool(_load().get("pin_hash"))


def status() -> dict:
    """Public status for the lock screen. Reveals nothing sensitive."""
    with _LOCK:
        st = _load()
        now = _now()
        cooldown = max(0, int(st.get("locked_until", 0)) - now)
        return {
            "configured": bool(st.get("pin_hash")),
            "locked": cooldown > 0,
            "cooldown_remaining": cooldown,
            "max_attempts": MAX_ATTEMPTS,
        }


def set_pin(new_pin: str) -> None:
    """Set or change the PIN. Resets attempts, clears any lockout, and
    invalidates all existing sessions (changing the PIN logs everyone
    out). Caller is responsible for the localhost/authorised check."""
    if not new_pin or len(new_pin) < 4:
        raise ValueError("PIN must be at least 4 characters.")
    with _LOCK:
        st = _load()
        salt_hex = secrets.token_bytes(16).hex()
        st["pin_salt"] = salt_hex
        st["pin_hash"] = _hash_pin(new_pin, salt_hex)
        st["failed_attempts"] = 0
        st["locked_until"] = 0
        st["sessions"] = {}
        _save(st)


def disable() -> None:
    """Remove the PIN entirely — turns the gate OFF. Escape hatch, used
    from localhost only."""
    with _LOCK:
        _save(_empty_state())


def reset_lockout() -> None:
    """Clear the failed-attempt counter and any active cooldown WITHOUT
    removing the PIN. This is the laptop-recovery action — you still need
    the correct PIN to get in, you just get your attempts back."""
    with _LOCK:
        st = _load()
        st["failed_attempts"] = 0
        st["locked_until"] = 0
        _save(st)


def verify_and_unlock(pin: str) -> dict:
    """Check a PIN. On success returns {"ok": True, "token": ...} and the
    caller should hand the token back to the client (cookie/header). On
    failure returns the lockout shape so the client can show attempts
    left / cooldown."""
    with _LOCK:
        st = _load()
        now = _now()
        if not st.get("pin_hash"):
            return {"ok": False, "configured": False}
        # In cooldown? Refuse without even checking the PIN.
        cooldown = int(st.get("locked_until", 0)) - now
        if cooldown > 0:
            return {"ok": False, "locked": True, "cooldown_remaining": cooldown}

        candidate = _hash_pin(pin or "", st["pin_salt"])
        if hmac.compare_digest(candidate, st["pin_hash"]):
            token = secrets.token_urlsafe(32)
            st["sessions"][token] = now + SESSION_TTL_SECONDS
            st["failed_attempts"] = 0
            st["locked_until"] = 0
            _save(st)
            return {"ok": True, "token": token}

        # Wrong PIN.
        st["failed_attempts"] = int(st.get("failed_attempts", 0)) + 1
        attempts_left = MAX_ATTEMPTS - st["failed_attempts"]
        result = {"ok": False, "attempts_left": max(0, attempts_left)}
        if attempts_left <= 0:
            st["locked_until"] = now + COOLDOWN_SECONDS
            st["failed_attempts"] = 0  # reset counter; cooldown is the gate now
            result = {"ok": False, "locked": True,
                      "cooldown_remaining": COOLDOWN_SECONDS}
        _save(st)
        return result


def valid_session(token: str | None) -> bool:
    """True if the token maps to a live (non-expired) session."""
    if not token:
        return False
    with _LOCK:
        st = _load()
        exp = (st.get("sessions") or {}).get(token)
        return bool(exp and int(exp) > _now())


def revoke_all_sessions() -> None:
    """Log every client out (without changing the PIN). Handy if a token
    might be compromised."""
    with _LOCK:
        st = _load()
        st["sessions"] = {}
        _save(st)
