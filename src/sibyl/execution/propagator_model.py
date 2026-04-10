"""Bouchaud propagator (transient impact) model for market impact estimation.

Implements the power-law transient impact model from Bouchaud et al.:

    G(v, t) = eta * v^delta * t^(-gamma)

where *v* is order size as a fraction of average daily volume (ADV), *t* is
time since order placement (seconds), and *gamma* controls the temporal decay.

The model parameters can be calibrated from historical shortfall data using
OLS on the log-log transform:

    log(impact) = log(eta) + delta * log(v) - gamma * log(t)

Usage::

    from sibyl.execution.propagator_model import (
        PropagatorConfig,
        PropagatorCostModel,
        PropagatorModel,
    )

    model = PropagatorModel(PropagatorConfig())
    bps = model.predict_impact_bps(order_size_frac=0.01, time_horizon_seconds=60)

    # Wrap in a cost model for execution
    cost_model = PropagatorCostModel(propagator=model)
"""

from __future__ import annotations

import json
import logging
import math
from dataclasses import asdict, dataclass, field
from pathlib import Path

import numpy as np

from sibyl.execution.trade_executor import DynamicCostModel
from sibyl.markets.base import OrderBook, Side
from sibyl.monitoring.implementation_shortfall import FillRecord, ShortfallResult

logger = logging.getLogger(__name__)

# Reasonable bounds for predicted impact (bps).
_MIN_IMPACT_BPS = 0.0
_MAX_IMPACT_BPS = 1000.0


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass
class PropagatorConfig:
    """Parameters for the Bouchaud propagator impact model."""

    eta: float = 1.0  # Impact coefficient (scaling factor)
    delta: float = 0.5  # Size exponent (concavity of volume impact)
    gamma: float = 0.5  # Decay exponent (transient impact decay rate)
    min_calibration_fills: int = 20  # Minimum fills to run calibration
    recalibrate_interval: int = 100  # Re-calibrate every N fills


# ---------------------------------------------------------------------------
# PropagatorModel
# ---------------------------------------------------------------------------


class PropagatorModel:
    """Bouchaud transient impact model.

    Predicts market impact in basis points as a function of order size
    (fraction of ADV) and time horizon (seconds):

        impact_bps = eta * v^delta * t^(-gamma)

    Parameters are calibrated from historical implementation shortfall
    data via log-log OLS regression.
    """

    def __init__(self, config: PropagatorConfig | None = None) -> None:
        self._config = config or PropagatorConfig()
        self._eta = self._config.eta
        self._delta = self._config.delta
        self._gamma = self._config.gamma
        self._calibrated = False
        self._fills_since_calibration = 0

    # ---- prediction --------------------------------------------------------

    def predict_impact_bps(
        self,
        order_size_frac: float,
        time_horizon_seconds: float = 60.0,
    ) -> float:
        """Predict expected market impact in basis points.

        Args:
            order_size_frac: Order size as a fraction of ADV (e.g. 0.01 = 1%).
            time_horizon_seconds: Time horizon for impact estimation.

        Returns:
            Predicted impact in bps, clamped to [0, 1000].
        """
        if order_size_frac <= 0.0 or time_horizon_seconds <= 0.0:
            return 0.0

        # G(v, t) = eta * v^delta * t^(-gamma)
        impact = (
            self._eta * (order_size_frac**self._delta) * (time_horizon_seconds ** (-self._gamma))
        )

        return float(max(_MIN_IMPACT_BPS, min(_MAX_IMPACT_BPS, impact)))

    # ---- calibration -------------------------------------------------------

    def calibrate(
        self,
        shortfall_history: list[ShortfallResult],
        fills: list[FillRecord],
    ) -> None:
        """Calibrate model parameters from historical shortfall data.

        Uses OLS on the log-log transform:

            log(impact) = log(eta) + delta * log(v) + (-gamma) * log(t)

        Only positive impact values with positive delay and quantity are
        used.  If fewer than ``min_calibration_fills`` valid data points
        are available, the model keeps its current parameters.

        Args:
            shortfall_history: Implementation shortfall decomposition results.
            fills: Corresponding fill records (used for order size proxy).
        """
        if len(shortfall_history) < self._config.min_calibration_fills:
            logger.debug(
                "Propagator calibration skipped: %d fills < %d minimum",
                len(shortfall_history),
                self._config.min_calibration_fills,
            )
            return

        # Build parallel arrays for the log-log regression.
        # We need: positive impact_bps, positive delay_seconds, positive quantity.
        log_impacts: list[float] = []
        log_sizes: list[float] = []
        log_times: list[float] = []

        # Build a lookup from (contract_id, side) -> FillRecord for matching.
        fill_map: dict[tuple[str, str], FillRecord] = {}
        for f in fills:
            fill_map[(f.contract_id, f.side)] = f

        for sr in shortfall_history:
            if sr.impact_bps <= 0.0 or sr.delay_seconds <= 0.0:
                continue

            fill = fill_map.get((sr.contract_id, sr.side))
            if fill is None or fill.quantity <= 0:
                continue

            # Use quantity as a proxy for order size fraction.
            # In prediction markets the ADV isn't always known, so we use
            # raw quantity and let eta absorb the scale.  For equities,
            # ADV-normalized size (fill.quantity / ADV) would give better
            # cross-asset comparability, but requires ADV data that is
            # not available in the fill record.
            v = float(fill.quantity)

            log_impacts.append(math.log(sr.impact_bps))
            log_sizes.append(math.log(v))
            log_times.append(math.log(sr.delay_seconds))

        n = len(log_impacts)
        if n < self._config.min_calibration_fills:
            logger.debug(
                "Propagator calibration skipped: %d valid points < %d minimum",
                n,
                self._config.min_calibration_fills,
            )
            return

        # OLS: log(impact) = beta0 + beta1 * log(v) + beta2 * log(t)
        # where beta0 = log(eta), beta1 = delta, beta2 = -gamma
        y = np.array(log_impacts)
        X = np.column_stack(
            [
                np.ones(n),
                np.array(log_sizes),
                np.array(log_times),
            ]
        )

        # Use numpy lstsq for robust OLS
        result, _, _, _ = np.linalg.lstsq(X, y, rcond=None)
        log_eta, delta, neg_gamma = result[0], result[1], result[2]

        new_eta = math.exp(log_eta)
        new_delta = delta
        new_gamma = -neg_gamma  # gamma = -beta2

        # Sanity checks: reject degenerate fits
        if new_eta <= 0 or not math.isfinite(new_eta):
            logger.warning("Propagator calibration rejected: eta=%.4f", new_eta)
            return
        if not math.isfinite(new_delta) or not math.isfinite(new_gamma):
            logger.warning(
                "Propagator calibration rejected: delta=%.4f, gamma=%.4f",
                new_delta,
                new_gamma,
            )
            return

        self._eta = new_eta
        self._delta = new_delta
        self._gamma = new_gamma
        self._calibrated = True
        self._fills_since_calibration = 0

        logger.info(
            "Propagator calibrated: eta=%.4f, delta=%.4f, gamma=%.4f (n=%d)",
            self._eta,
            self._delta,
            self._gamma,
            n,
        )

    @property
    def is_calibrated(self) -> bool:
        """Whether the model has been calibrated from data."""
        return self._calibrated

    @property
    def params(self) -> dict[str, float]:
        """Current model parameters."""
        return {
            "eta": self._eta,
            "delta": self._delta,
            "gamma": self._gamma,
        }

    # ---- persistence -------------------------------------------------------

    def save(self, path: str | Path) -> None:
        """Save model parameters to JSON."""
        data = {
            "eta": self._eta,
            "delta": self._delta,
            "gamma": self._gamma,
            "calibrated": self._calibrated,
            "fills_since_calibration": self._fills_since_calibration,
            "config": asdict(self._config),
        }
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(data, indent=2))

    @classmethod
    def load(cls, path: str | Path) -> PropagatorModel:
        """Load model parameters from JSON."""
        p = Path(path)
        raw = json.loads(p.read_text())

        config_data = raw.get("config", {})
        config = PropagatorConfig(**config_data)
        model = cls(config)
        model._eta = raw["eta"]
        model._delta = raw["delta"]
        model._gamma = raw["gamma"]
        model._calibrated = raw.get("calibrated", False)
        model._fills_since_calibration = raw.get("fills_since_calibration", 0)
        return model


# ---------------------------------------------------------------------------
# PropagatorCostModel
# ---------------------------------------------------------------------------


@dataclass
class PropagatorCostModel(DynamicCostModel):
    """Dynamic cost model extended with Bouchaud propagator impact.

    Uses the propagator model for slippage estimation when calibrated,
    falling back to the parent :class:`DynamicCostModel` orderbook-based
    linear model when propagator data is insufficient.
    """

    propagator: PropagatorModel = field(default_factory=PropagatorModel)

    def estimate_slippage(
        self,
        orderbook: OrderBook,
        side: Side,
        quantity: int,
    ) -> int:
        """Estimate slippage using propagator model when calibrated.

        Falls back to :meth:`DynamicCostModel.estimate_slippage` when
        the propagator has not been calibrated from data.
        """
        if not self.propagator.is_calibrated:
            return super().estimate_slippage(orderbook, side, quantity)

        # Use propagator prediction: convert from BPS to cents.
        # order_size_frac is approximated as quantity / near-side depth.
        near_depth = self._get_near_depth(orderbook, side)
        if near_depth <= 0:
            return super().estimate_slippage(orderbook, side, quantity)

        order_size_frac = quantity / near_depth
        impact_bps = self.propagator.predict_impact_bps(
            order_size_frac=order_size_frac,
            time_horizon_seconds=60.0,
        )

        # Convert BPS to cents: for a price around mid, 1 bps = mid/10000.
        mid = self._get_mid_price(orderbook)
        if mid <= 0:
            return super().estimate_slippage(orderbook, side, quantity)

        slippage_cents = max(1, round(impact_bps * mid / 10_000))
        return slippage_cents

    def per_side_cost_with_propagator(
        self,
        price_cents: int,
        order_size_frac: float,
        time_horizon_seconds: float = 60.0,
    ) -> int:
        """Per-side cost using propagator impact directly.

        Useful when you have the order size fraction and don't need
        orderbook-based depth estimation.

        Args:
            price_cents: Contract price in cents.
            order_size_frac: Order size as a fraction of ADV.
            time_horizon_seconds: Time horizon for impact estimation.

        Returns:
            Total per-side cost in cents (propagator slippage + fees).
        """
        impact_bps = self.propagator.predict_impact_bps(
            order_size_frac=order_size_frac,
            time_horizon_seconds=time_horizon_seconds,
        )
        slippage_cents = max(1, round(impact_bps * price_cents / 10_000))
        pct_fee = round(price_cents * self.exchange_fee_pct)
        return slippage_cents + self.exchange_fee_cents + pct_fee

    # ---- helpers -----------------------------------------------------------

    @staticmethod
    def _get_near_depth(orderbook: OrderBook, side: Side) -> int:
        """Sum of quantities at top 5 levels on the near side."""
        if side == Side.YES:
            levels = orderbook.yes_asks[:5]
        else:
            levels = orderbook.yes_bids[:5]
        return sum(lvl.quantity for lvl in levels)

    @staticmethod
    def _get_mid_price(orderbook: OrderBook) -> int:
        """Mid price from the order book (cents)."""
        if orderbook.yes_bids and orderbook.yes_asks:
            best_bid = orderbook.yes_bids[0].price_cents
            best_ask = orderbook.yes_asks[0].price_cents
            return (best_bid + best_ask) // 2
        return 0
