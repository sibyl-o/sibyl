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
    # Accumulated REALIZED P&L in integer cents (closed-lot gains/losses net of
    # the sell-side transaction cost). Tracked so the cohort book can publish an
    # ADR-013 residual snapshot + emit matching 'adjustment' ledger events — see
    # _emit_realized / _write_residual_snapshot. Σ(emitted adjustments) is kept
    # exactly equal to this field, so fold_realized_matches reconciles to 0.
    realized_cents: int = 0
    # Persisted per-book cycle ordinal (#1799): the idempotency discriminator
    # for shadow 'adjustment' events. Incremented once per rebalance cycle and
    # saved with the ledger, so a same-day SECOND realization of one ticker
    # (aged exit → re-buy → later-cycle exit) mints a distinct key, while two
    # staggered processes replaying ONE cycle (both loaded the same seq — the
    # #41 double-fire) still collide and dedup. See _emit_realized.
    cycle_seq: int = 0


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
                    realized_cents=int(raw.get("realized_cents", 0)),
                    cycle_seq=int(raw.get("cycle_seq", 0)),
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
                    "realized_cents": self._ledger.realized_cents,
                    "cycle_seq": self._ledger.cycle_seq,
                    "max_holding_days": self._ev.max_holding_days,
                    "model_dir": self._ev.model_dir,
                },
                indent=2,
            )
        )
        tmp.replace(path)  # atomic

    # ------------------------------------------------------------------ #
    #  ADR-013 shadow ledger: residual 'adjustment' producer             #
    # ------------------------------------------------------------------ #
    #
    # The cohort book is a dollar/NAV book with fractional shares — it does NOT
    # map to the integer-cents PnLTracker fill fold the LiveTrader books use.
    # So, like the base equities Alpaca book, it is a RESIDUAL book: it emits an
    # 'adjustment' event carrying the realized delta on every close/trim, and
    # publishes a residual snapshot (``realized_pnl_cents`` only, NO cash_cents)
    # at the soak's key path. The soak then folds realized-only
    # (fold_realized_matches) and Σ(adjustments) == snapshot realized by
    # construction. Tag is the cohort domain (``equities_<H>d``) so it lands in
    # the same bucket the soak folds — _resolve_ledger_domain (contract-based)
    # cannot produce a horizon suffix, so this producer owns its tag.

    @property
    def _ledger_domain(self) -> str:
        return f"equities_{self._ev.max_holding_days}d"

    def _residual_snapshot_path(self) -> Path | None:
        """The ADR-013 soak key for this cohort book —
        ``data/paper_equities_<H>d_state.json`` next to the strategy's dollar
        ledger. ``None`` when no state_path is configured."""
        if not self._ev.state_path:
            return None
        return (
            Path(self._ev.state_path).parent
            / f"paper_equities_{self._ev.max_holding_days}d_state.json"
        )

    def _emit_realized(self, ticker: str, realized_cents: int, occurred: datetime) -> None:
        """Append a residual 'adjustment' event for a closed/trimmed lot's
        realized P&L. Shadow-only (gated on SIBYL_PAPER_LEDGER_SHADOW=1) and
        fail-soft — the shadow leg must never break the rebalance.

        Idempotency keys on (ticker, cycle DATE, persisted ``cycle_seq``) — NOT
        the microsecond ``occurred`` wall-clock. The key has to thread between
        two opposite failure modes, both observed live on the equities_252d
        book:

        - **µs-granular (the #41 bug, +3326c drift):** a unique key per cycle
          *invocation* meant two processes running the SAME cycle concurrently
          across a staggered restart wrote each close twice —
          ``ON CONFLICT (…, idempotency_key) DO NOTHING`` never collided →
          permanent duplicate rows.
        - **date-granular (the #1799 bug, −1242c drift, 2026-08-13):** "a
          ticker closes at most once per day" is FALSE — an aged lot exits, is
          re-bought the same cycle (still in target), and exits AGAIN when a
          later same-day cycle's target changes (deploys restart the daemon and
          each start runs a cycle). The second, genuinely DISTINCT realization
          collided with the first and was silently dropped: the checkpoint
          accumulated both, the fold held one, and the ledger soak pinned red
          at exactly the dropped sum.

        The persisted per-book ``cycle_seq`` discriminator resolves both: two
        staggered processes replaying ONE cycle loaded the same seq from disk →
        same key → dedup (#41 preserved); a later same-day cycle loads/bumps a
        new seq → distinct key → the second realization lands (#1799 fixed). A
        crash between append and save replays with the same seq → dedups, and
        the checkpoint mutation was lost with the process → both stores stay
        consistent. The ``occurred`` timestamp is still recorded on the event;
        only the dedup key is (date, seq)-granular."""
        import os

        if os.environ.get("SIBYL_PAPER_LEDGER_SHADOW") != "1":
            return
        try:
            from sibyl.learning.paper_ledger import LedgerEvent, append_event, idempotency_key

            append_event(
                LedgerEvent(
                    domain=self._ledger_domain,
                    account="paper",
                    event_type="adjustment",
                    contract_id=ticker,
                    side="",
                    quantity=0,
                    price_cents=0,
                    realized_pnl_cents=realized_cents,
                    occurred_at=occurred,
                    # (date, cycle_seq) dedup key: stable across the µs-apart
                    # `occurred` of two overlapping invocations of ONE cycle
                    # (#41), distinct across two same-day cycles that each
                    # realize the same ticker (#1799).
                    idempotency_key=idempotency_key(
                        "adjustment",
                        ticker,
                        occurred.date().isoformat(),
                        discriminator=str(self._ledger.cycle_seq),
                    ),
                )
            )
        except Exception:  # pragma: no cover — shadow path must never break trading
            logger.debug("equities_value: shadow adjustment append failed", exc_info=True)

    def _write_residual_snapshot(self) -> None:
        """Publish the ADR-013 residual snapshot the soak folds against:
        ``realized_pnl_cents`` only (NO cash_cents/day_start_equity_cents, so the
        soak classifies it residual and uses the realized-only fold). Atomic,
        fail-soft. This is the cohort book's soak key — the LiveTrader's frozen
        PnLTracker checkpoint is redirected off this path (see the cohort TOMLs)
        so there is exactly one writer."""
        path = self._residual_snapshot_path()
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = Path(f"{path}.tmp")
            tmp.write_text(
                json.dumps(
                    {
                        "realized_pnl_cents": self._ledger.realized_cents,
                        "max_holding_days": self._ev.max_holding_days,
                        "ts": datetime.now(UTC).isoformat(),
                        "source": "equities_value_residual",
                    },
                    indent=2,
                )
            )
            tmp.replace(path)
        except OSError:
            logger.debug("equities_value: residual snapshot write failed", exc_info=True)

    # ------------------------------------------------------------------ #
    #  Trading helpers                                                    #
    # ------------------------------------------------------------------ #

    def _cost(self, notional: float) -> float:
        return abs(notional) * (self._ev.round_trip_cost_bps / 10_000.0)

    def _realized_cents(self, shares: float, price: float, entry_price: float) -> int:
        """Realized P&L of closing ``shares`` at ``price`` in integer cents:
        proceeds net of the sell-side transaction cost, minus the lots' cost
        basis. Accumulated into ``_ledger.realized_cents`` and emitted verbatim
        so Σ(adjustments) == the residual snapshot exactly."""
        proceeds = shares * price
        return round(((proceeds - self._cost(proceeds)) - shares * entry_price) * 100)

    def _sell_all(self, ticker: str, price: float, occurred: datetime) -> None:
        lot = self._ledger.holdings.pop(ticker, None)
        if not lot:
            return
        shares = lot["shares"]
        proceeds = shares * price
        self._ledger.cash += proceeds - self._cost(proceeds)
        realized = self._realized_cents(shares, price, lot["entry_price"])
        self._ledger.realized_cents += realized
        self._emit_realized(ticker, realized, occurred)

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

        occurred = datetime.now(UTC)  # one cycle timestamp → idempotency key per close
        today = occurred.date()
        # Advance the persisted cycle ordinal BEFORE any close so this cycle's
        # emissions carry their own idempotency discriminator (#1799). Two
        # staggered processes replaying this same cycle both loaded the same
        # persisted seq → same keys → dedup (#41 preserved).
        self._ledger.cycle_seq += 1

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
                self._sell_all(ticker, price, occurred)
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
                buy_cost = self._cost(notional)
                self._ledger.cash -= notional + buy_cost
                # Record a COST-INCLUSIVE entry basis (#41 follow-up): the buy-side
                # transaction cost is paid from cash here, so it must enter the
                # lot's basis — otherwise realized P&L (proceeds − sell_cost −
                # shares·entry) omits it and OVERSTATES the cash-true PnL by the
                # cumulative buy-side cost. Baking it into entry_price makes
                # realized == the net cash delta (both legs' costs netted).
                if lot:
                    # weighted-average entry; reset clock on net adds is avoided —
                    # keep original entry_date so the holding still ages out.
                    total = cur_shares + delta
                    lot["entry_price"] = (
                        cur_shares * lot["entry_price"] + notional + buy_cost
                    ) / total
                    lot["shares"] = total
                else:
                    self._ledger.holdings[ticker] = {
                        "shares": float(delta),
                        "entry_price": (notional + buy_cost) / delta,
                        "entry_date": today.isoformat(),
                    }
                buys += 1
            else:  # trim
                self._sell_partial(ticker, -delta, price, occurred)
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
        self._write_residual_snapshot()  # ADR-013 soak key (realized-only residual)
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

    def _sell_partial(self, ticker: str, shares: float, price: float, occurred: datetime) -> None:
        lot = self._ledger.holdings.get(ticker)
        if not lot:
            return
        shares = min(shares, lot["shares"])
        proceeds = shares * price
        self._ledger.cash += proceeds - self._cost(proceeds)
        realized = self._realized_cents(shares, price, lot["entry_price"])
        self._ledger.realized_cents += realized
        self._emit_realized(ticker, realized, occurred)
        lot["shares"] -= shares
        if lot["shares"] <= 1e-9:
            self._ledger.holdings.pop(ticker, None)
