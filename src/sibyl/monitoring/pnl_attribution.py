"""PnL attribution decomposition.

Breaks each trade into three cost components:

* **gross_edge** -- predicted model edge at signal time (always positive).
* **timing_cost** -- market movement between signal and fill (always positive).
* **execution_cost** -- spread + impact at fill time (always positive).
* **net_edge** -- residual after subtracting costs (can be negative).

After settlement, ``edge_captured_pct`` shows what fraction of gross edge
was actually realized as profit.

Usage::

    from sibyl.monitoring.pnl_attribution import PnLAttributor

    attr = PnLAttributor()
    trade = attr.attribute_trade(
        contract_id="KXBTC-UP-50K", side="buy",
        predicted_prob=0.60, market_price_cents=50,
        fill_price_cents=52, signal_time=1e6, fill_time=1e6 + 1,
        mid_at_fill_cents=51,
    )
    attr.add_settlement("KXBTC-UP-50K", realized_pnl_cents=8)
    for s in attr.summarize(period="daily"):
        print(s)
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TradeAttribution:
    """Per-trade PnL decomposition into edge and cost components."""

    contract_id: str
    side: str
    gross_edge_cents: int
    execution_cost_cents: int
    timing_cost_cents: int
    net_edge_cents: int
    realized_pnl_cents: int | None  # None until settlement
    edge_captured_pct: float | None  # None until settlement
    signal_time: float  # epoch seconds — needed for daily grouping
    fill_time: float  # epoch seconds — latency = fill_time - signal_time
    vrp_variance_edge_cents: float | None = None  # Ahmad-Wilmott variance edge (Item 1.4)
    # WS-FLY FLY-4: which book sleeve this trade was allocated to
    # (equities / futures / commodity / fx / options-overlay). Empty =
    # unattributed (back-compat: old artifacts load with "").
    sleeve: str = ""


@dataclass(frozen=True)
class AttributionSummary:
    """Aggregate attribution over a period (single day or all-time)."""

    period: str
    trade_count: int
    gross_edge_total: int
    execution_cost_total: int
    timing_cost_total: int
    net_edge_total: int
    realized_pnl_total: int
    edge_capture_rate: float | None
    cost_as_pct_of_edge: float | None


# ---------------------------------------------------------------------------
# Attributor
# ---------------------------------------------------------------------------


class PnLAttributor:
    """Decompose trade PnL into edge, timing, and execution cost components.

    Workflow:

    1. Call :meth:`attribute_trade` for each fill.
    2. Call :meth:`add_settlement` when a contract settles.
    3. Call :meth:`summarize` for aggregate metrics.

    Persistence is via :meth:`save` / :meth:`load` (JSON).
    """

    def __init__(self) -> None:
        self._trades: list[TradeAttribution] = []
        self._settlements: dict[str, int] = {}

    # ---- attribution -------------------------------------------------------

    def attribute_trade(
        self,
        contract_id: str,
        side: str,
        predicted_prob: float,
        market_price_cents: int,
        fill_price_cents: int,
        signal_time: float,
        fill_time: float,
        mid_at_fill_cents: int,
        sleeve: str = "",
    ) -> TradeAttribution:
        """Decompose a single trade into edge and cost components.

        All monetary values are in integer cents. ``sleeve`` (WS-FLY FLY-4)
        tags the trade's book sleeve (equities / futures / commodity / fx /
        options-overlay) so :meth:`summarize_by_sleeve` can roll up per book;
        defaulting empty keeps every existing caller unchanged.
        """
        predicted_cents = round(predicted_prob * 100)

        gross_edge_cents = abs(predicted_cents - market_price_cents)
        timing_cost_cents = abs(mid_at_fill_cents - market_price_cents)
        execution_cost_cents = abs(fill_price_cents - mid_at_fill_cents)
        net_edge_cents = gross_edge_cents - execution_cost_cents - timing_cost_cents

        trade = TradeAttribution(
            contract_id=contract_id,
            side=side,
            gross_edge_cents=gross_edge_cents,
            execution_cost_cents=execution_cost_cents,
            timing_cost_cents=timing_cost_cents,
            net_edge_cents=net_edge_cents,
            realized_pnl_cents=None,
            edge_captured_pct=None,
            signal_time=signal_time,
            fill_time=fill_time,
            sleeve=sleeve,
        )
        self._trades.append(trade)
        return trade

    # ---- settlement --------------------------------------------------------

    def add_settlement(self, contract_id: str, realized_pnl_cents: int) -> None:
        """Record the realized PnL for *contract_id* after settlement."""
        self._settlements[contract_id] = realized_pnl_cents

    # ---- summarization -----------------------------------------------------

    def summarize(self, *, period: str = "all") -> list[AttributionSummary]:
        """Aggregate attributions into summaries.

        Parameters
        ----------
        period : str
            ``"all"`` for a single all-time summary, ``"daily"`` to group by
            UTC date of signal_time.

        Returns
        -------
        list[AttributionSummary]
            Sorted by period.  Empty list if no trades recorded.
        """
        if not self._trades:
            return []

        if period == "daily":
            buckets: dict[str, list[TradeAttribution]] = {}
            for t in self._trades:
                day = datetime.fromtimestamp(
                    t.signal_time,
                    tz=UTC,
                ).strftime("%Y-%m-%d")
                buckets.setdefault(day, []).append(t)
            return [self._build_summary(key, trades) for key, trades in sorted(buckets.items())]

        return [self._build_summary("all", self._trades)]

    def summarize_by_sleeve(self, *, period: str = "all") -> dict[str, list[AttributionSummary]]:
        """Aggregate attributions grouped by book sleeve (WS-FLY FLY-4).

        Mirrors :meth:`summarize` but partitions trades by their ``sleeve``
        tag first, so the dashboard (``/api/portal/pnl/by-sleeve``) can show
        per-book PnL attribution — equities vs futures vs commodity vs fx vs
        options-overlay. Trades with no sleeve tag bucket under
        ``"unattributed"`` (so the gap is visible, never silently merged).

        Parameters
        ----------
        period : str
            ``"all"`` for one summary per sleeve; ``"daily"`` to also group
            each sleeve by UTC date of signal_time.

        Returns
        -------
        dict[str, list[AttributionSummary]]
            ``{sleeve: <same list summarize() would return for its trades>}``,
            sorted by sleeve name. Empty dict if no trades recorded.
        """
        if not self._trades:
            return {}

        by_sleeve: dict[str, list[TradeAttribution]] = {}
        for t in self._trades:
            by_sleeve.setdefault(t.sleeve or "unattributed", []).append(t)

        out: dict[str, list[AttributionSummary]] = {}
        for sleeve, trades in sorted(by_sleeve.items()):
            if period == "daily":
                buckets: dict[str, list[TradeAttribution]] = {}
                for t in trades:
                    day = datetime.fromtimestamp(t.signal_time, tz=UTC).strftime("%Y-%m-%d")
                    buckets.setdefault(day, []).append(t)
                out[sleeve] = [self._build_summary(key, ts) for key, ts in sorted(buckets.items())]
            else:
                out[sleeve] = [self._build_summary(sleeve, trades)]
        return out

    def _build_summary(
        self,
        period: str,
        trades: list[TradeAttribution],
    ) -> AttributionSummary:
        """Build an :class:`AttributionSummary` for a bucket of trades."""
        gross_edge_total = sum(t.gross_edge_cents for t in trades)
        execution_cost_total = sum(t.execution_cost_cents for t in trades)
        timing_cost_total = sum(t.timing_cost_cents for t in trades)
        net_edge_total = sum(t.net_edge_cents for t in trades)

        # Deduplicate by contract_id — settlement PnL is per-contract,
        # not per-trade (multiple trades on the same contract share one
        # settlement outcome).
        seen_contracts: set[str] = set()
        realized_pnl_total = 0
        for t in trades:
            if t.contract_id not in seen_contracts:
                realized_pnl_total += self._settlements.get(t.contract_id, 0)
                seen_contracts.add(t.contract_id)

        if gross_edge_total == 0:
            edge_capture_rate: float | None = None
            cost_as_pct: float | None = None
        else:
            edge_capture_rate = realized_pnl_total / gross_edge_total
            cost_as_pct = (execution_cost_total + timing_cost_total) / gross_edge_total

        return AttributionSummary(
            period=period,
            trade_count=len(trades),
            gross_edge_total=gross_edge_total,
            execution_cost_total=execution_cost_total,
            timing_cost_total=timing_cost_total,
            net_edge_total=net_edge_total,
            realized_pnl_total=realized_pnl_total,
            edge_capture_rate=edge_capture_rate,
            cost_as_pct_of_edge=cost_as_pct,
        )

    # ---- persistence -------------------------------------------------------

    def save(self, path: str | Path) -> None:
        """Persist attributions and settlements to *path* as JSON."""
        data = {
            "trades": [asdict(t) for t in self._trades],
            "settlements": self._settlements,
        }
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(data, indent=2))

    @classmethod
    def load(cls, path: str | Path) -> PnLAttributor:
        """Load attributions from *path* (JSON).

        Returns a new :class:`PnLAttributor` populated with the saved state.
        """
        raw = json.loads(Path(path).read_text())
        attributor = cls()
        for t in raw.get("trades", []):
            attributor._trades.append(TradeAttribution(**t))
        attributor._settlements = raw.get("settlements", {})
        return attributor
