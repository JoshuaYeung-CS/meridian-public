"""M1: centralized UTC datetime parsing (social_climber/dt_util.py).

Covers the parsing matrix `parse_utc`/`epoch_utc` must handle (naive, "Z",
explicit UTC offset, explicit non-UTC offset, date-only, empty, garbage) and
proves the specific bug this module was written to close: the old
`datetime.fromisoformat(naive_string).timestamp()` pattern silently
interprets a bare-naive string as LOCAL time, skewing the epoch by the
machine's UTC offset. `epoch_utc` must not repeat that mistake regardless of
what timezone the test box happens to be in.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from social_climber import dt_util


# ---------- parse_utc ----------

def test_parse_utc_naive_promotes_to_utc():
    dt = dt_util.parse_utc("2026-04-30T14:31:18")
    assert dt is not None
    assert dt.tzinfo is not None
    assert dt.utcoffset() == timedelta(0)
    assert dt == datetime(2026, 4, 30, 14, 31, 18, tzinfo=timezone.utc)


def test_parse_utc_trailing_z():
    dt = dt_util.parse_utc("2026-04-30T14:31:18Z")
    assert dt == datetime(2026, 4, 30, 14, 31, 18, tzinfo=timezone.utc)
    assert dt.utcoffset() == timedelta(0)


def test_parse_utc_explicit_utc_offset():
    dt = dt_util.parse_utc("2026-04-30T14:31:18+00:00")
    assert dt == datetime(2026, 4, 30, 14, 31, 18, tzinfo=timezone.utc)


def test_parse_utc_nonzero_offset_normalizes_to_utc():
    # 09:31:18-05:00 is the same instant as 14:31:18 UTC.
    dt = dt_util.parse_utc("2026-04-30T09:31:18-05:00")
    assert dt == datetime(2026, 4, 30, 14, 31, 18, tzinfo=timezone.utc)
    assert dt.utcoffset() == timedelta(0)  # normalized, not left at -05:00


def test_parse_utc_date_only_is_midnight_utc():
    dt = dt_util.parse_utc("2026-04-30")
    assert dt == datetime(2026, 4, 30, 0, 0, 0, tzinfo=timezone.utc)


def test_parse_utc_empty_inputs_return_none():
    assert dt_util.parse_utc(None) is None
    assert dt_util.parse_utc("") is None
    assert dt_util.parse_utc("   ") is None


def test_parse_utc_garbage_returns_none_without_raising():
    assert dt_util.parse_utc("not a date") is None
    assert dt_util.parse_utc("2026-13-99T99:99:99") is None
    assert dt_util.parse_utc("¯\\_(ツ)_/¯") is None


def test_parse_utc_never_raises_on_unexpected_types():
    # Defensive: callers across the codebase have historically passed
    # through whatever a DB row or JSON blob handed them. parse_utc must
    # degrade to None, never raise, no matter the input type.
    assert dt_util.parse_utc(12345) is None
    assert dt_util.parse_utc([]) is None
    assert dt_util.parse_utc({}) is None


# ---------- epoch_utc ----------

def test_epoch_utc_matches_parse_utc_timestamp():
    s = "2026-04-30T14:31:18+00:00"
    assert dt_util.epoch_utc(s) == dt_util.parse_utc(s).timestamp()


def test_epoch_utc_garbage_returns_none():
    assert dt_util.epoch_utc("garbage") is None
    assert dt_util.epoch_utc(None) is None
    assert dt_util.epoch_utc("") is None


def test_epoch_utc_naive_as_local_bug_is_fixed():
    """The known bug: `_dt.fromisoformat(str(ts).replace("Z","+00:00")).timestamp()`
    on a bare-naive string (no Z, no offset) parses to a naive datetime, and
    `.timestamp()` on a naive datetime assumes it represents LOCAL wall-clock
    time — silently skewing the epoch by the machine's UTC offset.
    `epoch_utc` must treat the same naive string as UTC instead.
    """
    naive = "2026-07-15T12:00:00"

    # The OLD (buggy) call path, reproduced verbatim.
    old_epoch = datetime.fromisoformat(naive.replace("Z", "+00:00")).timestamp()

    # The NEW path.
    new_epoch = dt_util.epoch_utc(naive)

    # The only correct answer: the string read as UTC.
    correct_epoch = datetime(2026, 7, 15, 12, 0, 0, tzinfo=timezone.utc).timestamp()
    assert new_epoch == correct_epoch

    # Prove the fix against the *local* offset directly, rather than
    # trusting a hardcoded skew: if this box's local timezone were UTC, the
    # old and new epochs coincide by coincidence and there's nothing to
    # contrast — assert the equality explicitly for that case instead of
    # skipping, so the test still exercises (and pins) the "treat naive as
    # UTC" code path on a UTC test box.
    local_offset_s = datetime.fromisoformat(naive).astimezone().utcoffset().total_seconds()
    if local_offset_s == 0:
        assert old_epoch == new_epoch
    else:
        assert old_epoch != new_epoch
        # old_epoch is `correct_epoch` shifted by -local_offset (fromisoformat
        # interpreted the naive wall-clock string as local time, so it
        # subtracted the local UTC offset to get to the epoch).
        assert old_epoch == correct_epoch - local_offset_s


# ---------- now_utc ----------

def test_now_utc_is_aware_utc():
    now = dt_util.now_utc()
    assert now.tzinfo is not None
    assert now.utcoffset() == timedelta(0)


def test_now_utc_is_close_to_system_time():
    now = dt_util.now_utc()
    delta = abs((now - datetime.now(timezone.utc)).total_seconds())
    assert delta < 5


def test_now_utc_minus_parse_utc_of_naive_never_raises():
    # This is the exact shape of the intermittent boot-race crash ("can't
    # subtract offset-naive and offset-aware datetimes"): a stored naive
    # timestamp subtracted from "now". Both must be aware post-migration.
    parsed = dt_util.parse_utc("2026-01-01T00:00:00")
    assert parsed is not None
    delta = dt_util.now_utc() - parsed  # must not raise
    assert delta.total_seconds() > 0
