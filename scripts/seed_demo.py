#!/usr/bin/env python3
"""Seed a synthetic demo dataset into the local DB.

Builds a short, four-snapshot follower history out of entirely invented
handles so the UI renders populated — drift (unfollows, a favourite's
silent kick), returns (new followers and follow-backs after a wait),
long one-sided follows, and a couple of tags. No real data of any kind.

Safe by default: refuses to touch a DB that already holds snapshots
unless you pass --force (so it can't clobber a real import). Idempotent —
re-running with --force rebuilds the same deterministic demo.

Usage:
    python scripts/seed_demo.py [db_path] [--force]
"""
from __future__ import annotations

import datetime as dt
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from social_climber import config, db as dbm, ingest as ing, tags  # noqa: E402


def _ts(y: int, m: int, d: int) -> int:
    return int(dt.datetime(y, m, d, 12, 0, 0, tzinfo=dt.timezone.utc).timestamp())


# ── cast (all invented) ──────────────────────────────────────────────
MUT = ["nova.reads", "kai_wander", "mira.studio", "theo.blank", "luca.frames",
       "juno.field", "lyra.moon", "wren.atlas", "sol.marin", "ada.quill"]
FANS = ["poppy.ansel", "bo.tide", "edie.crane"]              # follow me only
ONE = ["ari.studio", "noor.reads", "d_okonkwo", "vale.noir"]  # I follow, waiting

# When a relationship started (unix). Drives wait-times + "new" recency.
SINCE = {
    "nova.reads": _ts(2026, 3, 20), "kai_wander": _ts(2026, 3, 22),
    "mira.studio": _ts(2026, 3, 25), "theo.blank": _ts(2026, 4, 1),
    "luca.frames": _ts(2026, 4, 3), "juno.field": _ts(2026, 4, 5),
    "lyra.moon": _ts(2026, 4, 8), "wren.atlas": _ts(2026, 4, 10),
    "sol.marin": _ts(2026, 4, 12), "ada.quill": _ts(2026, 4, 15),
    "poppy.ansel": _ts(2026, 5, 2), "bo.tide": _ts(2026, 5, 10),
    "edie.crane": _ts(2026, 5, 20),
    "ari.studio": _ts(2026, 5, 18),   # ~41d one-sided by the last snapshot
    "noor.reads": _ts(2026, 5, 25),   # ~34d
    "d_okonkwo": _ts(2026, 6, 9),     # ~19d
    "vale.noir": _ts(2026, 6, 16),    # ~12d
    "sena.void": _ts(2026, 4, 20), "iris.paper": _ts(2026, 5, 5),
    "cy.ferro": _ts(2026, 3, 15),     # a long-time favourite
    "otis.grove": _ts(2026, 4, 10),
    "orion_takes": _ts(2026, 6, 14), "nix.halo": _ts(2026, 6, 21),
    "hugo.reef": _ts(2026, 6, 28),
    "remy.dune": _ts(2026, 6, 7),     # following-side: I followed Jun 7
    "isla.verne": _ts(2026, 6, 14),   # following-side: I followed Jun 14
}
# Followers-side start (when THEY began following me) differs for the
# two accounts that followed back after a wait.
FLW_SINCE = {**SINCE, "remy.dune": _ts(2026, 6, 21), "isla.verne": _ts(2026, 6, 28)}

# ── four weekly snapshots; each lists (followers set, following set) ──
SNAPSHOTS = [
    ("2026-06-07_12-00-00",
     MUT + FANS + ["sena.void", "iris.paper", "cy.ferro", "otis.grove"],
     MUT + ONE + ["sena.void", "cy.ferro", "otis.grove", "remy.dune"]),
    ("2026-06-14_12-00-00",
     MUT + FANS + ["sena.void", "cy.ferro", "otis.grove", "orion_takes"],
     MUT + ONE + ["sena.void", "cy.ferro", "remy.dune", "isla.verne"]),
    ("2026-06-21_12-00-00",
     MUT + FANS + ["cy.ferro", "otis.grove", "orion_takes", "remy.dune", "nix.halo"],
     MUT + ONE + ["sena.void", "cy.ferro", "remy.dune", "isla.verne"]),
    ("2026-06-28_12-00-00",
     MUT + FANS + ["otis.grove", "orion_takes", "remy.dune", "nix.halo",
                   "hugo.reef", "isla.verne"],
     MUT + ONE + ["sena.void", "cy.ferro", "remy.dune", "isla.verne"]),
]

TAGS = {"favorite": ["cy.ferro", "nova.reads", "ari.studio"],
        "star": ["kai_wander", "orion_takes"]}


def _wrap_simple(pairs: list[tuple[str, int]]):
    return [{"string_list_data": [{"value": u, "href": f"https://www.instagram.com/{u}/",
                                   "timestamp": t}]} for u, t in pairs]


def _wrap_keyed(pairs: list[tuple[str, int]], key: str):
    return {key: [{"title": "", "string_list_data": [
        {"value": u, "href": f"https://www.instagram.com/{u}/", "timestamp": t}]}
        for u, t in pairs]}


def _write(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _build_export(root: Path, followers: list[str], following: list[str]) -> Path:
    ff = root / "followers_and_following"
    ff.mkdir(parents=True, exist_ok=True)
    _write(ff / "followers_1.json",
           _wrap_simple([(u, FLW_SINCE[u]) for u in followers]))
    _write(ff / "following.json",
           _wrap_keyed([(u, SINCE[u]) for u in following], "relationships_following"))
    # Empty-but-present secondary files so the "missing files" badge stays quiet.
    _write(ff / "pending_follow_requests.json",
           _wrap_keyed([], "relationships_follow_requests_sent"))
    _write(ff / "follow_requests_you_ve_received.json",
           _wrap_keyed([], "relationships_follow_requests_received"))
    return ff


def main() -> int:
    args = [a for a in sys.argv[1:]]
    force = "--force" in args
    args = [a for a in args if a != "--force"]
    db_path = Path(args[0]) if args else config.DB_PATH

    conn = dbm.connect(db_path)
    n = conn.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0]
    if n and not force:
        print(f"refusing: {db_path} already has {n} snapshot(s). Re-run with --force.",
              file=sys.stderr)
        return 1
    if n and force:
        for t in ("snapshots", "followers", "following", "pending_follow_requests",
                  "recently_unfollowed", "incoming_follow_requests", "profile_tags"):
            try:
                conn.execute(f"DELETE FROM {t}")
            except Exception:
                pass
        conn.commit()

    with tempfile.TemporaryDirectory() as tmp:
        for i, (label, followers, following) in enumerate(SNAPSHOTS, 1):
            ff = _build_export(Path(tmp) / f"snap_{i}", followers, following)
            res = ing._ingest_one(conn, ff, label, f"demo://{label}")
            conn.commit()
            print(f"  snapshot {i} [{label[:10]}]  followers={len(followers):>2} "
                  f"following={len(following):>2}  -> {type(res).__name__}")

    for flag, users in TAGS.items():
        for u in users:
            tags.set_flag(conn, u, flag, True)
    conn.commit()

    snaps = conn.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0]
    print(f"\nseeded {snaps} snapshots into {db_path}")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
