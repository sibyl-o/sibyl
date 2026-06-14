"""Domain-agnostic copy trade executor.

Executes copy trades detected by the Polymarket wallet monitor.
Routes signals based on domain and source_exchange, integrating:
  - LeaderScorer for quality-weighted Kelly sizing
  - AdversarialDetector for pump-and-dump / herding protection
  - UniversalContractMatcher for cross-exchange price improvement
  - LeaderSettlementTracker for feedback loop recording
  - Market impact awareness (cap at % of orderbook liquidity)
  - Execution jitter (random delay to avoid detection)

Replaces the crypto-specific version at domains/crypto/copy_trade_executor.py.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sibyl.constants import IPC_BASE_DIR
from sibyl.domains.crypto.polymarket_wallet_monitor import LeaderSignal

if TYPE_CHECKING:
    from sibyl.execution.fill_probability import FillProbabilityModel
    from sibyl.execution.leader_scorer import LeaderScorer
    from sibyl.execution.leader_settlement_tracker import LeaderSettlementTracker
    from sibyl.execution.maker_taker import MakerTakerOptimizer
    from sibyl.execution.smart_order_router import SmartOrderRouter
    from sibyl.markets.base import MarketClient
    from sibyl.monitoring.adversarial import AdversarialDetector
    from sibyl.trading.regime_tactics import RegimeExecutionTactics
    from sibyl.trading.vol_tracker import VolatilityTracker

logger = logging.getLogger(__name__)


@dataclass
class CopyExecutorConfig:
    """Configuration for the domain-agnostic copy trade executor."""

    max_position_per_market: int = 10
    max_simultaneous_positions: int = 20
    max_slippage_cents: int = 3
    min_convergence: int = 2
    kelly_fraction_cap: float = 0.12
    bankroll_cents: int = 10_000
    convergence_weight: float = 0.3
    min_leader_roi: float = 0.0
    max_leader_rank: int = 200
    leader_buckets: list[str] = field(
        default_factory=lambda: ["conviction", "specialist", "active_trader", "grinder"]
    )
    # Kill switch
    max_daily_loss_cents: int = 500
    ipc_dir: str = IPC_BASE_DIR
    dry_run: bool = True
    # Leader quality scoring
    min_domain_affinity: float = 0.55
    min_quality_trades: int = 10
    # Adversarial protection
    enable_adversarial_checks: bool = True
    enable_jitter: bool = True
    # Cross-exchange routing
    enable_cross_exchange: bool = False
    # Data paths
    leader_data_path: str = "data/leader_trades.parquet"
    copy_trades_path: str = "data/copy_trades.jsonl"
    # Imp 1: Domain model blend
    enable_model_blend: bool = False
    model_blend_alpha: float = 0.4
    # Imp 2: Bayesian belief scaling
    enable_bayesian_scaling: bool = True
    # Imp 3: Leader correlation
    enable_leader_correlation: bool = False
    # Imp 4: Regime-conditional sizing
    enable_regime_sizing: bool = False
    base_min_edge_cents: int = 3
    # Imp 5: Maker positioning
    enable_maker_positioning: bool = False
    edge_half_life_hours: float = 2.0
    # Stale signal gate
    max_signal_age_seconds: float = 120.0
    # Smart venue routing
    enable_smart_routing: bool = False
    # Thompson bandit sizing (mutually exclusive with enable_bayesian_scaling)
    enable_thompson_sizing: bool = False
    # IPC position sync
    enable_ipc_position_sync: bool = False
    # Phase 3: Exit management
    enable_exit_management: bool = False
    exit_time_threshold_hours: float = 1.0
    profit_take_pct: float = 0.50
    stop_loss_cents: int = 15
    # Phase 3: Dynamic slippage
    enable_dynamic_slippage: bool = False
    # Phase 3: Partial profit-taking (scale-out)
    enable_scale_out: bool = False
    scale_out_threshold_cents: int = 15
    scale_out_fraction: float = 0.5
    # Phase 3: Market-level portfolio correlation
    enable_market_correlation: bool = False
    # Phase 3: Edge capture feedback
    enable_edge_capture_feedback: bool = False
    edge_capture_threshold: float = 0.7
    # Phase 3: Vol scaling (independent of regime sizing)
    enable_vol_scaling: bool = False
    # Behavioral cluster concentration discount
    enable_cluster_discount: bool = False
    cluster_data_path: str = "data/wallet_clusters.parquet"


def kelly_fraction(
    model_prob: float,
    entry_price_cents: int,
    cap: float,
) -> float:
    """Half-Kelly for binary contracts.

    model_prob: estimated probability (0-1)
    entry_price_cents: price in cents (1-99)
    cap: maximum fraction to risk
    """
    if entry_price_cents <= 0 or entry_price_cents >= 100:
        return 0.0
    b = (100.0 / entry_price_cents) - 1.0
    if b <= 0:
        return 0.0
    f = (model_prob * (b + 1.0) - 1.0) / b
    # Half-Kelly for safety
    f = f * 0.5
    return max(0.0, min(f, cap))


class CopyTradeExecutor:
    """Domain-agnostic executor for copy trades.

    Integrates leader scoring, adversarial detection, cross-exchange
    matching, and settlement tracking for a complete copy trade pipeline.

    Risk checks:
      1. Kill switch (daily loss limit)
      2. Position limits (per market + total)
      3. Max slippage from leader entry price
      4. Convergence filter
      5. Leader quality filter (bucket, ROI, rank)
      6. Leader domain affinity gate
      7. Adversarial pattern detection
      8. Market impact cap

    Writes fills to IPC file for OCaml reconciliation.
    """

    def __init__(
        self,
        config: CopyExecutorConfig | None = None,
        polymarket_client: MarketClient | None = None,
        kalshi_client: MarketClient | None = None,
        scorer: LeaderScorer | None = None,
        adversarial: AdversarialDetector | None = None,
        settlement_tracker: LeaderSettlementTracker | None = None,
        contract_matcher: Any = None,
        # Imp 1: domain model blend
        model_prob_fn: Callable[[str, str, str], float | None] | None = None,
        # Imp 3: leader correlation
        correlation_tracker: Any = None,
        # Imp 4: regime sizing
        regime_tactics: RegimeExecutionTactics | None = None,
        vol_tracker: VolatilityTracker | None = None,
        # Imp 5: maker positioning
        fill_model: FillProbabilityModel | None = None,
        maker_taker: MakerTakerOptimizer | None = None,
        # Imp 7: smart venue routing
        smart_router: SmartOrderRouter | None = None,
        # Imp 8: Thompson bandit leader weighting
        leader_bandit: Any = None,
        # Main system kill switch check (injected from RiskManager)
        system_kill_switch_fn: Callable[[], bool] | None = None,
        # Full risk pipeline check (PositionLimits, LiquidityGate, FeatureHealth,
        # CVaRGate, DriftGate). Pre-2026-04-19 the copy executor only checked the
        # kill switch and skipped the other 5 layers — architectural drift flagged
        # by the audit. Caller injects a check_signal_fn that wraps the per-process
        # RiskManager. Returning (False, reason_str) blocks the order and is logged
        # to the audit trail.
        risk_check_fn: Callable[[Any], tuple[bool, str]] | None = None,
    ):
        self.config = config or CopyExecutorConfig()
        self._system_kill_switch_fn = system_kill_switch_fn
        self._risk_check_fn = risk_check_fn
        self._poly_client = polymarket_client
        self._kalshi_client = kalshi_client
        self._scorer = scorer
        self._adversarial = adversarial
        self._tracker = settlement_tracker
        self._matcher = contract_matcher
        self._model_prob_fn = model_prob_fn
        self._correlation_tracker = correlation_tracker
        self._regime_tactics = regime_tactics
        self._vol_tracker = vol_tracker
        self._fill_model = fill_model
        self._maker_taker = maker_taker
        self._smart_router = smart_router
        self._leader_bandit = leader_bandit

        logger.info(
            "CopyTradeExecutor: dry_run=%s, bankroll=%d¢, max_pos=%d",
            self.config.dry_run,
            self.config.bankroll_cents,
            self.config.max_simultaneous_positions,
        )

        # token_id -> quantity held
        self._positions: dict[str, int] = {}
        self._position_sides: dict[str, str] = {}  # Exec C4: track BUY/SELL per position
        # token_id -> leader wallet for active positions (Imp 3)
        self._active_leaders: dict[str, str] = {}
        # token_id -> (entry_price_cents, entry_time, side) for exit management
        self._position_entries: dict[str, tuple[int, float, str]] = {}
        self._daily_pnl_cents: int = 0
        self._daily_pnl_reset_day: str = ""
        self._kill_switch_active: bool = False
        self._pnl_state_path = Path(self.config.ipc_dir) / "copy_pnl_state.json"
        self._load_pnl_state()
        self._orders_placed: int = 0
        self._orders_filled: int = 0

        # Behavioral cluster assignments (loaded from parquet)
        self._cluster_assignments: dict[str, int] = {}
        if self.config.enable_cluster_discount:
            self._load_cluster_assignments()
        # Imp 6: herding penalties from batch (token_id -> penalty)
        self._herding_penalties: dict[str, float] = {}
        # IPC position sync cooldown
        self._last_ipc_sync: float = 0.0
        # Edge capture tracking
        self._edge_captures: list[float] = []
        self._fill_model_probs: dict[str, float] = {}  # token_id -> model_prob at fill

    def _load_pnl_state(self) -> None:
        """Load persisted daily PnL state from disk (survives restarts)."""
        try:
            if self._pnl_state_path.exists():
                data = json.loads(self._pnl_state_path.read_text())
                self._daily_pnl_cents = data.get("daily_pnl_cents", 0)
                self._daily_pnl_reset_day = data.get("daily_pnl_reset_day", "")
                self._kill_switch_active = data.get("kill_switch_active", False)
                logger.info(
                    "Loaded PnL state: day=%s pnl=%d kill_switch=%s",
                    self._daily_pnl_reset_day,
                    self._daily_pnl_cents,
                    self._kill_switch_active,
                )
        except Exception:
            logger.debug("Failed to load PnL state", exc_info=True)

    def _load_cluster_assignments(self) -> None:
        """Load wallet cluster assignments from parquet."""
        try:
            cluster_path = Path(self.config.cluster_data_path)
            if cluster_path.exists():
                import pandas as pd

                df = pd.read_parquet(cluster_path)
                self._cluster_assignments = {
                    row["wallet"]: int(row["cluster_id"]) for _, row in df.iterrows()
                }
                logger.info(
                    "Loaded %d cluster assignments from %s",
                    len(self._cluster_assignments),
                    cluster_path,
                )
        except Exception:
            logger.debug("Failed to load cluster assignments", exc_info=True)

    def _persist_pnl_state(self) -> None:
        """Persist daily PnL state to disk so kill switch survives restarts."""
        try:
            self._pnl_state_path.parent.mkdir(parents=True, exist_ok=True)
            data = {
                "daily_pnl_cents": self._daily_pnl_cents,
                "daily_pnl_reset_day": self._daily_pnl_reset_day,
                "kill_switch_active": self._kill_switch_active,
                "updated_at": datetime.now(UTC).isoformat(),
            }
            self._pnl_state_path.write_text(json.dumps(data))
        except Exception:
            logger.debug("Failed to persist PnL state", exc_info=True)

    @property
    def active_position_count(self) -> int:
        return sum(1 for qty in self._positions.values() if qty > 0)

    def _check_kill_switch(self) -> bool:
        """Check if kill switch should be active."""
        today = datetime.now(UTC).strftime("%Y-%m-%d")
        if today != self._daily_pnl_reset_day:
            self._daily_pnl_cents = 0
            self._daily_pnl_reset_day = today
            self._kill_switch_active = False
            self._persist_pnl_state()

        if self._daily_pnl_cents <= -self.config.max_daily_loss_cents:
            if not self._kill_switch_active:
                logger.warning(
                    "Kill switch triggered: daily loss %d cents exceeds limit %d",
                    -self._daily_pnl_cents,
                    self.config.max_daily_loss_cents,
                )
                self._kill_switch_active = True
                self._persist_pnl_state()
            return True
        return False

    def should_exit_position(
        self,
        token_id: str,
        current_price_cents: int,
        time_to_resolution_hours: float,
    ) -> dict | None:
        """Check if an existing position should be exited.

        Returns exit info dict with reason, or None if no exit needed.

        Exit rules (checked in order):
          1. Time-decay: flatten if time_to_resolution < threshold
          2. Profit-take: exit if unrealized gain > profit_take_pct of max possible
          3. Stop-loss: exit if price moved against by stop_loss_cents
        """
        if not self.config.enable_exit_management:
            return None
        entry = self._position_entries.get(token_id)
        if entry is None:
            return None
        entry_price, _entry_time, side = entry
        qty = self._positions.get(token_id, 0)
        if qty <= 0:
            return None

        # Rule 1: Time-decay exit (skip if TTR unknown/negative)
        if 0 < time_to_resolution_hours < self.config.exit_time_threshold_hours:
            return {
                "token_id": token_id,
                "reason": "time_decay",
                "exit_price_cents": current_price_cents,
                "quantity": qty,
                "time_to_resolution_hours": time_to_resolution_hours,
            }

        # Rule 2: Profit-take exit
        if side == "BUY":
            max_profit = 100 - entry_price
            unrealized = current_price_cents - entry_price
        else:
            max_profit = entry_price
            unrealized = entry_price - current_price_cents

        if max_profit > 0 and unrealized > 0:
            gain_pct = unrealized / max_profit
            if gain_pct >= self.config.profit_take_pct:
                return {
                    "token_id": token_id,
                    "reason": "profit_take",
                    "exit_price_cents": current_price_cents,
                    "quantity": qty,
                    "gain_pct": gain_pct,
                }

        # Rule 3: Stop-loss exit
        if side == "BUY":
            adverse_move = entry_price - current_price_cents
        else:
            adverse_move = current_price_cents - entry_price

        if adverse_move >= self.config.stop_loss_cents:
            return {
                "token_id": token_id,
                "reason": "stop_loss",
                "exit_price_cents": current_price_cents,
                "quantity": qty,
                "adverse_cents": adverse_move,
            }

        return None

    def compute_scale_out(
        self,
        token_id: str,
        current_price_cents: int,
    ) -> int:
        """Compute how many contracts to scale out of a position.

        Returns 0 if no scale-out needed, otherwise the quantity to reduce.
        Triggers when unrealized gain exceeds scale_out_threshold_cents.
        """
        if not self.config.enable_scale_out:
            return 0
        entry = self._position_entries.get(token_id)
        if entry is None:
            return 0
        entry_price, _entry_time, side = entry
        qty = self._positions.get(token_id, 0)
        if qty <= 1:
            return 0

        if side == "BUY":
            unrealized = current_price_cents - entry_price
        else:
            unrealized = entry_price - current_price_cents

        if unrealized >= self.config.scale_out_threshold_cents:
            return max(1, int(qty * self.config.scale_out_fraction))
        return 0

    def _filter_signal(self, signal: LeaderSignal) -> str | None:
        """Check if signal passes all filters. Returns rejection reason or None."""
        if self._kill_switch_active or self._check_kill_switch():
            return "kill_switch"

        if self.active_position_count >= self.config.max_simultaneous_positions:
            return "max_positions"

        if signal.token_id in self._positions and self._positions[signal.token_id] > 0:
            return "already_positioned"

        if signal.leader_bucket not in self.config.leader_buckets:
            return "bucket_filter"

        if signal.leader_roi < self.config.min_leader_roi:
            return "roi_filter"

        if signal.leader_rank > self.config.max_leader_rank:
            return "rank_filter"

        if signal.convergence_count < self.config.min_convergence:
            return "convergence_filter"

        # Don't enter positions that would immediately trigger time-decay exit
        # Negative TTR means unknown expiry — treat as far from expiry
        if self.config.enable_exit_management:
            ttr = getattr(signal, "time_to_resolution_hours", None)
            if ttr is not None and 0 < ttr < self.config.exit_time_threshold_hours:
                return "near_expiry"

        # Stale signal gate
        detected_at = getattr(signal, "detected_at", None)
        if detected_at:
            try:
                detected = datetime.fromisoformat(str(detected_at))
                if detected.tzinfo is None:
                    detected = detected.replace(tzinfo=UTC)
                age_s = (datetime.now(UTC) - detected).total_seconds()
                if age_s > self.config.max_signal_age_seconds:
                    return f"stale_{int(age_s)}s"
            except (ValueError, TypeError):
                pass

        # Slippage check (with optional dynamic scaling)
        if signal.side == "BUY":
            current_price = signal.current_yes_ask
        else:
            current_price = signal.current_yes_bid
        slippage = abs(current_price - signal.leader_price_cents)
        effective_slippage: float = float(self.config.max_slippage_cents)
        if self.config.enable_dynamic_slippage:
            spread = signal.current_yes_ask - signal.current_yes_bid
            effective_slippage *= max(1.0, spread / 2.0)
            ttr = getattr(signal, "time_to_resolution_hours", None)
            if ttr is not None and ttr < 4.0:
                effective_slippage *= 1.5
        if slippage > effective_slippage:
            return f"slippage_{slippage}c"

        # Leader quality gate (Phase 2C)
        if self._scorer is not None:
            quality = self._scorer.score(signal.leader_wallet)
            domain = getattr(signal, "domain", "general")
            domain_fit = self._scorer.domain_affinity(signal.leader_wallet, domain)

            if (
                domain_fit < self.config.min_domain_affinity
                and quality.n_trades_30d > self.config.min_quality_trades
            ):
                return "domain_affinity_filter"

        # Adversarial checks (Phase 5)
        if self.config.enable_adversarial_checks and self._adversarial is not None:
            if self._adversarial.is_pump_and_dump(signal.leader_wallet):
                return "pump_and_dump"

        return None

    def _compute_size(self, signal: LeaderSignal) -> int:
        """Compute order size via Kelly + convergence + quality + overlays.

        Flow:
          1. entry_price from signal
          2. model_prob: blend domain model + leader_confidence     [Imp 1]
          3. effective_kelly_cap: regime-adjusted                   [Imp 4]
          4. base_f = kelly_fraction(model_prob, entry_price, cap)
          5. convergence boost
          6. cap f at effective_kelly_cap
          7. leader correlation discount                            [Imp 3]
          8. quality scaling (existing LeaderScorer composite)
          9. Bayesian belief scaling                                [Imp 2]
         10. herding penalty                                        [Imp 6]
         11. vol_tracker kelly_scale                                [Imp 4]
         12. f <= 0 → return 0
         13. quantity = bankroll * f / entry_price
         14. min(quantity, max_position_per_market)
         15. market impact cap (existing)
        """
        if signal.side == "BUY":
            entry_price = signal.current_yes_ask
        else:
            entry_price = signal.current_yes_bid

        domain = getattr(signal, "domain", "general")

        # [Imp 1] Blend domain model probability with leader confidence
        model_prob = signal.leader_confidence
        if self.config.enable_model_blend and self._model_prob_fn is not None:
            domain_prob = self._model_prob_fn(signal.token_id, signal.market_title, domain)
            if domain_prob is not None:
                alpha = self.config.model_blend_alpha
                model_prob = alpha * domain_prob + (1.0 - alpha) * signal.leader_confidence

        # [Imp 4] Regime-adjusted Kelly cap
        effective_kelly_cap = self.config.kelly_fraction_cap
        if self.config.enable_regime_sizing and self._regime_tactics is not None:
            regime = self._read_regime()
            _, effective_kelly_cap = self._regime_tactics.adjust(
                self.config.base_min_edge_cents, self.config.kelly_fraction_cap, regime
            )

        base_f = kelly_fraction(
            model_prob=model_prob,
            entry_price_cents=entry_price,
            cap=effective_kelly_cap,
        )

        # Convergence boost
        boost = 1.0 + max(0, signal.convergence_count - 1) * self.config.convergence_weight
        f = min(base_f * boost, effective_kelly_cap)

        # [Imp 3] Leader correlation discount
        if self.config.enable_leader_correlation and self._correlation_tracker is not None:
            active_wallets = list(set(self._active_leaders.values()))
            f *= self._correlation_tracker.convergence_discount(
                signal.leader_wallet, active_wallets
            )

        # [Phase 3 GAP 4] Market-level portfolio correlation discount
        if self.config.enable_market_correlation and self._correlation_tracker is not None:
            active_tokens = [t for t, q in self._positions.items() if q > 0]
            f *= self._correlation_tracker.portfolio_correlation_discount(
                signal.token_id, active_tokens
            )

        # [Cluster] Behavioral cluster concentration discount
        if self.config.enable_cluster_discount and self._cluster_assignments:
            active_wallets_for_cluster = list(set(self._active_leaders.values()))
            from sibyl.execution.wallet_cluster import WalletClusterer

            f *= WalletClusterer.cluster_concentration_discount(
                signal.leader_wallet, active_wallets_for_cluster, self._cluster_assignments
            )

        # Quality scaling (Phase 2C)
        if self._scorer is not None:
            quality = self._scorer.score(signal.leader_wallet)
            f *= quality.composite_score

        # [Imp 2] Bayesian belief scaling OR Thompson bandit (mutually exclusive)
        if self.config.enable_thompson_sizing and self._leader_bandit is not None:
            f *= self._leader_bandit.sample_weight(signal.leader_wallet)
        elif self.config.enable_bayesian_scaling and self._tracker is not None:
            belief = self._tracker.get_belief(signal.leader_wallet)
            f *= belief.mean  # Beta(2,2) prior → 0.5; rises with wins

        # [Imp 6] Herding penalty from batch
        herd_penalty = self._herding_penalties.get(signal.token_id, 1.0)
        if herd_penalty < 1.0:
            f *= herd_penalty

        # [Phase 3 GAP 6] Edge capture feedback
        if self.config.enable_edge_capture_feedback:
            ecr = self.edge_capture_ratio
            if ecr < self.config.edge_capture_threshold:
                f *= ecr

        # [Imp 4] Volatility scaling
        if self.config.enable_regime_sizing and self._vol_tracker is not None:
            f *= self._vol_tracker.kelly_scale()

        # [Phase 3 GAP 7] Independent vol scaling
        if (
            self.config.enable_vol_scaling
            and not self.config.enable_regime_sizing
            and self._vol_tracker is not None
        ):
            f *= self._vol_tracker.kelly_scale()

        if f <= 0:
            return 0

        position_value = self.config.bankroll_cents * f
        quantity = int(position_value / entry_price) if entry_price > 0 else 0
        quantity = min(quantity, self.config.max_position_per_market)

        # Market impact cap (Phase 5B)
        if self._adversarial is not None:
            # Use ask side quantity as proxy for visible liquidity.
            # The 5x multiplier is a heuristic: leader_size represents
            # observed fill size, and total visible liquidity on the ask
            # side is typically 3-10x a single trade.  The floor of 100
            # prevents division-by-zero in thin markets.  Both are
            # conservative estimates — real impact depends on full book
            # depth which is not available from IPC signals.
            visible_liquidity = max(signal.leader_size * 5, 100)
            quantity = self._adversarial.cap_for_impact(quantity, visible_liquidity)

        return quantity

    def _read_regime(self) -> int | None:
        """Read current regime from IPC file."""
        regime_path = Path(self.config.ipc_dir) / "regime.json"
        try:
            data = json.loads(regime_path.read_text())
            val = data.get("regime")
            return int(val) if val is not None else None
        except Exception:
            return None

    def _sync_ocaml_positions(self) -> None:
        """Read OCaml position ledger to prevent double-entry."""
        if not self.config.enable_ipc_position_sync:
            return
        now = time.monotonic()
        if now - self._last_ipc_sync < 5.0:
            return
        self._last_ipc_sync = now
        pos_path = Path(self.config.ipc_dir) / "positions.json"
        try:
            data = json.loads(pos_path.read_text())
            for token_id, qty in data.get("positions", {}).items():
                if qty > 0 and token_id not in self._positions:
                    self._positions[token_id] = qty
                    logger.debug("IPC sync: added position %s=%d from OCaml", token_id[:10], qty)
        except Exception:
            # Best-effort DX position sync — positions.json is routinely absent
            # when the OCaml DX engine isn't running, so this stays at debug to
            # avoid log spam. exc_info captures the cause instead of a silent
            # `pass` swallowing it (a malformed payload would otherwise be
            # invisible).
            logger.debug("IPC position sync failed for %s", pos_path, exc_info=True)

    def on_copy_settlement(self, token_id: str, entry_price: int, outcome: bool) -> None:
        """Track edge capture and accumulate daily PnL after settlement."""
        # Exec C4: Check position side — BUY(YES) and SELL(NO) have different PnL
        # For YES position: win = 100 - entry, lose = -entry
        # For NO/SELL position (short): win = entry, lose = -(100 - entry)
        _side = self._position_sides.get(token_id, "BUY")
        if _side == "SELL":
            pnl_cents = entry_price if not outcome else -(100 - entry_price)
        else:
            pnl_cents = (100 - entry_price) if outcome else (-entry_price)
        qty = self._positions.get(token_id, 1)
        self._daily_pnl_cents += pnl_cents * qty
        self._persist_pnl_state()

        model_prob = self._fill_model_probs.pop(token_id, None)
        if model_prob is None:
            return
        predicted_edge = abs(model_prob * 100 - entry_price)
        realized_edge = float(100 - entry_price) if outcome else float(-entry_price)
        if predicted_edge > 0:
            self._edge_captures.append(realized_edge / predicted_edge)
        if self.edge_capture_ratio < 0.5 and len(self._edge_captures) >= 10:
            logger.warning(
                "Edge capture ratio %.2f below 0.5 threshold (%d samples)",
                self.edge_capture_ratio,
                len(self._edge_captures),
            )

    @property
    def edge_capture_ratio(self) -> float:
        """Rolling edge capture ratio over last 50 settlements."""
        if len(self._edge_captures) < 10:
            return 1.0
        recent = self._edge_captures[-50:]
        return sum(recent) / len(recent)

    async def execute_signal(self, signal: LeaderSignal) -> dict | None:
        """Execute a copy trade signal. Returns fill info or None.

        Applies all risk filters, computes Kelly sizing, optionally
        checks cross-exchange prices, places order (or logs in dry_run mode).
        """
        # Check main system kill switch FIRST — before any processing,
        # including dry-run. This prevents accumulating phantom positions
        # when the main system has halted trading.
        if self._system_kill_switch_fn is not None and self._system_kill_switch_fn():
            logger.warning("Copy trade blocked: main system kill switch is active")
            return None

        self._sync_ocaml_positions()
        rejection = self._filter_signal(signal)
        if rejection:
            logger.debug(
                "Signal rejected (%s): %s %s %s [%s]",
                rejection,
                signal.leader_name,
                signal.side,
                signal.token_id[:10],
                getattr(signal, "domain", "?"),
            )
            return None

        # Execution jitter (Phase 5C)
        if self.config.enable_jitter and self._adversarial is not None:
            jitter = self._adversarial.get_jitter_seconds()
            await asyncio.sleep(jitter)

        quantity = self._compute_size(signal)
        if quantity <= 0:
            logger.debug("Zero size for signal: %s", signal.token_id[:10])
            return None

        entry_price = signal.current_yes_ask if signal.side == "BUY" else signal.current_yes_bid
        domain = getattr(signal, "domain", "general")
        source_exchange = getattr(signal, "source_exchange", "polymarket")
        order_style = "taker"

        # [Imp 5] Maker/taker positioning
        if self.config.enable_maker_positioning and self._maker_taker is not None:
            spread = signal.current_yes_ask - signal.current_yes_bid
            mid = (signal.current_yes_bid + signal.current_yes_ask) // 2
            # Recompute model_prob for edge calculation (same logic as _compute_size)
            m_prob = signal.leader_confidence
            if self.config.enable_model_blend and self._model_prob_fn is not None:
                d_prob = self._model_prob_fn(signal.token_id, signal.market_title, domain)
                if d_prob is not None:
                    m_prob = (
                        self.config.model_blend_alpha * d_prob
                        + (1.0 - self.config.model_blend_alpha) * signal.leader_confidence
                    )
            edge = abs(m_prob * 100.0 - mid)
            fill_prob = 0.5
            if self._fill_model is not None and self._fill_model.is_fitted:
                fill_prob = self._fill_model.predict(
                    spread_bps=spread * 100,
                    depth_ratio=max(1.0, signal.leader_size / max(quantity, 1)),
                    mid_vol=0.02,
                    size_pct=quantity / max(signal.leader_size * 5, 100),
                    horizon_s=self.config.edge_half_life_hours * 3600,
                )
            decision = self._maker_taker.recommend(
                edge, fill_prob, float(spread), self.config.edge_half_life_hours
            )
            if decision.style == "maker":
                order_style = "maker"
                if signal.side == "BUY":
                    entry_price = signal.current_yes_bid + 1
                else:
                    entry_price = signal.current_yes_ask - 1

        # Smart venue routing (Phase 2 Imp 7)
        execution_exchange = source_exchange
        if self.config.enable_smart_routing and self._smart_router is not None:
            try:
                route = self._smart_router.route(
                    contract_id=signal.token_id,
                    side=signal.side,
                    quantity=quantity,
                )
                venue = getattr(route, "venue", source_exchange)
                if route is not None and venue != source_exchange:
                    execution_exchange = route.venue
                    if hasattr(route, "price_cents") and route.price_cents is not None:
                        entry_price = route.price_cents
            except Exception as e:
                logger.debug("Smart routing failed, using source exchange: %s", e)

        # Store model_prob for edge capture tracking
        m_prob_for_tracking = signal.leader_confidence
        if self.config.enable_model_blend and self._model_prob_fn is not None:
            d_prob = self._model_prob_fn(signal.token_id, signal.market_title, domain)
            if d_prob is not None:
                m_prob_for_tracking = (
                    self.config.model_blend_alpha * d_prob
                    + (1.0 - self.config.model_blend_alpha) * signal.leader_confidence
                )
        self._fill_model_probs[signal.token_id] = m_prob_for_tracking

        fill_info: dict[str, Any] = {
            "token_id": signal.token_id,
            "side": signal.side,
            "quantity": quantity,
            "price_cents": entry_price,
            "leader": signal.leader_name,
            "convergence": signal.convergence_count,
            "domain": domain,
            "source_exchange": source_exchange,
            "execution_exchange": execution_exchange,
            "order_style": order_style,
            "timestamp": datetime.now(UTC).isoformat(),
            "dry_run": self.config.dry_run,
            "model_prob": m_prob_for_tracking,
        }

        # Cross-exchange price check (Phase 4B)
        if (
            self.config.enable_cross_exchange
            and self._matcher is not None
            and self._kalshi_client is not None
        ):
            try:
                match = await self._matcher.find_matches(
                    token_id=signal.token_id,
                    market_title=signal.market_title,
                    domain=domain,
                    kalshi_markets=[],  # Would be populated from live Kalshi data
                )
                if match is not None and match.kalshi_price_cents is not None:
                    # Compare prices: prefer better price
                    if signal.side == "BUY" and match.kalshi_price_cents < entry_price:
                        fill_info["execution_exchange"] = "kalshi"
                        fill_info["kalshi_ticker"] = match.kalshi_ticker
                        entry_price = match.kalshi_price_cents
                        fill_info["price_cents"] = entry_price
                    elif signal.side == "SELL" and match.kalshi_price_cents > entry_price:
                        fill_info["execution_exchange"] = "kalshi"
                        fill_info["kalshi_ticker"] = match.kalshi_ticker
                        entry_price = match.kalshi_price_cents
                        fill_info["price_cents"] = entry_price
            except Exception as e:
                logger.debug("Cross-exchange check failed: %s", e)

        # Risk pipeline runs in BOTH dry_run (paper) and live mode — paper books
        # without risk checks accumulate phantom positions that don't reflect
        # what live would actually trade, defeating the point of paper testing.
        # This was a known bypass: pre-2026-04-19 the dry_run branch sat above
        # the risk_check_fn block so paper trades skipped all 6 layers.
        if self._risk_check_fn is not None:
            try:
                ok, reason = self._risk_check_fn(
                    {
                        "contract_id": signal.token_id,
                        "side": signal.side,
                        "price_cents": entry_price,
                        "quantity": quantity,
                        "model_prob": m_prob_for_tracking,
                        "strategy": "copy_trader",
                        "domain": domain,
                        "execution_exchange": fill_info.get("execution_exchange"),
                    }
                )
                if not ok:
                    logger.warning(
                        "Copy trade BLOCKED by risk pipeline (%s): %s %d %s @%dc%s",
                        reason,
                        signal.side,
                        quantity,
                        signal.token_id[:10],
                        entry_price,
                        " [DRY RUN]" if self.config.dry_run else "",
                    )
                    self._orders_blocked = getattr(self, "_orders_blocked", 0) + 1
                    return None
            except Exception as e:
                logger.error(
                    "Risk check raised %s — refusing order: %s",
                    type(e).__name__,
                    e,
                )
                return None

        if self.config.dry_run:
            # Enforce max_position_per_market even in dry-run mode so
            # simulated positions stay realistic and don't exceed limits.
            current_pos = self._positions.get(signal.token_id, 0)
            booked = min(quantity, max(0, self.config.max_position_per_market - current_pos))
            if booked <= 0:
                logger.debug(
                    "DRY RUN: skip %s — already at max position %d",
                    signal.token_id[:10],
                    current_pos,
                )
                return None
            logger.info(
                "DRY RUN: %s %d @ %dc (%s, conv=%d, domain=%s)",
                signal.side,
                booked,
                entry_price,
                signal.leader_name,
                signal.convergence_count,
                domain,
            )
            self._positions[signal.token_id] = current_pos + booked
            self._active_leaders[signal.token_id] = signal.leader_wallet
            self._position_entries[signal.token_id] = (
                entry_price,
                time.monotonic(),
                signal.side,
            )
            self._orders_placed += 1

            # Record for settlement tracking (Phase 3B)
            self._record_copy_trade(signal, quantity, entry_price)
            return fill_info

        # Live execution (risk pipeline already ran above for both dry_run
        # and live paths — this branch only handles the actual order placement).
        client = self._poly_client
        if fill_info.get("execution_exchange") == "kalshi" and self._kalshi_client is not None:
            client = self._kalshi_client

        if client is None:
            logger.warning(
                "No client configured for %s, skipping execution",
                fill_info.get("execution_exchange"),
            )
            return None

        try:
            from sibyl.markets.base import Order, Side

            order = Order(
                order_id=f"copy_{uuid.uuid4().hex[:16]}",
                contract_id=signal.token_id,
                # Exec C2: Map correctly — BUY→YES (enter), SELL→SELL (exit position)
                side=Side.YES if signal.side == "BUY" else Side.SELL,
                price_cents=entry_price,
                quantity=quantity,
                strategy="copy_trader",
            )
            result = await client.place_order(order)
            self._orders_placed += 1
            # Exec C1: Only count as filled if order actually filled (not resting)
            if getattr(result, "status", "filled") == "filled":
                self._orders_filled += 1
                self._positions[signal.token_id] = (
                    self._positions.get(signal.token_id, 0) + quantity
                )
            else:
                logger.info(
                    "Order %s placed but not immediately filled (status=%s)",
                    order.order_id[:8],
                    getattr(result, "status", "unknown"),
                )
            self._active_leaders[signal.token_id] = signal.leader_wallet
            self._position_entries[signal.token_id] = (
                entry_price,
                time.monotonic(),
                signal.side,
            )
            fill_info["order_id"] = result.order_id
            fill_info["dry_run"] = False
            logger.info(
                "FILLED: %s %d @ %dc (%s, conv=%d, domain=%s) order=%s",
                signal.side,
                quantity,
                entry_price,
                signal.leader_name,
                signal.convergence_count,
                domain,
                result.order_id,
            )

            self._record_copy_trade(signal, quantity, entry_price)
            return fill_info
        except Exception as e:
            logger.error("Order placement failed: %s", e)
            return None

    def _record_copy_trade(self, signal: LeaderSignal, quantity: int, price_cents: int) -> None:
        """Record copy trade for settlement tracking."""
        if self._tracker is None:
            return
        try:
            from sibyl.execution.leader_settlement_tracker import CopyTradeRecord

            record = CopyTradeRecord(
                token_id=signal.token_id,
                leader_wallet=signal.leader_wallet,
                leader_name=signal.leader_name,
                domain=getattr(signal, "domain", "general"),
                side=signal.side,
                entry_price_cents=price_cents,
                quantity=quantity,
                executed_at=datetime.now(UTC),
                source_exchange=getattr(signal, "source_exchange", "polymarket"),
            )
            self._tracker.track_copy_trade(record)
        except Exception as e:
            logger.debug("Failed to record copy trade: %s", e)

        # Also record in adversarial detector
        if self._adversarial is not None:
            self._adversarial.record_entry(
                wallet=signal.leader_wallet,
                token_id=signal.token_id,
                side=signal.side,
                price_cents=price_cents,
            )

    async def execute_batch(self, signals: list[LeaderSignal]) -> list[dict]:
        """Execute multiple signals, returning list of fills."""
        # [Imp 6] Check herding before executing and store penalties
        self._herding_penalties = {}
        if self.config.enable_adversarial_checks and self._adversarial is not None:
            herd_penalties = self._adversarial.check_herding_velocity(
                [s.to_dict() for s in signals]
            )
            for signal in signals:
                penalty = herd_penalties.get(signal.token_id, 1.0)
                if penalty < 1.0:
                    self._herding_penalties[signal.token_id] = penalty
                    logger.info(
                        "Herding penalty %.2f for %s",
                        penalty,
                        signal.token_id[:10],
                    )

        fills = []
        for signal in signals:
            fill = await self.execute_signal(signal)
            if fill:
                fills.append(fill)

        # Clear after batch
        self._herding_penalties = {}
        return fills

    def write_fills_ipc(self, fills: list[dict]) -> None:
        """Write fill records to IPC for OCaml reconciliation."""
        if not fills:
            return

        import os
        import tempfile

        from sibyl.domains.crypto.polymarket_wallet_monitor import _json_dumps_pretty

        ipc_dir = Path(self.config.ipc_dir)
        ipc_dir.mkdir(parents=True, exist_ok=True)
        ipc_path = ipc_dir / "copy_fills.json"

        payload: dict[str, Any] = {
            "fills": fills,
            "updated_at": datetime.now(UTC).isoformat(),
            "positions": {k: v for k, v in self._positions.items() if v > 0},
            "orders_placed": self._orders_placed,
            "orders_filled": self._orders_filled,
        }
        data = _json_dumps_pretty(payload) + b"\n"

        tmp_fd, tmp_path = tempfile.mkstemp(dir=str(ipc_dir), suffix=".tmp", prefix="copy_fills_")
        try:
            os.write(tmp_fd, data)
            os.close(tmp_fd)
            tmp_fd = -1
            Path(tmp_path).rename(ipc_path)
        except Exception:
            if tmp_fd >= 0:
                os.close(tmp_fd)
            Path(tmp_path).unlink(missing_ok=True)
            raise

    @property
    def stats(self) -> dict:
        return {
            "active_positions": self.active_position_count,
            "orders_placed": self._orders_placed,
            "orders_filled": self._orders_filled,
            "daily_pnl_cents": self._daily_pnl_cents,
            "kill_switch_active": self._kill_switch_active,
            "dry_run": self.config.dry_run,
        }
