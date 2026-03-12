"""Cross-exchange latency arbitrage detection.

Tracks price updates across multiple exchanges per contract and fires
divergence signals when prices disagree beyond a configurable threshold.
Cooldown logic suppresses repeated signals on the same contract pair.

Reference:
    Foucault, T. & Menkveld, A.J. (2008). "Competition for Order Flow and
    Smart Order Routing Systems." Journal of Finance 63(1), 119-158.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass
class LatencyArbConfig:
    """Parameters for latency arbitrage detection."""

    min_divergence_bps: float = 10.0  # minimum divergence in basis points
    max_latency_ms: float = 500.0  # max acceptable latency between quotes
    cooldown_seconds: float = 5.0  # suppress repeat signals

    def __post_init__(self) -> None:
        if self.min_divergence_bps < 0:
            raise ValueError(
                f"min_divergence_bps must be >= 0, got {self.min_divergence_bps}"
            )
        if self.max_latency_ms <= 0:
            raise ValueError(f"max_latency_ms must be > 0, got {self.max_latency_ms}")
        if self.cooldown_seconds < 0:
            raise ValueError(
                f"cooldown_seconds must be >= 0, got {self.cooldown_seconds}"
            )


# ---------------------------------------------------------------------------
# Signal dataclass
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DivergenceSignal:
    """Snapshot of a detected cross-exchange price divergence."""

    contract_id: str
    exchange_a: str
    exchange_b: str
    price_a: float
    price_b: float
    divergence_bps: float
    latency_ms: float
    timestamp: float
    actionable: bool  # True if latency <= max and divergence >= min


# ---------------------------------------------------------------------------
# Detector
# ---------------------------------------------------------------------------


class LatencyArbDetector:
    """Detect cross-exchange latency arbitrage opportunities.

    For each contract, tracks the latest price from every exchange.  When a
    new price arrives, the detector compares it against all other exchanges
    that have quoted the same contract.  If the divergence exceeds the
    configured threshold and cooldown has elapsed, a :class:`DivergenceSignal`
    is emitted.

    Divergence in basis points::

        abs(price_a - price_b) / midpoint * 10_000

    Latency in milliseconds::

        abs(ts_a - ts_b) * 1000
    """

    def __init__(self, config: LatencyArbConfig | None = None) -> None:
        self.config = config or LatencyArbConfig()
        # _prices: dict[contract_id, dict[exchange, (price, timestamp)]]
        self._prices: dict[str, dict[str, tuple[float, float]]] = {}
        # _cooldowns: dict[(contract_id, exchange_a, exchange_b), last_signal_time]
        self._cooldowns: dict[tuple[str, str, str], float] = {}
        self._signals: list[DivergenceSignal] = []

    # ---- streaming updates -------------------------------------------------

    def update_price(
        self,
        exchange: str,
        contract_id: str,
        price: float,
        ts: float | None = None,
    ) -> DivergenceSignal | None:
        """Record a price update and check for divergence against other exchanges.

        Parameters
        ----------
        exchange:
            Exchange identifier (e.g. ``"kalshi"``, ``"polymarket"``).
        contract_id:
            Contract or market identifier.
        price:
            Observed price (typically in cents, 1-99).
        ts:
            Monotonic timestamp of the observation.  Defaults to
            ``time.monotonic()`` if not provided.

        Returns
        -------
        DivergenceSignal or None
            The *most divergent* actionable signal found across other
            exchanges, or ``None`` if no divergence exceeds the threshold
            (or cooldown is active).
        """
        if ts is None:
            ts = time.monotonic()

        # Initialise contract bucket if needed
        if contract_id not in self._prices:
            self._prices[contract_id] = {}

        # Store / overwrite this exchange's latest quote
        self._prices[contract_id][exchange] = (price, ts)

        # Compare against every *other* exchange quoting this contract
        best_signal: DivergenceSignal | None = None

        for other_exchange, (other_price, other_ts) in self._prices[contract_id].items():
            if other_exchange == exchange:
                continue

            midpoint = (price + other_price) / 2.0
            if midpoint == 0:
                continue

            divergence_bps = abs(price - other_price) / midpoint * 10_000
            latency_ms = abs(ts - other_ts) * 1000.0
            actionable = (
                divergence_bps >= self.config.min_divergence_bps
                and latency_ms <= self.config.max_latency_ms
            )

            if divergence_bps < self.config.min_divergence_bps:
                continue

            # Cooldown key uses sorted exchange names to avoid (A,B)/(B,A) dupes
            pair = tuple(sorted((exchange, other_exchange)))
            cooldown_key = (contract_id, pair[0], pair[1])

            last_signal_time = self._cooldowns.get(cooldown_key, 0.0)
            if ts - last_signal_time < self.config.cooldown_seconds:
                continue

            signal = DivergenceSignal(
                contract_id=contract_id,
                exchange_a=pair[0],
                exchange_b=pair[1],
                price_a=price if exchange == pair[0] else other_price,
                price_b=other_price if exchange == pair[0] else price,
                divergence_bps=divergence_bps,
                latency_ms=latency_ms,
                timestamp=ts,
                actionable=actionable,
            )

            self._signals.append(signal)
            self._cooldowns[cooldown_key] = ts

            logger.info(
                "Divergence detected: %s %s/%s %.1f bps (%.0f ms, actionable=%s)",
                contract_id,
                signal.exchange_a,
                signal.exchange_b,
                divergence_bps,
                latency_ms,
                actionable,
            )

            # Keep the most divergent signal as return value
            if best_signal is None or divergence_bps > best_signal.divergence_bps:
                best_signal = signal

        return best_signal

    # ---- accessors ---------------------------------------------------------

    def get_divergences(self) -> list[DivergenceSignal]:
        """Return a copy of all recorded divergence signals."""
        return list(self._signals)

    @property
    def signal_count(self) -> int:
        """Total number of divergence signals emitted."""
        return len(self._signals)
