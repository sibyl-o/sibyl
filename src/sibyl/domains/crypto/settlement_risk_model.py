"""Settlement risk quantification for prediction market contracts.

Extends the SettlementRuleEngine with quantitative risk metrics:

1. **Proximity risk** — How close the underlying price is to the
   contract's strike.  Contracts near the strike have maximum
   settlement uncertainty (essentially a coin flip).

2. **Oracle basis risk** — The risk that the settlement oracle
   (e.g., CoinMarketCap) disagrees with real-time exchange prices.
   Higher for illiquid assets or during volatile periods.

3. **Timing risk** — Risk from the narrow observation window.
   During the 1-hour Kalshi observation window, brief price spikes
   can flip settlement outcomes.

4. **Convergence uncertainty** — Estimated uncertainty in the
   terminal value based on current volatility and time remaining.

These risks combine into a composite ``settlement_risk_score`` in
[0, 1] that can be used to:
- Reduce position sizes near settlement for at-risk contracts
- Adjust edge calculations for settlement uncertainty
- Gate the settlement_edge_boost from SettlementRuleEngine

Usage::

    model = SettlementRiskModel(SettlementRiskConfig())
    risk = model.compute_risk(
        hours_to_settlement=2.0,
        current_price=48,
        strike_price=50,
        volatility=0.5,
    )
    if risk.settlement_risk_score > 0.7:
        # High risk: reduce position size
        ...

References:
    Ottaviani, M. & Sørensen, P. (2007). "Outcome manipulation in
    corporate prediction markets." Journal of the European Economic
    Association, 5(2-3), 554-563.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass
class SettlementRiskConfig:
    """Configuration for settlement risk model.

    Attributes:
        proximity_bandwidth: Cents around the strike within which
            proximity risk is elevated.  Outside this band,
            proximity risk drops to near zero.
        oracle_basis_bps: Estimated oracle basis risk in basis points.
            Higher for less liquid assets.
        observation_window_hours: Length of the settlement observation
            window.  Kalshi uses 1 hour for crypto.
        vol_scaling: How much to weight volatility in the timing risk
            calculation.  Higher = more conservative.
    """

    proximity_bandwidth: float = 10.0  # cents
    oracle_basis_bps: float = 50.0  # 50 bps typical oracle deviation
    observation_window_hours: float = 1.0  # Kalshi observation window
    vol_scaling: float = 1.0

    def __post_init__(self) -> None:
        if self.proximity_bandwidth <= 0:
            raise ValueError(
                f"proximity_bandwidth must be > 0, got {self.proximity_bandwidth}",
            )
        if self.oracle_basis_bps < 0:
            raise ValueError(
                f"oracle_basis_bps must be >= 0, got {self.oracle_basis_bps}",
            )
        if self.observation_window_hours <= 0:
            raise ValueError(
                f"observation_window_hours must be > 0, got {self.observation_window_hours}",
            )


@dataclass(frozen=True, slots=True)
class SettlementRisk:
    """Quantified settlement risk for a contract.

    Attributes:
        proximity_risk: Risk from price being near the strike [0, 1].
            1.0 = exactly at strike, 0.0 = far from strike.
        oracle_basis_risk: Risk from oracle price disagreement [0, 1].
            Based on estimated basis in bps and volatility.
        timing_risk: Risk from narrow observation window [0, 1].
            Higher when volatility is high relative to time remaining.
        convergence_uncertainty: Estimated probability that the contract
            could flip outcome given current vol and time [0, 1].
        settlement_risk_score: Composite risk score [0, 1].
            Weighted combination of all component risks.
    """

    proximity_risk: float
    oracle_basis_risk: float
    timing_risk: float
    convergence_uncertainty: float
    settlement_risk_score: float


class SettlementRiskModel:
    """Quantify settlement risk for prediction market contracts.

    Stateless: all inputs are passed per call.
    """

    def __init__(
        self,
        config: SettlementRiskConfig | None = None,
    ) -> None:
        self._config = config or SettlementRiskConfig()

    @property
    def config(self) -> SettlementRiskConfig:
        return self._config

    def compute_risk(
        self,
        hours_to_settlement: float,
        current_price: float,
        strike_price: float,
        volatility: float,
    ) -> SettlementRisk:
        """Compute settlement risk for a contract.

        Args:
            hours_to_settlement: Hours until settlement (positive).
            current_price: Current underlying asset price (in same
                units as strike_price, e.g., USD).
            strike_price: Contract strike price.
            volatility: Annualized volatility of the underlying asset
                (as a fraction, e.g., 0.5 = 50%).

        Returns:
            SettlementRisk with component and composite scores.
        """
        # 1. Proximity risk: Gaussian kernel centered at strike
        proximity = self._proximity_risk(current_price, strike_price)

        # 2. Oracle basis risk: basis deviation relative to distance from strike
        oracle = self._oracle_basis_risk(
            current_price,
            strike_price,
            volatility,
        )

        # 3. Timing risk: vol during observation window
        timing = self._timing_risk(volatility, hours_to_settlement)

        # 4. Convergence uncertainty: could the contract flip?
        convergence = self._convergence_uncertainty(
            current_price,
            strike_price,
            volatility,
            hours_to_settlement,
        )

        # Composite: weighted average (proximity dominates)
        composite = 0.40 * proximity + 0.15 * oracle + 0.15 * timing + 0.30 * convergence
        composite = max(0.0, min(1.0, composite))

        return SettlementRisk(
            proximity_risk=proximity,
            oracle_basis_risk=oracle,
            timing_risk=timing,
            convergence_uncertainty=convergence,
            settlement_risk_score=composite,
        )

    def feature_names(self) -> list[str]:
        """Return feature names for ML consumption."""
        return [
            "settlement_proximity_risk",
            "settlement_oracle_risk",
            "settlement_timing_risk",
            "settlement_convergence_uncertainty",
            "settlement_risk_score",
        ]

    def features_as_dict(self, risk: SettlementRisk) -> dict[str, float]:
        """Convert SettlementRisk to a flat dict for ML features."""
        return {
            "settlement_proximity_risk": risk.proximity_risk,
            "settlement_oracle_risk": risk.oracle_basis_risk,
            "settlement_timing_risk": risk.timing_risk,
            "settlement_convergence_uncertainty": risk.convergence_uncertainty,
            "settlement_risk_score": risk.settlement_risk_score,
        }

    def _proximity_risk(
        self,
        current_price: float,
        strike_price: float,
    ) -> float:
        """Gaussian kernel: risk peaks at strike, decays with distance."""
        distance = abs(current_price - strike_price)
        bandwidth = self._config.proximity_bandwidth
        # Gaussian: exp(-0.5 * (d/bw)^2)
        return math.exp(-0.5 * (distance / bandwidth) ** 2)

    def _oracle_basis_risk(
        self,
        current_price: float,
        strike_price: float,
        volatility: float,
    ) -> float:
        """Risk from oracle price disagreement.

        The oracle (e.g., CoinMarketCap) may quote a different price
        than the exchange.  This matters most when the price is near
        the strike and volatility is high (wider basis range).
        """
        basis_fraction = self._config.oracle_basis_bps / 10_000.0
        # Estimated oracle deviation in price units
        oracle_dev = current_price * basis_fraction * (1.0 + volatility)

        distance = abs(current_price - strike_price)
        if distance <= 0:
            return 1.0

        # Risk = oracle deviation / distance from strike
        # If oracle deviation is larger than distance, high risk
        ratio = oracle_dev / distance
        return max(0.0, min(1.0, ratio))

    def _timing_risk(
        self,
        volatility: float,
        hours_to_settlement: float,
    ) -> float:
        """Risk from price movement during observation window.

        Higher volatility + smaller time to settlement = higher risk
        that a brief spike during the observation window flips the
        outcome.
        """
        window_hours = self._config.observation_window_hours
        vol_scaling = self._config.vol_scaling

        # Annualized vol → hourly vol: vol * sqrt(window / 8760)
        hourly_vol = volatility * math.sqrt(window_hours / 8760.0)

        # Scale by proximity to settlement
        if hours_to_settlement <= 0:
            time_scale = 1.0
        elif hours_to_settlement <= window_hours:
            time_scale = 1.0  # already in observation window
        else:
            # Decay with distance from settlement
            time_scale = window_hours / hours_to_settlement

        risk = hourly_vol * vol_scaling * time_scale * 10.0  # normalize
        return max(0.0, min(1.0, risk))

    def _convergence_uncertainty(
        self,
        current_price: float,
        strike_price: float,
        volatility: float,
        hours_to_settlement: float,
    ) -> float:
        """Probability that the contract could flip settlement outcome.

        Uses a simple normal CDF approximation: given current distance
        from strike and expected price movement over remaining time,
        what's the probability of crossing the strike?
        """
        distance = abs(current_price - strike_price)

        if hours_to_settlement <= 0:
            # At settlement: flip if very close to strike
            return 1.0 if distance < 1.0 else 0.0

        # Expected price movement over remaining time
        # σ_remaining = vol_annual * sqrt(hours / 8760)
        sigma_remaining = (
            volatility
            * current_price
            * math.sqrt(
                hours_to_settlement / 8760.0,
            )
        )

        if sigma_remaining <= 0:
            return 0.0

        # Probability of crossing strike ≈ 2 * Φ(-|d|/σ)
        # Using complementary error function
        z = distance / sigma_remaining
        # erfc(z/sqrt(2)) gives 2 * Phi(-z)
        flip_prob = math.erfc(z / math.sqrt(2.0))

        return max(0.0, min(1.0, flip_prob))
