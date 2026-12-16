"""User-managed tags: favorites, want-remove, watchlist (a.k.a. wait-back).

Each flag has its own added_at column, set when the flag flips 0 -> 1 and
cleared when it flips back. This is what powers the wait-back overdue alerts.
"""

import sqlite3

from .db import utc_now_iso

# Canonical, ordered list of tag flags. VALID_FLAGS derives from it, and
# get_tags / set_flag build their rows and INSERTs by iterating it — so a
# newly-added flag stays in sync everywhere instead of drifting out of a
# hand-maintained positional list.
_FLAGS = (
    "favorite", "want_remove", "watchlist", "deactivated", "unavailable",
    "random_request", "now_public",
    "to_follow", "star",
)
VALID_FLAGS = frozenset(_FLAGS)


def _added_at_col(flag: str) -> str:
    return f"{flag}_added_at"


def get_tags(conn: sqlite3.Connection, username: str) -> dict:
    row = conn.execute(
        "SELECT * FROM profile_tags WHERE username = ?", (username,)
    ).fetchone()
    if row is None:
        result = {"username": username}
        for f in _FLAGS:
            result[f] = False
            result[_added_at_col(f)] = None
        result["profile_url"] = None
        result["notes"] = None
        return result
    keys = row.keys()
    result = {"username": row["username"]}
    for f in _FLAGS:
        ac = _added_at_col(f)
        result[f] = bool(row[f]) if f in keys else False
        result[ac] = row[ac] if ac in keys else None
    result["profile_url"] = row["profile_url"]
    result["notes"] = row["notes"]
    return result


def set_flag(
    conn: sqlite3.Connection,
    username: str,
    flag: str,
    value: bool,
    profile_url: str | None = None,
) -> dict:
    if flag not in VALID_FLAGS:
        raise ValueError(f"Unknown tag: {flag}")

    now = utc_now_iso()
    existing = conn.execute(
        "SELECT * FROM profile_tags WHERE username = ?", (username,)
    ).fetchone()

    if existing is None:
        cols = {f: 0 for f in _FLAGS}
        added = {_added_at_col(f): None for f in _FLAGS}
        if value:
            cols[flag] = 1
            added[_added_at_col(flag)] = now
        # Build the column + value lists by iterating _FLAGS in lockstep, so the
        # INSERT columns always match their values.
        col_names = ["username"]
        vals: list = [username]
        for f in _FLAGS:
            col_names += [f, _added_at_col(f)]
            vals += [cols[f], added[_added_at_col(f)]]
        col_names += ["profile_url", "updated_at"]
        vals += [profile_url, now]
        placeholders = ", ".join("?" for _ in col_names)
        conn.execute(
            f"INSERT INTO profile_tags ({', '.join(col_names)}) VALUES ({placeholders})",
            vals,
        )
    else:
        current_value = bool(existing[flag])
        new_value = 1 if value else 0
        added_at_col = _added_at_col(flag)
        if value and not current_value:
            new_added_at = now
        elif not value:
            new_added_at = None
        else:
            new_added_at = existing[added_at_col]

        conn.execute(
            f"""
            UPDATE profile_tags
            SET {flag} = ?, {added_at_col} = ?, profile_url = COALESCE(?, profile_url), updated_at = ?
            WHERE username = ?
            """,
            (new_value, new_added_at, profile_url, now, username),
        )

    conn.commit()
    return get_tags(conn, username)


def list_with_flag(conn: sqlite3.Connection, flag: str) -> list[dict]:
    if flag not in VALID_FLAGS:
        raise ValueError(f"Unknown tag: {flag}")
    rows = conn.execute(
        f"""
        SELECT username, profile_url, {flag}_added_at AS added_at
        FROM profile_tags WHERE {flag} = 1 ORDER BY username ASC
        """,
    ).fetchall()
    return [
        {"username": r["username"], "profile_url": r["profile_url"], "added_at": r["added_at"]}
        for r in rows
    ]


def all_flagged_usernames(conn: sqlite3.Connection) -> dict[str, dict]:
    """Return every tagged user with both the flag-booleans AND the
    matching `<flag>_added_at` timestamps. Callers that only need the
    booleans look up by flag name; callers that need the 'when did I
    tag this?' answer look up `<flag>_added_at`.

    The added_at fields are why the To-follow / Wait-back / Want-remove
    list rows can show 'added 3d ago' captions — without this they
    were stripped on the way through build_row()."""
    rows = conn.execute(
        "SELECT username, "
        "favorite, favorite_added_at, "
        "want_remove, want_remove_added_at, "
        "watchlist, watchlist_added_at, "
        "deactivated, deactivated_added_at, "
        "unavailable, unavailable_added_at, "
        "random_request, random_request_added_at, "
        "now_public, now_public_added_at, "
        "to_follow, to_follow_added_at, "
        "star, star_added_at "
        "FROM profile_tags "
        "WHERE favorite = 1 OR want_remove = 1 OR watchlist = 1 OR deactivated = 1 OR unavailable = 1 OR random_request = 1 OR now_public = 1 OR to_follow = 1 OR star = 1"
    ).fetchall()
    return {
        r["username"]: {
            "favorite": bool(r["favorite"]),
            "favorite_added_at": r["favorite_added_at"],
            "want_remove": bool(r["want_remove"]),
            "want_remove_added_at": r["want_remove_added_at"],
            "watchlist": bool(r["watchlist"]),
            "watchlist_added_at": r["watchlist_added_at"],
            "deactivated": bool(r["deactivated"]),
            "deactivated_added_at": r["deactivated_added_at"],
            "unavailable": bool(r["unavailable"]),
            "unavailable_added_at": r["unavailable_added_at"],
            "random_request": bool(r["random_request"]),
            "random_request_added_at": r["random_request_added_at"],
            "now_public": bool(r["now_public"]),
            "now_public_added_at": r["now_public_added_at"],
            "to_follow": bool(r["to_follow"]),
            "to_follow_added_at": r["to_follow_added_at"],
            "star": bool(r["star"]),
            "star_added_at": r["star_added_at"],
        }
        for r in rows
    }
