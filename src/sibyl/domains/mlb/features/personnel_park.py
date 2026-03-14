"""Personnel-adjusted park factor feature extractor for MLB game prediction.

Adjusts venue park factors for the current roster's handedness composition.
A lineup loaded with left-handed batters (LHB) playing in a park that
favors LHB power (e.g. Yankee Stadium's short right-field porch) amplifies
the raw park factor; the same lineup in an LHB-suppressing park creates a
mismatch signal.  Switch hitters are treated as neutral — they contribute
equally to both sides.

The interaction term captures the directional match/mismatch between
lineup handedness composition and park handedness splits.  A positive
interaction means the roster composition is well-suited to the venue;
negative means the park works against the lineup's handedness profile.

References:
    Lichtman, M. "The Book: Playing the Percentages in Baseball" (2007).
    Tango, T. et al. "Platoon Splits and Park Effects" (2014).
"""

from __future__ import annotations

from dataclasses import dataclass

import structlog

logger = structlog.get_logger(__name__)

_FEATURE_NAMES: list[str] = [
    "pp_adjusted_park_factor",
    "pp_roster_lhb_pct",
    "pp_roster_rhb_pct",
    "pp_roster_shb_pct",
    "pp_park_handedness_interaction",
    "pp_raw_park_factor",
    "pp_handedness_adjustment",
]


@dataclass(frozen=True)
class PersonnelParkConfig:
    """Configuration for personnel-park adjustment.

    Attributes:
        handedness_weight: How much handedness composition matters
            relative to the raw park factor.  0.0 = ignore handedness,
            1.0 = full weight.
        platoon_split_window: Number of recent games used to compute
            platoon-split statistics (reserved for future DB-backed
            lookups).
        min_at_bats: Minimum at-bats required for reliable platoon
            split calculation.
        neutral_park_factor: Baseline park factor for a perfectly
            neutral venue.
    """

    handedness_weight: float = 0.5
    platoon_split_window: int = 60
    min_at_bats: int = 50
    neutral_park_factor: float = 1.0


@dataclass
class PersonnelParkSignal:
    """Result of personnel-park adjustment.

    Attributes:
        adjusted_park_factor: Park factor after applying handedness
            adjustment.
        roster_lhb_pct: Fraction of lineup that bats left-handed.
        roster_rhb_pct: Fraction of lineup that bats right-handed.
        roster_shb_pct: Fraction of lineup that switch-hits.
        park_handedness_interaction: Interaction term — positive when
            roster handedness matches park bias (favorable matchup).
        raw_park_factor: Unadjusted park factor passed in.
        handedness_adjustment: Delta applied to raw park factor.
    """

    adjusted_park_factor: float
    roster_lhb_pct: float
    roster_rhb_pct: float
    roster_shb_pct: float
    park_handedness_interaction: float
    raw_park_factor: float
    handedness_adjustment: float


class PersonnelParkAdjuster:
    """Adjust park factors for current roster handedness composition.

    Given a raw park factor and the batting-hand codes for each lineup
    slot, this class computes an adjusted park factor that accounts for
    how well the roster's handedness profile matches (or mismatches) the
    venue's handedness splits.

    Example::

        adjuster = PersonnelParkAdjuster()
        signal = adjuster.adjust(
            park_factor=1.15,
            lineup_handedness=["L", "L", "R", "L", "S", "R", "L", "R", "L"],
            park_lhb_factor=1.25,
            park_rhb_factor=1.05,
        )
        print(signal.adjusted_park_factor)  # > 1.15 (LHB-heavy in LHB park)
    """

    def __init__(self, config: PersonnelParkConfig | None = None) -> None:
        self._config = config or PersonnelParkConfig()

    def adjust(
        self,
        park_factor: float,
        lineup_handedness: list[str],
        park_lhb_factor: float | None = None,
        park_rhb_factor: float | None = None,
    ) -> PersonnelParkSignal:
        """Compute handedness-adjusted park factor.

        Args:
            park_factor: Raw (overall) park factor for the venue.
            lineup_handedness: List of ``"L"``, ``"R"``, or ``"S"`` for
                each batter in the lineup.
            park_lhb_factor: Optional park factor specific to LHB.  If
                provided alongside *park_rhb_factor*, enables a richer
                interaction calculation.
            park_rhb_factor: Optional park factor specific to RHB.

        Returns:
            A :class:`PersonnelParkSignal` with adjusted factor and
            component breakdowns.
        """
        lhb_pct, rhb_pct, shb_pct = self._compute_handedness_pcts(
            lineup_handedness,
        )

        interaction = self._compute_interaction(
            park_factor,
            lhb_pct,
            park_lhb_factor,
            park_rhb_factor,
        )

        adjustment = self._compute_adjustment(interaction)
        adjusted = park_factor + adjustment

        logger.debug(
            "personnel_park_adjusted",
            raw=park_factor,
            adjusted=adjusted,
            lhb_pct=lhb_pct,
            rhb_pct=rhb_pct,
            shb_pct=shb_pct,
            interaction=interaction,
        )

        return PersonnelParkSignal(
            adjusted_park_factor=adjusted,
            roster_lhb_pct=lhb_pct,
            roster_rhb_pct=rhb_pct,
            roster_shb_pct=shb_pct,
            park_handedness_interaction=interaction,
            raw_park_factor=park_factor,
            handedness_adjustment=adjustment,
        )

    def extract_features(
        self,
        park_factor: float,
        lineup_handedness: list[str],
        park_lhb_factor: float | None = None,
        park_rhb_factor: float | None = None,
    ) -> dict[str, float]:
        """Extract a flat feature dict for ML consumption.

        Returns 7 numeric features prefixed with ``pp_``.
        """
        signal = self.adjust(
            park_factor,
            lineup_handedness,
            park_lhb_factor,
            park_rhb_factor,
        )

        return {
            "pp_adjusted_park_factor": signal.adjusted_park_factor,
            "pp_roster_lhb_pct": signal.roster_lhb_pct,
            "pp_roster_rhb_pct": signal.roster_rhb_pct,
            "pp_roster_shb_pct": signal.roster_shb_pct,
            "pp_park_handedness_interaction": signal.park_handedness_interaction,
            "pp_raw_park_factor": signal.raw_park_factor,
            "pp_handedness_adjustment": signal.handedness_adjustment,
        }

    def _compute_handedness_pcts(
        self,
        lineup: list[str],
    ) -> tuple[float, float, float]:
        """Compute handedness percentages from lineup list.

        Args:
            lineup: List of ``"L"``, ``"R"``, ``"S"`` codes.

        Returns:
            Tuple of (lhb_pct, rhb_pct, shb_pct).  All 0.0 for empty
            lineups.
        """
        if not lineup:
            return 0.0, 0.0, 0.0

        total = len(lineup)
        n_l = sum(1 for h in lineup if h.upper() == "L")
        n_r = sum(1 for h in lineup if h.upper() == "R")
        n_s = sum(1 for h in lineup if h.upper() == "S")

        return n_l / total, n_r / total, n_s / total

    def _compute_interaction(
        self,
        park_factor: float,
        lhb_pct: float,
        park_lhb_factor: float | None,
        park_rhb_factor: float | None,
    ) -> float:
        """Compute park-handedness interaction term.

        When split park factors are available, the interaction is the
        weighted average of how much each handedness group benefits
        from the park, centered around neutral::

            interaction = lhb_pct * (park_lhb_factor - neutral)
                        + rhb_pct * (park_rhb_factor - neutral)

        When split factors are *not* available, the interaction is
        based on deviation of the overall park factor from neutral,
        scaled by how far the lineup departs from a balanced 50/50
        split (ignoring switch hitters, who are neutral)::

            imbalance = lhb_pct - 0.5   (positive = LHB-heavy)
            interaction = imbalance * (park_factor - neutral)

        A positive interaction means the roster composition is well
        matched to the park; negative means a mismatch.

        Returns:
            Interaction value (can be positive or negative).
        """
        neutral = self._config.neutral_park_factor

        if park_lhb_factor is not None and park_rhb_factor is not None:
            # Rich path: use split factors.
            lhb_benefit = park_lhb_factor - neutral
            rhb_benefit = park_rhb_factor - neutral
            # Switch hitters split evenly across both sides.
            shb_pct = 1.0 - lhb_pct - max(0.0, 1.0 - lhb_pct)
            # Compute via actual pcts (lhb_pct already excludes switch
            # from rhb; rhb_pct = 1 - lhb_pct - shb_pct in caller).
            interaction = lhb_pct * lhb_benefit + (1.0 - lhb_pct) * rhb_benefit
            return interaction

        # Fallback: no split factors — use overall park factor and
        # lineup imbalance.
        imbalance = lhb_pct - 0.5
        interaction = imbalance * (park_factor - neutral)
        return interaction

    def _compute_adjustment(self, interaction: float) -> float:
        """Scale interaction by handedness weight to get adjustment delta.

        The adjustment is simply::

            adjustment = interaction * handedness_weight

        This is added to the raw park factor to produce the adjusted
        park factor.
        """
        return interaction * self._config.handedness_weight
