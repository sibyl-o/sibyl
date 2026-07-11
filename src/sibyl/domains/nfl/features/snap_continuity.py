"""Snap-count continuity features for NFL (v5, panel family #4).

The snap_counts table (nflreadr/PFR, 2016+, REG + playoff games — PFR
publishes no preseason snaps) was ingested but read by ZERO extractors.
This closes that gap with the panel-approved continuity family —
roster/usage stability signals that serve the v5 plan's backup-QB
under-shading thesis: markets over-shade a team toward its "true" rating
when the players actually taking the snaps changed.

Features (6 — 3 per team, home_/away_ prefixed by this extractor itself so
the orchestrator merges them unprefixed like other matchup extractors):

- ``{side}_snap_continuity`` — Σ_p min(snaps_p,last, snaps_p,prev) /
  max(Σ last, Σ prev) over OFFENSE snaps of the team's last two completed
  games. 1.0 = identical usage, low = churn. NaN with <2 prior games.
- ``{side}_ol_continuity`` — same, restricted to the offensive line
  (position T/G/C) — OL cohesion is the classic under-priced continuity
  signal.
- ``{side}_qb_starts_continuity`` — consecutive completed games (counting
  back from the most recent) with the SAME top-offense-snap QB
  (pfr_player_id). A fresh backup = 1. NaN with no prior games or when the
  most recent game has no QB row (unknown starter).

Point-in-time discipline: one query per team over ``season = s AND week < w``
(strictly before — the game's own snaps can never reach its own features).
IN-SEASON only by design: cross-season carryover conflates offseason roster
churn with in-week continuity; week 1 is honest NaN, not a fabricated 1.0.
``pfr_player_id`` (stable) keys identity, never display names.

Missing data is NaN, never a fabricated value (#1248 convention).
"""

from __future__ import annotations

import logging
from collections import defaultdict
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sibyl.domains.nfl.db import NFLDatabase

logger = logging.getLogger(__name__)

#: The exact feature names this extractor emits.
SNAP_CONTINUITY_FEATURES = (
    "home_snap_continuity",
    "home_ol_continuity",
    "home_qb_starts_continuity",
    "away_snap_continuity",
    "away_ol_continuity",
    "away_qb_starts_continuity",
)

_OL_POSITIONS = frozenset({"T", "G", "C"})

# PIT-safe: strictly-before predicate; offense snaps only (the continuity
# thesis is about who RUNS the offense, not special teams).
_TEAM_SNAPS_QUERY = """
SELECT week, pfr_player_id, position, offense_snaps
FROM snap_counts
WHERE team = %s
  AND season = %s
  AND week < %s
  AND offense_snaps > 0
ORDER BY week
"""


def _overlap_continuity(last: dict[str, int], prev: dict[str, int]) -> float:
    """Share-weighted usage overlap of two games' snap distributions, [0, 1].

    Either side empty means MISSING data (e.g. no position-tagged OL rows for
    one game), not zero continuity — NaN, never a fabricated 0.0.
    """
    total_last = sum(last.values())
    total_prev = sum(prev.values())
    if total_last <= 0 or total_prev <= 0:
        return float("nan")
    shared = sum(min(n, prev.get(p, 0)) for p, n in last.items())
    return shared / max(total_last, total_prev)


class SnapContinuityFeatureExtractor:
    """Roster/usage continuity from snap counts (orchestrator convention)."""

    def __init__(self, db: NFLDatabase) -> None:
        self.db = db

    def extract(self, home_team: str, away_team: str, season: int, week: int) -> dict[str, float]:
        """Extract the 6 continuity features; per-side NaN on failure/no data."""
        features: dict[str, float] = dict.fromkeys(SNAP_CONTINUITY_FEATURES, float("nan"))
        for side, team in (("home", home_team), ("away", away_team)):
            try:
                cont, ol_cont, qb_streak = self._team_continuity(team, season, week)
            except Exception:
                logger.debug("snap_continuity: extraction failed for %s", team)
                continue
            features[f"{side}_snap_continuity"] = cont
            features[f"{side}_ol_continuity"] = ol_cont
            features[f"{side}_qb_starts_continuity"] = qb_streak
        return features

    def _team_continuity(self, team: str, season: int, week: int) -> tuple[float, float, float]:
        """(snap_continuity, ol_continuity, qb_starts_continuity) for one team."""
        rows = self.db.fetch_all(_TEAM_SNAPS_QUERY, (team, season, week))
        nan = float("nan")
        if not rows:
            return nan, nan, nan

        # week → {pfr_id: snaps}, plus per-week OL subset and top-snap QB.
        by_week: dict[int, dict[str, int]] = defaultdict(dict)
        ol_by_week: dict[int, dict[str, int]] = defaultdict(dict)
        qb_by_week: dict[int, tuple[int, str]] = {}
        for wk, pid, pos, snaps in rows:
            wk, snaps = int(wk), int(snaps)
            by_week[wk][pid] = snaps
            if pos in _OL_POSITIONS:
                ol_by_week[wk][pid] = snaps
            if pos == "QB":
                # Deterministic winner: most snaps, ties to the smaller
                # pfr_player_id (within-week row order is DB-dependent).
                cur_snaps, cur_pid = qb_by_week.get(wk, (0, ""))
                if snaps > cur_snaps or (snaps == cur_snaps and (not cur_pid or pid < cur_pid)):
                    qb_by_week[wk] = (snaps, pid)

        weeks = sorted(by_week)

        # Usage-overlap continuity needs the last TWO completed games.
        if len(weeks) >= 2:
            last, prev = weeks[-1], weeks[-2]
            cont = _overlap_continuity(by_week[last], by_week[prev])
            ol_cont = _overlap_continuity(ol_by_week[last], ol_by_week[prev])
        else:
            cont = ol_cont = nan

        # QB streak: consecutive most-recent games with the same starter,
        # walked over ALL completed games — a game with no QB row breaks the
        # streak (unknown starter) rather than being silently bridged, and an
        # unknown CURRENT starter is NaN, not a fabricated count.
        if weeks[-1] not in qb_by_week:
            qb_streak = nan
        else:
            current_qb = qb_by_week[weeks[-1]][1]
            streak = 0
            for wk in reversed(weeks):
                if wk not in qb_by_week or qb_by_week[wk][1] != current_qb:
                    break
                streak += 1
            qb_streak = float(streak)

        return cont, ol_cont, qb_streak

    def feature_names(self) -> list[str]:
        return list(SNAP_CONTINUITY_FEATURES)
