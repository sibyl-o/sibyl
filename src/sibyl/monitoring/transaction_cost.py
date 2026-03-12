"""Transaction cost analyzer with 3-way slippage decomposition.

Decomposes execution cost into spread (half-spread at signal time),
timing (mid-price drift between signal and fill), and impact (fill
price vs fill-time mid).  Extends the Perold/Bacidore framework from
:mod:`sibyl.monitoring.implementation_shortfall` with finer granularity.

Usage::

    from sibyl.monitoring.transaction_cost import TransactionCostAnalyzer

    tca = TransactionCostAnalyzer()
    decomp = tca.record_trade(
        contract_id="KXBTC-UP-50K",
        side="buy",
        signal_mid_cents=50,
        signal_spread_cents=4,
        fill_price_cents=53,
        fill_mid_cents=51,
        signal_time=1000.0,
        fill_time=1001.5,
    )
    report = tca.get_report()
    outliers = tca.get_outliers(threshold_bps=50.0)
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass
from pathlib import Path

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SlippageDecomposition:
    """Per-trade 3-way slippage decomposition.

    * **spread_bps** -- half-spread cost at signal time (always >= 0).
    * **timing_bps** -- mid-price drift between signal and fill (abs, >= 0).
    * **impact_bps** -- fill price vs fill-time mid (signed; positive = cost,
      negative = price improvement).
    * **total_bps** -- ``spread_bps + timing_bps + impact_bps``.
    * **delay_seconds** -- wall-clock latency from signal to fill.
    """

    contract_id: str
    side: str
    exchange: str
    spread_bps: float
    timing_bps: float
    impact_bps: float
    total_bps: float
    delay_seconds: float


@dataclass(frozen=True)
class TCAReport:
    """Aggregate transaction cost report over a set of trades."""

    period: str
    trade_count: int
    mean_spread_bps: float
    mean_timing_bps: float
    mean_impact_bps: float
    mean_total_bps: float
    median_total_bps: float
    p95_total_bps: float
    cost_per_contract_cents: float


# ---------------------------------------------------------------------------
# Analyzer
# ---------------------------------------------------------------------------


class TransactionCostAnalyzer:
    """Record trades and compute 3-way slippage decomposition reports.

    Maintains a history of :class:`SlippageDecomposition` entries alongside
    the corresponding signal mid prices for cost-per-contract computation.
    """

    def __init__(self) -> None:
        self._history: list[SlippageDecomposition] = []
        self._mids: list[int] = []

    # ---- recording ---------------------------------------------------------

    def record_trade(
        self,
        contract_id: str,
        side: str,
        signal_mid_cents: int,
        signal_spread_cents: int,
        fill_price_cents: int,
        fill_mid_cents: int,
        signal_time: float,
        fill_time: float,
        *,
        quantity: int = 1,
        exchange: str = "kalshi",
    ) -> SlippageDecomposition:
        """Decompose a single trade into spread + timing + impact.

        *quantity* is accepted for call-site convenience but does not affect
        the per-contract BPS decomposition.

        Returns a :class:`SlippageDecomposition`.  When *signal_mid_cents* is
        zero a zero-valued decomposition is returned (division guard).
        """
        mid = signal_mid_cents
        delay_seconds = fill_time - signal_time

        if mid == 0:
            logger.warning(
                "Zero signal mid for %s — recording zero-cost decomposition",
                contract_id,
            )
            decomp = SlippageDecomposition(
                contract_id=contract_id,
                side=side,
                exchange=exchange,
                spread_bps=0.0,
                timing_bps=0.0,
                impact_bps=0.0,
                total_bps=0.0,
                delay_seconds=delay_seconds,
            )
            self._history.append(decomp)
            self._mids.append(mid)
            return decomp

        spread_bps = (signal_spread_cents / 2) / mid * 10_000
        timing_bps = abs(fill_mid_cents - signal_mid_cents) / mid * 10_000

        if side == "buy":
            impact_bps = (fill_price_cents - fill_mid_cents) / mid * 10_000
        else:
            impact_bps = (fill_mid_cents - fill_price_cents) / mid * 10_000

        total_bps = spread_bps + timing_bps + impact_bps

        decomp = SlippageDecomposition(
            contract_id=contract_id,
            side=side,
            exchange=exchange,
            spread_bps=spread_bps,
            timing_bps=timing_bps,
            impact_bps=impact_bps,
            total_bps=total_bps,
            delay_seconds=delay_seconds,
        )
        self._history.append(decomp)
        self._mids.append(mid)
        return decomp

    # ---- reporting ---------------------------------------------------------

    def get_report(self, *, period: str = "all") -> TCAReport | None:
        """Compute aggregate TCA report over all recorded trades.

        Returns ``None`` when no trades have been recorded.
        """
        if not self._history:
            return None
        return self._build_report(period, self._history, self._mids)

    def get_report_by_exchange(self) -> dict[str, TCAReport]:
        """Compute separate TCA reports for each exchange."""
        if not self._history:
            return {}

        exchanges: dict[str, tuple[list[SlippageDecomposition], list[int]]] = {}
        for decomp, mid in zip(self._history, self._mids):
            exchanges.setdefault(decomp.exchange, ([], []))
            exchanges[decomp.exchange][0].append(decomp)
            exchanges[decomp.exchange][1].append(mid)

        return {
            ex: self._build_report(ex, history, mids) for ex, (history, mids) in exchanges.items()
        }

    # ---- internals ---------------------------------------------------------

    @staticmethod
    def _build_report(
        period: str,
        history: list[SlippageDecomposition],
        mids: list[int],
    ) -> TCAReport:
        """Build a :class:`TCAReport` from a slice of history."""
        n = len(history)
        mean_spread = sum(d.spread_bps for d in history) / n
        mean_timing = sum(d.timing_bps for d in history) / n
        mean_impact = sum(d.impact_bps for d in history) / n
        mean_total = sum(d.total_bps for d in history) / n

        sorted_totals = sorted(d.total_bps for d in history)
        median_total = sorted_totals[n // 2]
        p95_total = sorted_totals[min(int(n * 0.95), n - 1)]

        avg_mid = sum(mids) / n
        cost_per_contract = mean_total * avg_mid / 10_000

        return TCAReport(
            period=period,
            trade_count=n,
            mean_spread_bps=mean_spread,
            mean_timing_bps=mean_timing,
            mean_impact_bps=mean_impact,
            mean_total_bps=mean_total,
            median_total_bps=median_total,
            p95_total_bps=p95_total,
            cost_per_contract_cents=cost_per_contract,
        )

    def get_outliers(
        self,
        *,
        threshold_bps: float = 50.0,
    ) -> list[SlippageDecomposition]:
        """Return trades where ``total_bps > threshold_bps``, sorted desc."""
        outliers = [d for d in self._history if d.total_bps > threshold_bps]
        outliers.sort(key=lambda d: d.total_bps, reverse=True)
        return outliers

    # ---- persistence -------------------------------------------------------

    def save(self, path: str | Path) -> None:
        """Persist history and mids to *path* as JSON."""
        data = {
            "history": [asdict(s) for s in self._history],
            "mids": self._mids,
        }
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(data, indent=2))

    @classmethod
    def load(cls, path: str | Path) -> TransactionCostAnalyzer:
        """Load a saved analyzer from *path* (JSON)."""
        raw = json.loads(Path(path).read_text())
        analyzer = cls()
        for s in raw.get("history", []):
            analyzer._history.append(SlippageDecomposition(**s))
        analyzer._mids = raw.get("mids", [])
        return analyzer
