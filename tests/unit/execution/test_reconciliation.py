"""Tests for daily reconciliation — local state vs exchange verification."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from sibyl.execution.reconciliation import Reconciler, ReconciliationReport
from sibyl.markets.base import Fill, MarketClient, Position, Side

pytestmark = pytest.mark.anyio


# ============================================================
# Helpers
# ============================================================


def _mock_client(
    positions: list[Position] | None = None,
    balance_cents: int = 50000,
    fills: list[Fill] | None = None,
) -> AsyncMock:
    """Create a mock MarketClient with preconfigured responses."""
    client = AsyncMock(spec=MarketClient)
    client.get_positions.return_value = positions or []
    client.get_balance_cents.return_value = balance_cents
    client.get_fills.return_value = fills or []
    return client


def _position(contract_id: str = "C-1", side: Side = Side.YES, quantity: int = 10) -> Position:
    return Position(contract_id=contract_id, side=side, quantity=quantity, avg_entry_cents=50)


def _fill(fill_id: str = "f-1", order_id: str = "o-1", contract_id: str = "C-1") -> Fill:
    return Fill(
        fill_id=fill_id,
        order_id=order_id,
        contract_id=contract_id,
        side=Side.YES,
        price_cents=50,
        quantity=5,
    )


# ============================================================
# Clean reconciliation
# ============================================================


class TestCleanReconciliation:
    """No discrepancies when local matches exchange."""

    async def test_positions_match(self):
        """Identical positions → clean."""
        positions = [_position("C-1", Side.YES, 10), _position("C-2", Side.NO, 5)]
        client = _mock_client(positions=positions)

        recon = Reconciler(
            client,
            local_positions=positions,
            local_balance_cents=50000,
        )
        report = await recon.run()

        assert report.clean
        assert report.positions_checked == 2

    async def test_balance_matches(self):
        """Balance within tolerance → clean."""
        client = _mock_client(balance_cents=50000)

        recon = Reconciler(
            client,
            local_positions=[],
            local_balance_cents=50050,  # Within 100¢ tolerance
            balance_tolerance_cents=100,
        )
        report = await recon.run()

        assert report.clean
        assert report.balance_checked

    async def test_fills_match(self):
        """All exchange fills have local records → clean."""
        fills = [_fill("f-1"), _fill("f-2")]
        client = _mock_client(fills=fills)

        recon = Reconciler(
            client,
            local_fills=fills,
        )
        report = await recon.run()

        assert report.clean


# ============================================================
# Position discrepancies
# ============================================================


class TestPositionDiscrepancies:
    """Detect position mismatches."""

    async def test_phantom_position(self):
        """Local has position, exchange doesn't → critical."""
        client = _mock_client(positions=[])  # Exchange says no positions

        recon = Reconciler(
            client,
            local_positions=[_position("C-1", Side.YES, 10)],
        )
        report = await recon.run()

        assert not report.clean
        assert report.critical_count == 1
        assert "Phantom" in report.discrepancies[0].description

    async def test_missing_position_when_local_book_non_empty(self):
        """Exchange has unknown position, local has OTHER positions → critical.

        Real-drift case (partial fill we missed, broker-side manual trade).
        Non-empty local gives us a reference frame, so the discrepancy IS
        critical.
        """
        exchange_positions = [
            _position("C-1", Side.YES, 10),
            _position("C-2", Side.NO, 5),  # also in local
        ]
        client = _mock_client(positions=exchange_positions)

        recon = Reconciler(
            client,
            local_positions=[_position("C-2", Side.NO, 5)],
        )
        report = await recon.run()

        assert not report.clean
        missing = [d for d in report.discrepancies if d.contract_id == "C-1"]
        assert len(missing) == 1
        assert missing[0].severity == "critical"
        assert "Missing" in missing[0].description

    async def test_missing_position_when_local_book_empty_is_warning(self):
        """2026-05-26 false-positive fix: empty-local + exchange-only
        positions → warning (not critical). The empty book is either a
        ghost-state from a prior session or an adoption case; either way
        not real drift. Pairs with PR #430's LiveTrader-side empty-book
        escalation guard (defense-in-depth).
        """
        exchange_positions = [
            _position("C-1", Side.YES, 10),
            _position("C-2", Side.NO, 5),
            _position("C-3", Side.YES, 3),
        ]
        client = _mock_client(positions=exchange_positions)

        recon = Reconciler(
            client,
            local_positions=[],
        )
        report = await recon.run()

        assert not report.clean
        assert report.critical_count == 0
        warns = [d for d in report.discrepancies if d.severity == "warning"]
        assert len(warns) == 3
        # Auto-fixable so the broadened auto-adopt filter still adopts these.
        assert all(d.auto_fixable for d in warns)
        assert all("Missing position" in d.description for d in warns)

    async def test_update_local_state_refreshes_positions(self):
        """``update_local_state(positions=...)`` is the wiring point the
        LiveTrader reconciliation loop uses to push the trader's current
        positions into the reconciler before each cycle. Without this,
        ``_local_positions`` stays at construction-time injection (often
        empty), every broker position emits "Missing position" critical,
        and 3 consecutive rounds trip the kill switch.

        Regression for P1-C (2026-05-15): pins the contract that
        ``update_local_state(positions=non_empty_list)`` is respected by
        ``_check_positions`` on the very next ``run()``.
        """
        positions = [_position("C-1", Side.YES, 10), _position("C-2", Side.NO, 5)]
        client = _mock_client(positions=positions)

        # Constructed with EMPTY local positions (simulates LiveTrader at start)
        recon = Reconciler(client, local_positions=[])

        # First run: stale empty local → 2 missing-position criticals
        report1 = await recon.run()
        assert report1.warning_count == 2  # empty local → warning per 2026-05-26 fix
        assert all("Missing" in d.description for d in report1.discrepancies)

        # LiveTrader pushes fresh positions in (the fix landing in P1-C)
        recon.update_local_state(positions=positions)

        # Second run: local now matches broker → clean
        report2 = await recon.run()
        assert report2.clean
        assert report2.critical_count == 0

    async def test_quantity_mismatch_small(self):
        """Small quantity mismatch → warning."""
        exchange_pos = [_position("C-1", Side.YES, 12)]
        local_pos = [_position("C-1", Side.YES, 10)]
        client = _mock_client(positions=exchange_pos)

        recon = Reconciler(client, local_positions=local_pos)
        report = await recon.run()

        assert not report.clean
        assert report.warning_count == 1
        assert "mismatch" in report.discrepancies[0].description.lower()

    async def test_quantity_mismatch_large(self):
        """Large quantity mismatch → critical."""
        exchange_pos = [_position("C-1", Side.YES, 50)]
        local_pos = [_position("C-1", Side.YES, 10)]
        client = _mock_client(positions=exchange_pos)

        recon = Reconciler(client, local_positions=local_pos)
        report = await recon.run()

        assert not report.clean
        assert report.critical_count == 1

    async def test_side_mismatch(self):
        """Side mismatch → critical."""
        exchange_pos = [_position("C-1", Side.NO, 10)]
        local_pos = [_position("C-1", Side.YES, 10)]
        client = _mock_client(positions=exchange_pos)

        recon = Reconciler(client, local_positions=local_pos)
        report = await recon.run()

        assert not report.clean
        assert report.critical_count == 1
        assert "Side" in report.discrepancies[0].description


# ============================================================
# Balance discrepancies
# ============================================================


class TestBalanceDiscrepancies:
    """Detect balance mismatches."""

    async def test_balance_mismatch_warning(self):
        """Balance off by moderate amount → warning."""
        client = _mock_client(balance_cents=50000)

        recon = Reconciler(
            client,
            local_positions=[],
            local_balance_cents=49500,  # Off by 500¢
            balance_tolerance_cents=100,
        )
        report = await recon.run()

        assert not report.clean
        assert report.warning_count == 1

    async def test_balance_mismatch_critical(self):
        """Balance off by large amount → critical."""
        client = _mock_client(balance_cents=50000)

        recon = Reconciler(
            client,
            local_positions=[],
            local_balance_cents=45000,  # Off by 5000¢ ($50)
            balance_tolerance_cents=100,
        )
        report = await recon.run()

        assert not report.clean
        assert report.critical_count == 1

    async def test_no_balance_check_when_not_provided(self):
        """Skip balance check when local balance not provided."""
        client = _mock_client()

        recon = Reconciler(client, local_positions=[])
        report = await recon.run()

        assert not report.balance_checked

    async def test_paper_mode_skips_balance_category(self):
        """reconcile_balance=False (paper) raises NO balance discrepancy even on
        a huge mismatch — the dual paper-ledger drift is not a real risk event,
        and it previously escalated to a false reconciliation_escalation halt."""
        client = _mock_client(balance_cents=209)  # paper "exchange" drained to $2

        recon = Reconciler(
            client,
            local_positions=[],
            local_balance_cents=910609,  # PnLTracker truth ~$9.1k (would be critical)
            balance_tolerance_cents=100,
            reconcile_balance=False,
        )
        report = await recon.run()

        assert report.balance_checked  # still marked checked (just skipped)
        assert report.critical_count == 0
        assert not any(d.category == "balance" for d in report.discrepancies)

    async def test_live_mode_still_flags_balance(self):
        """reconcile_balance=True (default, live) still raises the discrepancy."""
        client = _mock_client(balance_cents=50000)

        recon = Reconciler(
            client,
            local_positions=[],
            local_balance_cents=45000,  # off by $50
            balance_tolerance_cents=100,
            reconcile_balance=True,
        )
        report = await recon.run()

        assert report.critical_count == 1
        assert any(d.category == "balance" for d in report.discrepancies)


# ============================================================
# Portfolio-relative balance tolerance (D16)
# ============================================================


class TestRelativeBalanceTolerance:
    """D16: effective tolerance = max(abs_floor, rel_pct * |exchange_balance|)."""

    async def test_small_book_uses_absolute_floor(self):
        """Tiny book: rel leg ~0, the 100¢ floor governs. diff=99 → clean."""
        client = _mock_client(balance_cents=500)
        recon = Reconciler(
            client,
            local_positions=[],
            local_balance_cents=401,  # diff = 99¢ < 100¢ floor
            balance_tolerance_cents=100,
            balance_tolerance_rel_pct=0.0001,
        )
        report = await recon.run()
        assert report.clean

    async def test_large_book_relative_leg_widens_tolerance(self):
        """$1M book: 1bp = 10_000¢ tolerance; diff=150¢ → clean (would false-trip pre-D16)."""
        client = _mock_client(balance_cents=100_000_000)
        recon = Reconciler(
            client,
            local_positions=[],
            local_balance_cents=99_999_850,  # diff = 150¢
            balance_tolerance_cents=100,
            balance_tolerance_rel_pct=0.0001,
        )
        report = await recon.run()
        assert report.clean

    async def test_large_book_still_trips_on_real_drift(self):
        """Wide tolerance still fires on a diff far above it (50_000¢ > 10_000¢)."""
        client = _mock_client(balance_cents=100_000_000)
        recon = Reconciler(
            client,
            local_positions=[],
            local_balance_cents=99_950_000,  # diff = 50_000¢
            balance_tolerance_cents=100,
            balance_tolerance_rel_pct=0.0001,
        )
        report = await recon.run()
        assert not report.clean
        assert report.discrepancies[0].category == "balance"

    async def test_severity_scales_with_effective_tolerance(self):
        """Critical only above 10x the effective tolerance, not a flat $10.

        $1M book → effective tol 10_000¢. diff=50_000¢ is >tol but <10x → warning
        (pre-D16 this was 'critical' because diff>1000¢ flat)."""
        client = _mock_client(balance_cents=100_000_000)
        recon = Reconciler(
            client,
            local_positions=[],
            local_balance_cents=99_950_000,  # diff = 50_000¢ (5x tol)
            balance_tolerance_cents=100,
            balance_tolerance_rel_pct=0.0001,
        )
        report = await recon.run()
        assert report.warning_count == 1
        assert report.critical_count == 0

    async def test_rel_pct_zero_preserves_flat_floor(self):
        """rel_pct=0 → pure absolute floor (legacy behavior preserved)."""
        client = _mock_client(balance_cents=100_000_000)
        recon = Reconciler(
            client,
            local_positions=[],
            local_balance_cents=99_999_850,  # diff = 150¢ > 100¢ floor
            balance_tolerance_cents=100,
            balance_tolerance_rel_pct=0.0,
        )
        report = await recon.run()
        assert not report.clean  # with rel=0, 150¢ trips the flat 100¢ floor


# ============================================================
# Fill discrepancies
# ============================================================


class TestFillDiscrepancies:
    """Detect missing fills."""

    async def test_missing_fills(self):
        """Exchange has fills not in local records."""
        exchange_fills = [_fill("f-1"), _fill("f-2"), _fill("f-3")]
        local_fills = [_fill("f-1")]  # Missing f-2 and f-3
        client = _mock_client(fills=exchange_fills)

        recon = Reconciler(client, local_fills=local_fills)
        report = await recon.run()

        assert not report.clean
        assert any("Missing 2 fills" in d.description for d in report.discrepancies)


# ============================================================
# Report formatting
# ============================================================


class TestReportFormatting:
    """ReconciliationReport summary output."""

    async def test_clean_summary(self):
        """Clean report shows CLEAN."""
        client = _mock_client()
        recon = Reconciler(client, local_positions=[])
        report = await recon.run()

        summary = report.summary()
        assert "CLEAN" in summary

    async def test_dirty_summary(self):
        """Report with issues shows discrepancy count."""
        client = _mock_client(positions=[])

        recon = Reconciler(
            client,
            local_positions=[_position("C-1")],
        )
        report = await recon.run()

        summary = report.summary()
        assert "Discrepancies:" in summary
        assert "Critical:" in summary

    def test_report_properties(self):
        """Report properties compute correctly."""
        from sibyl.execution.reconciliation import Discrepancy

        report = ReconciliationReport()
        report.discrepancies = [
            Discrepancy("position", "C-1", "test", "a", "b", "critical"),
            Discrepancy("position", "C-2", "test", "a", "b", "warning"),
            Discrepancy("balance", "", "test", "a", "b", "critical"),
        ]

        assert not report.clean
        assert report.critical_count == 2
        assert report.warning_count == 1


class TestUpdateLocalState:
    """update_local_state refreshes the snapshot before each run."""

    async def test_balance_refresh_eliminates_stale_drift(self):
        # Trader started with $1000, has since spent $300 on fills.
        # Reconciler was constructed with the startup bankroll; the
        # exchange now reports the post-fill balance. Without the
        # refresh, the reconciler would see a $300 drift and start
        # escalating; with it, drift is zero.
        client = _mock_client(balance_cents=70_000)
        recon = Reconciler(client, local_balance_cents=100_000)

        recon.update_local_state(balance_cents=70_000)
        report = await recon.run()

        assert report.clean
        assert report.critical_count == 0

    async def test_positions_refresh(self):
        # Trader closed out C-1 since startup; refresh local view to []
        # should reconcile cleanly against the exchange's empty book.
        client = _mock_client(positions=[])
        recon = Reconciler(client, local_positions=[_position("C-1")])

        recon.update_local_state(positions=[])
        report = await recon.run()

        assert report.clean

    async def test_partial_refresh_leaves_other_fields_alone(self):
        client = _mock_client(positions=[_position("C-1")], balance_cents=50_000)
        recon = Reconciler(
            client,
            local_positions=[_position("C-1")],
            local_balance_cents=50_000,
        )

        # Refresh only the balance — positions list must be preserved.
        recon.update_local_state(balance_cents=50_000)
        report = await recon.run()

        assert report.clean


class TestDiscrepancyLogging:
    """Audit 2026-05-21 AU-FOLLOWUP-1: per-discrepancy detail must be logged."""

    async def test_discrepancy_detail_logged_at_warning(self, caplog):
        """When discrepancies are found, each one's detail must hit the log
        at warning level — pre-fix only the count was logged, blocking
        diagnosis without restart."""
        import logging

        # Exchange has a position the local side doesn't know about
        client = _mock_client(positions=[_position("C-1", Side.YES, 10)])
        recon = Reconciler(client, local_positions=[])

        caplog.set_level(logging.WARNING, logger="sibyl.execution.reconciliation")
        report = await recon.run()

        # 2026-05-26: empty local → missing-position is warning, not critical
        assert report.warning_count == 1
        # Detail logged: contract_id + local + exchange + description
        detail_logs = [r for r in caplog.records if "Reconciliation discrepancy" in r.getMessage()]
        assert len(detail_logs) == 1
        msg = detail_logs[0].getMessage()
        assert "category=position" in msg
        # 2026-05-26: severity is now "warning" on empty-local (was "critical"
        # before the false-positive cluster fix). Either value indicates the
        # detail-log machinery is working.
        assert "severity=warning" in msg or "severity=critical" in msg
        assert "contract=C-1" in msg
        assert "Missing position" in msg

    async def test_clean_runs_emit_no_discrepancy_log(self, caplog):
        """When clean, no per-discrepancy lines should fire."""
        import logging

        client = _mock_client(positions=[])
        recon = Reconciler(client, local_positions=[])

        caplog.set_level(logging.WARNING, logger="sibyl.execution.reconciliation")
        report = await recon.run()

        assert report.clean
        detail_logs = [r for r in caplog.records if "Reconciliation discrepancy" in r.getMessage()]
        assert detail_logs == []


class TestAutoFixMissingPosition:
    """Audit 2026-05-21 AU-FOLLOWUP-2: auto_fix must adopt exchange-side
    missing positions into local state via position_adopter callback."""

    async def test_auto_fix_adopts_missing_position(self):
        """Exchange has C-1, local doesn't, auto_fix=True with adopter →
        adopter called once with exchange position; discrepancy.auto_fixed=True;
        report.auto_fixes_applied=1."""
        exch_pos = _position("C-1", Side.YES, 10)
        client = _mock_client(positions=[exch_pos])
        adopted: list = []

        def adopter(p):
            adopted.append(p)

        recon = Reconciler(client, local_positions=[], position_adopter=adopter)
        report = await recon.run(auto_fix=True)

        # 2026-05-26: empty local → warning + adopt (filter accepts both)
        assert report.warning_count == 1
        assert report.auto_fixes_applied == 1
        assert report.discrepancies[0].auto_fixed is True
        assert len(adopted) == 1
        assert adopted[0].contract_id == "C-1"
        assert adopted[0].side == Side.YES
        assert adopted[0].quantity == 10

    async def test_auto_fix_without_adopter_is_noop_with_warning(self, caplog):
        """auto_fix=True but no position_adopter → discrepancy still reported,
        not adopted, warning emitted."""
        import logging

        client = _mock_client(positions=[_position("C-1", Side.YES, 10)])
        recon = Reconciler(client, local_positions=[])  # no adopter

        caplog.set_level(logging.WARNING, logger="sibyl.execution.reconciliation")
        report = await recon.run(auto_fix=True)

        # 2026-05-26: empty local → missing-position is warning, not critical
        assert report.warning_count == 1
        assert report.auto_fixes_applied == 0
        assert report.discrepancies[0].auto_fixed is False
        # Warning emitted about missing adopter
        warning_msgs = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert any("no position_adopter was" in m for m in warning_msgs)

    async def test_auto_fix_disabled_by_default(self):
        """auto_fix=False (default) → adopter never called even if set."""
        client = _mock_client(positions=[_position("C-1", Side.YES, 10)])
        adopted: list = []
        recon = Reconciler(client, local_positions=[], position_adopter=lambda p: adopted.append(p))

        report = await recon.run()  # auto_fix=False

        # 2026-05-26: empty local → warning, not critical
        assert report.warning_count == 1
        assert report.auto_fixes_applied == 0
        assert adopted == []

    async def test_auto_fix_skips_phantom_positions(self):
        """Phantom (local has, exchange doesn't) is auto_fixable=True but
        intentionally NOT adopted — removing local state could mask
        partial-fill loss. Operator-manual only."""
        client = _mock_client(positions=[])  # exchange empty
        adopted: list = []
        recon = Reconciler(
            client,
            local_positions=[_position("C-1", Side.YES, 10)],
            position_adopter=lambda p: adopted.append(p),
        )

        report = await recon.run(auto_fix=True)

        assert report.critical_count == 1
        assert report.discrepancies[0].description.startswith("Phantom")
        # Adopter NOT called for phantom case
        assert adopted == []
        assert report.auto_fixes_applied == 0

    async def test_auto_fix_adopter_exception_logged_not_raised(self, caplog):
        """If adopter raises, the cycle continues with discrepancy unfixed."""
        import logging

        client = _mock_client(positions=[_position("C-1", Side.YES, 10)])

        def raising_adopter(p):
            raise RuntimeError("simulated adopter failure")

        recon = Reconciler(client, local_positions=[], position_adopter=raising_adopter)

        caplog.set_level(logging.ERROR, logger="sibyl.execution.reconciliation")
        report = await recon.run(auto_fix=True)  # must not raise

        # 2026-05-26: empty local → warning, not critical (the auto-fix filter
        # accepts both, so adoption is still attempted — and the adopter's
        # exception still gets caught + logged).
        assert report.warning_count == 1
        assert report.discrepancies[0].auto_fixed is False
        assert report.auto_fixes_applied == 0
        error_msgs = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
        assert any("position_adopter raised" in m for m in error_msgs)

    async def test_pnl_tracker_adopt_position_integration(self):
        """End-to-end: Reconciler+PnLTracker wired together — after auto_fix,
        next cycle reconciles clean."""
        from sibyl.monitoring.pnl_tracker import PnLTracker

        exch_pos = _position("BTC-2026-01", Side.YES, 5)
        client = _mock_client(positions=[exch_pos])
        tracker = PnLTracker(initial_equity_cents=10_000_00)

        recon = Reconciler(
            client,
            local_positions=tracker.open_positions,
            position_adopter=tracker.adopt_position,
        )

        # First cycle: 1 missing-position discrepancy, auto-fixed
        report1 = await recon.run(auto_fix=True)
        assert report1.auto_fixes_applied == 1
        assert tracker.open_positions  # tracker now has the position

        # Refresh local view from tracker (LiveTrader does this each cycle)
        recon.update_local_state(positions=tracker.open_positions)

        # Second cycle: clean
        report2 = await recon.run(auto_fix=True)
        assert report2.clean
        assert report2.auto_fixes_applied == 0


# ============================================================
# DX position drift check (D10)
# ============================================================


class TestDXPositionCheck:
    """_check_dx_positions surfaces OCaml DX drift as dx_position discrepancies
    (observability only — no PG ledger write)."""

    def _ledger(self, entries, *, age_s: float = 0.0):
        from datetime import UTC, datetime, timedelta

        from sibyl.ipc.message import PositionLedger

        ts = (datetime.now(UTC) - timedelta(seconds=age_s)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        return PositionLedger(
            positions=entries,
            total_equity_cents=1_000_000,
            net_delta=0.0,
            updated_at=ts,
            source="dx",
        )

    def _entry(self, instrument: str, quantity: int):
        from datetime import UTC, datetime

        from sibyl.ipc.message import PositionEntry

        return PositionEntry(
            instrument=instrument,
            quantity=quantity,
            avg_price_cents=4500,
            delta=0.5,
            updated_at=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        )

    async def test_no_dx_ledger_is_clean(self):
        """_dx_ledger defaults to None → no dx_position discrepancies."""
        recon = Reconciler(_mock_client(), local_positions=[])
        report = await recon.run()
        assert [d for d in report.discrepancies if d.category == "dx_position"] == []

    async def test_matching_dx_positions_clean(self):
        local = [_position("BTC-PERP", Side.BUY, 10)]
        recon = Reconciler(_mock_client(positions=local), local_positions=local)
        recon.update_dx_positions(self._ledger([self._entry("BTC-PERP", 10)]))
        report = await recon.run()
        assert [d for d in report.discrepancies if d.category == "dx_position"] == []

    async def test_small_mismatch_is_warning(self):
        local = [_position("ETH-PERP", Side.BUY, 8)]
        recon = Reconciler(_mock_client(positions=local), local_positions=local)
        recon.update_dx_positions(self._ledger([self._entry("ETH-PERP", 10)]))  # diff 2
        report = await recon.run()
        dx = [d for d in report.discrepancies if d.category == "dx_position"]
        assert len(dx) == 1
        assert dx[0].severity == "warning"
        assert dx[0].contract_id == "ETH-PERP"
        assert dx[0].auto_fixable is False

    async def test_large_mismatch_is_critical(self):
        local = [_position("SOL-PERP", Side.BUY, 2)]
        recon = Reconciler(_mock_client(positions=local), local_positions=local)
        recon.update_dx_positions(self._ledger([self._entry("SOL-PERP", 20)]))  # diff 18
        report = await recon.run()
        dx = [d for d in report.discrepancies if d.category == "dx_position"]
        assert len(dx) == 1
        assert dx[0].severity == "critical"

    async def test_dx_position_unknown_to_local_flags_full_qty(self):
        """DX holds a position the local book has none of → diff = full DX qty."""
        recon = Reconciler(_mock_client(positions=[]), local_positions=[])
        recon.update_dx_positions(self._ledger([self._entry("XRP-PERP", 3)]))
        report = await recon.run()
        dx = [d for d in report.discrepancies if d.category == "dx_position"]
        assert len(dx) == 1
        assert dx[0].contract_id == "XRP-PERP"

    async def test_stale_ledger_warns_and_skips_per_position(self):
        """A stale ledger emits exactly one warning and no per-position checks."""
        local = [_position("BTC-PERP", Side.BUY, 8)]
        recon = Reconciler(_mock_client(positions=local), local_positions=local)
        # 10 min old vs 300s threshold; entry qty would otherwise mismatch.
        recon.update_dx_positions(self._ledger([self._entry("BTC-PERP", 99)], age_s=600))
        report = await recon.run()
        dx = [d for d in report.discrepancies if d.category == "dx_position"]
        assert len(dx) == 1
        assert dx[0].severity == "warning"
        assert "stale" in dx[0].description

    async def test_update_dx_positions_overwrites_previous(self):
        local = [_position("BTC-PERP", Side.BUY, 10)]
        recon = Reconciler(_mock_client(positions=local), local_positions=local)
        recon.update_dx_positions(self._ledger([self._entry("BTC-PERP", 50)]))  # would flag
        recon.update_dx_positions(self._ledger([self._entry("BTC-PERP", 10)]))  # matches
        report = await recon.run()
        assert [d for d in report.discrepancies if d.category == "dx_position"] == []
