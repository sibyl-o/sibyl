"""
Unified risk gate orchestrator for prediction market trading.

Runs every signal through the full risk hierarchy before allowing execution:

    Layer 1: KILL SWITCH       — Block if emergency shutdown is active (cheapest, highest severity)
    Layer 2: POSITION LIMITS   — Check/reduce position size, exposure, correlation
    Layer 2.5: VPIN            — Order-flow toxicity (when configured)
    Layer 2.6: MARGIN GATE     — Block when futures margin would breach soft-block
    Layer 3: LIQUIDITY GATE    — Block or scale on thin order books
    Layer 4: FEATURE HEALTH    — Block if data pipeline is degraded
    Layer 5: CVAR GATE         — Scale/block on EVT tail risk (GPD-based CVaR)
    Layer 6: DRIFT GATE        — Scale position sizes when calibration drift detected

The risk manager is the single entry point for all risk checks. Strategies
produce Signals, the risk manager validates them, and only approved signals
reach the trade executor.

Usage:
    from sibyl.risk.risk_manager import RiskManager, RiskManagerConfig

    rm = RiskManager(bankroll_cents=100_000)
    result = rm.check_signal(signal, features, positions)
    if result.approved:
        executor.submit(result.signal)  # May have reduced quantity
    else:
        logger.warning("Blocked: %s", result.reason)
"""

from __future__ import annotations

import copy
import logging
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sibyl.log_config import log_timing

if TYPE_CHECKING:
    from sibyl.learning.autoencoder_drift import AutoencoderDriftDetector
    from sibyl.learning.feature_drift import PCADriftDetector
    from sibyl.learning.online_feature_selection import OnlineFeatureSelector
    from sibyl.monitoring.flash_crash import FlashCrashDetector
    from sibyl.monitoring.psi_monitor import FeaturePSIMonitor
    from sibyl.risk.tail_risk import CVaRCheckResult, CVaRGate
    from sibyl.risk.vpin_gate import VPINEstimator

from sibyl.civil import Basis
from sibyl.markets.base import OrderBook, Position
from sibyl.risk.drift_gate import DriftGate, DriftGateResult
from sibyl.risk.feature_health import (
    FeatureHealthChecker,
    HealthCheckResult,
    HealthConfig,
)
from sibyl.risk.kill_switch import KillSwitch, KillSwitchConfig, KillSwitchEvent
from sibyl.risk.liquidity_gate import LiquidityCheckResult, LiquidityConfig, LiquidityGate
from sibyl.risk.margin_gate import MarginGate, MarginGateResult
from sibyl.risk.position_limits import LimitCheckResult, LimitConfig, PositionLimitChecker
from sibyl.trading.signal import Signal

logger = logging.getLogger(__name__)


def _resolve_day_basis(name: str | None) -> Basis | None:
    """``"KALSHI_ET"`` -> :class:`Basis`; ``None`` when nothing was declared.

    Mirrors OCaml's ``Civil.of_name_exn``, including the message. ``Basis[name]``
    alone raises a bare ``KeyError: 'KALSHI_EST'``, which is the least helpful
    thing to read while a book refuses to start. An empty string is a real value
    to find in TOML and is rejected rather than treated as absent, because
    "declared as nothing" is a config mistake, not a request for the default.
    """
    if name is None:
        return None
    try:
        return Basis[name]
    except KeyError:
        valid = ", ".join(b.name for b in Basis)
        raise ValueError(
            f"unknown civil-day basis {name!r} in risk.day_basis — expected one of "
            f"{valid}. Refusing to start rather than seat this book on a default "
            f"calendar, which would look healthy and be wrong."
        ) from None


@dataclass
class RiskManagerConfig:
    """Configuration for the unified risk manager."""

    # Sub-component configs (use defaults if not provided)
    limit_config: LimitConfig = field(default_factory=LimitConfig)
    kill_switch_config: KillSwitchConfig = field(default_factory=KillSwitchConfig)
    health_config: HealthConfig = field(default_factory=HealthConfig)
    liquidity_config: LiquidityConfig = field(default_factory=LiquidityConfig)

    # Feature health check frequency — don't re-check on every signal
    health_check_cache_seconds: int = 60

    # Whether to enforce each layer (allows selective bypass for testing)
    enforce_feature_health: bool = True
    enforce_kill_switch: bool = True
    enforce_position_limits: bool = True
    enforce_drift_gate: bool = True
    enforce_liquidity: bool = True
    enforce_cvar_gate: bool = True
    enforce_vpin_gate: bool = False  # Opt-in VPIN toxicity gate
    enforce_flash_crash: bool = False  # Opt-in flash crash kill switch enhancement
    # Opt-in (#1078): hard-reject signals from a domain whose feature pipeline is
    # starved (scoring the {0.5, 0.0} neutral stub). DEFAULT FALSE — observe-first via
    # the #1061 tripwire + shadow counter; flip True only after the would-have-blocked
    # rate is ~0 FP for the soak window. A default-True fail-closed gate would
    # dormant-book a degraded domain mid-soak and starve the flywheel.
    enforce_feature_starvation: bool = False
    # Opt-in (#1080-A): hard-reject signals for a domain under a scoped, TTL'd
    # data-quality halt. DEFAULT FALSE — observe-first (logs the would-halt). The
    # halt is PER-DOMAIN (within data_quality_env) and never blocks the control
    # plane (run/train/settlement). Flip True per book after the observe soak.
    enforce_data_quality_halt: bool = False
    data_quality_env: str = "paper"  # data-quality halt namespace for this book (paper|live)
    # Opt-in (#12): scale position size by the cross-domain correlation-stress multiplier
    # (1.0/0.5/0.2, computed weekly by correlation_stress_check). DEFAULT FALSE —
    # observe-first (logs the would-scale); the read is fail-safe to 1.0.
    enforce_correlation_stress: bool = False
    enforce_margin_gate: bool = True  # Layer 2.6 — no-op when margin_gate is None

    # If True, layer exceptions block the signal (fail-closed).
    # DriftGate always fails open regardless of this setting.
    fail_closed: bool = True


@dataclass
class RiskCheckResult:
    """Result of passing a signal through the full risk hierarchy."""

    approved: bool
    signal: Signal
    reason: str = ""
    layer: str = ""  # Which layer blocked/reduced
    original_quantity: int = 0
    reduced: bool = False

    # Sub-results for observability
    health_result: HealthCheckResult | None = None
    limit_result: LimitCheckResult | None = None
    liquidity_result: LiquidityCheckResult | None = None
    cvar_result: CVaRCheckResult | None = None
    drift_result: DriftGateResult | None = None
    margin_result: MarginGateResult | None = None
    kill_switch_active: bool = False

    @property
    def was_modified(self) -> bool:
        return self.reduced and self.signal.quantity != self.original_quantity


class RiskManager:
    """Unified risk gate orchestrating all risk layers.

    Holds state for kill switch (persistent), feature health (cached),
    and position limits (stateless per check). Each call to check_signal
    runs the layers in priority order and short-circuits on first hard block.

    The risk manager owns the KillSwitch instance because the kill switch
    persists across trading sessions (once triggered, stays triggered until
    manually reset).
    """

    def __init__(
        self,
        bankroll_cents: int,
        config: RiskManagerConfig | None = None,
        correlation_groups: dict[str, str] | None = None,
        feature_groups: dict[str, dict] | None = None,
        drift_gate: DriftGate | None = None,
        pca_detector: PCADriftDetector | None = None,
        pca_feature_names: list[str] | None = None,
        autoencoder_detector: AutoencoderDriftDetector | None = None,
        autoencoder_feature_names: list[str] | None = None,
        cvar_gate: CVaRGate | None = None,
        psi_monitor: FeaturePSIMonitor | None = None,
        vpin_estimator: VPINEstimator | None = None,
        group_resolver: Callable[[str], str | None] | None = None,
        sector_map: dict[str, str] | None = None,
        flash_crash_detector: FlashCrashDetector | None = None,
        online_selector: OnlineFeatureSelector | None = None,
        kill_switch_on_trigger: Callable[[Any], None] | None = None,
        margin_gate: MarginGate | None = None,
        *,
        event_bus: Any | None = None,
        audit_trail: Any | None = None,
        domain: str | None = None,
        day_basis: str | None = None,
    ):
        self.config = config or RiskManagerConfig()

        # Refuse to start if any layer is disabled in config without an
        # explicit operator override token. Pre-2026-04-19 it was possible
        # to silently disable a layer just by setting enforce_kill_switch=false
        # in any TOML — security audit flagged this as CRITICAL. The override
        # token must match SIBYL_RISK_OVERRIDE in the environment. Pytest is
        # exempt (tests deliberately construct disabled-layer instances).
        import os as _os
        import sys as _sys

        _disabled = [
            ("enforce_kill_switch", self.config.enforce_kill_switch),
            ("enforce_position_limits", self.config.enforce_position_limits),
            ("enforce_cvar_gate", self.config.enforce_cvar_gate),
            ("enforce_feature_health", self.config.enforce_feature_health),
        ]
        _disabled_layers = [name for name, enforced in _disabled if not enforced]
        if _disabled_layers and "pytest" not in _sys.modules:
            override = _os.environ.get("SIBYL_RISK_OVERRIDE", "")
            if not override:
                raise RuntimeError(
                    f"RiskManager refusing to start: layer(s) {_disabled_layers} disabled "
                    f"in config but SIBYL_RISK_OVERRIDE env var not set. "
                    f"Set SIBYL_RISK_OVERRIDE=<reason> to acknowledge the override; "
                    f"the value is recorded in the startup banner for the audit trail."
                )
            logger.warning(
                "RISK OVERRIDE: layers %s disabled — operator reason: %s",
                _disabled_layers,
                override,
            )

        # Layer 4: Feature health checker
        self._health_checker = FeatureHealthChecker(
            self.config.health_config,
            feature_groups=feature_groups,
            pca_detector=pca_detector,
            pca_feature_names=pca_feature_names,
            autoencoder_detector=autoencoder_detector,
            autoencoder_feature_names=autoencoder_feature_names,
            psi_monitor=psi_monitor,
            online_selector=online_selector,
        )
        # Factory groups carry their domain; never apply another domain's
        # requirements or drift distribution to this prediction.
        from dataclasses import replace

        self._domain_health_checkers = {
            name: FeatureHealthChecker(
                replace(self.config.health_config, block_on_low_count=False),
                feature_groups={
                    k: v
                    for k, v in (feature_groups or {}).items()
                    if v.get("domain") == name or not v.get("domain")
                },
            )
            for name in {v["domain"] for v in (feature_groups or {}).values() if v.get("domain")}
        }
        self._last_health_scope: tuple[str, str] | None = None
        self._last_health_features: str | None = None
        self._last_health_result: HealthCheckResult | None = None
        self._last_health_check_time: float | None = None  # monotonic seconds

        # Layer 1: Kill switch (persistent state). event_bus/audit_trail/domain
        # are threaded through so KillSwitch._trigger() can persist trips to
        # sibyl_events + audit JSONL — audit R-P0-1 / postmortem P1 §7. All
        # three are optional: when None, the kill switch logs in-memory only
        # (the pre-2026-05-13 behavior). The audit trail singleton is the
        # default when a caller passes audit_trail=... explicitly.
        self._kill_switch = KillSwitch(
            initial_equity_cents=bankroll_cents,
            config=self.config.kill_switch_config,
            on_trigger=kill_switch_on_trigger,
            event_bus=event_bus,
            audit_trail=audit_trail,
            domain=domain,
            # An explicitly declared calendar wins over the domain table. A book
            # seated on the wrong calendar looks completely healthy, so this must
            # not fall back.
            basis=_resolve_day_basis(day_basis),
        )

        # Layer 2: Position limits
        self._position_checker = PositionLimitChecker(
            bankroll_cents=bankroll_cents,
            config=self.config.limit_config,
            correlation_groups=correlation_groups,
            group_resolver=group_resolver,
            sector_map=sector_map,
        )

        # Drift gate (optional)
        self._drift_gate = drift_gate

        # CVaR gate (optional)
        self._cvar_gate = cvar_gate

        # Liquidity gate
        self._liquidity_gate = LiquidityGate(self.config.liquidity_config)

        # VPIN gate (optional)
        self._vpin_estimator = vpin_estimator

        # Margin gate (Layer 2.6, optional — futures expansion ADR-003)
        self._margin_gate = margin_gate

        # Flash crash detector (optional, enhances kill switch)
        self._flash_crash_detector = flash_crash_detector

        # External positions from OCaml DX (updated per-cycle by LiveTrader)
        self._external_positions: list[Position] = []

        # Thread safety: guards _external_positions, bankroll, and stats
        self._lock = threading.RLock()

        # Stats
        self._total_checks = 0
        self._total_approved = 0
        self._total_blocked = 0
        self._total_reduced = 0
        self._blocks_by_layer: dict[str, int] = {}
        self._recent_checks: deque[bool] = deque(maxlen=100)  # True=approved

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------

    @property
    def kill_switch(self) -> KillSwitch:
        """Direct access to the kill switch for equity updates."""
        return self._kill_switch

    @property
    def health_checker(self) -> FeatureHealthChecker:
        """Direct access to the health checker for inspection."""
        return self._health_checker

    @property
    def position_checker(self) -> PositionLimitChecker:
        """Direct access to position limit checker."""
        return self._position_checker

    @property
    def last_health_result(self) -> HealthCheckResult | None:
        return self._last_health_result

    @property
    def rejection_rate(self) -> float:
        """Cumulative rejection rate (blocked / total checks)."""
        if self._total_checks == 0:
            return 0.0
        return self._total_blocked / self._total_checks

    @property
    def recent_rejection_rate(self) -> float:
        """Rolling rejection rate over last 100 checks."""
        if not self._recent_checks:
            return 0.0
        return 1.0 - (sum(self._recent_checks) / len(self._recent_checks))

    def stats(self) -> dict[str, object]:
        """Return risk gate statistics for monitoring/dashboard."""
        return {
            "total_checks": self._total_checks,
            "total_approved": self._total_approved,
            "total_blocked": self._total_blocked,
            "total_reduced": self._total_reduced,
            "rejection_rate": round(self.rejection_rate, 4),
            "recent_rejection_rate": round(self.recent_rejection_rate, 4),
            "blocks_by_layer": dict(self._blocks_by_layer),
        }

    # ------------------------------------------------------------------
    # Core API
    # ------------------------------------------------------------------

    def check_signal(
        self,
        signal: Signal,
        features: dict[str, float] | None = None,
        positions: list[Position] | None = None,
        orderbook: OrderBook | None = None,
        *,
        audit_mode: bool = False,
    ) -> RiskCheckResult:
        """Run a signal through all risk layers.

        Args:
            signal: The trade signal to validate.
            features: Current game features (for health check).
                If None and enforce_feature_health is True, the health
                check uses the last cached result.
            positions: Current open positions (for limit checks).
                If None, assumes no open positions.
            orderbook: Current order book snapshot (for liquidity check).
                If None, the liquidity gate passes through.
            audit_mode: If True, runs ALL layers regardless of blocking
                for diagnostic purposes. The result reflects the first
                blocker but all layers are evaluated.

        Returns:
            RiskCheckResult with approval status and any modifications.
        """
        # L1: Each risk layer uses `except Exception` to fail-closed on errors.
        # In Python 3, Exception does NOT catch KeyboardInterrupt or SystemExit
        # (which derive from BaseException), so Ctrl-C propagates normally.
        # Fail-closed is intentional: a broken risk layer must block, not pass.
        with self._lock:
            return self._check_signal_unlocked(
                signal,
                features,
                positions,
                orderbook,
                audit_mode=audit_mode,
            )

    def _check_signal_unlocked(
        self,
        signal: Signal,
        features: dict[str, float] | None,
        positions: list[Position] | None,
        orderbook: OrderBook | None,
        *,
        audit_mode: bool = False,
    ) -> RiskCheckResult:
        """Internal: run signal through all risk layers (caller holds _lock)."""
        self._total_checks += 1
        original_qty = signal.quantity
        positions = positions or []
        # Include external positions (OCaml DX) in exposure calculations
        if self._external_positions:
            positions = list(positions) + self._external_positions
        first_block: RiskCheckResult | None = None
        audit_blocks: list[str] = []

        # Single copy — all layers mutate working, caller's signal untouched
        working = copy.copy(signal)
        working.metadata = dict(signal.metadata)

        # Collect sub-results for observability
        limit_sub: LimitCheckResult | None = None
        liq_sub: LiquidityCheckResult | None = None
        health_sub: HealthCheckResult | None = None
        cvar_sub: CVaRCheckResult | None = None
        drift_sub: DriftGateResult | None = None

        # Layer 1: Kill switch — cheapest check, highest severity (O(1) boolean)
        if self.config.enforce_kill_switch:
            try:
                result = self._check_kill_switch(working)
            except Exception:
                logger.error("Layer 1 (kill_switch) raised", exc_info=True)
                # _fail_closed_result already calls _record_block
                result = self._fail_closed_result(working, original_qty, "kill_switch")
            else:
                if result is not None:
                    self._record_block("kill_switch")
            if result is not None:
                if not audit_mode:
                    return result
                if first_block is None:
                    first_block = result
                audit_blocks.append("kill_switch")

        # Flash crash enhancement (part of Layer 1)
        # If in cooldown after a CRITICAL flash crash event, trigger kill switch.
        # Only call manual_trigger if not already triggered — otherwise we
        # overwrite the original trigger reason (e.g., daily_loss).
        if (
            self.config.enforce_flash_crash
            and self._flash_crash_detector is not None
            and self._flash_crash_detector.in_cooldown()
            and not self._kill_switch.is_triggered
        ):
            self._kill_switch.manual_trigger("flash_crash")
            self._record_block("kill_switch")
            self._publish_flash_crash_anomaly(working)
            result = RiskCheckResult(
                approved=False,
                signal=working,
                reason="Kill switch active: manual: flash_crash",
                layer="kill_switch",
                original_quantity=original_qty,
                kill_switch_active=True,
            )
            if not audit_mode:
                return result
            if first_block is None:
                first_block = result
            audit_blocks.append("kill_switch")

        # Layer 2: Position limits — stateful, blocks overexposure
        if self.config.enforce_position_limits:
            try:
                limit_sub = self._position_checker.check(working, positions)
            except Exception:
                logger.error("Layer 2 (position_limits) raised", exc_info=True)
                if self.config.fail_closed:
                    block_result = self._fail_closed_result(
                        working,
                        original_qty,
                        "position_limits",
                    )
                    if not audit_mode:
                        return block_result
                    if first_block is None:
                        first_block = block_result
                    audit_blocks.append("position_limits")
                else:
                    logger.warning("Layer 2 (position_limits) BYPASSED due to fail_closed=False")
                limit_sub = None
            else:
                if not limit_sub.approved:
                    self._record_block(limit_sub.layer)
                    block_result = RiskCheckResult(
                        approved=False,
                        signal=working,
                        reason=limit_sub.reason,
                        layer=limit_sub.layer,
                        original_quantity=original_qty,
                        limit_result=limit_sub,
                    )
                    if not audit_mode:
                        return block_result
                    if first_block is None:
                        first_block = block_result
                    audit_blocks.append(limit_sub.layer)
                elif limit_sub.reduced:
                    self._total_reduced += 1

        # Layer 2.5: VPIN toxicity gate — order flow imbalance check
        if self.config.enforce_vpin_gate and self._vpin_estimator is not None:
            try:
                vpin_result = self._vpin_estimator.check()
            except Exception:
                logger.error("Layer 2.5 (vpin) raised", exc_info=True)
                if self.config.fail_closed:
                    block_result = self._fail_closed_result(
                        working,
                        original_qty,
                        "vpin",
                    )
                    if not audit_mode:
                        return block_result
                    if first_block is None:
                        first_block = block_result
                    audit_blocks.append("vpin")
                vpin_result = None
            else:
                if vpin_result is not None and not vpin_result.approved:
                    self._record_block("vpin")
                    block_result = RiskCheckResult(
                        approved=False,
                        signal=working,
                        reason=f"VPIN block: {vpin_result.reason}",
                        layer="vpin",
                        original_quantity=original_qty,
                    )
                    if not audit_mode:
                        return block_result
                    if first_block is None:
                        first_block = block_result
                    audit_blocks.append("vpin")
                elif vpin_result is not None and vpin_result.scaled:
                    # Cap scale at 1.0 — risk layers can only REDUCE, never increase (audit C10)
                    _vpin_scale = min(vpin_result.scale, 1.0)
                    new_qty = max(1, int(working.quantity * _vpin_scale))
                    logger.info(
                        "VPIN scale: %s qty %d→%d (%.0f%%, vpin=%.3f)",
                        working.contract_id,
                        working.quantity,
                        new_qty,
                        vpin_result.scale * 100,
                        vpin_result.vpin,
                    )
                    working.quantity = new_qty
                    # M7: Track VPIN scaling in total_reduced counter so it
                    # is reflected in stats and the reduced flag on the result.
                    self._total_reduced += 1

        # Correlation-stress scaling (#12, observe-first). A book-level multiplier
        # (1.0/0.5/0.2) from cross-domain P&L correlation under an elevated-correlation shock
        # (computed weekly by scripts/correlation_stress_check.py). Default OFF: log the
        # would-scale; only reduce quantity when enforce_correlation_stress is on. The read
        # is fail-safe to 1.0 (a stress signal must never create a dormant book on its own).
        try:
            from sibyl.risk.correlation_stress_state import read_multiplier

            _corr_mult = read_multiplier()
            if _corr_mult < 1.0:
                if self.config.enforce_correlation_stress:
                    _old_qty = working.quantity
                    _new_qty = max(1, int(_old_qty * _corr_mult))
                    if _new_qty < _old_qty:  # reduce-only — never increase or false-count
                        logger.info(
                            "correlation-stress scale: %s qty %d→%d (%.0f%%)",
                            working.contract_id,
                            _old_qty,
                            _new_qty,
                            _corr_mult * 100,
                        )
                        working.quantity = _new_qty
                        self._total_reduced += 1
                else:
                    logger.debug(
                        "correlation-stress multiplier=%.2f for %s (observe-only)",
                        _corr_mult,
                        working.contract_id,
                    )
        except Exception:  # noqa: BLE001 — a stress read must not crash the signal path
            logger.warning("correlation-stress read failed (continuing)", exc_info=True)

        # Layer 2.6: Margin gate — futures margin utilization (Phase 1 of futures expansion).
        # No-op for prediction-market and equity signals; the underlying MarginManager
        # returns zero margin requirement for non-futures positions, so the gate always
        # approves. Closing-order signals (opposite-side same-contract) bypass the check.
        margin_sub: MarginGateResult | None = None
        if self.config.enforce_margin_gate and self._margin_gate is not None:
            try:
                # Equity comes from the kill switch's running tracker (updated on every
                # fill / settlement / periodic snapshot via update_equity).
                equity_cents = self._kill_switch._current_equity_cents
                merged_positions = list(positions or []) + list(self._external_positions)
                margin_sub = self._margin_gate.check(working, merged_positions, equity_cents)
            except Exception:
                logger.error("Layer 2.6 (margin_gate) raised", exc_info=True)
                if self.config.fail_closed:
                    block_result = self._fail_closed_result(
                        working,
                        original_qty,
                        "margin_gate",
                    )
                    if not audit_mode:
                        return block_result
                    if first_block is None:
                        first_block = block_result
                    audit_blocks.append("margin_gate")
                margin_sub = None
            else:
                if margin_sub is not None and not margin_sub.approved:
                    self._record_block("margin_gate")
                    block_result = RiskCheckResult(
                        approved=False,
                        signal=working,
                        reason=f"Margin gate block: {margin_sub.reason}",
                        layer="margin_gate",
                        original_quantity=original_qty,
                        margin_result=margin_sub,
                    )
                    if not audit_mode:
                        return block_result
                    if first_block is None:
                        first_block = block_result
                    audit_blocks.append("margin_gate")

        # Layer 3: Liquidity gate — market data check, block or scale
        if self.config.enforce_liquidity:
            try:
                liq_sub = self._liquidity_gate.check(working, orderbook)
            except Exception:
                logger.error("Layer 3 (liquidity) raised", exc_info=True)
                if self.config.fail_closed:
                    block_result = self._fail_closed_result(working, original_qty, "liquidity")
                    if not audit_mode:
                        return block_result
                    if first_block is None:
                        first_block = block_result
                    audit_blocks.append("liquidity")
                liq_sub = None
            else:
                if not liq_sub.approved:
                    self._record_block("liquidity")
                    block_result = RiskCheckResult(
                        approved=False,
                        signal=working,
                        reason=f"Liquidity block: {liq_sub.reason}",
                        layer="liquidity",
                        original_quantity=original_qty,
                        liquidity_result=liq_sub,
                    )
                    if not audit_mode:
                        return block_result
                    if first_block is None:
                        first_block = block_result
                    audit_blocks.append("liquidity")
                elif liq_sub.scaled:
                    _liq_scale = min(liq_sub.scale, 1.0)
                    new_qty = max(1, int(working.quantity * _liq_scale))
                    logger.info(
                        "Liquidity scale: %s qty %d→%d (%.0f%%, %s)",
                        working.contract_id,
                        working.quantity,
                        new_qty,
                        liq_sub.scale * 100,
                        liq_sub.reason,
                    )
                    working.quantity = new_qty

        # Layer 4: Feature health — checks data pipeline quality
        if self.config.enforce_feature_health:
            try:
                result = self._check_feature_health(working, features)
            except Exception:
                logger.error("Layer 4 (feature_health) raised", exc_info=True)
                # _fail_closed_result already calls _record_block
                result = self._fail_closed_result(working, original_qty, "feature_health")
            else:
                if result is not None:
                    self._record_block("feature_health")
            if result is not None:
                if not audit_mode:
                    return result
                if first_block is None:
                    first_block = result
                audit_blocks.append("feature_health")
            health_sub = self._last_health_result

        # Layer 5: CVaR gate — tail risk scaling/blocking
        if self.config.enforce_cvar_gate and self._cvar_gate is not None:
            try:
                cvar_sub = self._cvar_gate.check(working)
            except Exception:
                logger.error("Layer 5 (cvar_gate) raised", exc_info=True)
                if self.config.fail_closed:
                    block_result = self._fail_closed_result(working, original_qty, "cvar_gate")
                    if not audit_mode:
                        return block_result
                    if first_block is None:
                        first_block = block_result
                    audit_blocks.append("cvar_gate")
                cvar_sub = None
            else:
                if not cvar_sub.approved:
                    self._record_block("cvar_gate")
                    block_result = RiskCheckResult(
                        approved=False,
                        signal=working,
                        reason=f"CVaR gate: {cvar_sub.reason}",
                        layer="cvar_gate",
                        original_quantity=original_qty,
                        cvar_result=cvar_sub,
                    )
                    if not audit_mode:
                        return block_result
                    if first_block is None:
                        first_block = block_result
                    audit_blocks.append("cvar_gate")
                elif cvar_sub.is_elevated:
                    _cvar_scale = min(cvar_sub.scale, 1.0)
                    new_qty = max(1, int(working.quantity * _cvar_scale))
                    logger.info(
                        "CVaR scale: %s qty %d→%d (%.0f%%, CVaR=%d¢)",
                        working.contract_id,
                        working.quantity,
                        new_qty,
                        cvar_sub.scale * 100,
                        cvar_sub.cvar_cents,
                    )
                    working.quantity = new_qty

        # Layer 6: Drift gate — scaling only, always fails open
        if self.config.enforce_drift_gate and self._drift_gate is not None:
            try:
                drift_sub = self._drift_gate.check(working)
            except Exception:
                # DriftGate always fails open — it only scales, never blocks
                logger.error("Layer 6 (drift_gate) raised, failing open", exc_info=True)
                drift_sub = DriftGateResult(
                    approved=True,
                    scale=1.0,
                    is_drifting=False,
                    reason="drift_check_error",
                )
            if drift_sub.is_drifting:
                _drift_scale = min(drift_sub.scale, 1.0)
                new_qty = max(1, int(working.quantity * _drift_scale))
                logger.info(
                    "Drift scale: %s qty %d→%d (%.0f%%)",
                    working.contract_id,
                    working.quantity,
                    new_qty,
                    drift_sub.scale * 100,
                )
                working.quantity = new_qty

        # In audit mode, return the first block with all sub-results attached
        if audit_mode and first_block is not None:
            first_block.health_result = health_sub
            first_block.limit_result = limit_sub
            first_block.liquidity_result = liq_sub
            first_block.cvar_result = cvar_sub
            first_block.drift_result = drift_sub
            logger.info("Audit mode: %d layers blocked: %s", len(audit_blocks), audit_blocks)
            return first_block

        # All layers passed
        self._total_approved += 1
        self._recent_checks.append(True)
        logger.debug(
            "risk_approved: %s %s %dx @%d¢",
            working.side,
            working.contract_id[:20],
            working.quantity,
            working.price_cents,
            extra={
                "contract_id": working.contract_id,
                "side": str(working.side),
                "qty": working.quantity,
                "original_qty": original_qty,
                "reduced": working.quantity != original_qty,
            },
        )
        return RiskCheckResult(
            approved=True,
            signal=working,
            layer="all_passed",
            original_quantity=original_qty,
            reduced=working.quantity != original_qty,
            health_result=health_sub,
            limit_result=limit_sub,
            liquidity_result=liq_sub,
            cvar_result=cvar_sub,
            drift_result=drift_sub,
            margin_result=margin_sub,
        )

    def update_equity(
        self,
        current_equity_cents: int,
        positions_open: int = 0,
        orders_open: int = 0,
    ) -> KillSwitchEvent | None:
        """Update equity tracking for the kill switch.

        Call this on every fill, settlement, or periodic equity snapshot.
        Returns a KillSwitchEvent if the kill switch was triggered.

        Also propagates the equity to the CVaR gate (if wired) so cents-threshold
        comparisons stay proportional to actual portfolio size — fixes D8 (CVaR
        equity_cents was frozen at construction).
        """
        with self._lock:
            event = self._kill_switch.update_equity(
                current_equity_cents=current_equity_cents,
                positions_open=positions_open,
                orders_open=orders_open,
            )
            if self._cvar_gate is not None:
                self._cvar_gate.update_equity(current_equity_cents)
            return event

    def refit_cvar_stress_floor(self, returns_matrix: Any, weights: dict[str, float]) -> int | None:
        """Recompute the CVaR gate's Student-t copula stress floor (workstream 3).

        Mirrors :meth:`update_equity`'s propagation to the CVaR gate. The floor
        can only TIGHTEN the gate (``check()`` thresholds on
        ``max(historical CVaR, floor)``) and is fail-soft, so a stress-fit fault
        (R worker down, degenerate matrix) leaves the gate exactly as it was.
        Returns the floor now in effect (cents), or ``None`` if no CVaR gate is
        wired.

        Call on a SLOW cadence only — an R copula fit is serialized through the
        warm worker, so this must never sit on the per-signal ``check_signal``
        path.
        """
        with self._lock:
            if self._cvar_gate is None:
                return None
            try:
                from sibyl.ipc.r_bridge import get_rbridge

                rbridge = get_rbridge()
            except Exception:  # noqa: BLE001 — R optional; Gaussian fallback
                rbridge = None
            return self._cvar_gate.refit_stress_floor(returns_matrix, weights, rbridge=rbridge)

    def update_bankroll(self, bankroll_cents: int) -> None:
        """Update bankroll for position limit calculations.

        M9: Rejects negative/zero values — a zero bankroll would disable
        all percentage-based position limits, and negative is never valid.
        """
        if bankroll_cents <= 0:
            logger.warning(
                "update_bankroll called with invalid value %d — ignoring",
                bankroll_cents,
            )
            return
        with self._lock:
            self._position_checker.update_bankroll(bankroll_cents)

    def record_api_error(
        self, positions_open: int = 0, orders_open: int = 0
    ) -> KillSwitchEvent | None:
        """Record an API error for consecutive error tracking."""
        with self._lock:
            return self._kill_switch.record_error(
                positions_open=positions_open,
                orders_open=orders_open,
            )

    def update_external_positions(self, positions: list[Position]) -> None:
        """Update external positions (e.g., from OCaml DX) for consolidated exposure.

        M8: Validates that each position has required fields before accepting.
        Invalid positions are logged and excluded to prevent downstream errors
        in exposure calculations.
        """
        # Validate outside lock to avoid holding lock during iteration
        validated: list[Position] = []
        for pos in positions:
            if (
                hasattr(pos, "contract_id")
                and hasattr(pos, "quantity")
                and hasattr(pos, "avg_entry_cents")
                and pos.contract_id
                and isinstance(pos.quantity, int)
                and pos.quantity != 0
            ):
                validated.append(pos)
            else:
                logger.warning(
                    "Ignoring invalid external position: %r",
                    pos,
                )
        with self._lock:
            self._external_positions = validated

    def record_api_success(self) -> None:
        """Record a successful API call (resets error counter)."""
        with self._lock:
            self._kill_switch.record_success()

    def new_trading_day(self, equity_cents: int | None = None) -> None:
        """Reset daily tracking for a new trading day."""
        self._kill_switch.new_trading_day(equity_cents)

    def reset_kill_switch(self) -> None:
        """Re-arm the kill switch after manual review."""
        self._kill_switch.reset()

    def status(self) -> dict:
        """Get comprehensive risk manager status."""
        return {
            "kill_switch": self._kill_switch.status(),
            "feature_health": {
                "last_check": self._last_health_result.summary()
                if self._last_health_result
                else "no check yet",
                "healthy": self._last_health_result.healthy if self._last_health_result else None,
            },
            "stats": {
                "total_checks": self._total_checks,
                "approved": self._total_approved,
                "blocked": self._total_blocked,
                "reduced": self._total_reduced,
                "blocks_by_layer": dict(self._blocks_by_layer),
            },
        }

    # ------------------------------------------------------------------
    # Internal checks
    # ------------------------------------------------------------------

    def _check_feature_health(
        self, signal: Signal, features: dict[str, float] | None
    ) -> RiskCheckResult | None:
        """Layer 4: Verify feature pipeline is healthy.

        Cache only within one contract/domain and an unchanged feature vector.
        Domain-specific critical groups replace the legacy NFL-sized total-count
        rule. Missing features cannot borrow another contract's healthy result.

        Returns RiskCheckResult if blocked, None if passed.
        """
        # Feature-starvation gate (#1078). The #1061 tripwire flags a domain scoring
        # the {0.5, 0.0} neutral stub (starved feature pipeline). Record the
        # would-have-blocked SHADOW metric on every starved signal (observe-first) so
        # the operator can size the false-positive rate, and only hard-reject when
        # enforce_feature_starvation is explicitly enabled (default OFF — see config).
        from sibyl.monitoring.feature_starvation import get_counter

        try:
            _starvation = get_counter()
            if _starvation.is_starved_recently(signal.domain):
                _starvation.record_would_block(signal.domain)
                if self.config.enforce_feature_starvation:
                    return RiskCheckResult(
                        approved=False,
                        signal=signal,
                        reason=f"Feature starvation detected (domain={signal.domain})",
                        layer="feature_health",
                        original_quantity=signal.quantity,
                    )
        except Exception:  # noqa: BLE001 — a shadow-counter fault must NOT fail-closed into the score path
            logger.warning("feature_starvation gate check failed (continuing)", exc_info=True)

        if features is None and not self._health_checker._feature_groups:
            return None  # Explicit no-feature opt-out; no cached approval needed.
        scope = (signal.domain, signal.contract_id)
        # repr preserves NaN/inf and absent values; no cleaning may hide missing
        # data before the health checker sees it.
        fingerprint = repr(sorted(features.items())) if features is not None else None
        if self._domain_health_checkers and signal.domain not in self._domain_health_checkers:
            return RiskCheckResult(
                approved=False,
                signal=signal,
                layer="feature_health",
                reason="Feature health: no requirements for prediction domain",
                original_quantity=signal.quantity,
            )
        ttl_s = self.config.health_check_cache_seconds
        now = time.monotonic()
        cache_fresh = (
            self._last_health_result is not None
            and scope == self._last_health_scope
            and fingerprint == self._last_health_features
            and self._last_health_check_time is not None
            and (now - self._last_health_check_time) <= ttl_s
        )

        if cache_fresh:
            # Cache hit — skip the expensive PSI/PCA/AE pipeline. Return
            # cached evaluation only.
            return self._evaluate_cached_health(signal)

        # Cache miss or stale → need to refresh.
        if features is not None:
            self._run_health_check(features, domain=signal.domain)
            self._last_health_scope = scope
            self._last_health_features = fingerprint
            return self._evaluate_cached_health(signal)

        # No features available to refresh with — handle stale + first-run
        # cases as before (fail-safe / fail-closed behavior preserved).
        if self._last_health_result is None:
            if not self._health_checker._feature_groups:
                # No groups configured — explicit opt-out
                return None
            logger.warning(
                "Feature health: groups configured but no features available, "
                "blocking signal (fail-safe)"
            )
            return RiskCheckResult(
                approved=False,
                signal=signal,
                reason="Feature health: no features available (fail-safe)",
                layer="feature_health",
                original_quantity=signal.quantity,
            )

        # Stale cache + no features → fail-closed (we cannot verify data
        # pipeline health; refusing to trade is the safe choice).
        age = now - (self._last_health_check_time or 0.0)
        logger.error(
            "Feature health cache stale (%.0fs > %ds) and no features "
            "available for refresh — blocking signal (fail-closed)",
            age,
            ttl_s,
        )
        return RiskCheckResult(
            approved=False,
            signal=signal,
            reason=(
                f"Feature health: cache stale ({age:.0f}s) and no features to refresh (fail-closed)"
            ),
            layer="feature_health",
            original_quantity=signal.quantity,
        )

    def _evaluate_cached_health(self, signal: Signal) -> RiskCheckResult | None:
        """Block if the cached health result is unhealthy; pass otherwise."""
        if self._last_health_result is not None and not self._last_health_result.healthy:
            critical = self._last_health_result.critical_issues
            return RiskCheckResult(
                approved=False,
                signal=signal,
                reason=f"Feature health degraded: {'; '.join(critical) or 'check details'}",
                layer="feature_health",
                original_quantity=signal.quantity,
                health_result=self._last_health_result,
            )
        return None

    def _run_health_check(self, features: dict[str, float], *, domain: str = "") -> None:
        """Execute a feature health check and cache the result."""
        with log_timing(logger, "health_check"):
            checker = self._domain_health_checkers.get(domain, self._health_checker)
            self._last_health_result = checker.check_features(features)
        self._last_health_check_time = time.monotonic()

    def _check_kill_switch(self, signal: Signal) -> RiskCheckResult | None:
        """Layer 1: Check if kill switch is active.

        Returns RiskCheckResult if blocked, None if passed.
        """
        if self._kill_switch.is_triggered:
            event = self._kill_switch.trigger_event
            reason = f"Kill switch active: {event.reason}" if event else "Kill switch active"
            return RiskCheckResult(
                approved=False,
                signal=signal,
                reason=reason,
                layer="kill_switch",
                original_quantity=signal.quantity,
                kill_switch_active=True,
            )

        # Scoped data-quality halt (#1080-A). Per-domain + per-env, TTL-bounded,
        # control-plane-safe (gates ONLY signal approval here — never run/train/
        # settlement/queue consumers). Observe-first: log a would-halt and only
        # hard-reject THIS signal's domain (never globally) when
        # enforce_data_quality_halt is enabled. Fail-soft + LOUD on a read error.
        try:
            from sibyl.risk.data_quality_halt import is_halted as _dq_is_halted

            if _dq_is_halted(signal.domain, env=self.config.data_quality_env):
                if self.config.enforce_data_quality_halt:
                    return RiskCheckResult(
                        approved=False,
                        signal=signal,
                        reason=f"Data-quality halt active (domain={signal.domain})",
                        layer="kill_switch",
                        original_quantity=signal.quantity,
                        kill_switch_active=True,
                    )
                # observe-only: the writer logs the halt SET once; keep this at DEBUG
                # so it cannot flood the hot path (runs on every signal).
                logger.debug("data_quality halt active for domain=%s (observe-only)", signal.domain)
        except Exception:  # noqa: BLE001 — a halt-read fault must not crash the signal path
            logger.warning("data_quality halt read failed (continuing)", exc_info=True)

        return None  # Passed

    def _record_block(self, layer: str) -> None:
        """Record a blocked signal for stats."""
        self._total_blocked += 1
        self._blocks_by_layer[layer] = self._blocks_by_layer.get(layer, 0) + 1
        self._recent_checks.append(False)

    def _fail_closed_result(
        self,
        signal: Signal,
        original_qty: int,
        layer: str,
    ) -> RiskCheckResult:
        """Build a blocked result for a layer that raised an exception."""
        self._record_block(layer)
        return RiskCheckResult(
            approved=False,
            signal=signal,
            reason=f"{layer} raised exception (fail-closed)",
            layer=layer,
            original_quantity=original_qty,
        )

    def _publish_flash_crash_anomaly(self, signal: Signal) -> None:
        # Best-effort publish to the AnomalyToTicket subscriber. The
        # subscriber's per-day dedup_key swallows repeats inside a UTC day
        # if the kill switch flips off and back on. Failures here must not
        # break the risk path — risk_manager fail-closed semantics already
        # blocked the trade.
        try:
            from sibyl.learning.anomaly_to_ticket import get_subscriber
        except Exception:  # noqa: BLE001
            return
        subscriber = get_subscriber()
        if subscriber is None:
            return
        domain = getattr(signal, "domain", None) or signal.metadata.get("domain") or "global"
        layer_scores: dict[str, Any] = {}
        if self._flash_crash_detector is not None:
            try:
                layer_scores = {
                    "in_cooldown": True,
                    "spread_baseline": float(self._flash_crash_detector.spread_baseline),
                }
            except Exception:  # noqa: BLE001
                layer_scores = {"in_cooldown": True}
        try:
            subscriber.handle(
                "flash_crash",
                {
                    "domain": str(domain),
                    "tripped_at": datetime.now(UTC).isoformat(),
                    "layer_scores": layer_scores,
                    "contract_id": getattr(signal, "contract_id", None),
                },
            )

        except Exception:  # noqa: BLE001
            logger.debug("flash_crash anomaly publish failed", exc_info=True)
