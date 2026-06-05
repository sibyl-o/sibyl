"""Per-cycle value-rebalance strategy for equities holding-horizon paper soak.

The 6 ``sibyl-paper-equities*`` services (base + ``-30d/-60d/-90d/-120d/-250d``)
cannot trade through the normal ``DirectionalStrategy`` path: that path is a
prediction-market tool (it discards any price outside 1-99¢, so dollar-priced
stocks yield no signal) and v7 is a cross-sectional LambdaRank that returns an
unbounded rank score, not a probability. Equities need the
"rank the whole universe → pick top-N → rebalance" path.

This strategy is **self-contained and headless**: each poll cycle it scores the
universe with the configured model, builds the top-N value portfolio, force-exits
any holding older than ``max_holding_days``, rebalances its own *dollar* NAV
ledger (persisted to a per-horizon JSON state file), marks-to-market off the same
EquityDataStore closes the scoring uses, and returns ``[]``. It places **zero**
broker orders, so it never touches — and can never conflict with — Festina's
shared Alpaca paper book. The only variable across the 6 services is
``max_holding_days`` (the holding horizon under test); they share ``models/
equities_v7``.

Festina (weekly conviction-composite on the real Alpaca account) and these
services (raw-model across 5 holding horizons on isolated books) are deliberately
distinct experiments.
"""

from __future__ import annotations

import json
import logging
import math
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from sibyl.trading.strategy import StrategyConfig, TradingStrategy

logger = logging.getLogger(__name__)


@dataclass
class EquitiesValueConfig:
    """Configuration for :class:`EquitiesValueRebalanceStrategy`."""

    model_dir: str = "models/equities_v7"
    top_n: int = 20
    max_holding_days: int = 252  # the per-horizon knob (30/60/90/120/250)
    min_piotroski: int = 5
    min_altman_z: float = 2.0
    max_sector_pct: float = 0.25
    include_adrs: bool = False
    bankroll_dollars: float = 25_000.0
    # Round-trip transaction cost in basis points, charged per side on traded
    # notional. Non-zero keeps the horizon comparison honest — shorter horizons
    # churn more, so a free book would flatter 30d over 250d.
    round_trip_cost_bps: float = 5.0
    state_path: str = ""  # per-horizon ledger JSON; required for persistence


@dataclass
class _Ledger:
    """The isolated dollar book: cash + per-ticker lots + NAV history."""

    cash: float
    holdings: dict[str, dict[str, Any]] = field(
        default_factory=dict
    )  # ticker -> {shares, entry_price, entry_date}
    nav_history: list[dict[str, Any]] = field(
        default_factory=list
    )  # [{date, nav, cash, n_holdings}]
    # ADR-013: cumulative closed-trade realized P&L in INTEGER cents. The soak
    # validates this book as a realized-residual (like equities-Alpaca/copy) —
    # the shadow ledger's adjustment events must sum to exactly this value, so
    # it is accumulated as integer cents (per-close rounding) to avoid float
    # drift between the events and the persisted total. Starts at 0 on a ledger
    # written before instrumentation; only forward closes are captured.
    realized_cents: int = 0
    # Monotonic per-close counter → stable, collision-free idempotency keys for
    # the shadow adjustment events (two closes of the same ticker on one day).
    close_seq: int = 0


class EquitiesValueRebalanceStrategy(TradingStrategy):
    """Cycle-driven value rebalancer over an isolated dollar NAV ledger."""

    def __init__(
        self,
        ev_config: EquitiesValueConfig,
        config: StrategyConfig | None = None,
    ) -> None:
        super().__init__(config)
        self._ev = ev_config
        self._ledger = self._load_ledger()

    @property
    def name(self) -> str:
        return f"equities_value_{self._ev.max_holding_days}d"

    async def on_market_data(self, contract_id, market_data, orderbook=None, positions=None):  # type: ignore[override]
        # Tick-driven path is unused — this strategy rebalances once per cycle.
        return []

    # ------------------------------------------------------------------ #
    #  Ledger persistence                                                #
    # ------------------------------------------------------------------ #

    def _load_ledger(self) -> _Ledger:
        path = self._ev.state_path
        if path and Path(path).is_file():
            try:
                raw = json.loads(Path(path).read_text())
                return _Ledger(
                    cash=float(raw.get("cash", self._ev.bankroll_dollars)),
                    holdings=dict(raw.get("holdings", {})),
                    nav_history=list(raw.get("nav_history", [])),
                    realized_cents=int(raw.get("realized_pnl_cents", 0)),
                    close_seq=int(raw.get("close_seq", 0)),
                )
            except (json.JSONDecodeError, OSError, ValueError):
                logger.warning("equities_value: unreadable ledger %s — starting fresh", path)
        return _Ledger(cash=self._ev.bankroll_dollars)

    def _save_ledger(self) -> None:
        path = self._ev.state_path
        if not path:
            return
        tmp = Path(f"{path}.tmp")
        tmp.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(
            json.dumps(
                {
                    "cash": self._ledger.cash,
                    "holdings": self._ledger.holdings,
                    "nav_history": self._ledger.nav_history[-512:],  # bound growth
                    "max_holding_days": self._ev.max_holding_days,
                    "model_dir": self._ev.model_dir,
                    # ADR-013 realized-residual: the soak folds this total.
                    "realized_pnl_cents": int(self._ledger.realized_cents),
                    "close_seq": int(self._ledger.close_seq),
                },
                indent=2,
            )
        )
        tmp.replace(path)  # atomic

    # ------------------------------------------------------------------ #
    #  Trading helpers                                                    #
    # ------------------------------------------------------------------ #

    def _cost(self, notional: float) -> float:
        return abs(notional) * (self._ev.round_trip_cost_bps / 10_000.0)

    def _ledger_domain(self) -> str:
        """Domain tag for this cohort's shadow paper-ledger events.

        Derived from the ledger filename (``equities_value_30d_ledger.json`` →
        ``equities_value_30d``; base ``equities_value_ledger.json`` →
        ``equities_value``) so the producer and the soak's discovery agree on
        ONE rule. Deliberately distinct from the cohort's PnLTracker book domain
        (``equities_30d``) to avoid idempotency-key collisions in the shared
        ``paper_ledger_events`` table.
        """
        name = Path(self._ev.state_path).name if self._ev.state_path else "equities_value_ledger"
        return name.removesuffix(".json").removesuffix("_ledger") or "equities_value"

    def _accrue_realized(self, shares: float, price: float, entry_price: float) -> None:
        """Accrue closed-trade realized P&L (integer cents) and shadow-log it.

        Realized = proceeds − sell-side cost − cost basis, rounded to cents and
        summed as an integer so the shadow adjustment events reproduce the
        persisted ``realized_pnl_cents`` exactly (no float drift vs the soak
        tolerance). The shadow event is gated on ``SIBYL_PAPER_LEDGER_SHADOW=1``
        and fully fail-soft — it never affects the dollar ledger.
        """
        proceeds = shares * price
        realized_dollars = proceeds - self._cost(proceeds) - shares * entry_price
        delta_cents = round(realized_dollars * 100)
        if delta_cents == 0:
            return
        self._ledger.realized_cents += int(delta_cents)
        self._ledger.close_seq += 1
        self._shadow_ledger_realized(int(delta_cents), self._ledger.close_seq)

    def _shadow_ledger_realized(self, delta_cents: int, seq: int) -> None:
        """Append one realized-delta ``adjustment`` to ``paper_ledger_events``.

        Gated + fail-soft (ADR-013 shadow phase). The events' realized deltas
        sum to the ledger's persisted ``realized_pnl_cents``, so the soak folds
        this book through the existing realized-residual path — no new fold
        logic — under the distinct ``equities_value_*`` domain.
        """
        import os
        from datetime import UTC, datetime

        if os.environ.get("SIBYL_PAPER_LEDGER_SHADOW") != "1":
            return
        try:
            from sibyl.learning.paper_ledger import LedgerEvent, append_event

            domain = self._ledger_domain()
            occurred = datetime.now(UTC)
            append_event(
                LedgerEvent(
                    domain=domain,
                    account="paper",
                    event_type="adjustment",
                    contract_id="__equities_value_close__",
                    side="",
                    quantity=0,
                    price_cents=0,
                    realized_pnl_cents=int(delta_cents),
                    occurred_at=occurred,
                    idempotency_key=f"eqv-close|{domain}|{seq}",
                )
            )
        except Exception:  # pragma: no cover — shadow path must never break trading
            logger.debug("equities_value shadow ledger append failed", exc_info=True)

    def _sell_all(self, ticker: str, price: float) -> None:
        lot = self._ledger.holdings.pop(ticker, None)
        if not lot:
            return
        self._accrue_realized(lot["shares"], price, lot["entry_price"])
        proceeds = lot["shares"] * price
        self._ledger.cash += proceeds - self._cost(proceeds)

    def _nav(self, marks: dict[str, float]) -> float:
        equity = self._ledger.cash
        for tkr, lot in self._ledger.holdings.items():
            equity += lot["shares"] * marks.get(tkr, lot["entry_price"])
        return equity

    @staticmethod
    def _age_days(entry_date: str, today: date) -> int:
        try:
            return (today - date.fromisoformat(entry_date)).days
        except (ValueError, TypeError):
            return 0

    # ------------------------------------------------------------------ #
    #  The once-per-cycle rebalance                                      #
    # ------------------------------------------------------------------ #

    async def generate_cycle_signals(self, positions=None, equity_cents=None):  # type: ignore[override]
        from sibyl.domains.equities.value_portfolio import (
            ValuePortfolioBuilder,
            ValuePortfolioConfig,
            score_universe,
        )

        try:
            scored = score_universe(self._ev.model_dir, include_adrs=self._ev.include_adrs)
        except FileNotFoundError:
            logger.warning(
                "equities_value(%dd): model %s missing — skipping cycle (book untouched)",
                self._ev.max_holding_days,
                self._ev.model_dir,
            )
            return []

        marks = scored.latest_close
        if not scored.scores or not marks:
            # Data outage — do NOT liquidate the book on missing data.
            logger.warning(
                "equities_value(%dd): no scores/prices this cycle — book untouched",
                self._ev.max_holding_days,
            )
            return []

        today = datetime.now(UTC).date()

        target = ValuePortfolioBuilder(
            ValuePortfolioConfig(
                n_positions=self._ev.top_n,
                min_piotroski_f=self._ev.min_piotroski,
                min_altman_z=self._ev.min_altman_z,
                max_sector_pct=self._ev.max_sector_pct,
            )
        ).build(
            scores=scored.scores,
            quality_data=scored.quality_data,
            sector_map=scored.sector_map,
        )
        target_weights = target.holdings  # ticker -> weight (Σ ≤ 1)

        # 1) Force-exit aged holdings, and any holding no longer in the target.
        exits = 0
        for ticker in list(self._ledger.holdings):
            lot = self._ledger.holdings[ticker]
            aged = self._age_days(lot.get("entry_date", ""), today) >= self._ev.max_holding_days
            if aged or ticker not in target_weights:
                price = marks.get(ticker, lot["entry_price"])
                self._sell_all(ticker, price)
                exits += 1

        # 2) Rebalance to target dollar allocations on the post-exit NAV.
        nav = self._nav(marks)
        buys = sells = 0
        for ticker, weight in target_weights.items():
            price = marks.get(ticker)
            if not price or price <= 0:
                continue  # can't price → leave alone
            target_dollars = nav * weight
            lot = self._ledger.holdings.get(ticker)
            cur_shares = lot["shares"] if lot else 0.0
            target_shares = math.floor(target_dollars / price)
            delta = target_shares - cur_shares
            if delta == 0:
                continue
            notional = delta * price
            if delta > 0:
                if notional + self._cost(notional) > self._ledger.cash:
                    # not enough cash (cost/rounding) — buy what we can afford
                    affordable = math.floor(
                        self._ledger.cash / (price * (1 + self._ev.round_trip_cost_bps / 10_000.0))
                    )
                    delta = max(0, affordable - 0)
                    if delta <= 0:
                        continue
                    notional = delta * price
                self._ledger.cash -= notional + self._cost(notional)
                if lot:
                    # weighted-average entry; reset clock on net adds is avoided —
                    # keep original entry_date so the holding still ages out.
                    total = cur_shares + delta
                    lot["entry_price"] = (cur_shares * lot["entry_price"] + notional) / total
                    lot["shares"] = total
                else:
                    self._ledger.holdings[ticker] = {
                        "shares": float(delta),
                        "entry_price": float(price),
                        "entry_date": today.isoformat(),
                    }
                buys += 1
            else:  # trim
                self._sell_partial(ticker, -delta, price)
                sells += 1

        # 3) Record NAV and persist.
        nav_after = self._nav(marks)
        self._ledger.nav_history.append(
            {
                "date": today.isoformat(),
                "ts": datetime.now(UTC).isoformat(),
                "nav": round(nav_after, 2),
                "cash": round(self._ledger.cash, 2),
                "n_holdings": len(self._ledger.holdings),
            }
        )
        self._save_ledger()
        logger.info(
            "equities_value(%dd): NAV=$%.2f cash=$%.2f holdings=%d (exits=%d buys=%d trims=%d)",
            self._ev.max_holding_days,
            nav_after,
            self._ledger.cash,
            len(self._ledger.holdings),
            exits,
            buys,
            sells,
        )
        return []  # headless — all trading happens in the internal ledger

    def _sell_partial(self, ticker: str, shares: float, price: float) -> None:
        lot = self._ledger.holdings.get(ticker)
        if not lot:
            return
        shares = min(shares, lot["shares"])
        self._accrue_realized(shares, price, lot["entry_price"])
        proceeds = shares * price
        self._ledger.cash += proceeds - self._cost(proceeds)
        lot["shares"] -= shares
        if lot["shares"] <= 1e-9:
            self._ledger.holdings.pop(ticker, None)
