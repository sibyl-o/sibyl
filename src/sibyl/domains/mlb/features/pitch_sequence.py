"""Pitch sequence modeling using Markov chains for MLB.

Derives matchup-level features like pitcher predictability, pitch mix
entropy, and situational tendencies from pitch-by-pitch data.

The core idea: build a transition matrix from pitch sequences and measure
how predictable a pitcher's sequencing is.  A pitcher who always follows
a fastball with a slider is highly predictable (low transition entropy);
one who varies sequencing freely is less so (high entropy).

Features produced:
    transition_entropy       Avg Shannon entropy across transition matrix rows
    sequence_complexity      2^transition_entropy  (effective # of transitions)
    n_pitch_types_used       Distinct pitch types thrown
    primary_pitch_pct        Proportion of most-thrown pitch type
    ff_pct                   Fastball (FF) proportion
    platoon_diff_ff          |FF% vs LHB - FF% vs RHB|
    first_pitch_strike_pct   Fraction of first pitches in strike zone
    ahead_fastball_pct       FF% when pitcher is ahead in count
    behind_offspeed_pct      Non-FF% when pitcher is behind in count
    pitch_mix_entropy        Normalized Shannon entropy of pitch mix
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np
import pandas as pd
import structlog

logger = structlog.get_logger(__name__)

PITCH_TYPES: tuple[str, ...] = ("FF", "SL", "CH", "CU", "SI", "FC", "FS")

_FEATURE_NAMES: list[str] = [
    "transition_entropy",
    "sequence_complexity",
    "n_pitch_types_used",
    "primary_pitch_pct",
    "ff_pct",
    "platoon_diff_ff",
    "first_pitch_strike_pct",
    "ahead_fastball_pct",
    "behind_offspeed_pct",
    "pitch_mix_entropy",
]


@dataclass(frozen=True)
class PitchSequenceConfig:
    """Configuration for pitch sequence analysis."""

    n_pitch_types: int = 7
    markov_order: int = 2
    min_pitches: int = 50
    entropy_smoothing: float = 0.01


@dataclass
class PitchSequenceProfile:
    """Summary of a pitcher's sequencing profile."""

    pitcher_id: str
    n_pitches: int
    transition_entropy: float
    pitch_mix: dict[str, float] = field(default_factory=dict)
    situational_mix: dict[str, dict[str, float]] = field(default_factory=dict)
    platoon_split: dict[str, dict[str, float]] = field(default_factory=dict)
    sequence_complexity: float = 1.0


class PitchSequenceAnalyzer:
    """Analyse pitch sequences via Markov chain transition matrices.

    Given a DataFrame of pitches (with ``pitch_type``, ``pitcher_id``,
    ``stand``, ``balls``, ``strikes`` columns), this class computes:

    * An N x N transition probability matrix (row *i*, col *j* = P(next
      pitch is type *j* | current pitch is type *i*)).
    * Shannon entropy of each row, averaged to give overall *transition
      entropy*.
    * Pitch-mix proportions and situational breakdowns.
    """

    def __init__(self, config: PitchSequenceConfig | None = None) -> None:
        self._config = config or PitchSequenceConfig()

    # ------------------------------------------------------------------
    # Core Markov methods
    # ------------------------------------------------------------------

    def transition_matrix(
        self,
        pitch_types: list[str],
        order: int = 1,
    ) -> np.ndarray:
        """Build a row-normalised transition probability matrix.

        Args:
            pitch_types: Ordered list of pitch type codes.
            order: Markov order (1 = bigram, 2 = use last 2 pitches
                flattened into a state, etc.).  For simplicity the
                higher-order approach maps ``(t-order+1, ..., t)`` onto
                a single preceding state index; the matrix dimension
                grows as ``n_types ** order``.

        Returns:
            2-D numpy array of shape ``(n_states, n_types)`` with rows
            summing to 1.  Empty/degenerate input returns a 0x0 array.
        """
        types = [p for p in pitch_types if p in PITCH_TYPES]
        if len(types) < 2:
            return np.zeros((0, 0))

        type_to_idx = {t: i for i, t in enumerate(PITCH_TYPES)}
        n = len(PITCH_TYPES)

        if order < 1:
            order = 1

        n_states = n**order
        counts = np.zeros((n_states, n), dtype=np.float64)

        for i in range(order, len(types)):
            # Build the state index from the preceding ``order`` pitches.
            state_idx = 0
            valid = True
            for j in range(order):
                p = types[i - order + j]
                if p not in type_to_idx:
                    valid = False
                    break
                state_idx = state_idx * n + type_to_idx[p]
            if not valid:
                continue
            next_idx = type_to_idx.get(types[i])
            if next_idx is None:
                continue
            counts[state_idx, next_idx] += 1.0

        # Apply Laplace smoothing only to rows that were actually visited.
        visited = counts.sum(axis=1) > 0
        smoothing = self._config.entropy_smoothing
        counts[visited] += smoothing

        row_sums = counts.sum(axis=1, keepdims=True)
        # Avoid division by zero for states never visited.
        row_sums = np.where(row_sums == 0, 1.0, row_sums)
        matrix = counts / row_sums
        return matrix

    def sequence_entropy(self, matrix: np.ndarray) -> float:
        """Average Shannon entropy across visited transition matrix rows.

        Only rows with non-zero probability mass contribute (unvisited
        states are skipped).  Returns 0.0 for empty matrices.
        """
        if matrix.size == 0:
            return 0.0

        entropies: list[float] = []
        for row in matrix:
            s = row.sum()
            if s < 1e-12:
                continue
            # Skip unvisited rows (all entries effectively zero).
            if np.max(row) < 1e-12:
                continue
            probs = row / s
            h = -float(np.sum(probs * np.log2(probs + 1e-15)))
            entropies.append(h)

        if not entropies:
            return 0.0
        return float(np.mean(entropies))

    # ------------------------------------------------------------------
    # High-level analysis
    # ------------------------------------------------------------------

    def analyze(
        self,
        pitches: pd.DataFrame,
        pitcher_id: str,
    ) -> PitchSequenceProfile:
        """Build a full :class:`PitchSequenceProfile` for a pitcher.

        Args:
            pitches: DataFrame with at least ``pitch_type`` and
                ``pitcher_id`` columns.  Optional: ``stand``, ``balls``,
                ``strikes``.
            pitcher_id: Filter pitches to this pitcher.

        Returns:
            A populated :class:`PitchSequenceProfile`.  If the pitcher
            has fewer than ``min_pitches``, the profile is returned with
            zero entropy / empty dicts.
        """
        empty = PitchSequenceProfile(
            pitcher_id=pitcher_id,
            n_pitches=0,
            transition_entropy=0.0,
        )

        if pitches is None or pitches.empty:
            return empty

        pdf = pitches[pitches["pitcher_id"] == pitcher_id]
        if len(pdf) < self._config.min_pitches:
            return empty

        types_list: list[str] = pdf["pitch_type"].dropna().tolist()
        known = [t for t in types_list if t in PITCH_TYPES]

        mat = self.transition_matrix(known, order=self._config.markov_order)
        entropy = self.sequence_entropy(mat)
        complexity = 2.0**entropy

        mix = self._pitch_mix(known)
        sit = self._situational_breakdown(pdf)
        platoon = self._platoon_breakdown(pdf)

        return PitchSequenceProfile(
            pitcher_id=pitcher_id,
            n_pitches=len(pdf),
            transition_entropy=entropy,
            pitch_mix=mix,
            situational_mix=sit,
            platoon_split=platoon,
            sequence_complexity=complexity,
        )

    def extract_features(
        self,
        pitches: pd.DataFrame,
        pitcher_id: str,
    ) -> dict[str, float]:
        """Extract a flat feature dict for ML consumption.

        Returns ~10 numeric features.  If insufficient data, all values
        are ``NaN``.
        """
        nan = float("nan")
        empty: dict[str, float] = {k: nan for k in _FEATURE_NAMES}

        if pitches is None or pitches.empty:
            return empty

        pdf = pitches[pitches["pitcher_id"] == pitcher_id]
        if len(pdf) < self._config.min_pitches:
            return empty

        types_list: list[str] = pdf["pitch_type"].dropna().tolist()
        known = [t for t in types_list if t in PITCH_TYPES]
        if not known:
            return empty

        mat = self.transition_matrix(known, order=self._config.markov_order)
        entropy = self.sequence_entropy(mat)
        complexity = 2.0**entropy

        mix = self._pitch_mix(known)
        unique_types = len(mix)
        primary_pct = max(mix.values()) if mix else nan
        ff_pct = mix.get("FF", 0.0)

        platoon = self._platoon_breakdown(pdf)
        l_ff = platoon.get("L", {}).get("FF", 0.0)
        r_ff = platoon.get("R", {}).get("FF", 0.0)
        platoon_diff = abs(l_ff - r_ff) if platoon else nan

        first_strike = self._first_pitch_strike_pct(pdf)

        ahead_ff = self._ahead_fastball_pct(pdf)
        behind_os = self._behind_offspeed_pct(pdf)

        mix_entropy = self._normalized_mix_entropy(known)

        return {
            "transition_entropy": entropy,
            "sequence_complexity": complexity,
            "n_pitch_types_used": float(unique_types),
            "primary_pitch_pct": primary_pct,
            "ff_pct": ff_pct,
            "platoon_diff_ff": platoon_diff,
            "first_pitch_strike_pct": first_strike,
            "ahead_fastball_pct": ahead_ff,
            "behind_offspeed_pct": behind_os,
            "pitch_mix_entropy": mix_entropy,
        }

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _pitch_mix(types: list[str]) -> dict[str, float]:
        """Compute proportion of each pitch type."""
        if not types:
            return {}
        total = len(types)
        counts: dict[str, int] = {}
        for t in types:
            counts[t] = counts.get(t, 0) + 1
        return {t: c / total for t, c in sorted(counts.items())}

    def _situational_breakdown(
        self,
        pdf: pd.DataFrame,
    ) -> dict[str, dict[str, float]]:
        """Pitch mix grouped by count (balls-strikes)."""
        result: dict[str, dict[str, float]] = {}
        if "balls" not in pdf.columns or "strikes" not in pdf.columns:
            return result

        for (b, s), group in pdf.groupby(["balls", "strikes"]):
            count_key = f"{int(b)}-{int(s)}"
            types = [t for t in group["pitch_type"].dropna().tolist() if t in PITCH_TYPES]
            if types:
                result[count_key] = self._pitch_mix(types)
        return result

    def _platoon_breakdown(
        self,
        pdf: pd.DataFrame,
    ) -> dict[str, dict[str, float]]:
        """Pitch mix split by batter handedness (L/R)."""
        result: dict[str, dict[str, float]] = {}
        if "stand" not in pdf.columns:
            return result

        for side, group in pdf.groupby("stand"):
            types = [t for t in group["pitch_type"].dropna().tolist() if t in PITCH_TYPES]
            if types:
                result[str(side)] = self._pitch_mix(types)
        return result

    @staticmethod
    def _first_pitch_strike_pct(pdf: pd.DataFrame) -> float:
        """Fraction of 0-0 pitches that are strikes.

        If ``strikes`` / ``balls`` columns are unavailable we return NaN.
        A pitch at 0-0 count is a first pitch; we consider it a "strike"
        if the next pitch in the at-bat has strikes==1 (i.e., the count
        advanced).  As a simpler proxy when sequence info is unavailable,
        we just measure proportion of pitches at 0-0 count that are FF
        (first-pitch fastball rate), which correlates strongly with
        first-pitch strike tendency.
        """
        if "balls" not in pdf.columns or "strikes" not in pdf.columns:
            return float("nan")

        first = pdf[(pdf["balls"] == 0) & (pdf["strikes"] == 0)]
        if first.empty:
            return float("nan")

        # Use pitch_type as proxy: fastball on first pitch strongly
        # correlates with strike-throwing intent.
        known = first["pitch_type"].dropna()
        if known.empty:
            return float("nan")

        strikes = known.isin(["FF", "SI", "FC", "FS"])
        return float(strikes.sum() / len(known))

    @staticmethod
    def _ahead_fastball_pct(pdf: pd.DataFrame) -> float:
        """FF% when pitcher is ahead (strikes > balls)."""
        if "balls" not in pdf.columns or "strikes" not in pdf.columns:
            return float("nan")

        ahead = pdf[pdf["strikes"] > pdf["balls"]]
        types = [t for t in ahead["pitch_type"].dropna().tolist() if t in PITCH_TYPES]
        if not types:
            return float("nan")
        return sum(1 for t in types if t == "FF") / len(types)

    @staticmethod
    def _behind_offspeed_pct(pdf: pd.DataFrame) -> float:
        """Non-FF% when pitcher is behind (balls > strikes)."""
        if "balls" not in pdf.columns or "strikes" not in pdf.columns:
            return float("nan")

        behind = pdf[pdf["balls"] > pdf["strikes"]]
        types = [t for t in behind["pitch_type"].dropna().tolist() if t in PITCH_TYPES]
        if not types:
            return float("nan")
        return sum(1 for t in types if t != "FF") / len(types)

    @staticmethod
    def _normalized_mix_entropy(types: list[str]) -> float:
        """Normalised Shannon entropy of pitch mix in [0, 1]."""
        if not types:
            return 0.0
        unique, counts = np.unique(types, return_counts=True)
        n_types = len(unique)
        if n_types <= 1:
            return 0.0
        probs = counts / counts.sum()
        raw = float(-np.sum(probs * np.log(probs)))
        max_h = math.log(n_types)
        return raw / max_h if max_h > 0 else 0.0
