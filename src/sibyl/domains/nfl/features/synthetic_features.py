"""Synthetic feature extraction for NFL games.

Creates 42 derived features from base feature outputs. This module computes
interaction, momentum, and research-driven features WITHOUT direct database access.

Features are organized into three groups:
1. Interaction Features (10): QB-OL synergy, defensive balance,
   explosive mismatch, coaching confidence
2. Momentum Features (13): Form intensity, pressure consistency, turnover momentum, RZ efficiency
3. Research-Driven Features (19): nfelo EPA weighting, coaching rationality, rookie adjustments

All features use base features as input and compute derived metrics that capture
complex relationships missed by individual features.

References:
    - nfl-analytics/py/features/synthetic_interaction_features.py
    - nfl-analytics/py/features/synthetic_momentum_features.py
    - nfl-analytics/py/features/research_driven_features.py
"""

import logging
from typing import Any

logger = logging.getLogger(__name__)

# League average constants (calibrated from 2020-2024 NFL data)
LEAGUE_AVG_ANY_A = 6.0  # Adjusted net yards per attempt
LEAGUE_AVG_TTT = 2.7  # Time to throw (seconds)
LEAGUE_AVG_4TH_DOWN_GO_RATE = 0.15  # 4th down go rate
POINTS_PER_TURNOVER = 4.0  # Expected points per turnover


class SyntheticFeatureExtractor:
    """Computes derived features from other feature outputs.

    This extractor takes a dictionary of base features and computes 42 synthetic
    features that capture complex relationships. No database access is required.

    Features:
        - Interaction (10): QB-OL synergy, defensive balance,
          explosive mismatch, coaching confidence
        - Momentum (13): Form intensity, pressure consistency, turnover momentum, RZ efficiency
        - Research-Driven (19): nfelo EPA weighting, coaching rationality, rookie adjustments
    """

    def extract(self, base_features: dict[str, float]) -> dict[str, float]:
        """Extract synthetic features from base features.

        Args:
            base_features: Dictionary of base features from other extractors.
                Missing features will use default values (0.0 or league average).

        Returns:
            Dictionary of 42 synthetic features with prefixes:
                - syn_*: Interaction features (10 total)
                - mom_*: Momentum features (13 total)
                - res_*: Research-driven features (19 total)
        """
        features = {}

        # Compute all feature groups
        features.update(self._interaction_features(base_features))
        features.update(self._momentum_features(base_features))
        features.update(self._research_driven_features(base_features))

        return features

    def _interaction_features(self, f: dict[str, float]) -> dict[str, float]:
        """Compute interaction features (10 total).

        Captures synergies and mismatches:
        - QB × OL synergy (elite QB + elite OL amplification)
        - Defensive balance (exploitable vs balanced defenses)
        - Explosive mismatch (big play potential)
        - Coaching confidence (established vs new systems)

        Args:
            f: Base features dictionary

        Returns:
            Dictionary of interaction features
        """
        features = {}

        # QB-OL Synergy (home and away)
        # Formula: (qb_any_a - league_avg) * (time_to_throw - league_avg)
        for side in ["home", "away"]:
            qb_any_a = f.get(f"{side}_qb_any_a_4wk", LEAGUE_AVG_ANY_A)
            time_to_throw = f.get(f"{side}_ngs_time_to_throw", LEAGUE_AVG_TTT)

            qb_delta = (qb_any_a - LEAGUE_AVG_ANY_A) / 3.0  # Normalize
            ol_delta = (time_to_throw - LEAGUE_AVG_TTT) / 0.5  # Normalize
            synergy = qb_delta * ol_delta

            features[f"syn_{side}_qb_ol_synergy"] = float(min(max(synergy, -2.0), 2.0))

        # Defensive Balance Index (home and away)
        # Formula: abs(pass_epa_allowed - rush_epa_allowed) * consistency_score
        for side in ["home", "away"]:
            pass_epa = f.get(f"{side}_def_pass_epa_allowed_per_play", 0.0)
            rush_epa = f.get(f"{side}_def_rush_epa_allowed_per_play", 0.0)
            consistency = f.get(f"{side}_def_epa_consistency_score", 0.5)

            imbalance = abs(pass_epa - rush_epa)
            balance_index = imbalance * consistency * 10.0  # Scale to ~[0, 2]

            features[f"syn_{side}_defensive_balance_index"] = float(min(balance_index, 3.0))

        # Explosive Mismatch (matchup-level, both directions)
        # Formula: off_explosive_rate / def_explosive_allowed
        for off_side, def_side in [("home", "away"), ("away", "home")]:
            off_explosive = f.get(f"{off_side}_off_explosive_play_rate", 0.10)
            def_explosive = f.get(f"{def_side}_def_explosive_play_rate_allowed", 0.10)

            ratio = off_explosive / max(def_explosive, 0.01)  # Avoid division by zero
            features[f"syn_explosive_mismatch_{off_side}"] = float(min(max(ratio, 0.25), 4.0))

        # Coaching Confidence (home and away)
        # Formula: oc_continuity * (1 - off_epa_std) + dc_continuity * (1 - def_epa_std)
        for side in ["home", "away"]:
            oc_continuity = f.get(f"{side}_oc_continuity", 0.5)
            dc_continuity = f.get(f"{side}_dc_continuity", 0.5)
            off_epa_std = f.get(f"{side}_off_epa_std_4wk", 0.2)
            def_epa_std = f.get(f"{side}_def_epa_std_4wk", 0.2)

            confidence = oc_continuity * (1.0 - min(off_epa_std, 0.99))
            confidence += dc_continuity * (1.0 - min(def_epa_std, 0.99))
            confidence /= 2.0  # Average

            features[f"syn_{side}_coaching_confidence"] = float(min(max(confidence, 0.0), 1.0))

        # Differential features
        features["syn_qb_ol_synergy_diff"] = (
            features["syn_home_qb_ol_synergy"] - features["syn_away_qb_ol_synergy"]
        )
        features["syn_coaching_confidence_diff"] = (
            features["syn_home_coaching_confidence"] - features["syn_away_coaching_confidence"]
        )

        return features

    def _momentum_features(self, f: dict[str, float]) -> dict[str, float]:
        """Compute momentum features (13 total).

        Captures recent form and trends:
        - Form intensity (recent vs medium-term performance)
        - Pressure consistency (reliable vs boom/bust pass rush)
        - Turnover momentum (luck-adjusted turnover impact)

        Args:
            f: Base features dictionary

        Returns:
            Dictionary of momentum features
        """
        features = {}

        # Form Intensity (home and away)
        # Formula: off_epa_per_play * (1 + off_success_rate) / 2
        for side in ["home", "away"]:
            off_epa = f.get(f"{side}_off_epa_per_play", 0.0)
            success_rate = f.get(f"{side}_off_success_rate", 0.45)

            intensity = off_epa * (1.0 + success_rate) / 2.0
            features[f"mom_{side}_form_intensity"] = float(intensity)

        # Pressure Consistency (home and away)
        # Formula: def_sack_rate * def_epa_consistency_score
        for side in ["home", "away"]:
            sack_rate = f.get(f"{side}_def_sack_rate", 0.065)
            consistency = f.get(f"{side}_def_epa_consistency_score", 0.5)

            pressure_consistency = sack_rate * consistency
            features[f"mom_{side}_pressure_consistency"] = float(pressure_consistency)

        # Turnover Momentum (home and away)
        # Formula: turnover_luck_last_3 * POINTS_PER_TURNOVER
        for side in ["home", "away"]:
            turnover_luck = f.get(f"{side}_turnover_luck_last_3", 0.0)

            momentum = turnover_luck * POINTS_PER_TURNOVER
            features[f"mom_{side}_turnover_momentum"] = float(momentum)

        # Additional momentum features (estimated from available data)
        for side in ["home", "away"]:
            # Red zone efficiency (proxy)
            off_epa = f.get(f"{side}_off_epa_per_play", 0.0)
            features[f"mom_{side}_rz_efficiency"] = float(off_epa * 0.55)  # Scaled proxy

            # Momentum direction (proxy from EPA trend)
            features[f"mom_{side}_momentum_direction"] = float(off_epa * 0.8)  # Proxy

        # Differential features
        features["mom_form_intensity_diff"] = (
            features["mom_home_form_intensity"] - features["mom_away_form_intensity"]
        )
        features["mom_pressure_consistency_diff"] = (
            features["mom_home_pressure_consistency"] - features["mom_away_pressure_consistency"]
        )
        features["mom_turnover_momentum_diff"] = (
            features["mom_home_turnover_momentum"] - features["mom_away_turnover_momentum"]
        )

        return features

    def _research_driven_features(self, f: dict[str, float]) -> dict[str, float]:
        """Compute research-driven features (19 total).

        Based on published NFL analytics research:
        - nfelo EPA weighting (offensive EPA 1.6x more predictive)
        - Coaching rationality (analytics-optimal decision rates)
        - Career year regression, rookie adjustments, etc.

        Args:
            f: Base features dictionary

        Returns:
            Dictionary of research-driven features
        """
        features = {}

        # nfelo EPA Weighting (home and away)
        # Formula: off_epa * 0.6 + def_epa_allowed * 0.4
        # (nfelo research found 1.6:1.0 ratio, normalized to 0.6:0.4)
        for side in ["home", "away"]:
            off_epa = f.get(f"{side}_off_epa_per_play", 0.0)
            def_epa = f.get(f"{side}_def_epa_allowed_per_play", 0.0)

            weighted_epa = off_epa * 0.6 + def_epa * 0.4
            features[f"res_{side}_nfelo_epa_weight"] = float(weighted_epa)

        # Coaching Rationality (home and away)
        # Formula: (fourth_down_go_rate - LEAGUE_AVG_4TH_DOWN) * off_success_rate
        for side in ["home", "away"]:
            fourth_down_rate = f.get(f"{side}_fourth_down_go_rate", LEAGUE_AVG_4TH_DOWN_GO_RATE)
            success_rate = f.get(f"{side}_off_success_rate", 0.45)

            rationality = (fourth_down_rate - LEAGUE_AVG_4TH_DOWN_GO_RATE) * success_rate
            features[f"res_{side}_coaching_rationality"] = float(rationality)

        # Additional research-driven features (estimated from available data).
        # NOTE: 6 of these 12 features (per side) are CONSTANT proxies
        # that provide no discriminative signal.  They are retained for
        # schema compatibility with trained models:
        #   - rookie_qb_adj (always 1.0), career_year_regression (1.0),
        #     injury_recovery (1.0), 2pt_aggressiveness (0.10),
        #     1st_down_pass_rate (0.58)
        # Only yac_over_expected varies (scaled from off EPA).
        for side in ["home", "away"]:
            # Rookie QB adjustment (proxy - assume veteran)
            features[f"res_{side}_rookie_qb_adj"] = 1.0

            # Career year regression (proxy - assume normal)
            features[f"res_{side}_career_year_regression"] = 1.0

            # Injury recovery factor (proxy - assume healthy)
            features[f"res_{side}_injury_recovery"] = 1.0

            # YAC over expected (proxy from offensive EPA)
            off_epa = f.get(f"{side}_off_epa_per_play", 0.0)
            features[f"res_{side}_yac_over_expected"] = float(off_epa * 2.0)  # Scaled proxy

            # Two-point conversion aggressiveness (proxy)
            features[f"res_{side}_2pt_aggressiveness"] = 0.10  # League average

            # First down pass rate (proxy)
            features[f"res_{side}_1st_down_pass_rate"] = 0.58  # League optimal

        # Differential features
        features["res_nfelo_epa_weight_diff"] = (
            features["res_home_nfelo_epa_weight"] - features["res_away_nfelo_epa_weight"]
        )
        features["res_coaching_rationality_diff"] = (
            features["res_home_coaching_rationality"] - features["res_away_coaching_rationality"]
        )
        features["res_yac_over_expected_diff"] = (
            features["res_home_yac_over_expected"] - features["res_away_yac_over_expected"]
        )

        return features


def _safe_get(d: dict[str, Any], key: str, default: float = 0.0) -> float:
    """Safely get a value from dict, returning default if missing or invalid.

    Args:
        d: Dictionary to query
        key: Key to retrieve
        default: Default value if key missing or invalid

    Returns:
        Value from dict or default
    """
    try:
        value = d.get(key, default)
        if value is None:
            return default
        return float(value)
    except (ValueError, TypeError):
        logger.warning(f"Invalid value for {key}, using default {default}")
        return default
