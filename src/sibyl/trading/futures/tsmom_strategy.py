"""Time-Series Momentum (TSMOM) strategy for futures.

Reference: Moskowitz, Ooi, Pedersen (2012), *Time Series Momentum*, JFE.
The simplest persistent CTA signal: at month-end, look at the trailing
12-month return on a continuous-contract series for each tradeable
future; long if positive, short if negative. Size each leg to a target
annualized volatility, sum across the portfolio for a vol-targeted
multi-asset overlay.

This implementation is the *signal generator* — given a continuous price
series per family and a current portfolio, it emits ``Signal`` objects
to bring positions into line with the desired direction and size. The
LiveTrader orchestration layer is responsible for periodic invocation
(typically end-of-month after the close) and for converting Signals into
Orders via the existing risk + executor pipeline.

Pure logic: no broker queries, no I/O. The continuous-series data and
realized vol come from the caller; the strategy maps inputs to signals
deterministically. That makes the strategy easy to backtest end-to-end
with the chunk D.6 BacktestMtmDriver / BacktestMarginEnforcer drivers.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from math import copysign
from pathlib import Path
from typing import Any

from sibyl.civil import Basis, civil_day
from sibyl.markets.base import MarketData, OrderBook, Position, Side
from sibyl.markets.continuous_series import ContinuousPoint, annualized_return
from sibyl.markets.futures_registry import FuturesContractRegistry
from sibyl.trading.futures.contract_expiry import is_expired, last_trading_day
from sibyl.trading.futures.macro_regime_overlay import RegimeMultiplierParams
from sibyl.trading.signal import Signal
from sibyl.trading.strategy import StrategyConfig, TradingStrategy
from sibyl.trading.volatility_tracker import VolatilityTracker

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


@dataclass
class TSMOMConfig(StrategyConfig):
    """Configuration for the TSMOMStrategy.

    Defaults track the original Moskowitz-Ooi-Pedersen specification:
    12-month lookback, monthly rebalance, vol-targeted to 10% annualized.
    Conservative for retail: low base notional, hard cap on contracts per
    family.
    """

    lookback_observations: int = 252
    target_vol_annualized: float = 0.10
    max_leverage_per_family: float = 2.0
    max_contracts_per_family: int = 10
    base_capital_cents: int = 10_000_000  # $100k default — operator should override
    min_signal_magnitude: float = 0.02  # |annualized return| < 2% → no signal
    enabled_roots: tuple[str, ...] = ("ES", "MES", "ZN", "ZB", "VX")
    rebalance_cooldown_seconds: int = 86_400 * 27  # ~monthly
    # Audit 2026-05-25 §3f follow-up: directory for the
    # tsmom_state.jsonl snapshot the /api/portal/futures widget reads.
    # Default is `data/` relative to the cwd so paper-mode runs land
    # alongside other strategy state files.
    state_dir: str = "data"


@dataclass
class FamilyState:
    """Per-family state cached across calls. Caller refreshes
    ``continuous_series`` from the data layer between invocations; the
    strategy consults the latest series each cycle and computes the
    desired position from scratch (no path dependence)."""

    root: str
    continuous_series: list[ContinuousPoint] = field(default_factory=list)
    last_signal_at: datetime | None = None


# ---------------------------------------------------------------------------
# Strategy
# ---------------------------------------------------------------------------


# Caller-injected: returns the most-recent continuous series for a family
# root, in date-ascending order. Production wires this to a parquet-backed
# fetcher; tests inject a closure over a fixture list.
ContinuousSeriesFetcher = Callable[[str], list[ContinuousPoint] | None]


class TSMOMStrategy(TradingStrategy):
    """Time-series momentum across a configurable family universe.

    Per cycle (once per ``on_cycle_start``):
      1. Fetch the latest continuous price series for each enabled family.
      2. Compute the trailing 12-month annualized return.
      3. Direction: +1 long if return > min_signal_magnitude, -1 short if
         return < -min_signal_magnitude, 0 (flat) otherwise.
      4. Size: target_vol_annualized / realized_vol_per_family, capped at
         max_leverage_per_family. Convert to contract count via the
         family's notional value at the latest price.
      5. Emit a Signal per family whose desired direction or size differs
         from the current portfolio position.

    The strategy is direction-aware: rolling from long ES to short ES
    requires *two* signals (close long, open short) — emitted as separate
    items so the executor can sequence them through the kill-switch /
    margin-gate pipeline.
    """

    def __init__(
        self,
        config: TSMOMConfig | None = None,
        registry: FuturesContractRegistry | None = None,
        series_fetcher: ContinuousSeriesFetcher | None = None,
        vol_tracker: VolatilityTracker | None = None,
        macro_provider: object | None = None,
        regime_params: RegimeMultiplierParams | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        super().__init__(config or TSMOMConfig())
        self._tsmom_config: TSMOMConfig = self.config  # type: ignore[assignment]
        self._registry = registry or FuturesContractRegistry()
        # The cycle's "now": it dates the front month AND which held months are live.
        self._clock: Callable[[], datetime] = clock or (lambda: datetime.now(UTC))
        self._logged: dict[str, object] = {}  # _log_on_change: last value per key
        self._series_fetcher = series_fetcher
        self._vol_tracker = vol_tracker
        self._states: dict[str, FamilyState] = {
            root: FamilyState(root=root) for root in self._tsmom_config.enabled_roots
        }
        # Macro-regime exposure multiplier ∈ (0,1] — scales gross exposure DOWN in
        # stressed regimes (high VIX / inverted curve). NEVER touches direction.
        # Refreshed per-cycle from macro_provider (if injected); 1.0 = no overlay.
        self._macro_provider = macro_provider
        self._regime_params = regime_params
        self._macro_exposure_multiplier: float = 1.0

    def set_macro_exposure_multiplier(self, multiplier: float) -> None:
        """Apply a risk-OFF exposure scalar (clamped to (0,1]). A value > 1 would
        be leverage-ON via macro — refused, since this overlay only de-risks."""
        self._macro_exposure_multiplier = max(0.0, min(1.0, float(multiplier)))

    def refresh_macro_regime(self, as_of: object | None = None) -> float:
        """Recompute the exposure multiplier from the live macro regime (VIX +
        curve). No-op (stays 1.0) when no provider is injected. Fail-soft: a bad
        macro read leaves the prior multiplier untouched."""
        if self._macro_provider is None:
            return self._macro_exposure_multiplier
        from datetime import date

        from sibyl.trading.futures.macro_regime_overlay import (
            load_macro_regime,
            macro_regime_multiplier,
        )

        vix, curve_bps = load_macro_regime(self._macro_provider, as_of or date.today())
        self.set_macro_exposure_multiplier(
            macro_regime_multiplier(vix, curve_bps, self._regime_params)
        )
        return self._macro_exposure_multiplier

    @property
    def name(self) -> str:
        return "tsmom"

    # ------------------------------------------------------------------
    # TradingStrategy ABC required hooks
    # ------------------------------------------------------------------

    async def on_market_data(
        self,
        contract_id: str,
        market_data: MarketData,
        orderbook: OrderBook | None = None,
        positions: list[Position] | None = None,
    ) -> list[Signal]:
        """No-op for TSMOM.

        Per-tick market data is not the strategy's input; TSMOM is a
        cycle-driven strategy whose signals come from on_cycle_start.
        Returning an empty list keeps the strategy a quiet citizen on
        the LiveTrader poll loop.
        """
        return []

    async def on_cycle_start(self, positions: list[Position] | None = None) -> None:
        """Periodic refresh hook — reset point. Actual rebalance is in generate_cycle_signals()."""
        return None

    async def generate_cycle_signals(
        self,
        positions: list[Position] | None = None,
        equity_cents: int | None = None,
    ) -> list[Signal]:
        """Cycle-driven hook called by LiveTrader once per poll cycle.

        Delegates to generate_signals() which holds the TSMOM rebalance
        logic (rolling annualized return + vol targeting).
        """
        # Refresh the macro-regime exposure scalar before sizing this cycle.
        self.refresh_macro_regime()
        return self.generate_signals(
            positions=list(positions or []),
            equity_cents=equity_cents,
        )

    # ------------------------------------------------------------------
    # Signal generation
    # ------------------------------------------------------------------

    def generate_signals(
        self,
        positions: list[Position],
        equity_cents: int | None = None,
    ) -> list[Signal]:
        """Compute the desired multi-family rebalance and emit signals.

        Args:
            positions: Current open futures positions across all families.
            equity_cents: Live portfolio equity for sizing. When None,
                the strategy falls back to ``config.base_capital_cents``.

        Returns:
            One signal per family that needs an adjustment. Empty when
            the portfolio is already aligned with desired exposures.
        """
        equity = equity_cents or self._tsmom_config.base_capital_cents
        signals: list[Signal] = []
        now = self._clock()
        # The UTC day, as front_month's as_of and the futures settler date it; the
        # exchange's own trade date is the rest of #2479 D2.
        positions_by_root, expired_by_root, undatable_by_root = self._split_positions_by_root(
            positions, civil_day(now, Basis.INTERNAL_UTC)
        )
        # Audit 2026-05-25 §3f follow-up: collect per-root signal state
        # for the /api/portal/futures dashboard widget. Captures the
        # full latest-cycle picture (every active root, not just the
        # ones that emitted a signal this cycle) so the operator sees
        # the regime state for every family.
        by_root_state: dict[str, dict[str, Any]] = {}

        for root in self._tsmom_config.enabled_roots:
            state = self._states[root]
            if self._series_fetcher is None:
                logger.debug("TSMOM: no series_fetcher configured; skipping %s", root)
                continue
            series = self._series_fetcher(root)
            if series is None or len(series) < self._tsmom_config.lookback_observations:
                logger.debug(
                    "TSMOM: %s has %d points, need %d — skipping",
                    root,
                    len(series) if series else 0,
                    self._tsmom_config.lookback_observations,
                )
                continue
            state.continuous_series = series

            ret = annualized_return(
                series,
                lookback_days=self._tsmom_config.lookback_observations,
            )
            if ret is None:
                continue

            direction = self._direction_from_return(ret)
            target_quantity = self._cap_live_position(
                root,
                self._target_quantity(
                    root=root,
                    direction=direction,
                    latest_price_cents=series[-1].adjusted_settle_cents,
                    equity_cents=equity,
                ),
            )

            # LIVE months only. An expired month can be neither added to nor closed
            # by an order in the front month, so netting it in hides the live
            # position (futures-01: VX +5 +3 -3 expired, -11 live, read as -6).
            current_qty = positions_by_root.get(root, 0)
            expired_legs = expired_by_root.get(root, {})
            undatable_legs = undatable_by_root.get(root, {})
            delta = target_quantity - current_qty

            # Resolve front month for the dashboard row even when delta
            # is 0 (no signal emitted) — operator should see the regime
            # for every family, not just the ones that triggered.
            try:
                front_month = self._registry.front_month(root, as_of=now.date()).contract_month
            except Exception:  # noqa: BLE001 — front_month is best-effort metadata
                front_month = None

            by_root_state[root] = {
                "direction": ("long" if direction > 0 else "short" if direction < 0 else "flat"),
                "tsmom_return": float(ret),
                "lookback_observations": int(self._tsmom_config.lookback_observations),
                "front_month": front_month,
                "target_quantity": int(target_quantity),
                "current_quantity": int(current_qty),
                "delta": int(delta),
                # Held months past their last trading day: quarantined, not netted.
                "expired_quantity": int(sum(expired_legs.values())),
                "expired_contracts": dict(sorted(expired_legs.items())),
                "undatable_contracts": dict(sorted(undatable_legs.items())),
            }

            if delta == 0:
                continue
            if undatable_legs:
                # Fail closed: live or expired, a month the registry cannot date makes
                # the live position unknown, and either guess can over-trade the cap.
                logger.error(
                    "TSMOM: no %s order: held %s cannot be dated by the registry",
                    root,
                    sorted(undatable_legs),
                )
                continue

            sig = self._build_signal(
                root=root,
                series=series,
                delta=delta,
                ret=ret,
                now=now,
            )
            if sig is not None:
                signals.append(sig)
                state.last_signal_at = now

        # Persist the per-root snapshot for the dashboard. Best-effort;
        # any failure logs and continues — TSMOM live trading must not
        # depend on dashboard observability.
        if by_root_state:
            self._write_state_snapshot(now=now, by_root=by_root_state)

        return signals

    def _write_state_snapshot(self, *, now: datetime, by_root: dict[str, dict[str, Any]]) -> None:
        """Append a one-line JSON snapshot of the latest cycle's per-root
        TSMOM state to ``data/tsmom_state.jsonl``. Closes audit 2026-05-25
        §3f follow-up — the futures dashboard widget reads this file to
        show live signal direction per family.

        Append-only JSONL so historical cycles remain queryable.
        ``FuturesPanelReader.read_tsmom`` reads only the last non-empty
        line, so this writer doesn't need to rotate.
        """
        try:
            path = Path(self._tsmom_config.state_dir) / "tsmom_state.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            row = json.dumps(
                {"ts": now.isoformat(), "by_root": by_root},
                sort_keys=True,
                default=str,
            )
            with path.open("a", encoding="utf-8") as fh:
                fh.write(row + "\n")
                fh.flush()
                os.fsync(fh.fileno())
        except Exception as exc:  # noqa: BLE001
            logger.warning("TSMOM state snapshot write failed: %s", exc)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _direction_from_return(self, ret: float) -> int:
        """+1 / 0 / -1 based on the magnitude threshold."""
        if abs(ret) < self._tsmom_config.min_signal_magnitude:
            return 0
        return int(copysign(1, ret))

    def _target_quantity(
        self,
        root: str,
        direction: int,
        latest_price_cents: int,
        equity_cents: int,
    ) -> int:
        """Vol-targeted contract count for a family, signed by direction."""
        if direction == 0:
            return 0
        try:
            family = self._registry.family(root)
        except KeyError:
            logger.warning("TSMOM: unknown family %s, target qty = 0", root)
            return 0
        # Notional per contract = latest price (in cents) × multiplier_cents / 100.
        # Example: ES at 528000c × 50 / 100 = 264_000c notional? no wait:
        # ES at $5280 (= 528_000c), $50/pt → notional per contract = $5280 × 50 = $264k.
        # In our cents convention: 528_000 × 50 = 26_400_000c = $264_000.
        notional_per_contract_cents = latest_price_cents * family.multiplier_cents
        if notional_per_contract_cents <= 0:
            return 0

        leverage = self._vol_target_leverage()
        # Macro-regime overlay scales gross exposure (never direction).
        target_notional = int(equity_cents * leverage * self._macro_exposure_multiplier)
        contracts = target_notional // notional_per_contract_cents
        # Uncapped here: max_contracts_per_family binds in _cap_live_position.
        contracts = max(0, contracts)
        return direction * int(contracts)

    def _cap_live_position(self, root: str, target: int) -> int:
        """Bound the LIVE position a rebalance leaves behind to +/-max_contracts_per_family.

        The order is ``target - current_live``, so it leaves exactly the target.
        Capping the target therefore refuses any opening beyond the cap, and a live
        position already beyond it (VXV26 -11 against 10) can only be reduced.
        """
        cap = self._tsmom_config.max_contracts_per_family
        capped = max(-cap, min(cap, target))
        self._log_on_change(
            f"cap:{root}",
            (target, capped) if capped != target else None,
            "TSMOM: %s target %+d capped to %+d (max_contracts_per_family=%d)",
            root,
            target,
            capped,
            cap,
            level=logging.INFO,
        )
        return capped

    def _log_on_change(
        self, key: str, value: object, msg: str, *args: Any, level: int = logging.WARNING
    ) -> None:
        """Log ``msg`` when ``value`` changes for ``key`` (None: nothing to log), once,
        not on every poll cycle while it holds."""
        if value is not None and self._logged.get(key) != value:
            logger.log(level, msg, *args)
        self._logged[key] = value

    def _vol_target_leverage(self) -> float:
        """Lookup live vol-target multiplier; fall back to 1.0 if unavailable."""
        if self._vol_tracker is None:
            return 1.0
        return self._vol_tracker.vol_target_leverage(
            target_vol=self._tsmom_config.target_vol_annualized,
            max_leverage=self._tsmom_config.max_leverage_per_family,
        )

    def _split_positions_by_root(
        self, positions: list[Position], as_of: date
    ) -> tuple[dict[str, int], dict[str, dict[str, int]], dict[str, dict[str, int]]]:
        """Signed contract counts per family root: LIVE, EXPIRED and UNDATABLE months.

        A month is expired once ``as_of`` is past its last trading day by the
        registry's own rule. A month the registry cannot date is kept apart, in
        neither count: the caller places no order for its root.
        """
        live: dict[str, int] = {}
        expired: dict[str, dict[str, int]] = {}
        undatable: dict[str, dict[str, int]] = {}
        for pos in positions:
            root = self._infer_root(pos.contract_id)
            if root is None:
                continue
            signed = pos.quantity if pos.side in (Side.BUY, Side.YES) else -pos.quantity
            state = is_expired(self._registry, pos.contract_id, as_of)
            if state is None:
                legs = undatable.setdefault(root, {})
                legs[pos.contract_id] = legs.get(pos.contract_id, 0) + signed
            elif state:
                legs = expired.setdefault(root, {})
                legs[pos.contract_id] = legs.get(pos.contract_id, 0) + signed
                self._log_on_change(
                    f"expired:{pos.contract_id}",
                    signed,
                    "TSMOM: held %s %+d is past its last trading day %s; quarantined, "
                    "not netted into %s (awaiting a final settlement, #2479 D2)",
                    pos.contract_id,
                    signed,
                    last_trading_day(self._registry, pos.contract_id),
                    root,
                )
            else:
                live[root] = live.get(root, 0) + signed
        return live, expired, undatable

    def _infer_root(self, contract_id: str) -> str | None:
        """Strip the trailing 3-char month-year suffix to get the root."""
        if len(contract_id) < 4:
            return None
        candidate = contract_id[:-3]
        if candidate in self._states:
            return candidate
        return None

    def _build_signal(
        self,
        root: str,
        series: list[ContinuousPoint],
        delta: int,
        ret: float,
        now: datetime,
    ) -> Signal | None:
        """Convert a desired delta into a Signal on the family's front-month
        contract id (the symbol the executor uses for the actual broker call).
        """
        if delta == 0:
            return None
        front = self._registry.front_month(root, as_of=now.date())
        signal_side = Side.BUY if delta > 0 else Side.SELL
        latest = series[-1].adjusted_settle_cents
        return Signal(
            contract_id=f"{root}{front.contract_month}",
            side=signal_side,
            quantity=abs(delta),
            price_cents=latest,
            edge_cents=int(abs(ret) * 100),
            model_prob=0.5 + min(0.49, abs(ret)),
            confidence=min(1.0, abs(ret) * 5.0),
            strategy=self.name,
            domain="futures",
            metadata={
                "tsmom_return": ret,
                "lookback_observations": self._tsmom_config.lookback_observations,
                "front_month": front.contract_month,
            },
        )
