"""
Daily reconciliation — verify local state matches exchange truth.

Compares local positions, balance, and fills against the Kalshi API to
detect drift caused by missed fills, network errors, or bugs. Reports
discrepancies and optionally auto-corrects minor mismatches.

Designed to run as a scheduled task (cron 6am ET daily).

Usage:
    from sibyl.execution.reconciliation import Reconciler

    reconciler = Reconciler(kalshi_client, local_positions, local_balance)
    report = await reconciler.run()
    if not report.clean:
        print(report.summary())
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sibyl.markets.base import Fill, MarketClient, Position

if TYPE_CHECKING:
    from sibyl.ipc.message import PositionLedger

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Discrepancy types
# ---------------------------------------------------------------------------


@dataclass
class Discrepancy:
    """A single mismatch between local and exchange state."""

    category: str  # "position", "balance", "fill"
    contract_id: str  # "" for balance discrepancies
    description: str
    local_value: str  # Human-readable local state
    exchange_value: str  # Human-readable exchange state
    severity: str  # "info", "warning", "critical"
    auto_fixable: bool = False
    auto_fixed: bool = False  # Set True when auto_fix actually adopted exchange truth

    def __repr__(self) -> str:
        return (
            f"[{self.severity.upper()}] {self.category}: {self.description} "
            f"(local={self.local_value}, exchange={self.exchange_value})"
        )


@dataclass
class ReconciliationReport:
    """Results of a reconciliation run."""

    timestamp: datetime = field(default_factory=lambda: datetime.now(UTC))
    discrepancies: list[Discrepancy] = field(default_factory=list)
    positions_checked: int = 0
    fills_checked: int = 0
    balance_checked: bool = False
    auto_fixes_applied: int = 0

    @property
    def clean(self) -> bool:
        """True if no discrepancies found."""
        return len(self.discrepancies) == 0

    @property
    def critical_count(self) -> int:
        return sum(1 for d in self.discrepancies if d.severity == "critical")

    @property
    def warning_count(self) -> int:
        return sum(1 for d in self.discrepancies if d.severity == "warning")

    def summary(self) -> str:
        """Human-readable summary of reconciliation results."""
        lines = [
            f"{'=' * 60}",
            f"Reconciliation Report — {self.timestamp:%Y-%m-%d %H:%M UTC}",
            f"{'=' * 60}",
            f"Positions checked: {self.positions_checked}",
            f"Fills checked:     {self.fills_checked}",
            f"Balance checked:   {'yes' if self.balance_checked else 'no'}",
        ]

        if self.clean:
            lines.append("\nResult: CLEAN — all state matches exchange")
        else:
            lines.append(f"\nDiscrepancies: {len(self.discrepancies)}")
            lines.append(f"  Critical: {self.critical_count}")
            lines.append(f"  Warnings: {self.warning_count}")

            if self.auto_fixes_applied:
                lines.append(f"  Auto-fixed: {self.auto_fixes_applied}")

            lines.append("\nDetails:")
            for d in self.discrepancies:
                lines.append(f"  {d!r}")

        lines.append(f"{'=' * 60}")
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# Reconciler
# ---------------------------------------------------------------------------


class Reconciler:
    """Compares local trading state against the exchange.

    Checks:
        1. Position match — quantity and side for each contract
        2. Balance match — cash balance within tolerance
        3. Fill completeness — all exchange fills exist locally
    """

    def __init__(
        self,
        client: MarketClient,
        local_positions: list[Position] | None = None,
        local_balance_cents: int | None = None,
        local_fills: list[Fill] | None = None,
        balance_tolerance_cents: int = 100,  # absolute floor: 100¢ ($1)
        balance_tolerance_rel_pct: float = 0.0001,  # 1bp relative leg (D16)
        alert_manager: Any | None = None,
        position_adopter: Any | None = None,
        reconcile_balance: bool = True,
    ):
        """Initialize the reconciler.

        ``balance_tolerance_cents`` is the **absolute floor** on balance drift
        before a discrepancy is raised. ``balance_tolerance_rel_pct`` adds a
        portfolio-relative leg so large crypto/futures books (where $1 is noise)
        don't false-trip (D16): the effective tolerance per check is
        ``max(balance_tolerance_cents, round(balance_tolerance_rel_pct *
        abs(exchange_balance)))``. With the defaults the floor dominates until
        the exchange balance exceeds $10,000 (1,000,000¢); above that the
        relative leg scales linearly. Callers that set only the absolute floor
        are unaffected for books below that crossover.

        ``position_adopter`` (audit 2026-05-21 AU-FOLLOWUP-2) is an optional
        callback accepting one ``Position`` argument. When the reconciler is
        called with ``auto_fix=True`` and detects a critical "Missing
        position" discrepancy (exchange has position, local doesn't), it
        invokes the adopter to bring the local tracker in line with broker
        truth. Typically wired to ``PnLTracker.adopt_position`` by the
        factory. Without an adopter set, ``auto_fix=True`` logs a warning
        and is a no-op for position-class discrepancies.

        ``reconcile_balance`` (default True for real exchanges) gates the cash
        balance check. In **paper mode** it MUST be False: a paper trader's
        "exchange" balance is the in-process ``PaperMarketClient._balance_cents``
        (debited on order reserve), which drifts from the ``PnLTracker`` cash
        ledger that supplies ``local_balance_cents`` — two representations of
        the same paper money that are never kept in lockstep. Reconciling them
        produces a permanent multi-thousand-dollar "critical balance mismatch"
        every cycle, which escalates to a *false* ``reconciliation_escalation``
        kill-switch trip (the dominant halt cause on gmk). There is no real
        broker drift to detect in paper mode; real-loss protection comes from
        the independent drawdown / daily-loss / CVaR kill-switch layers, which
        still fire. Position + fill reconciliation are unaffected.
        """
        self._client = client
        self._local_positions = local_positions or []
        self._local_balance = local_balance_cents
        self._local_fills = local_fills or []
        self._balance_tolerance = balance_tolerance_cents
        self._balance_tolerance_rel_pct = balance_tolerance_rel_pct
        self._alert_manager = alert_manager
        self._position_adopter = position_adopter
        self._reconcile_balance = reconcile_balance
        # D10: most-recent OCaml DX position ledger, cached by the trading loop
        # before each run() so _check_dx_positions can surface DX broker drift.
        self._dx_ledger: PositionLedger | None = None

    def update_dx_positions(self, ledger: PositionLedger | None) -> None:
        """Cache the latest OCaml DX position ledger for the next run() (D10).

        Called by LiveTrader._reconciliation_loop before each cycle. Read by
        _check_dx_positions inside run() to emit dx_position discrepancies.
        """
        self._dx_ledger = ledger

    def _effective_balance_tolerance(self, exchange_balance_cents: int) -> int:
        """Per-check tolerance: absolute floor OR a relative leg, whichever is
        larger (D16). Keeps small books at the 100¢ floor while letting large
        crypto/futures books scale so rounding noise doesn't false-trip."""
        rel = round(self._balance_tolerance_rel_pct * abs(exchange_balance_cents))
        return max(self._balance_tolerance, rel)

    def update_local_state(
        self,
        *,
        positions: list[Position] | None = None,
        balance_cents: int | None = None,
        fills: list[Fill] | None = None,
    ) -> None:
        # Without this refresh, _local_balance stays frozen at startup
        # bankroll while client.get_balance_cents() advances with fills —
        # every cycle reports a "critical" balance drift and three of
        # those in a row trip the kill switch on a healthy paper book.
        if positions is not None:
            self._local_positions = positions
        if balance_cents is not None:
            self._local_balance = balance_cents
        if fills is not None:
            self._local_fills = fills

    async def run(
        self,
        auto_fix: bool = False,
        timeout_seconds: float = 30.0,
    ) -> ReconciliationReport:
        """Run full reconciliation against exchange.

        Args:
            auto_fix: If True, attempt to auto-correct ``auto_fixable=True``
                discrepancies by adopting exchange truth into local state.
                As of AU-FOLLOWUP-2 (2026-05-21) only the "Missing position"
                case is implemented — it calls ``position_adopter`` (set
                in the constructor) with the exchange-side Position so the
                local PnLTracker takes ownership. Phantom-position and
                quantity-mismatch auto-fix paths are intentionally not
                implemented because they require *removing* or *mutating*
                local state and could mask partial-fill loss; those remain
                operator-manual.
            timeout_seconds: Max time for all exchange API calls.

        Returns:
            ReconciliationReport with all findings.
        """
        if auto_fix and self._position_adopter is None:
            logger.warning(
                "auto_fix=True requested but no position_adopter was "
                "configured on Reconciler — position discrepancies will "
                "be reported but not corrected. Wire "
                "Reconciler(position_adopter=pnl_tracker.adopt_position) "
                "in the factory to enable adoption."
            )
        report = ReconciliationReport()

        try:
            async with asyncio.timeout(timeout_seconds):
                # 1. Reconcile positions
                await self._check_positions(report)

                # 1.2. Reconcile OCaml DX derivative positions (D10) — no-op
                # when no DX ledger has been cached (bridge not wired).
                self._check_dx_positions(report)

                # 1.5. Auto-fix missing positions (AU-FOLLOWUP-2)
                if auto_fix:
                    await self._auto_fix_missing_positions(report)

                # 2. Reconcile balance
                if self._local_balance is not None:
                    await self._check_balance(report)

                # 3. Reconcile fills
                if self._local_fills:
                    await self._check_fills(report)
        except TimeoutError:
            logger.error("Reconciliation timed out after %.0fs", timeout_seconds)
            report.discrepancies.append(
                Discrepancy(
                    category="system",
                    contract_id="",
                    description=f"Reconciliation timed out after {timeout_seconds}s",
                    local_value="timeout",
                    exchange_value="unknown",
                    severity="warning",
                )
            )

        if report.clean:
            logger.info("Reconciliation CLEAN — all state matches exchange")
        else:
            logger.warning(
                "Reconciliation found %d discrepancies (%d critical)",
                len(report.discrepancies),
                report.critical_count,
            )
            # Audit 2026-05-21 AU-FOLLOWUP-1: emit per-discrepancy detail at
            # warning level so the operator can diagnose without re-running.
            # Pre-fix: only the count was logged; tracing "what's mismatched"
            # required adding logging + restart. paper-crypto + paper-nhl
            # spent 14h re-tripping the kill switch with no visibility into
            # which contract / which side was off.
            for d in report.discrepancies:
                logger.warning(
                    "Reconciliation discrepancy: category=%s severity=%s "
                    "contract=%s desc=%r local=%r exchange=%r auto_fixable=%s",
                    d.category,
                    d.severity,
                    d.contract_id or "(none)",
                    d.description,
                    d.local_value,
                    d.exchange_value,
                    d.auto_fixable,
                )
            # Alert operator on any mismatch
            if self._alert_manager is not None:
                from sibyl.monitoring.alert_manager import AlertLevel

                level = AlertLevel.CRITICAL if report.critical_count > 0 else AlertLevel.WARNING
                self._alert_manager.alert(
                    level,
                    "Reconciliation Mismatch",
                    f"{len(report.discrepancies)} discrepancies ({report.critical_count} critical)",
                    metadata={
                        "discrepancies": [
                            {
                                "category": d.category,
                                "contract_id": d.contract_id,
                                "description": d.description,
                                "severity": d.severity,
                            }
                            for d in report.discrepancies
                        ],
                    },
                )

        return report

    # -------------------------------------------------------------------
    # Position reconciliation
    # -------------------------------------------------------------------

    async def _check_positions(self, report: ReconciliationReport) -> None:
        """Compare local positions against exchange."""
        exchange_positions = await self._client.get_positions()

        # Build lookup maps
        local_map = {p.contract_id: p for p in self._local_positions}
        exchange_map = {p.contract_id: p for p in exchange_positions}

        all_contracts = set(local_map.keys()) | set(exchange_map.keys())
        report.positions_checked = len(all_contracts)

        # Empty-local-book defense (2026-05-26 follow-up to PR #430's B fix):
        # When the local book is empty (just started, or just cleared post-
        # halt), exchange-only positions are either (a) ghost positions from
        # a previous session that should not be reconstructed, or (b) real
        # positions that need adoption via auto_fix. Either way, they are
        # NOT critical drift — there is no decision-making mismatch on an
        # empty local book. Downgrading severity to "warning" prevents the
        # consecutive-critical escalator from incrementing AT THE SOURCE,
        # which is cleaner than relying on the LiveTrader-side guard alone
        # (defense-in-depth: both layers protect against this false-positive
        # cluster that has hit 16+ times since 2026-05-14).
        is_local_book_empty = len(self._local_positions) == 0

        for contract_id in all_contracts:
            local = local_map.get(contract_id)
            exchange = exchange_map.get(contract_id)

            if local and not exchange:
                # We think we have a position, exchange says no
                report.discrepancies.append(
                    Discrepancy(
                        category="position",
                        contract_id=contract_id,
                        description="Phantom position — local has position, exchange does not",
                        local_value=f"{local.side.value} {local.quantity}",
                        exchange_value="none",
                        severity="critical",
                        auto_fixable=True,
                    )
                )

            elif exchange and not local:
                # Exchange has a position we don't know about.
                # If local book is entirely empty this is the adoption-or-ghost
                # case (above) — downgrade to warning so the consecutive-
                # critical escalator does not fire on a freshly-started
                # paper book.
                missing_severity = "warning" if is_local_book_empty else "critical"
                report.discrepancies.append(
                    Discrepancy(
                        category="position",
                        contract_id=contract_id,
                        description="Missing position — exchange has position, local does not",
                        local_value="none",
                        exchange_value=f"{exchange.side.value} {exchange.quantity}",
                        severity=missing_severity,
                        auto_fixable=True,
                    )
                )

            elif local and exchange:
                # Both have position — check quantity and side
                if local.side != exchange.side:
                    report.discrepancies.append(
                        Discrepancy(
                            category="position",
                            contract_id=contract_id,
                            description="Side mismatch",
                            local_value=local.side.value,
                            exchange_value=exchange.side.value,
                            severity="critical",
                            auto_fixable=True,
                        )
                    )
                elif local.quantity != exchange.quantity:
                    diff = abs(local.quantity - exchange.quantity)
                    severity = "critical" if diff > 5 else "warning"
                    report.discrepancies.append(
                        Discrepancy(
                            category="position",
                            contract_id=contract_id,
                            description=f"Quantity mismatch (off by {diff})",
                            local_value=str(local.quantity),
                            exchange_value=str(exchange.quantity),
                            severity=severity,
                            auto_fixable=True,
                        )
                    )

    # -------------------------------------------------------------------
    # Auto-fix — adopt exchange truth for "Missing position" critical
    # discrepancies (audit 2026-05-21 AU-FOLLOWUP-2)
    # -------------------------------------------------------------------

    async def _auto_fix_missing_positions(self, report: ReconciliationReport) -> None:
        """Call ``position_adopter`` for each "Missing position" critical
        discrepancy so subsequent reconciliation cycles converge.

        Scope: ONLY the "exchange has, local doesn't" case is auto-fixed —
        adopting is additive and safe. Phantom (local has, exchange doesn't)
        requires *removing* local state and could mask a partial-fill loss
        on the exchange side; left for operator inspection. Quantity
        mismatch could indicate a fill the local side missed but also a
        partial fill loss; same reason.

        Side effects:
            - Calls ``self._position_adopter(exchange_position)`` once per
              eligible discrepancy
            - Sets ``d.auto_fixed = True`` on the discrepancy
            - Increments ``report.auto_fixes_applied``
        """
        if self._position_adopter is None:
            return

        # Accept BOTH critical and warning for "Missing position" — the
        # 2026-05-26 empty-local-book fix downgrades the severity to
        # warning when local is empty (to suppress the escalation
        # false-positive cluster), but the auto-adopt path is exactly
        # what should run in that case (broker positions need bringing
        # into local view). The severity downgrade affects only the
        # kill-switch escalator, not the adoption logic.
        eligible = [
            d
            for d in report.discrepancies
            if d.category == "position"
            and d.auto_fixable
            and d.severity in ("critical", "warning")
            and d.description.startswith("Missing position")
        ]
        if not eligible:
            return

        # Re-snapshot exchange positions for the adoption call. Re-fetch is
        # cheap (same client.get_positions() that _check_positions just
        # used; typically cached in client). The alternative (storing on
        # self._last_exchange_positions in _check_positions) couples state
        # across methods for no benefit here.
        try:
            exchange_positions = await self._client.get_positions()
        except Exception:
            logger.exception(
                "Auto-fix: failed to re-fetch exchange positions; "
                "skipping adoption for %d discrepancies",
                len(eligible),
            )
            return

        exch_by_id = {p.contract_id: p for p in exchange_positions}

        for d in eligible:
            exch_pos = exch_by_id.get(d.contract_id)
            if exch_pos is None:
                # Exchange dropped the position between check and fix —
                # nothing to adopt. Leave d.auto_fixed=False so the
                # discrepancy remains visible next cycle.
                continue
            try:
                self._position_adopter(exch_pos)
            except Exception:
                logger.exception(
                    "Auto-fix: position_adopter raised for %s; discrepancy remains",
                    exch_pos.contract_id,
                )
                continue
            d.auto_fixed = True
            report.auto_fixes_applied += 1
            logger.warning(
                "Reconciliation auto-fix: adopted missing position "
                "contract=%s side=%s qty=%d avg_entry_cents=%d",
                exch_pos.contract_id,
                exch_pos.side.value,
                exch_pos.quantity,
                exch_pos.avg_entry_cents or 0,
            )

    # -------------------------------------------------------------------
    # Balance reconciliation
    # -------------------------------------------------------------------

    async def _check_balance(self, report: ReconciliationReport) -> None:
        """Compare local balance against exchange."""
        report.balance_checked = True
        if not self._reconcile_balance:
            # Paper mode: the "exchange" balance is an in-process paper ledger
            # that drifts from the PnLTracker cash ledger — reconciling them is
            # meaningless and tripped a false reconciliation_escalation halt.
            # See __init__ ``reconcile_balance``. Positions/fills still reconcile.
            return
        exchange_balance = await self._client.get_balance_cents()
        local = self._local_balance if self._local_balance is not None else 0

        diff = abs(local - exchange_balance)

        tolerance = self._effective_balance_tolerance(exchange_balance)
        if diff > tolerance:
            # Critical at 10x the effective tolerance (was a flat >1000¢, which
            # mislabeled every large-book drift as critical — D16).
            severity = "critical" if diff > 10 * tolerance else "warning"
            report.discrepancies.append(
                Discrepancy(
                    category="balance",
                    contract_id="",
                    description=f"Balance mismatch (off by {diff}¢ = ${diff / 100:.2f})",
                    local_value=f"{self._local_balance}¢",
                    exchange_value=f"{exchange_balance}¢",
                    severity=severity,
                    auto_fixable=True,
                )
            )

    # -------------------------------------------------------------------
    # Fill reconciliation
    # -------------------------------------------------------------------

    async def _check_fills(self, report: ReconciliationReport) -> None:
        """Check that all exchange fills have local records."""
        exchange_fills = await self._client.get_fills()
        report.fills_checked = len(exchange_fills)

        local_fill_ids = {f.fill_id for f in self._local_fills}

        missing = 0
        for ef in exchange_fills:
            if ef.fill_id not in local_fill_ids:
                missing += 1

        if missing > 0:
            report.discrepancies.append(
                Discrepancy(
                    category="fill",
                    contract_id="",
                    description=f"Missing {missing} fills from local records",
                    local_value=str(len(self._local_fills)),
                    exchange_value=str(len(exchange_fills)),
                    severity="warning" if missing <= 3 else "critical",
                    auto_fixable=False,
                )
            )

    # -------------------------------------------------------------------
    # DX position drift check (D10 — OCaml DX broker reconciliation)
    # -------------------------------------------------------------------

    def _check_dx_positions(
        self,
        report: ReconciliationReport,
        stale_threshold_s: float = 300.0,
    ) -> None:
        """Surface OCaml DX position drift vs the local book as discrepancies.

        Synchronous — reads the cached ``_dx_ledger`` (set by the trading loop
        via :meth:`update_dx_positions`); no I/O. Emits ``category="dx_position"``
        discrepancies. Does NOT write to the positions_ledger PG table: DX is not
        in ``VALID_BROKERS`` and full ledger persistence is a separate L-sized
        follow-on — this closes the *observability* blind spot (logged + alerted)
        without DB side effects (D10).

        Staleness: if the ledger's ``updated_at`` is older than
        ``stale_threshold_s``, emit one warning and skip per-position checks
        (stale OCaml state can't be trusted).
        """
        ledger = self._dx_ledger
        if ledger is None:
            return  # DXBridge not wired / no file yet — not a fault.

        try:
            updated = datetime.fromisoformat(ledger.updated_at.replace("Z", "+00:00"))
            age_s = (datetime.now(UTC) - updated).total_seconds()
        except (ValueError, TypeError, AttributeError):
            age_s = float("inf")

        if age_s > stale_threshold_s:
            report.discrepancies.append(
                Discrepancy(
                    category="dx_position",
                    contract_id="",
                    description=(
                        f"OCaml DX position ledger is stale "
                        f"({age_s:.0f}s > {stale_threshold_s:.0f}s) — "
                        f"DX exposure cannot be trusted this cycle"
                    ),
                    local_value=f"{len(self._local_positions)} local positions",
                    exchange_value=f"updated_at={ledger.updated_at}",
                    severity="warning",
                    auto_fixable=False,
                )
            )
            return

        # Per-contract net quantity from the local book (mirrors _check_positions'
        # contract-keyed map). DX entries are long-only (OCaml hedger).
        local_qty: dict[str, int] = {}
        for p in self._local_positions:
            local_qty[p.contract_id] = local_qty.get(p.contract_id, 0) + int(p.quantity)

        for entry in ledger.positions:
            contract = entry.instrument
            dx_q = abs(int(entry.quantity))
            loc_q = local_qty.get(contract, 0)
            diff = abs(dx_q - loc_q)
            if diff == 0:
                continue
            report.discrepancies.append(
                Discrepancy(
                    category="dx_position",
                    contract_id=contract,
                    description=(
                        f"DX position diverges from local book for {contract} (off by {diff})"
                    ),
                    local_value=f"{loc_q} contracts (local)",
                    exchange_value=f"{dx_q} contracts (OCaml DX)",
                    severity="warning" if diff <= 5 else "critical",
                    auto_fixable=False,
                )
            )
