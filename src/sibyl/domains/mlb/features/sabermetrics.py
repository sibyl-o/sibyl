"""Advanced sabermetric feature calculator for MLB game prediction.

Computes wOBA, FIP, wRC+, BABIP, and ISO from boxscore counting stats
already in the database — no FanGraphs API required.

Linear weights are calibrated to the 2024 MLB season.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SabermetricsConfig:
    """League-calibrated constants for sabermetric calculations.

    Default values are based on the 2024 MLB season.
    """

    league_avg_woba: float = 0.320
    woba_scale: float = 1.185
    fip_constant: float = 3.15
    league_avg_era: float = 4.08

    # Linear weights for wOBA (2024 calibrated)
    w_bb: float = 0.690
    w_hbp: float = 0.720
    w_1b: float = 0.880
    w_2b: float = 1.240
    w_3b: float = 1.560
    w_hr: float = 2.010


@dataclass
class SabermetricProfile:
    """Container for a team's computed sabermetric stats."""

    team: str
    n_games: int
    woba: float | None
    wrc_plus: float | None
    babip: float | None
    iso: float | None
    fip: float | None
    fip_minus: float | None


class SabermetricsCalculator:
    """Calculate advanced sabermetric statistics from counting stats.

    All methods are pure computation — no database or API access.
    """

    def __init__(self, config: SabermetricsConfig | None = None) -> None:
        self.config = config or SabermetricsConfig()

    # ------------------------------------------------------------------
    # Individual metric computations
    # ------------------------------------------------------------------

    def compute_woba(
        self,
        bb: int | float,
        hbp: int | float,
        singles: int | float,
        doubles: int | float,
        triples: int | float,
        hr: int | float,
        ab: int | float,
        sf: int | float,
    ) -> float | None:
        """Weighted on-base average.

        wOBA = (w_bb*BB + w_hbp*HBP + w_1b*1B + w_2b*2B + w_3b*3B + w_hr*HR)
               / (AB + BB + SF + HBP)
        """
        denom = ab + bb + sf + hbp
        if denom <= 0:
            return None
        c = self.config
        numerator = (
            c.w_bb * bb
            + c.w_hbp * hbp
            + c.w_1b * singles
            + c.w_2b * doubles
            + c.w_3b * triples
            + c.w_hr * hr
        )
        return float(numerator / denom)

    def compute_wrc_plus(self, woba: float | None, park_factor: float = 1.0) -> float | None:
        """Weighted runs created plus (100 = league average).

        Simplified formula:
        wRC+ = (wOBA / league_avg_wOBA) * 100 / park_factor
        """
        if woba is None or park_factor <= 0:
            return None
        c = self.config
        if c.league_avg_woba <= 0:
            return None
        return float((woba / c.league_avg_woba) * 100.0 / park_factor)

    def compute_babip(
        self,
        hits: int | float,
        hr: int | float,
        ab: int | float,
        so: int | float,
        sf: int | float,
    ) -> float | None:
        """Batting average on balls in play.

        BABIP = (H - HR) / (AB - SO - HR + SF)
        """
        denom = ab - so - hr + sf
        if denom <= 0:
            return None
        return float((hits - hr) / denom)

    def compute_iso(self, slg: float | None, avg: float | None) -> float | None:
        """Isolated power = SLG - AVG."""
        if slg is None or avg is None:
            return None
        if np.isnan(slg) or np.isnan(avg):
            return None
        return float(slg - avg)

    def compute_fip(
        self,
        hr: int | float,
        bb: int | float,
        hbp: int | float,
        so: int | float,
        ip: float,
    ) -> float | None:
        """Fielding independent pitching.

        FIP = (13*HR + 3*(BB+HBP) - 2*SO) / IP + fip_constant
        """
        if ip <= 0:
            return None
        return float((13 * hr + 3 * (bb + hbp) - 2 * so) / ip + self.config.fip_constant)

    def compute_fip_minus(self, fip: float | None) -> float | None:
        """FIP- (100 = league average, lower = better).

        FIP- = (FIP / league_avg_ERA) * 100
        """
        if fip is None or self.config.league_avg_era <= 0:
            return None
        return float((fip / self.config.league_avg_era) * 100.0)

    # ------------------------------------------------------------------
    # DataFrame-level feature extraction
    # ------------------------------------------------------------------

    def extract_features(
        self,
        batting_df: pd.DataFrame,
        pitching_df: pd.DataFrame,
        team: str,
        *,
        n_games: int = 30,
    ) -> dict[str, float | None]:
        """Extract sabermetric features for a team from recent games.

        Args:
            batting_df: Team batting boxscore data with columns: team,
                game_id, ab, h, doubles, triples, hr, bb, so, hbp, sf.
                Optionally: slg, avg (for ISO; derived from counting stats
                if missing).
            pitching_df: Team pitching boxscore data with columns: team,
                game_id, ip, hr, bb, hbp, so.
            team: Team abbreviation to filter on.
            n_games: Number of most recent games to aggregate.

        Returns:
            Dict with keys: woba, wrc_plus, babip, iso, fip, fip_minus.
            Values are None when the metric cannot be computed.
        """
        result: dict[str, float | None] = {
            "woba": None,
            "wrc_plus": None,
            "babip": None,
            "iso": None,
            "fip": None,
            "fip_minus": None,
        }

        # --- batting ---
        bat = self._filter_team_games(batting_df, team, n_games)
        if bat is not None and not bat.empty:
            ab = float(bat["ab"].sum())
            h = float(bat["h"].sum())
            hr = float(bat["hr"].sum())
            bb = float(bat["bb"].sum())
            so = float(bat["so"].sum())
            hbp = float(bat["hbp"].sum()) if "hbp" in bat.columns else 0.0
            sf = float(bat["sf"].sum()) if "sf" in bat.columns else 0.0
            doubles = float(bat["doubles"].sum()) if "doubles" in bat.columns else 0.0
            triples = float(bat["triples"].sum()) if "triples" in bat.columns else 0.0
            singles = h - doubles - triples - hr

            woba = self.compute_woba(bb, hbp, singles, doubles, triples, hr, ab, sf)
            result["woba"] = woba
            result["wrc_plus"] = self.compute_wrc_plus(woba)
            result["babip"] = self.compute_babip(h, hr, ab, so, sf)

            # ISO: prefer explicit slg/avg columns, else derive
            slg: float | None = None
            avg: float | None = None
            if "slg" in bat.columns and "avg" in bat.columns:
                slg = float(bat["slg"].mean())
                avg = float(bat["avg"].mean())
            elif ab > 0:
                tb = singles + 2 * doubles + 3 * triples + 4 * hr
                slg = tb / ab
                avg = h / ab
            result["iso"] = self.compute_iso(slg, avg)

        # --- pitching ---
        pit = self._filter_team_games(pitching_df, team, n_games)
        if pit is not None and not pit.empty:
            p_hr = float(pit["hr"].sum())
            p_bb = float(pit["bb"].sum())
            p_hbp = float(pit["hbp"].sum()) if "hbp" in pit.columns else 0.0
            p_so = float(pit["so"].sum())
            p_ip = float(pit["ip"].sum())

            fip = self.compute_fip(p_hr, p_bb, p_hbp, p_so, p_ip)
            result["fip"] = fip
            result["fip_minus"] = self.compute_fip_minus(fip)

        return result

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _filter_team_games(
        df: pd.DataFrame | None, team: str, n_games: int
    ) -> pd.DataFrame | None:
        """Filter to a team's most recent *n_games* by game_id ordering."""
        if df is None or df.empty:
            return None
        team_df = df[df["team"] == team]
        if team_df.empty:
            return None
        if "game_id" in team_df.columns:
            unique_games = team_df["game_id"].drop_duplicates().sort_values(ascending=False)
            recent_ids = unique_games.head(n_games)
            team_df = team_df[team_df["game_id"].isin(recent_ids)]
        return team_df
