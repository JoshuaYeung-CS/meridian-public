"""Centralized UTC datetime parsing.

Every timestamp this codebase stores is UTC, but the strings that carry it
are not uniform: `db.utc_now_iso()` writes a tz-aware ISO string
("...+00:00"), while `db.parse_label_to_iso()` (snapshot labels parsed from
IG export folder names) writes a *naive-looking* one
("2026-04-30T14:31:18" — no "Z", no offset) that is UTC in fact, not local
time. IG exports and legacy rows add a third and fourth shape on top
("...Z", explicit non-UTC offsets).

Python's stdlib has no way to know a naive string is "secretly UTC" —
`datetime.fromisoformat(naive_string).timestamp()` interprets it as LOCAL
time, silently skewing the resulting epoch by the machine's UTC offset.
Every parse in this codebase used to repeat its own ad-hoc version of the
"promote naive to UTC" dance (or, in one case, forgot to). Centralizing it
here means that footgun can only be stepped on once.

This module only standardizes how stored/IG timestamp strings get READ.
It does not change what gets written — `db.utc_now_iso` and
`db.parse_label_to_iso` are untouched.
"""

from datetime import datetime, timezone


def parse_utc(s: str | None) -> datetime | None:
    """Parse a stored or IG-export timestamp into a tz-aware UTC datetime.

    Accepts:
      - naive ISO strings ("2026-04-30T14:31:18") — treated AS UTC (promoted,
        not converted). This is the shape `db.parse_label_to_iso` writes into
        `snapshots.taken_at`; treating it as anything but UTC is the exact
        bug this module exists to close.
      - trailing "Z" ("2026-04-30T14:31:18Z").
      - explicit UTC offset ("2026-04-30T14:31:18+00:00").
      - explicit non-UTC offset ("2026-04-30T09:31:18-05:00") — normalized
        to UTC (the returned datetime's wall-clock fields reflect UTC, not
        the original offset).
      - bare date strings ("2026-04-30") — midnight UTC.

    Returns None on empty/garbage input of any type. Never raises — this
    runs against years of live export data spanning several schema eras, so
    a malformed string must degrade to "no data" rather than 500 a request.
    """
    if not s:
        return None
    try:
        text = str(s).strip().replace("Z", "+00:00")
        dt = datetime.fromisoformat(text)
    except (ValueError, TypeError):
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def epoch_utc(s: str | None) -> float | None:
    """`parse_utc(s).timestamp()`, or None on failure.

    Use this instead of `datetime.fromisoformat(s).timestamp()` — that
    pattern is the naive-as-local footgun verbatim: a bare-naive string
    (no "Z"/offset) parses to a naive datetime, and `.timestamp()` on a
    naive datetime assumes it's LOCAL wall-clock time, skewing the epoch by
    the machine's UTC offset. `epoch_utc` routes through `parse_utc`, which
    always treats a naive result as UTC, so the epoch is correct regardless
    of the machine's timezone.
    """
    dt = parse_utc(s)
    if dt is None:
        return None
    return dt.timestamp()


def now_utc() -> datetime:
    """The current time as a tz-aware UTC datetime.

    Use this instead of a bare `datetime.now(timezone.utc)` scattered across
    call sites. The point isn't the one-line savings — it's an invariant:
    every subtraction between two datetimes in this codebase should have
    both operands sourced from `parse_utc`/`now_utc`, both always aware, so
    a stray naive value can never reach arithmetic and raise "can't
    subtract offset-naive and offset-aware datetimes" (the intermittent
    boot-race crash this module was written to close off for good).
    """
    return datetime.now(timezone.utc)
