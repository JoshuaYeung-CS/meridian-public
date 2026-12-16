"""diffs.diff() — the who-unfollowed-whom split.

`diff()` is a pure function over two `SnapshotData` snapshots. The
crown-jewel behaviour is the two-way split of a vanished relationship:

  * A follower who dropped out of `followers` = an *inbound* unfollow
    ("they unfollowed you") UNLESS you had also unfollowed them (they
    land in `you_removed_as_follower` instead).
  * An account that dropped out of `following` = *you* stopped
    following IF you appear in the self-initiated record, otherwise
    it reads as "they removed you as a follower".

The split is driven by `ever_self_unfollowed` (the union of every
snapshot's `recently_unfollowed` set) — the authoritative record of
self-initiated unfollows. These tests build the two snapshots by hand
(the function is pure, so no DB is needed) and pin which bucket each
account lands in.
"""

from __future__ import annotations

from social_climber.diffs import diff
from social_climber.queries import SnapshotData


def _snap(
    *,
    followers=(),
    following=(),
    pending=(),
    recent=(),
    unfollowed=(),
    incoming=(),
) -> SnapshotData:
    """Tiny SnapshotData builder so each test reads as sets, not kwargs."""
    return SnapshotData(
        followers=set(followers),
        following=set(following),
        pending=set(pending),
        recent_follow_requests=set(recent),
        recently_unfollowed=set(unfollowed),
        incoming_requests=set(incoming),
    )


def test_diff_splits_inbound_unfollow_from_you_unfollowing_them():
    """The headline split: one account drops out of *followers* (they
    unfollowed you) and a different account drops out of *following*
    where you initiated (you unfollowed them). Each must land in its
    own bucket and NOT bleed into the other side."""
    # Old: you follow {alice, bob}; your followers are {carol, dave}.
    old = _snap(following={"alice", "bob"}, followers={"carol", "dave"})
    # New: you unfollowed alice (she's gone from following) and carol
    # stopped following you (gone from followers). bob + dave unchanged.
    new = _snap(following={"bob"}, followers={"dave"})

    # `ever_self_unfollowed` says YOU initiated the alice unfollow.
    result = diff(old, new, ever_self_unfollowed={"alice"})

    # Following-side: alice was your own unfollow.
    assert result["you_unfollowed"] == ["alice"]
    assert result["they_removed_you_as_follower"] == []

    # Followers-side: carol is a pure inbound unfollow (you never
    # unfollowed her, so she's not in the self-initiated set).
    assert result["they_unfollowed_you"] == ["carol"]
    assert result["you_removed_as_follower"] == []

    # Cross-contamination guard: alice (a following-side event) must not
    # appear on the followers-side buckets, and carol must not appear on
    # the following-side buckets.
    assert "alice" not in result["they_unfollowed_you"]
    assert "carol" not in result["you_unfollowed"]


def test_diff_they_removed_you_when_not_self_initiated():
    """An account that vanishes from `following` but is NOT in the
    self-initiated record reads as 'they removed you as a follower'
    (they blocked/removed you, so IG dropped them from your following)
    rather than 'you unfollowed'."""
    old = _snap(following={"alice", "bob"}, followers={"z"})
    new = _snap(following={"bob"}, followers={"z"})

    # Empty self-initiated set → the alice disappearance was NOT your doing.
    result = diff(old, new, ever_self_unfollowed=set())

    assert result["they_removed_you_as_follower"] == ["alice"]
    assert result["you_unfollowed"] == []


def test_diff_you_removed_as_follower_when_self_initiated_on_followers_side():
    """Symmetric followers-side split: a follower disappears AND you're
    in the self-initiated set for them → 'you removed them as a
    follower' (a mutual break you started), not a pure inbound unfollow."""
    old = _snap(followers={"alice", "keep"}, following={"alice"})
    new = _snap(followers={"keep"}, following=set())

    result = diff(old, new, ever_self_unfollowed={"alice"})

    assert result["you_removed_as_follower"] == ["alice"]
    assert result["they_unfollowed_you"] == []


def test_diff_unfollowers_you_still_follow():
    """A follower who left while you still follow them is surfaced
    separately (the 'they dropped you but you're still following' list)."""
    old = _snap(followers={"alice", "keep"}, following={"alice"})
    new = _snap(followers={"keep"}, following={"alice"})  # still following alice

    result = diff(old, new, ever_self_unfollowed=set())

    assert result["unfollowers_you_still_follow"] == ["alice"]
    # Also a pure inbound unfollow since you didn't initiate.
    assert result["they_unfollowed_you"] == ["alice"]


def test_diff_new_followers_and_new_following():
    """The additive buckets: accounts gained since the old snapshot."""
    old = _snap(followers={"a"}, following={"x"})
    new = _snap(followers={"a", "b", "c"}, following={"x", "y"})

    result = diff(old, new, ever_self_unfollowed=set())

    assert result["new_followers"] == ["b", "c"]
    assert result["new_following"] == ["y"]


def test_diff_empty_previous_snapshot_first_import():
    """First-snapshot / empty-previous case: diffing an empty old
    snapshot against a populated new one yields everything as 'new' and
    nothing as an unfollow. This is what the very first import does —
    there's no predecessor, so no relationship can have been lost."""
    empty = _snap()
    new = _snap(followers={"alice", "bob"}, following={"alice", "carol"})

    result = diff(empty, new, ever_self_unfollowed=set())

    assert result["new_followers"] == ["alice", "bob"]
    assert result["new_following"] == ["alice", "carol"]
    # No losses possible against an empty predecessor.
    assert result["they_unfollowed_you"] == []
    assert result["you_unfollowed"] == []
    assert result["you_removed_as_follower"] == []
    assert result["they_removed_you_as_follower"] == []


def test_diff_falls_back_to_new_recently_unfollowed_when_ever_set_omitted():
    """When `ever_self_unfollowed` is not passed, `diff()` falls back to
    the NEW snapshot's own `recently_unfollowed` set as the
    self-initiated signal. Pin that fallback: alice is in new's
    recently_unfollowed, so her following-side departure reads as
    'you unfollowed'."""
    old = _snap(following={"alice", "bob"}, followers={"z"})
    new = _snap(following={"bob"}, followers={"z"}, unfollowed={"alice"})

    # Note: no ever_self_unfollowed kwarg → fallback path.
    result = diff(old, new)

    assert result["you_unfollowed"] == ["alice"]
    assert result["they_removed_you_as_follower"] == []
    # The recently_unfollowed set is also surfaced as its own bucket.
    assert result["new_recently_unfollowed"] == ["alice"]
