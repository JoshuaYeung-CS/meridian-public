"""alerts.compute_alerts() — the home-screen alert engine.

compute_alerts diffs the latest snapshot against its chronological
predecessor and emits per-event alerts. The crown-jewel behaviour is
the "they unfollowed you" alert: someone in your followers in the
previous snapshot who is gone in the latest one.

That event can surface through two channels, and compute_alerts
deliberately dedupes them so the user sees exactly one entry:

  * diff channel  → kind "they_unfollowed_you" (fires per import)
  * stateful      → kind "recent_unfollow"     (persists for a week,
                    only while the unfollow is within
                    RECENT_UNFOLLOW_ALERT_DAYS of *now*)

Whether the stateful one fires depends on how long ago the snapshot was
taken relative to the wall clock, so to stay deterministic these tests
assert the unfollow is reported under *one* of those kinds rather than
pinning the exact channel. Shape (username / severity / message) is
checked on whichever fires.
"""

from __future__ import annotations

from social_climber import alerts as alerts_mod
from social_climber import ingest as ingest_mod
from social_climber import queries as q
from social_climber import tags


# Kinds that both mean "this account stopped following you".
_UNFOLLOW_KINDS = {"they_unfollowed_you", "recent_unfollow"}


def _all_alerts(result: dict) -> list[dict]:
    return list(result["diff"]) + list(result["stateful"])


def test_compute_alerts_fires_unfollow_alert(tmp_conn, make_export):
    """Someone who followed you in snapshot 1 is gone in snapshot 2 →
    an unfollow alert fires for exactly that account, and the surviving
    follower produces no unfollow alert."""
    s1 = make_export(followers=["fan", "stay"], following=["idol"], label_dir="2026-05-01_12-00-00")
    s2 = make_export(followers=["stay"], following=["idol"], label_dir="2026-05-02_12-00-00")
    id1 = ingest_mod.import_path(tmp_conn, s1).imports[0].snapshot_id
    id2 = ingest_mod.import_path(tmp_conn, s2).imports[0].snapshot_id

    result = alerts_mod.compute_alerts(tmp_conn)

    # Latest/previous wiring is correct.
    assert result["latest_snapshot_id"] == id2
    assert result["previous_snapshot_id"] == id1

    # The unfollow surfaces under one of the unfollow kinds, for `fan`.
    unfollow_alerts = [
        a for a in _all_alerts(result)
        if a["kind"] in _UNFOLLOW_KINDS and a["username"] == "fan"
    ]
    assert len(unfollow_alerts) == 1, (
        f"Expected exactly one unfollow alert for 'fan', got: "
        f"{[(a['kind'], a['username']) for a in _all_alerts(result)]}"
    )
    alert = unfollow_alerts[0]
    assert alert["username"] == "fan"
    assert "unfollowed you" in alert["message"].lower()
    assert alert["severity"] in ("normal", "high")

    # The account that stayed a follower generates no unfollow alert.
    assert not any(
        a["kind"] in _UNFOLLOW_KINDS and a["username"] == "stay"
        for a in _all_alerts(result)
    )


def test_compute_alerts_favorite_unfollow_is_high_severity(tmp_conn, make_export):
    """A ★ favorite who unfollows gets a high-severity, favorite-flavored
    alert (kind favorite_unfollowed_you on the diff side, or
    favorite_recent_unfollow on the stateful side)."""
    from social_climber import tags

    s1 = make_export(followers=["vip", "stay"], following=["x"], label_dir="2026-05-01_12-00-00")
    s2 = make_export(followers=["stay"], following=["x"], label_dir="2026-05-02_12-00-00")
    ingest_mod.import_path(tmp_conn, s1)
    # Tag the account as a favorite before the second import / alert run.
    tags.set_flag(tmp_conn, "vip", "favorite", True)
    ingest_mod.import_path(tmp_conn, s2)

    result = alerts_mod.compute_alerts(tmp_conn)

    vip_alerts = [
        a for a in _all_alerts(result)
        if a["username"] == "vip"
        and a["kind"] in {
            "favorite_unfollowed_you", "favorite_recent_unfollow",
            "they_unfollowed_you", "recent_unfollow",
        }
    ]
    assert vip_alerts, (
        f"No unfollow alert for favorite 'vip': "
        f"{[(a['kind'], a['username']) for a in _all_alerts(result)]}"
    )
    # Favorite unfollow is high severity and marked with the ★.
    assert any(a["severity"] == "high" for a in vip_alerts)
    assert any("★" in a["message"] for a in vip_alerts)


def test_compute_alerts_empty_on_single_snapshot(tmp_conn, make_export):
    """With only one snapshot there's no predecessor to diff against, so
    no diff alerts fire and previous_snapshot_id is None. (The very
    first import can't have lost any relationships.)"""
    only = make_export(followers=["a", "b"], following=["x"], label_dir="2026-05-01_12-00-00")
    sid = ingest_mod.import_path(tmp_conn, only).imports[0].snapshot_id

    result = alerts_mod.compute_alerts(tmp_conn)

    assert result["latest_snapshot_id"] == sid
    assert result["previous_snapshot_id"] is None
    assert result["diff"] == []
    # No unfollow alerts of any kind against a lone snapshot.
    assert not any(a["kind"] in _UNFOLLOW_KINDS for a in _all_alerts(result))


def test_compute_alerts_empty_on_empty_db(tmp_conn):
    """No snapshots at all → fully empty alert payload, no crash."""
    result = alerts_mod.compute_alerts(tmp_conn)
    assert result == {
        "diff": [],
        "stateful": [],
        "latest_snapshot_id": None,
        "previous_snapshot_id": None,
    }


def test_compute_alerts_new_follower_is_not_an_unfollow(tmp_conn, make_export):
    """A gained follower must never be reported as an unfollow. Guards
    against a sign-flip in the follower diff."""
    s1 = make_export(followers=["stay"], following=["x"], label_dir="2026-05-01_12-00-00")
    s2 = make_export(followers=["stay", "newcomer"], following=["x"], label_dir="2026-05-02_12-00-00")
    ingest_mod.import_path(tmp_conn, s1)
    ingest_mod.import_path(tmp_conn, s2)

    result = alerts_mod.compute_alerts(tmp_conn)

    assert not any(
        a["kind"] in _UNFOLLOW_KINDS and a["username"] == "newcomer"
        for a in _all_alerts(result)
    )


# ---------------------------------------------------------------------------
# privacy_resolver — compute_alerts should compute privacy once per home
# compute instead of once per internal section (H3).
# ---------------------------------------------------------------------------

def _seed_two_unchanged_snapshots(tmp_conn, make_export):
    """Two identical snapshots where 'idol1' and 'idol2' are followed but
    don't follow back. Nothing changed between them, so no diff alerts
    fire — but the watchlist wait-back section (idol1) and the
    want-remove follow-up section (idol2) both unconditionally run a
    bulk privacy lookup for their own candidate set regardless of
    per-entry date gating. That's two separate call sites touching an
    overlapping {idol1, idol2} username set, which is the "overlapping
    username sets" scenario H3 targets."""
    s1 = make_export(followers=[], following=["idol1", "idol2"], label_dir="2026-05-01_12-00-00")
    s2 = make_export(followers=[], following=["idol1", "idol2"], label_dir="2026-05-02_12-00-00")
    ingest_mod.import_path(tmp_conn, s1)
    ingest_mod.import_path(tmp_conn, s2)
    tags.set_flag(tmp_conn, "idol1", "watchlist", True)
    tags.set_flag(tmp_conn, "idol2", "want_remove", True)


def test_privacy_resolver_reused_across_overlapping_call_sites(tmp_conn, make_export, monkeypatch):
    """With a resolver supplied, the real privacy_status_bulk (the
    expensive per-user DB scan) fires at most once for the whole
    compute_alerts pass, no matter how many internal sections ask for
    overlapping usernames — and compute_alerts never falls back to
    calling privacy_status_bulk directly."""
    _seed_two_unchanged_snapshots(tmp_conn, make_export)

    # Guard: prove compute_alerts never reaches for the direct import
    # when a resolver is supplied.
    direct_calls: list[list[str]] = []

    def _counting_direct_bulk(conn, usernames):
        direct_calls.append(list(usernames))
        return q.privacy_status_bulk(conn, usernames)

    monkeypatch.setattr(alerts_mod, "privacy_status_bulk", _counting_direct_bulk)

    # A minimal stand-in for server.py's memoized resolver: compute the
    # underlying bulk classification lazily, once, on first use, and
    # serve every subsequent resolver call from that cached map.
    bulk_calls: list[list[str]] = []
    resolver_calls: list[list[str]] = []
    _cache: dict[str, dict] = {}

    def resolver(usernames: list[str]) -> dict:
        resolver_calls.append(list(usernames))
        if "map" not in _cache:
            universe = sorted({"idol1", "idol2"})
            bulk_calls.append(universe)
            _cache["map"] = q.privacy_status_bulk(tmp_conn, universe)
        return {u: _cache["map"].get(u, "unknown") for u in usernames}

    alerts_mod.compute_alerts(tmp_conn, privacy_resolver=resolver)

    assert direct_calls == [], (
        "compute_alerts called privacy_status_bulk directly despite a resolver being supplied"
    )
    assert len(bulk_calls) <= 1, (
        f"underlying privacy_status_bulk computation ran {len(bulk_calls)} times, expected at most once: {bulk_calls}"
    )
    # Sanity: the resolver actually got exercised by more than one
    # internal call site (watchlist + want_remove), proving the single
    # bulk_calls entry above is genuine reuse and not just an unused
    # resolver.
    assert len(resolver_calls) >= 2, (
        f"expected multiple compute_alerts sections to consult the resolver, got: {resolver_calls}"
    )


def test_privacy_resolver_default_none_preserves_standalone_behavior(tmp_conn, make_export, monkeypatch):
    """Without a resolver (the default), compute_alerts must behave
    exactly as before: every internal section calls the real
    privacy_status_bulk directly."""
    _seed_two_unchanged_snapshots(tmp_conn, make_export)

    direct_calls: list[list[str]] = []
    real_bulk = q.privacy_status_bulk

    def _counting_bulk(conn, usernames):
        direct_calls.append(list(usernames))
        return real_bulk(conn, usernames)

    monkeypatch.setattr(alerts_mod, "privacy_status_bulk", _counting_bulk)

    result = alerts_mod.compute_alerts(tmp_conn)

    assert len(direct_calls) >= 2, (
        f"expected multiple independent privacy_status_bulk calls with no resolver, got: {direct_calls}"
    )
    assert result["latest_snapshot_id"] is not None
