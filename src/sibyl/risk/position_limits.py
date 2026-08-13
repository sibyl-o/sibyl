"""
Position and exposure limit enforcement for prediction market trading.

Implements the first three risk layers:
    Layer 1: POSITION SIZE    — Max 5% per contract, Kelly-adjusted
    Layer 2: TOTAL EXPOSURE   — Max 25% of bankroll in open positions
    Layer 3: CORRELATION LIMITS — Max 10% in correlated group (same game, team)

Signals pass through these checks before reaching the executor. Rejected
signals are logged with the reason. Signals can also be REDUCED (quantity
scaled down) to fit within limits.

Usage:
    from sibyl.risk.position_limits import PositionLimitChecker, LimitConfig

    checker = PositionLimitChecker(bankroll_cents=100_000)
    result = checker.check(signal, current_positions)
    if result.approved:
        executor.submit(signal)
    else:
        logger.warning("Blocked: %s", result.reason)
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sibyl.markets.base import Position
from sibyl.trading.signal import COMPLEMENT_SIDE, Signal, is_exit_signal

logger = logging.getLogger(__name__)

# Layer names emitted on the ``LimitCheckResult.layer`` of each PositionLimits
# sub-check when it fails (see ``PositionLimitChecker.check``). The risk-gates
# dashboard panel imports this set so EVERY sub-check breach rolls up to the
# single "PositionLimits" strip — historically only ``position_size`` was
# mapped, so total_exposure / sector_concentration / correlation / cash_reserve
# / expiry_concentration / per_contract_limit / futures_notional breaches were
# silently dropped from the operator view (re-audit 2026-06-10). Keep this in
# sync when adding a sub-check.
POSITION_LIMIT_SUBCHECK_LAYERS = frozenset(
    {
        "position_size",
        "total_exposure",
        "correlation",
        "sector_concentration",
        "expiry_concentration",
        "bracket_concentration",
        "per_contract_limit",
        "cash_reserve",
        "futures_notional",
    }
)


@dataclass
class LimitConfig:
    """Configurable position and exposure limits."""

    max_position_pct: float = 0.05  # Max 5% of bankroll per position
    max_exposure_pct: float = 0.25  # Max 25% total exposure
    max_correlation_pct: float = 0.10  # Max 10% in correlated group
    max_sector_pct: float = 0.30  # Max 30% in one sector (equities)
    min_bankroll_reserve_pct: float = 0.50  # Keep 50% cash

    # Concentration limits (expert panel consensus 2026-04-05):
    # Prevent correlated exposure across same-expiry contracts
    max_per_contract_pct: float = 0.20  # Max 20% per individual contract
    max_same_expiry_contracts: int = 3  # Max 3 contracts with same expiry date
    # Max aggregate cost-basis on ONE scalar-bracket event (crypto/weather),
    # as a fraction of bankroll (Layer 4c $-ceiling). Resolver-independent — it
    # bounds a correlated event's total $ even when no Layer-3 group_resolver is
    # wired, so the count cap × per-position cap can't compound to a large
    # correlated bet (866-FU-2 / DE2). <= 0 disables the $-ceiling.
    #
    # Default 0.10 deliberately matches max_correlation_pct (a scalar-bracket
    # event IS a correlated group). Note it also equals the crypto
    # max_drawdown_pct (configs/paper_crypto.toml): a single event at the ceiling
    # whose NO legs collapse approaches — but stays under — the drawdown gate,
    # because (a) the realized collapse is < cost-basis (legs retain residual
    # value), (b) the leg-COUNT cap is the primary trip-#382 control, and (c) in
    # production Layer 3's per-asset cap also binds. Lower it for more headroom.
    # Like max_same_expiry_contracts, this is a fixed dataclass backstop — not yet
    # threaded from a RiskConfig TOML field (factory.py builds LimitConfig with
    # only the pct/exposure/correlation knobs); tune in code until plumbed.
    max_bracket_event_pct: float = 0.10

    # Futures gross-notional cap as a MULTIPLE of bankroll (leverage backstop).
    # A multiple — NOT a (0,1] fraction — because one futures contract's
    # dollar-delta notional routinely exceeds bankroll (1 ES ~= $250k). This is
    # the per-position complement to MarginGate's portfolio-utilization view.
    max_futures_gross_notional_mult: float = 3.0

    def __post_init__(self) -> None:
        for name in (
            "max_position_pct",
            "max_exposure_pct",
            "max_correlation_pct",
            "max_sector_pct",
        ):
            val = getattr(self, name)
            if not (0 < val <= 1):
                raise ValueError(f"{name} must be in (0, 1], got {val}")
        # min_bankroll_reserve_pct allows 0.0 (no reserve requirement)
        if not (0 <= self.min_bankroll_reserve_pct <= 1):
            raise ValueError(
                f"min_bankroll_reserve_pct must be in [0, 1], got {self.min_bankroll_reserve_pct}"
            )
        # Leverage multiple, deliberately outside the (0, 1] band above.
        if self.max_futures_gross_notional_mult <= 0:
            raise ValueError(
                "max_futures_gross_notional_mult must be > 0, "
                f"got {self.max_futures_gross_notional_mult}"
            )
        # Fraction-of-bankroll, but <= 0 is a valid "disable" sentinel. Written
        # as `not (x <= 1)` rather than `x > 1` so a NaN is REJECTED here (every
        # sibling pct band rejects NaN too): NaN would pass `x > 1` (False) at
        # config time, then crash the per-signal gate at `int(bankroll * nan)`.
        if not (self.max_bracket_event_pct <= 1):
            raise ValueError(
                f"max_bracket_event_pct must be <= 1 (<= 0 disables, not NaN), "
                f"got {self.max_bracket_event_pct}"
            )


@dataclass
class LimitCheckResult:
    """Result of a position limit check."""

    approved: bool
    signal: Signal
    reason: str = ""
    original_quantity: int = 0  # Quantity before any reduction
    reduced: bool = False  # True if quantity was reduced to fit
    layer: str = ""  # Which risk layer blocked/reduced

    @property
    def was_modified(self) -> bool:
        return self.reduced and self.signal.quantity != self.original_quantity


class PositionLimitChecker:
    """Enforces position size, total exposure, and correlation limits.

    Each signal is checked against all three layers in order.
    A signal can be:
    - APPROVED: passes all checks unmodified
    - REDUCED: quantity lowered to fit within limits
    - BLOCKED: rejected (quantity would be 0 after reduction)
    """

    def __init__(
        self,
        bankroll_cents: int,
        config: LimitConfig | None = None,
        correlation_groups: dict[str, str] | None = None,
        group_resolver: Callable[[str], str | None] | None = None,
        sector_map: dict[str, str] | None = None,
        event_bus: Any | None = None,
        domain: str | None = None,
    ):
        """
        Args:
            bankroll_cents: Current bankroll in cents.
            config: Limit thresholds (default: 5%/25%/10%).
            correlation_groups: Mapping of contract_id → group_id.
                Contracts in the same group share the correlation limit.
                Example: {"KC-WIN-SB": "KC", "KC-SPREAD-3": "KC"}
            group_resolver: Optional callable that dynamically resolves
                a contract_id to its correlation group. Used as fallback
                when the static correlation_groups dict has no entry.
            sector_map: Optional mapping of contract_id/ticker → GICS sector.
                Used for sector concentration limits in equities.
            event_bus: Optional ``PgEventBus`` for audit R-RISK-1 — when a
                signal is rejected, the gate name + layer + reason land in
                ``sibyl_events`` on ``channel="risk_breach"``. Mirrors the
                KillSwitch persistence pattern. Optional so production code
                that hasn't migrated yet keeps working unchanged.
            domain: Domain label for the published event (``equities``,
                ``crypto``, ...). Optional; falls through to event row
                ``domain=NULL`` when omitted.
        """
        self.bankroll_cents = bankroll_cents
        self.config = config or LimitConfig()
        self.correlation_groups = correlation_groups or {}
        self.group_resolver = group_resolver
        self.sector_map = sector_map or {}
        self._event_bus = event_bus
        self._domain = domain

    def _resolve_group(self, contract_id: str) -> str | None:
        """Resolve the correlation group for a contract ID.

        Checks the static dict first; falls back to the dynamic resolver.
        """
        group = self.correlation_groups.get(contract_id)
        if group is None and self.group_resolver is not None:
            group = self.group_resolver(contract_id)
        return group

    def update_bankroll(self, bankroll_cents: int) -> None:
        """Update bankroll (call after deposits, withdrawals, settlements)."""
        self.bankroll_cents = bankroll_cents

    def check(
        self,
        signal: Signal,
        positions: list[Position],
    ) -> LimitCheckResult:
        """Run all position limit checks on a signal.

        Checks in order:
        1. Single position size (Layer 1)
        2. Total exposure (Layer 2)
        3. Correlation group (Layer 3)
        4. Sector concentration (Layer 4)
        5. Cash reserve (minimum reserve)

        Returns LimitCheckResult with approved/rejected/reduced status.
        """
        original_qty = signal.quantity

        # Exit signals bypass position limit checks — they reduce exposure,
        # not increase it. Blocking an exit can trap the system in a losing
        # position (2026-07-16 MLB NYMPHI: an untagged 315x exit was reduced
        # by Layer 1 then blocked by Layer 3 for days while the book sat 17%
        # concentrated in one game).
        #
        # The bypass VERIFIES the claim instead of trusting metadata:
        #   - an exit is always the COMPLEMENT side of a held position, so a
        #     held opposite-side position in this contract must exist —
        #     otherwise this is an entry wearing an exit tag and falls
        #     through to the normal entry checks; and
        #   - quantity is clamped to the held quantity, so an oversized
        #     "exit" can close a position but never FLIP the remainder into
        #     a fresh opposite-side entry that skipped every limit layer.
        #
        # "Opposite side" means the true COMPLEMENT (YES↔NO, BUY↔SELL) — a
        # bare `!=` would let the paradigms cross-match (held BUY vs signal
        # YES) and widen the bypass. Quantities are SUMMED across matching
        # positions rather than taking the first, so the clamp stays correct
        # even when the one-position-per-contract invariant is diluted (the
        # RiskManager merges external OCaml DX positions into this list).
        if is_exit_signal(signal):
            complement = COMPLEMENT_SIDE.get(signal.side)
            held_qty = sum(
                pos.quantity
                for pos in positions
                if pos.contract_id == signal.contract_id
                and pos.side == complement
                and pos.quantity > 0
            )
            if held_qty > 0:
                clamped = signal.quantity > held_qty
                if clamped:
                    logger.info(
                        "Exit clamp %s qty %d→%d (close-only, held qty)",
                        signal.contract_id,
                        signal.quantity,
                        held_qty,
                    )
                    signal.quantity = held_qty
                return LimitCheckResult(
                    approved=True,
                    signal=signal,
                    original_quantity=original_qty,
                    reduced=clamped,
                    layer="exit_bypass",
                )
            # No opposite-side position held — not actually an exit; run the
            # entry checks below.

        # Layer 1: Single position size
        result = self._check_single_position(signal, positions)
        if not result.approved:
            self._publish_breach(signal, result)
            return result

        # Layer 1b: Futures gross-notional (multiplier-aware leverage backstop)
        result = self._check_futures_notional(signal, positions)
        if not result.approved:
            self._publish_breach(signal, result)
            return result

        # Layer 2: Total exposure
        result = self._check_total_exposure(signal, positions)
        if not result.approved:
            self._publish_breach(signal, result)
            return result

        # Layer 3: Correlation group
        result = self._check_correlation_group(signal, positions)
        if not result.approved:
            self._publish_breach(signal, result)
            return result

        # Layer 4: Sector concentration
        result = self._check_sector_concentration(signal, positions)
        if not result.approved:
            self._publish_breach(signal, result)
            return result

        # Layer 4b: Expiry concentration (expert panel 2026-04-05)
        result = self._check_expiry_concentration(signal, positions)
        if not result.approved:
            self._publish_breach(signal, result)
            return result

        # Layer 4c: Scalar-bracket leg-count concentration (crypto / weather /
        # economics). Caps the number of correlated bracket legs held on one
        # event — Layer 4b can't see these events (they live in the ticker, not
        # expiry metadata), so without this a single event can accumulate an
        # unbounded ladder of legs that stop out together (trip #382).
        result = self._check_bracket_concentration(signal, positions)
        if not result.approved:
            self._publish_breach(signal, result)
            return result

        # Layer 5: Cash reserve
        result = self._check_cash_reserve(signal, positions)
        if not result.approved:
            self._publish_breach(signal, result)
            return result

        return LimitCheckResult(
            approved=True,
            signal=signal,
            original_quantity=original_qty,
            reduced=signal.quantity != original_qty,
            layer="all_passed",
        )

    def _publish_breach(self, signal: Signal, result: LimitCheckResult) -> None:
        """Publish a position-limits trip to ``sibyl_events`` (audit R-RISK-1).

        Called from :meth:`check` when a layer rejects a signal. Best-effort —
        any exception inside the bus call is swallowed by ``publish_risk_breach``
        itself so a degraded PG can't break the trade-decision hot path.
        """
        if self._event_bus is None:
            return
        try:
            trace_id = None
            meta = signal.metadata or {}
            if isinstance(meta, dict):
                tid = meta.get("trace_id")
                if isinstance(tid, str) and tid:
                    trace_id = tid
            self._event_bus.publish_risk_breach(
                gate="position_limits",
                layer=result.layer,
                reason=result.reason or "rejected",
                contract_id=getattr(signal, "contract_id", None),
                domain=self._domain,
                trace_id=trace_id,
            )
        except Exception:  # noqa: BLE001 — must never crash the risk path
            logger.warning(
                "PositionLimits: publish_risk_breach failed",
                exc_info=True,
            )

    def _check_sector_concentration(
        self, signal: Signal, positions: list[Position]
    ) -> LimitCheckResult:
        """Layer 4: Max exposure per GICS sector (equities only)."""
        sector = self.sector_map.get(signal.contract_id)
        if not sector:
            return LimitCheckResult(approved=True, signal=signal, original_quantity=signal.quantity)

        max_sector_cents = int(self.bankroll_cents * self.config.max_sector_pct)

        # Sum net exposure in same sector
        sector_positions = [
            pos for pos in positions if self.sector_map.get(pos.contract_id) == sector
        ]
        sector_exposure = self._net_exposure(sector_positions)

        signal_cost = signal.price_cents * signal.quantity
        total_sector = sector_exposure + signal_cost

        if total_sector <= max_sector_cents:
            return LimitCheckResult(approved=True, signal=signal, original_quantity=signal.quantity)

        available = max(0, max_sector_cents - sector_exposure)
        max_qty = available // signal.price_cents if signal.price_cents > 0 else 0

        if max_qty <= 0:
            return LimitCheckResult(
                approved=False,
                signal=signal,
                original_quantity=signal.quantity,
                reason=(
                    f"Sector limit: sector '{sector}' would be {total_sector}¢ "
                    f"({total_sector / self.bankroll_cents:.1%}), "
                    f"max {max_sector_cents}¢ ({self.config.max_sector_pct:.0%})"
                ),
                layer="sector_concentration",
            )

        original = signal.quantity
        signal.quantity = max_qty
        return LimitCheckResult(
            approved=True,
            signal=signal,
            original_quantity=original,
            reduced=True,
            layer="sector_concentration",
        )

    def _check_single_position(self, signal: Signal, positions: list[Position]) -> LimitCheckResult:
        """Layer 1: Max position size as % of bankroll."""
        max_cost_cents = int(self.bankroll_cents * self.config.max_position_pct)

        # Include existing position in this contract
        existing_qty = 0
        for pos in positions:
            if pos.contract_id == signal.contract_id and pos.side == signal.side:
                existing_qty = pos.quantity

        # Total position cost after this signal
        total_qty = existing_qty + signal.quantity
        total_cost = total_qty * signal.price_cents

        if total_cost <= max_cost_cents:
            return LimitCheckResult(approved=True, signal=signal, original_quantity=signal.quantity)

        # Try to reduce quantity
        max_new_qty = max(0, (max_cost_cents // signal.price_cents) - existing_qty)
        if max_new_qty <= 0:
            return LimitCheckResult(
                approved=False,
                signal=signal,
                original_quantity=signal.quantity,
                reason=(
                    f"Position limit: {signal.contract_id} would be "
                    f"{total_cost}¢ ({total_cost / self.bankroll_cents:.1%}), "
                    f"max {max_cost_cents}¢ ({self.config.max_position_pct:.0%})"
                ),
                layer="position_size",
            )

        signal.quantity = max_new_qty
        logger.info(
            "Reduced %s qty %d→%d (position limit %.0f%%)",
            signal.contract_id,
            total_qty - existing_qty + max_new_qty - max_new_qty,
            max_new_qty,
            self.config.max_position_pct * 100,
        )
        return LimitCheckResult(
            approved=True,
            signal=signal,
            original_quantity=total_qty - existing_qty,
            reduced=True,
            layer="position_size",
        )

    def _futures_registry(self) -> Any:
        """Lazy-cached FuturesContractRegistry (kept off the import path)."""
        reg = getattr(self, "_fut_registry", None)
        if reg is None:
            from sibyl.markets.futures_registry import FuturesContractRegistry

            reg = FuturesContractRegistry()
            self._fut_registry = reg
        return reg

    def _futures_parser(self) -> Any:
        parser = getattr(self, "_fut_parser", None)
        if parser is None:
            from sibyl.domains.futures.parser import FuturesContractParser

            parser = FuturesContractParser()
            self._fut_parser = parser
        return parser

    def _bracket_event_id(self, contract_id: str) -> str | None:
        """Scalar-bracket event id for a crypto/weather/economics leg, else ``None``.

        Thin wrapper over
        :func:`sibyl.domains.shared.scalar_bracket.scalar_bracket_event_id` — the
        shared classifier for legs that settle off ONE underlying print and are
        therefore a single correlated exposure unit, not independent bets:

          * crypto price events — an exhaustive, mutually-exclusive partition
            (``KXBTC-26JUN0508-B62050`` / ``-T54200`` → ``KXBTC-26JUN0508``);
          * weather threshold ladders — ``KX{HIGH,LOW,SNOW,RAIN,WIND}`` per
            (city, date, metric), cumulative but same-print correlated
            (``KXHIGHNY-26JUN12-T75`` / ``-T80`` → ``KXHIGHNY-26JUN12``);
          * economics same-release strike ladders (866-FU-3) — per
            ``(indicator, period)`` release event, so ``KXCPI-26JUL-T0.1`` /
            ``-T0.2`` → ``ECON:CPI:2026-07`` and the FOMC outcome partition
            ``KXFEDDECISION-26JUL-*`` → ``ECON:FED_DECISION:2026-07``, while
            distinct *periods* (``KXGDP-26JUL30`` vs ``-26OCT29``) keep
            distinct keys — independent releases are never collapsed.

        Returns ``None`` for every other contract — binary 2-sided games,
        equities, futures, and economics ids the parser can't period-key —
        so the bracket-concentration check is a no-op for them. The key is
        upper-cased and opaque (grouping + the human reason string only, never
        sent to the exchange), so letter-case can never split the partition.
        (Imported lazily to keep the risk layer off the domain import path.)
        """
        from sibyl.domains.shared.scalar_bracket import scalar_bracket_event_id

        return scalar_bracket_event_id(contract_id)

    def _check_futures_notional(
        self, signal: Signal, positions: list[Position]
    ) -> LimitCheckResult:
        """Layer 1b: cap futures gross dollar-delta notional at a leverage multiple.

        The plain position-size layer uses ``price * qty``, which ignores the
        contract multiplier and so under-counts a leveraged futures position by
        the multiplier (1 ES ~= $250k, not ~$5k). This layer computes true
        notional via ``FuturesContractRegistry.notional_cents`` and caps gross
        exposure at ``max_futures_gross_notional_mult x bankroll``. Non-futures
        signals — and families whose price scale can't represent notional
        (e.g. 6J) — pass through unchanged.
        """
        meta = self._futures_parser().parse(signal.contract_id)
        if meta is None:
            return LimitCheckResult(approved=True, signal=signal, original_quantity=signal.quantity)

        root = meta.extra.get("root")
        try:
            per_contract = self._futures_registry().notional_cents(root, signal.price_cents, 1)
        except KeyError:
            per_contract = None
        if per_contract is None or per_contract <= 0:
            # 6J / unsupported price scale, or non-positive price — can't size
            # safely. This is a backstop, not the primary control, so let it
            # through but flag the unsupported case.
            if per_contract is None:
                logger.warning(
                    "Futures notional cap skipped for %s (root %s notional unsupported)",
                    signal.contract_id,
                    root,
                )
            return LimitCheckResult(approved=True, signal=signal, original_quantity=signal.quantity)

        max_notional = int(self.bankroll_cents * self.config.max_futures_gross_notional_mult)
        existing_qty = sum(
            pos.quantity
            for pos in positions
            if pos.contract_id == signal.contract_id and pos.side == signal.side
        )
        total_notional = (existing_qty + signal.quantity) * per_contract

        if total_notional <= max_notional:
            return LimitCheckResult(approved=True, signal=signal, original_quantity=signal.quantity)

        max_new_qty = max(0, (max_notional // per_contract) - existing_qty)
        if max_new_qty <= 0:
            return LimitCheckResult(
                approved=False,
                signal=signal,
                original_quantity=signal.quantity,
                reason=(
                    f"Futures notional: {signal.contract_id} gross "
                    f"${total_notional / 100:,.0f} exceeds cap ${max_notional / 100:,.0f} "
                    f"({self.config.max_futures_gross_notional_mult:.1f}x bankroll)"
                ),
                layer="futures_notional",
            )

        original = signal.quantity
        signal.quantity = max_new_qty
        return LimitCheckResult(
            approved=True,
            signal=signal,
            original_quantity=original,
            reduced=True,
            layer="futures_notional",
        )

    def _net_exposure(self, positions: list[Position]) -> int:
        """Net exposure of a position set — delegates to the ONE projection
        model (:meth:`_projected_net_exposure` with no signal).

        The former cost-basis body (``|yes_cost − no_cost|`` per contract,
        with a buy→yes/sell→no side map) carried the exact defect class the
        #1794 panel blocked at the correlation layer, live at every other
        caller (total exposure, sector, bracket-event, cash reserve): an
        oversized cheap opposite-side book "netted" real one-sided risk away.
        One formula, every layer — matched-quantity worst-case loss.
        """
        return self._projected_net_exposure(positions, None)

    @staticmethod
    def _binary_side_key(side: object) -> str | None:
        """``"yes"``/``"no"`` for binary-contract sides; ``None`` otherwise.

        Deliberately does NOT map equities-style buy/sell onto yes/no
        (panel review of #1794: an order ACTION is not a contract SIDE — a
        SELL closing a NO position mapped to the no-bucket would inflate,
        and a BUY-of-NO mapped to yes would net against YES and UNDER-count).
        Anything that is not literally a yes/no side falls back to gross
        accounting — over-counting is the only safe direction here.
        """
        raw = side.value if hasattr(side, "value") else str(side)
        raw = str(raw).lower()
        return raw if raw in ("yes", "no") else None

    def _projected_net_exposure(self, positions: list[Position], signal: Signal | None) -> int:
        """Worst-case-loss exposure of ``positions`` (+ ``signal`` if given).

        Per contract, a two-sided binary book's true worst-case loss is
        ``max(0, total_cost − 100¢ × min(qty_yes, qty_no))``: the worst
        settlement pays out only the SMALLER side, and matched pairs settle
        at exactly 100¢ regardless of outcome. This replaces the cost-basis
        ``|yes_cost − no_cost|`` netting (panel review of #1794), which both
        UNDER-counted (an oversized cheap "exit" netted away real one-sided
        risk: YES 50@99 + NO 500@10 read as 50¢ where the true worst loss is
        4,950¢) and OVER-counted the fix's own motivating case (an exit below
        entry price left phantom exposure equal to the price gap × quantity —
        with matched-quantity accounting it prices only the locked loss).

        An order on the opposite side of an existing same-contract position
        (an exit/close) therefore reduces projected exposure toward its
        locked P&L instead of adding fresh exposure — blocking the exit of a
        losing position turns a drawdown into a kill-switch trip (trip
        #2300) — while a same-side add and an OVERSIZED flip both price their
        unmatched remainder in full. Non-binary sides never net (gross,
        fail-closed).
        """
        cost: dict[str, dict[str, int]] = {}
        qty: dict[str, dict[str, int]] = {}
        gross_unmatched = 0

        def _fold(contract_id: str, side: object, price_cents: int, quantity: int) -> None:
            nonlocal gross_unmatched
            if quantity <= 0:
                return
            if not (0 <= price_cents <= 100):
                # Malformed price on a binary row: never let it net (a
                # negative price would UNDER-count) — gross at magnitude.
                gross_unmatched += abs(price_cents) * quantity
                return
            key = self._binary_side_key(side)
            if key is None:
                gross_unmatched += price_cents * quantity
                return
            c = cost.setdefault(contract_id, {"yes": 0, "no": 0})
            q = qty.setdefault(contract_id, {"yes": 0, "no": 0})
            c[key] += price_cents * quantity
            q[key] += quantity

        for pos in positions:
            _fold(pos.contract_id, pos.side, pos.avg_entry_cents, pos.quantity)
        if signal is not None:
            _fold(signal.contract_id, signal.side, signal.price_cents, signal.quantity)

        total = gross_unmatched
        for contract_id, c in cost.items():
            q = qty[contract_id]
            pairs = min(q["yes"], q["no"])
            total += max(0, c["yes"] + c["no"] - 100 * pairs)
        return total

    def _clip_quantity_to_projection(
        self, positions: list[Position], signal: Signal, *, limit: int
    ) -> int:
        """Largest quantity ≤ ``signal.quantity`` whose projected exposure
        stays ≤ ``limit``.

        The projection is V-shaped in an opposite-side order's quantity
        (falls while matching the held side, rises once the flip oversizes)
        and monotone rising for a same-side add — in both cases with
        f(0) = the existing exposure ≤ ``limit`` (callers pass
        ``max(cap, existing)``), the allowed set is a prefix [0, q*] and the
        boolean ``f(q) ≤ limit`` is monotone — bisect for the boundary.
        """
        if signal.quantity <= 0 or signal.price_cents <= 0:
            return 0

        def fits(q: int) -> bool:
            probe = Signal(
                contract_id=signal.contract_id,
                side=signal.side,
                quantity=q,
                price_cents=signal.price_cents,
                edge_cents=signal.edge_cents,
                model_prob=signal.model_prob,
                confidence=signal.confidence,
                strategy=signal.strategy,
            )
            return self._projected_net_exposure(positions, probe) <= limit

        lo, hi = 0, signal.quantity  # fits(0) holds by construction
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if fits(mid):
                lo = mid
            else:
                hi = mid - 1
        return lo

    def _check_total_exposure(self, signal: Signal, positions: list[Position]) -> LimitCheckResult:
        """Layer 2: Max total exposure across all positions.

        Uses net exposure: opposing YES/NO positions on the same
        contract cancel, preventing balanced books from triggering
        premature exposure limits.
        """
        max_exposure_cents = int(self.bankroll_cents * self.config.max_exposure_pct)

        # One projection model everywhere (panel of #1794): fold the order
        # into matched-quantity worst-case-loss accounting; a risk-non-
        # increasing order always passes; clips invert the projection.
        total_exposure = self._projected_net_exposure(positions, signal)
        current_exposure = self._projected_net_exposure(positions, None)

        if total_exposure <= max_exposure_cents or total_exposure <= current_exposure:
            return LimitCheckResult(approved=True, signal=signal, original_quantity=signal.quantity)

        max_qty = self._clip_quantity_to_projection(
            positions, signal, limit=max(max_exposure_cents, current_exposure)
        )

        if max_qty <= 0:
            return LimitCheckResult(
                approved=False,
                signal=signal,
                original_quantity=signal.quantity,
                reason=(
                    f"Exposure limit: net total would be {total_exposure}¢ "
                    f"({total_exposure / self.bankroll_cents:.1%}), "
                    f"max {max_exposure_cents}¢ ({self.config.max_exposure_pct:.0%})"
                ),
                layer="total_exposure",
            )

        original = signal.quantity
        signal.quantity = max_qty
        return LimitCheckResult(
            approved=True,
            signal=signal,
            original_quantity=original,
            reduced=True,
            layer="total_exposure",
        )

    def _check_correlation_group(
        self, signal: Signal, positions: list[Position]
    ) -> LimitCheckResult:
        """Layer 3: Max exposure in correlated contract group."""
        group = self._resolve_group(signal.contract_id)
        if group is None:
            # No group assigned, skip check
            logger.debug(
                "Correlation check: no group for %s, skipping",
                signal.contract_id,
            )
            return LimitCheckResult(approved=True, signal=signal, original_quantity=signal.quantity)

        max_group_cents = int(self.bankroll_cents * self.config.max_correlation_pct)

        group_positions = [
            pos for pos in positions if self._resolve_group(pos.contract_id) == group
        ]

        # Fold the order into per-contract matched-quantity netting so a
        # risk-REDUCING exit (opposite side of an existing same-contract
        # position) is not blocked as if it added fresh exposure. See trip
        # #2300 + the panel review of #1794 (worst-case-loss accounting).
        total_group = self._projected_net_exposure(group_positions, signal)
        projected_existing = self._projected_net_exposure(group_positions, None)

        # A risk-non-increasing order ALWAYS passes — even when the book
        # already sits over cap (panel round 2: blocking a strictly
        # risk-reducing order never reduces risk, it only traps positions;
        # an over-cap book must be allowed to unwind).
        if total_group <= max_group_cents or total_group <= projected_existing:
            return LimitCheckResult(approved=True, signal=signal, original_quantity=signal.quantity)

        # Risk-increasing and over cap: clip by inverting the projection —
        # exposure is V-shaped in opposite-side quantity, so headroom//price
        # is NOT its inverse (round 2: that clipped partial exits of over-cap
        # books to zero, reproducing #2300).
        max_qty = self._clip_quantity_to_projection(
            group_positions, signal, limit=max(max_group_cents, projected_existing)
        )

        if max_qty <= 0:
            return LimitCheckResult(
                approved=False,
                signal=signal,
                original_quantity=signal.quantity,
                reason=(
                    f"Correlation limit: group '{group}' would be {total_group}¢ "
                    f"({total_group / self.bankroll_cents:.1%}), "
                    f"max {max_group_cents}¢ ({self.config.max_correlation_pct:.0%})"
                ),
                layer="correlation",
            )

        original = signal.quantity
        signal.quantity = max_qty
        return LimitCheckResult(
            approved=True,
            signal=signal,
            original_quantity=original,
            reduced=True,
            layer="correlation",
        )

    def _check_expiry_concentration(
        self, signal: Signal, positions: list[Position]
    ) -> LimitCheckResult:
        """Layer 4b: Limit same-expiry contract concentration.

        Prevents building correlated exposure across many contracts
        with the same settlement date (e.g., 10 "BTC above $X" for same day).
        """
        original_qty = signal.quantity
        max_same = self.config.max_same_expiry_contracts
        if max_same <= 0:
            return LimitCheckResult(approved=True, signal=signal, original_quantity=signal.quantity)

        # Extract expiry from signal metadata (crypto/economics contracts)
        signal_meta = signal.metadata or {}
        signal_expiry = signal_meta.get("expiry_date") or signal_meta.get("expiry")
        if not signal_expiry:
            # No expiry info — can't check concentration, pass through
            return LimitCheckResult(approved=True, signal=signal, original_quantity=signal.quantity)

        # Count positions with same expiry
        same_expiry_count = 0
        for pos in positions:
            pos_meta = getattr(pos, "metadata", {}) or {}
            pos_expiry = pos_meta.get("expiry_date") or pos_meta.get("expiry")
            if pos_expiry == signal_expiry:
                same_expiry_count += 1

        if same_expiry_count >= max_same:
            return LimitCheckResult(
                approved=False,
                signal=signal,
                original_quantity=signal.quantity,
                reason=(
                    f"Expiry concentration: {same_expiry_count} positions with "
                    f"expiry {signal_expiry}, max {max_same}"
                ),
                layer="expiry_concentration",
            )

        # Also check per-contract max (20% of bankroll)
        max_per_contract = int(self.bankroll_cents * self.config.max_per_contract_pct)
        signal_cost = signal.price_cents * signal.quantity
        if signal_cost > max_per_contract:
            max_qty = max_per_contract // signal.price_cents if signal.price_cents > 0 else 0
            if max_qty <= 0:
                return LimitCheckResult(
                    approved=False,
                    signal=signal,
                    original_quantity=signal.quantity,
                    reason=(
                        f"Per-contract limit: {signal_cost}¢ > max {max_per_contract}¢ "
                        f"({self.config.max_per_contract_pct:.0%} of bankroll)"
                    ),
                    layer="per_contract_limit",
                )
            signal.quantity = max_qty

        return LimitCheckResult(
            approved=True,
            signal=signal,
            original_quantity=original_qty,
            reduced=signal.quantity != original_qty,
            layer="expiry_concentration",
        )

    def _check_bracket_concentration(
        self, signal: Signal, positions: list[Position]
    ) -> LimitCheckResult:
        """Layer 4c: cap the distinct legs on one scalar-bracket event
        (crypto / weather / economics).

        A scalar-bracket event — a crypto price event (e.g. ``KXBTC-26JUN0508``,
        an exhaustive mutually-exclusive partition), a weather threshold ladder
        (e.g. ``KXHIGHNY-26JUN12`` daily-high ``T``/``B`` legs, cumulative but
        same-print), or an economics release ladder (866-FU-3, e.g. the
        ``KXCPI-26JUL-T*`` strikes of one BLS print or the
        ``KXFEDDECISION-26JUL-*`` outcome partition of one FOMC announcement)
        — has legs that settle off one underlying print, so they move
        — and stop out — together: one correlated exposure unit, not independent
        bets. Sizing each leg as its own bet lets a single event accumulate a
        deep ladder of positively-correlated legs. This is the documented cause
        of recurring crypto
        ``drawdown`` kill-switch trips: in trip #382 the book accumulated 8
        ``no`` legs on ``KXBTC-26JUN0508`` (filled in the ~50–60¢ range) that
        collapsed toward zero together when the BTC print settled against them —
        the dominant driver of the realized 10.09% drawdown that correctly
        tripped the kill switch, with no per-event count cap to stop the
        accumulation. (Exact per-leg fills/sizing live in the trip-382 ledger;
        the load-bearing point here is the COUNT of correlated legs, which had
        no cap — not a precise P&L reconstruction.)

        Layer 4b (:meth:`_check_expiry_concentration`) was built for exactly
        this ("10 'BTC above $X' for same day") but can't see crypto/weather
        events: the expiry lives in the ticker, not in signal/position metadata,
        so it silently no-ops. This layer keys on the parsed event ticker instead
        and enforces TWO independent per-event controls (Non-scalar-bracket
        contracts — binary games, independent multi-strike, futures — get no
        event id, so both are a no-op for them):

        1. **Leg COUNT cap** (``max_same_expiry_contracts``, the same knob as 4b):
           at most N distinct legs per event. Adding to an already-held leg is
           allowed — only NEW legs beyond the cap are blocked. ``<= 0`` disables.

        2. **Aggregate $ ceiling** (``max_bracket_event_pct``, 866-FU-2): the
           total net cost-basis across all legs of one event is capped at a
           fraction of bankroll, reducing the signal to fit (or blocking if no
           room) exactly like Layer 3. Crucially this is **resolver-independent**
           — it bounds a correlated event's dollars even with no Layer-3
           ``group_resolver``, so the count cap (N) and the per-position cap
           (Layer 1) can't compound into an N×(per-position) correlated bet
           (DE2). In production Layer 3's per-asset cap also applies; this is the
           floor that holds without it. ``<= 0`` disables the $ ceiling.
        """
        event = self._bracket_event_id(signal.contract_id)
        if event is None:
            return LimitCheckResult(approved=True, signal=signal, original_quantity=signal.quantity)

        # Resolve the event's held legs once — both controls key off it. Keys
        # are upper-cased to match the case-insensitive event id (so a held leg
        # seen in a different case than the signal isn't miscounted as a new leg
        # — the same normalization scalar_bracket_event_id applies to the event).
        event_positions = [
            pos for pos in positions if self._bracket_event_id(pos.contract_id) == event
        ]
        held_legs = {pos.contract_id.upper() for pos in event_positions}

        # 1. Leg COUNT cap. Adding to a leg already held doesn't grow the count.
        max_legs = self.config.max_same_expiry_contracts
        if (
            max_legs > 0
            and signal.contract_id.upper() not in held_legs
            and len(held_legs) >= max_legs
        ):
            return LimitCheckResult(
                approved=False,
                signal=signal,
                original_quantity=signal.quantity,
                reason=(
                    f"Bracket concentration: event '{event}' already holds "
                    f"{len(held_legs)} legs, max {max_legs} per scalar-bracket event"
                ),
                layer="bracket_concentration",
            )

        # 2. Aggregate $ ceiling (resolver-independent; mirrors Layer 3 keyed on
        #    the scalar-bracket event). Reduce the signal to fit, or block at 0.
        max_event_cents = int(self.bankroll_cents * self.config.max_bracket_event_pct)
        if max_event_cents > 0:
            event_exposure = self._net_exposure(event_positions)
            signal_cost = signal.price_cents * signal.quantity
            if event_exposure + signal_cost > max_event_cents:
                available = max(0, max_event_cents - event_exposure)
                max_qty = available // signal.price_cents if signal.price_cents > 0 else 0
                if max_qty <= 0:
                    return LimitCheckResult(
                        approved=False,
                        signal=signal,
                        original_quantity=signal.quantity,
                        reason=(
                            f"Bracket concentration: event '{event}' $ exposure would be "
                            f"{event_exposure + signal_cost}¢ "
                            f"({(event_exposure + signal_cost) / self.bankroll_cents:.1%}), "
                            f"max {max_event_cents}¢ ({self.config.max_bracket_event_pct:.0%})"
                        ),
                        layer="bracket_concentration",
                    )
                original = signal.quantity
                signal.quantity = max_qty
                return LimitCheckResult(
                    approved=True,
                    signal=signal,
                    original_quantity=original,
                    reduced=True,
                    layer="bracket_concentration",
                )

        return LimitCheckResult(approved=True, signal=signal, original_quantity=signal.quantity)

    def _check_cash_reserve(self, signal: Signal, positions: list[Position]) -> LimitCheckResult:
        """Ensure minimum cash reserve is maintained."""
        min_reserve = int(self.bankroll_cents * self.config.min_bankroll_reserve_pct)
        current_exposure = self._net_exposure(positions)
        cash_after = self.bankroll_cents - current_exposure - (signal.price_cents * signal.quantity)

        if cash_after >= min_reserve:
            return LimitCheckResult(approved=True, signal=signal, original_quantity=signal.quantity)

        # Try to reduce
        available_cash = self.bankroll_cents - current_exposure - min_reserve
        max_qty = max(0, available_cash // signal.price_cents) if signal.price_cents > 0 else 0

        if max_qty <= 0:
            return LimitCheckResult(
                approved=False,
                signal=signal,
                original_quantity=signal.quantity,
                reason=(
                    f"Cash reserve: would leave {cash_after}¢, "
                    f"min reserve {min_reserve}¢ ({self.config.min_bankroll_reserve_pct:.0%})"
                ),
                layer="cash_reserve",
            )

        original = signal.quantity
        signal.quantity = max_qty
        return LimitCheckResult(
            approved=True,
            signal=signal,
            original_quantity=original,
            reduced=True,
            layer="cash_reserve",
        )
