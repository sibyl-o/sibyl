"""The boot-time checkpoint baseline-desync guard, driven through the real entry point.

Issue #2250. The guard at ``factory._restore_checkpoint`` used to rebase the
kill-switch AND drawdown high-water marks DOWN to the reconciled ledger equity
and write ``max_drawdown_pct: 0.0`` literally. Every case below is driven
through ``_restore_checkpoint`` itself with a real ``PnLTracker`` checkpoint on
disk, a real ``RiskManager``/``KillSwitch`` and a real ``DrawdownMonitor`` —
``_restore_checkpoint`` had no test that called it at all, and three of the
behaviours here (the latched-halt clear, the zeroed max drawdown, the collapsed
peak) lived under a green suite for three months because the helpers were
tested and the consumer was not.

The numbers are the measured ones from the gmk journal, not invented:

    2026-09-09T21:13  KILL SWITCH TRIGGERED: drawdown value=10.55% equity=$36.04
    2026-09-10T19:48  desync snapshot $36.04 != ledger $28.99  (was_triggered=True)
    2026-09-12T04:53  KILL SWITCH TRIGGERED: drawdown value=10.22% equity=$30.85
    2026-09-13T00:07  desync snapshot $30.85 != ledger $16.84
    2026-09-13T13:49  KILL SWITCH TRIGGERED: daily_loss value=6.29% equity=$15.78
    2026-09-14T00:06  desync snapshot $15.78 != ledger $0.46

Three firings, three snapshot equities, each one exactly a preceding trip's
equity: ``update_equity`` early-returns while ``_triggered``, so a latched
switch stops writing ``_current_equity_cents`` and reads as a desync forever
after.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from sibyl.cli.factory import (
    LedgerBaselinePlan,
    _ledger_baseline_rebase_plan,
    _restore_checkpoint,
)
from sibyl.execution.live_trader import LiveTraderConfig
from sibyl.monitoring.pnl_tracker import PnLTracker
from sibyl.risk.drawdown_monitor import DrawdownMonitor
from sibyl.risk.kill_switch import KillSwitch, KillSwitchConfig
from sibyl.risk.risk_manager import RiskManager, RiskManagerConfig

# /etc/sibyl/paper-mlb.toml [risk]
MLB_BANKROLL = 100_000
MLB_MAX_DAILY_LOSS_PCT = 0.05
MLB_MAX_DRAWDOWN_PCT = 0.10


class _StubExecutor:
    """Only surface ``_restore_checkpoint`` touches on the executor."""

    def __init__(self) -> None:
        self.restored: list[dict] = []

    def restore_tracked_orders(self, orders: dict) -> int:
        self.restored.append(orders)
        return len(orders)


class _StubClient:
    """Not a PaperMarketClient, so the position-sync branches are skipped."""


def _write_checkpoint(
    path: Path,
    *,
    initial_equity_cents: int,
    realized_pnl_cents: int,
    unrealized_pnl_cents: int = 0,
    kill_switch: dict | None = None,
    drawdown: dict | None = None,
) -> None:
    """A checkpoint in the exact shape ``PnLTracker.from_checkpoint`` requires."""
    equity = initial_equity_cents + realized_pnl_cents + unrealized_pnl_cents
    path.write_text(
        json.dumps(
            {
                "initial_equity_cents": initial_equity_cents,
                "cash_cents": equity,
                "realized_pnl_cents": realized_pnl_cents,
                "unrealized_pnl_cents": unrealized_pnl_cents,
                "day_start_equity_cents": equity,
                "trade_count": 711,
                "winning_trades": 149,
                "positions": {},
                "kill_switch": kill_switch,
                "drawdown": drawdown,
            }
        )
    )


def _boot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    kill_switch: dict | None,
    drawdown: dict | None,
    realized_pnl_cents: int,
    unrealized_pnl_cents: int = 0,
    initial_equity_cents: int = MLB_BANKROLL,
    bankroll_cents: int | None = None,
    paper: bool = True,
    caplog: pytest.LogCaptureFixture | None = None,
) -> tuple[PnLTracker, RiskManager, DrawdownMonitor]:
    """Drive the REAL ``_restore_checkpoint`` over a real checkpoint file."""
    # Neither ledger leg may fire: both reach PG, and neither is what is under test.
    monkeypatch.delenv("SIBYL_PAPER_LEDGER_CANONICAL", raising=False)
    monkeypatch.delenv("SIBYL_PAPER_LEDGER_SHADOW", raising=False)

    ckpt = tmp_path / "paper_mlb_state.json"
    _write_checkpoint(
        ckpt,
        initial_equity_cents=initial_equity_cents,
        realized_pnl_cents=realized_pnl_cents,
        unrealized_pnl_cents=unrealized_pnl_cents,
        kill_switch=kill_switch,
        drawdown=drawdown,
    )

    trader_config = LiveTraderConfig(
        mode="paper" if paper else "live",
        checkpoint_path=str(ckpt),
        contract_ids=[],
    )
    # The book's [risk] bankroll_cents, as the factory builds all three from it.
    bankroll = initial_equity_cents if bankroll_cents is None else bankroll_cents
    risk_mgr = RiskManager(
        # A re-seeded checkpoint's initial equity no longer equals it.
        bankroll_cents=bankroll,
        config=RiskManagerConfig(
            kill_switch_config=KillSwitchConfig(
                max_daily_loss_pct=MLB_MAX_DAILY_LOSS_PCT,
                max_drawdown_pct=MLB_MAX_DRAWDOWN_PCT,
            )
        ),
        domain="mlb",
    )
    monitor = DrawdownMonitor(initial_equity_cents=bankroll)
    if caplog is not None:
        caplog.set_level(logging.CRITICAL, logger="sibyl.cli.factory")
    tracker, _registry = _restore_checkpoint(
        trader_config,
        PnLTracker(initial_equity_cents=bankroll),
        monitor,
        risk_mgr,
        _StubExecutor(),
        _StubClient(),
        paper,
    )
    return tracker, risk_mgr, monitor


# ─────────────────────────────────────────────────────────────────────
# The defect, at the real entry point, with the real numbers
# ─────────────────────────────────────────────────────────────────────


class TestMultiDayBleedTripsTheDrawdownGate:
    def test_the_2026_09_13_boot_halts_instead_of_rebasing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """2026-09-13T00:07:52 on sibyl-paper-mlb, replayed.

        Snapshot $30.85, ledger $16.84 — a 45.4% hole. The old guard rebased
        peak AND day-start to $16.84 and wrote ``max_drawdown_pct: 0.0``, so
        the first update returned None and the book kept trading. Now nothing
        is rebased and the first update halts the book.

        The reason is ``ruin``: $16.84 is 1.7% of the $1,000 bankroll, and
        ``update_equity`` checks ruin before anything anchored to a day or a
        peak. Without it the reason was ``daily_loss`` (the daily budget is
        checked BEFORE the day roll, "prevents overnight loss absorption", and
        the preserved day-start anchor is breached first). Either way the book
        stops; ruin is the reason the daily paper reset does not clear.
        """
        _tracker, risk_mgr, monitor = _boot(
            tmp_path,
            monkeypatch,
            kill_switch={
                "triggered": False,
                "trigger_reason": None,
                "peak_equity_cents": 3085,
                "current_equity_cents": 3085,
                "day_start_equity_cents": 3085,
                "current_day": "2026-09-13@KALSHI_ET",
                "consecutive_errors": 0,
            },
            drawdown={
                "peak_equity_cents": 3085,
                "current_equity_cents": 3085,
                "max_drawdown_pct": 0.102,
                "last_day_equity": 3085,
            },
            realized_pnl_cents=1684 - MLB_BANKROLL,
            caplog=caplog,
        )
        ks = risk_mgr.kill_switch

        # The REFUSAL branch is what ran — not the rebase branch reaching the
        # same end state by another route.
        assert any(
            "Checkpoint baseline desync REFUSED (would_loosen)" in r.getMessage()
            for r in caplog.records
        ), [r.getMessage() for r in caplog.records]

        # The high-water mark survived the boot.
        assert ks.status()["peak_equity_cents"] == 3085
        assert monitor.peak_equity_cents == 3085
        # ... and so did the recorded drawdown. It never goes to 0.0.
        assert monitor.max_drawdown_pct >= 0.102
        # ... and so did the day anchor, which the old guard also moved down.
        assert ks.status()["day_start_equity_cents"] == 3085

        # And the boot itself halts the book — the guard now evaluates the
        # ladder against the reconciled equity instead of leaving it for the
        # first poll cycle, which runs check_signal BEFORE its update_equity.
        assert ks.is_triggered is True
        assert ks.last_trigger_reason == "ruin"
        assert ks.status()["current_equity_cents"] == 1684
        assert ks.status()["drawdown_pct"] == pytest.approx((3085 - 1684) / 3085, abs=1e-4)

    def test_a_bleed_inside_the_daily_budget_still_trips_the_drawdown_gate(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The issue's headline: a MULTI-DAY bleed, no single day over budget.

        4% a day is under the 5% daily-loss limit, so ``daily_loss`` never
        fires and only the peak-to-trough gate can stop it. With the boot
        rebase in place the peak was re-anchored to yesterday's equity on every
        restart, so the measured drawdown was 4% forever and 10% was
        unreachable. Here the peak is held and the book halts on day 3
        (1 - 0.96**3 = 11.5%).
        """
        peak = MLB_BANKROLL
        snapshot_peak = peak
        equities = [round(MLB_BANKROLL * 0.96**d) for d in range(1, 6)]
        tripped_on_day: int | None = None
        seen_peaks: list[int] = []

        for day, equity in enumerate(equities, start=1):
            yesterday = MLB_BANKROLL if day == 1 else equities[day - 2]
            _tracker, risk_mgr, monitor = _boot(
                tmp_path,
                monkeypatch,
                # Snapshot current is YESTERDAY's equity — the desync signal.
                kill_switch={
                    "triggered": False,
                    "trigger_reason": None,
                    "peak_equity_cents": snapshot_peak,
                    "current_equity_cents": yesterday,
                    "day_start_equity_cents": yesterday,
                    "current_day": "2026-09-01@KALSHI_ET",
                    "consecutive_errors": 0,
                },
                drawdown={
                    "peak_equity_cents": snapshot_peak,
                    "current_equity_cents": yesterday,
                    "max_drawdown_pct": (snapshot_peak - yesterday) / snapshot_peak,
                    "last_day_equity": yesterday,
                },
                realized_pnl_cents=equity - MLB_BANKROLL,
            )
            ks = risk_mgr.kill_switch
            seen_peaks.append(ks.status()["peak_equity_cents"])
            snapshot_peak = ks.status()["peak_equity_cents"]
            if ks.is_triggered:
                tripped_on_day = day
                assert ks.last_trigger_reason == "drawdown", "the daily budget held"
                assert ks.status()["drawdown_pct"] >= MLB_MAX_DRAWDOWN_PCT
                assert monitor.max_drawdown_pct > 0.0
                break

        assert tripped_on_day == 3, f"expected a day-3 drawdown trip, got {tripped_on_day}"
        # The peak never moved at all — it is still the all-time high.
        assert seen_peaks == [MLB_BANKROLL] * len(seen_peaks)

    def test_high_water_mark_never_moves_down_across_a_multi_day_bleed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Three consecutive daily boots down the real MLB slide.

        $36.04 → $28.99 → $16.84 → $0.46. Under the old guard each boot reset
        the peak to that day's equity and the gate measured only intraday, so
        the cumulative 98.7% loss never produced a drawdown trip. Here the peak
        is monotone and the FIRST boot already trips.
        """
        peaks: list[int] = []
        ledger_cents = [2899, 1684, 46]
        snapshot_cents = [3604, 3085, 1578]
        for snap, ledger in zip(snapshot_cents, ledger_cents, strict=True):
            _tracker, risk_mgr, monitor = _boot(
                tmp_path,
                monkeypatch,
                kill_switch={
                    "triggered": False,
                    "trigger_reason": None,
                    "peak_equity_cents": snap,
                    "current_equity_cents": snap,
                    "day_start_equity_cents": snap,
                    "current_day": "2026-09-13@KALSHI_ET",
                    "consecutive_errors": 0,
                },
                drawdown={
                    "peak_equity_cents": snap,
                    "current_equity_cents": snap,
                    "max_drawdown_pct": 0.0,
                    "last_day_equity": snap,
                },
                realized_pnl_cents=ledger - MLB_BANKROLL,
            )
            ks = risk_mgr.kill_switch
            peaks.append(ks.status()["peak_equity_cents"])
            assert ks.status()["peak_equity_cents"] == snap
            assert monitor.peak_equity_cents == snap
            # Halted at boot, before a single signal is evaluated.
            assert ks.is_triggered is True
            # The guard's own record_equity teaches the monitor the real
            # drawdown against the HELD peak — no later mark needed.
            assert monitor.max_drawdown_pct == pytest.approx((snap - ledger) / snap)

        # Every boot kept the restored peak; none adopted the smaller ledger.
        assert peaks == snapshot_cents


class TestRuinAtBoot:
    """The MLB checkpoint as it stood on gmk on 2026-11-28: 5c of equity, the snapshot
    and the ledger in agreement, the switch untriggered. With no desync the guard above
    never evaluates the ladder, so it fell to the first poll cycle, which checks signals
    before its own mark-to-market update. The boot ruin check closes that window."""

    def _ks(self, equity: int) -> dict:
        return {
            "triggered": False,
            "trigger_reason": None,
            "peak_equity_cents": equity,
            "current_equity_cents": equity,
            "day_start_equity_cents": equity,
            "current_day": "2026-10-29@KALSHI_ET",
            "consecutive_errors": 0,
        }

    def _dd(self, equity: int) -> dict:
        return {
            "peak_equity_cents": equity,
            "current_equity_cents": equity,
            "max_drawdown_pct": 0.0,
            "last_day_equity": equity,
        }

    def test_the_2026_11_28_mlb_checkpoint_halts_at_boot(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        _tracker, risk_mgr, _monitor = _boot(
            tmp_path,
            monkeypatch,
            kill_switch=self._ks(5),
            drawdown=self._dd(5),
            realized_pnl_cents=5 - MLB_BANKROLL,
            caplog=caplog,
        )
        ks = risk_mgr.kill_switch
        assert not any("desync" in r.getMessage() for r in caplog.records)
        assert ks.is_triggered is True
        assert ks.last_trigger_reason == "ruin"
        assert any("tripped at boot" in r.getMessage() for r in caplog.records)

    @pytest.mark.parametrize(
        ("initial", "equity", "trips"),
        [
            # paper-weather on gmk 2026-11-28: re-seeded (initial 241,397), equity 87,741.
            # Anchored on the tracker's initial the floor would be 120,698: a false trip.
            (241_397, 87_741, False),
            # paper-weather-ensemble: re-seeded by a withdrawal (initial -117,644). Anchored
            # on that, the check would be off; on the bankroll it binds at 50,000.
            (-117_644, 50_845, False),
            (-117_644, 49_999, True),
        ],
    )
    def test_a_re_seeded_books_anchor_is_the_config_bankroll(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        initial: int,
        equity: int,
        trips: bool,
    ) -> None:
        _tracker, risk_mgr, _monitor = _boot(
            tmp_path,
            monkeypatch,
            kill_switch=self._ks(equity),
            drawdown=self._dd(equity),
            initial_equity_cents=initial,
            bankroll_cents=100_000,
            realized_pnl_cents=equity - initial,
        )
        ks = risk_mgr.kill_switch
        assert ks.ruin_floor_cents == 50_000
        assert ks.is_triggered is trips
        assert ks.last_trigger_reason == ("ruin" if trips else None)

    def test_a_book_above_the_floor_boots_untriggered(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _tracker, risk_mgr, _monitor = _boot(
            tmp_path,
            monkeypatch,
            kill_switch=self._ks(60_000),
            drawdown=self._dd(60_000),
            realized_pnl_cents=60_000 - MLB_BANKROLL,
        )
        assert risk_mgr.kill_switch.is_triggered is False


class TestALatchedHaltIsNeverCleared:
    def test_desync_on_a_triggered_switch_refuses_and_holds_the_halt(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """2026-09-10T19:48:09-04:00: ``was_triggered=True``, halt cleared.

        The guard un-latched a live kill switch as a side effect of a
        bookkeeping check. That is the fail-open, and it is now refused.
        """
        _tracker, risk_mgr, monitor = _boot(
            tmp_path,
            monkeypatch,
            kill_switch={
                "triggered": True,
                "trigger_reason": "drawdown",
                "peak_equity_cents": 4029,
                "current_equity_cents": 3604,
                "day_start_equity_cents": 4029,
                "current_day": "2026-09-10@KALSHI_ET",
                "consecutive_errors": 0,
            },
            drawdown={
                "peak_equity_cents": 4029,
                "current_equity_cents": 3604,
                "max_drawdown_pct": 0.1055,
                "last_day_equity": 4029,
            },
            realized_pnl_cents=2899 - MLB_BANKROLL,
        )
        ks = risk_mgr.kill_switch
        assert ks.is_triggered is True
        assert ks.last_trigger_reason == "drawdown"
        assert ks.status()["peak_equity_cents"] == 4029
        assert monitor.max_drawdown_pct >= 0.1055
        # A latched kill switch does not adopt the ledger (update_equity
        # early-returns), so the monitor must not adopt it either — otherwise
        # the two gates sit on different scales.
        assert ks.status()["current_equity_cents"] == 3604
        assert monitor.current_equity_cents == 3604

    def test_the_primitive_itself_refuses_while_latched(self) -> None:
        """Not only the plan — the KillSwitch method refuses too."""
        ks = KillSwitch(
            initial_equity_cents=MLB_BANKROLL,
            config=KillSwitchConfig(max_drawdown_pct=MLB_MAX_DRAWDOWN_PCT),
            domain="mlb",
        )
        ks.restore_state(
            {
                "triggered": True,
                "trigger_reason": "drawdown",
                "peak_equity_cents": 4029,
                "current_equity_cents": 3604,
                "day_start_equity_cents": 4029,
            }
        )
        assert ks.rebase_baseline_scale(current_equity_cents=2899, peak_equity_cents=2899) is False
        assert ks.is_triggered is True
        assert ks.status()["peak_equity_cents"] == 4029
        assert ks.status()["day_start_equity_cents"] == 4029


class TestABookWithOpenPositionsIsNotRebased:
    def test_open_positions_alone_do_not_desync_a_checkpoint(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Measured on gmk 2026-09-17: every live checkpoint carrying a
        kill-switch snapshot has ``initial + realized + unrealized ==
        kill_switch.current_equity_cents`` EXACTLY — including the weather book
        with 15 open positions and $169.60 of unrealized. Mark-to-market
        against cost basis is not what makes this predicate fire.
        """
        # paper_weather_ensemble_state.json, 2026-09-17T07:19 (cents).
        _tracker, risk_mgr, monitor = _boot(
            tmp_path,
            monkeypatch,
            kill_switch={
                "triggered": False,
                "trigger_reason": None,
                "peak_equity_cents": 2_080_860,
                "current_equity_cents": 2_073_775,
                "day_start_equity_cents": 1_849_845,
                "current_day": "2026-09-17@KALSHI_ET",
                "consecutive_errors": 0,
            },
            drawdown={
                "peak_equity_cents": 2_080_860,
                "current_equity_cents": 2_073_775,
                "max_drawdown_pct": 0.0893383613301337,
                "last_day_equity": 1_853_585,
            },
            initial_equity_cents=100_000,
            realized_pnl_cents=2_073_775 - 100_000 - 16_960,
            unrealized_pnl_cents=16_960,
        )
        ks = risk_mgr.kill_switch
        # Untouched: no desync, so no rebase of any kind.
        assert ks.status()["peak_equity_cents"] == 2_080_860
        assert ks.status()["day_start_equity_cents"] == 1_849_845
        assert monitor.peak_equity_cents == 2_080_860
        assert monitor.max_drawdown_pct == pytest.approx(0.0893383613301337)


class TestAGenuineDesyncStillBehavesSanely:
    def test_the_original_trip_324_mechanism_still_reproduces(self) -> None:
        """The phantom the guard was written for, unchanged (commit 5c295facc).

        A stale $15.7k-scale day-start against a $10k ledger computes
        ``(1574265-1000000)/1574265 = 0.36478`` and trips ``daily_loss`` on the
        first update. Kept as the reference for what the guard was answering —
        note the direction: the 2026-06-05 ``_shadow_reseed_on_boot`` fix
        (efbd2256f) removed the fold defect that produced it at source.
        """
        ks = KillSwitch(
            initial_equity_cents=1_574_265,
            config=KillSwitchConfig(max_daily_loss_pct=0.05),
        )
        ks.restore_state(
            {
                "triggered": False,
                "peak_equity_cents": 1_577_165,
                "current_equity_cents": 1_567_815,
                "day_start_equity_cents": 1_574_265,
                "current_day": "2026-06-04",
            }
        )
        event = ks.update_equity(1_000_000)
        assert event is not None
        assert event.reason == "daily_loss"
        assert event.trigger_value == pytest.approx(0.36478, abs=1e-5)

    def test_ledger_above_the_snapshot_re_anchors_the_day(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The case the guard was written for, in the only direction that is safe.

        A fold that RECOVERS equity the snapshot lost track of: the peak is
        held and nothing measured gets smaller. The day anchor ends on the
        ledger, but the REBASE does not put it there — the boot-time
        ``update_equity`` does, after checking the recovered equity against the
        old anchor and finding a +57% day. No phantom trip.
        """
        _tracker, risk_mgr, monitor = _boot(
            tmp_path,
            monkeypatch,
            kill_switch={
                "triggered": False,
                "trigger_reason": None,
                "peak_equity_cents": 1_577_165,
                "current_equity_cents": 1_000_000,
                "day_start_equity_cents": 1_000_000,
                "current_day": "2026-06-04@KALSHI_ET",
                "consecutive_errors": 0,
            },
            drawdown={
                "peak_equity_cents": 1_577_165,
                "current_equity_cents": 1_000_000,
                "max_drawdown_pct": 0.36595,
                "last_day_equity": 1_000_000,
            },
            initial_equity_cents=1_000_000,
            realized_pnl_cents=574_265,  # ledger folded back up to $15,742.65
        )
        ks = risk_mgr.kill_switch
        status = ks.status()
        assert status["current_equity_cents"] == 1_574_265
        assert status["day_start_equity_cents"] == 1_574_265
        assert status["peak_equity_cents"] == 1_577_165  # held, not lowered
        # The day key is this book's own, re-stamped on the roll (ADR-029).
        assert ks.snapshot_state()["current_day"] == ks._day_key()
        assert monitor.peak_equity_cents == 1_577_165
        assert monitor.max_drawdown_pct == pytest.approx(0.36595)
        # And the re-anchored day means no phantom daily_loss trip.
        assert ks.update_equity(1_574_265) is None
        assert ks.is_triggered is False

    def test_an_upward_rebase_does_not_forgive_the_same_day_loss(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Panel finding, 5 of 5 legs; confirmed by run before it was fixed.

        An UPWARD desync (ledger $940 > snapshot $900) is applied — but the
        book started TODAY at $1,000, so it is 6% down against a 5% limit and
        the 10% drawdown gate is too far away to catch it. Re-anchoring the day
        to $940 forgave the whole 6%. The day anchor now only moves on a real
        roll of this book's civil day.
        """
        probe = KillSwitch(initial_equity_cents=100_000, domain="mlb")
        today = probe._day_key()  # THIS book's civil day, right now
        _tracker, risk_mgr, _monitor = _boot(
            tmp_path,
            monkeypatch,
            kill_switch={
                "triggered": False,
                "trigger_reason": None,
                "peak_equity_cents": 100_000,
                "current_equity_cents": 90_000,  # snapshot, stale-low
                "day_start_equity_cents": 100_000,  # opened today at $1,000
                "current_day": today,  # SAME civil day — no roll
                "consecutive_errors": 0,
            },
            drawdown={
                "peak_equity_cents": 100_000,
                "current_equity_cents": 90_000,
                "max_drawdown_pct": 0.10,
                "last_day_equity": 100_000,
            },
            initial_equity_cents=100_000,
            realized_pnl_cents=94_000 - 100_000,  # ledger $940 — UPWARD desync
        )
        ks = risk_mgr.kill_switch
        assert ks.status()["day_start_equity_cents"] == 100_000, "the loss was forgiven"
        assert ks.snapshot_state()["current_day"] == today
        # 6% against a 5% budget, and the drawdown gate (10%) cannot see it.
        assert ks.is_triggered is True
        assert ks.last_trigger_reason == "daily_loss"

    def test_an_upward_rebase_across_a_day_roll_still_trips_the_daily_gate(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Round-2 panel finding, 4 of 5 legs; reproduced before it was fixed.

        Same numbers as the same-day case, but the checkpoint's day key is
        YESTERDAY — the ordinary "written last night, restarted this morning"
        boot. Round one's fix ("re-anchor only when the day rolls") copied the
        second half of ``update_equity``'s roll without the first: it moved the
        anchor, so the boot-time check that follows measured 0%.

            desynced boot (apply + rolled): day_start=94000 trip=None
            clean boot    (same truth)    : day_start=100000 trip=daily_loss

        The desynced boot was strictly MORE permissive than a clean boot of the
        identical economic state. The roll now belongs to ``update_equity``
        alone, which checks the old anchor first.
        """
        _tracker, risk_mgr, _monitor = _boot(
            tmp_path,
            monkeypatch,
            kill_switch={
                "triggered": False,
                "trigger_reason": None,
                "peak_equity_cents": 100_000,
                "current_equity_cents": 90_000,  # stale-low snapshot
                "day_start_equity_cents": 100_000,  # opened YESTERDAY at $1,000
                "current_day": "2026-09-16@KALSHI_ET",  # a past day — it rolled
                "consecutive_errors": 0,
            },
            drawdown={
                "peak_equity_cents": 100_000,
                "current_equity_cents": 90_000,
                "max_drawdown_pct": 0.10,
                "last_day_equity": 100_000,
            },
            initial_equity_cents=100_000,
            realized_pnl_cents=94_000 - 100_000,  # ledger $940 — UPWARD desync
        )
        ks = risk_mgr.kill_switch
        assert ks.is_triggered is True
        assert ks.last_trigger_reason == "daily_loss", "the overnight gap was absorbed"
        # -6% measured against the OLD anchor, which the rebase must not move.
        assert ks.status()["day_start_equity_cents"] == 100_000

    def test_a_rebase_leaves_the_day_anchor_entirely_alone(self) -> None:
        """The primitive touches neither half of the day anchor, on any day."""
        for stored_day in ("2026-09-16@KALSHI_ET", None):
            ks = KillSwitch(
                initial_equity_cents=100_000,
                config=KillSwitchConfig(max_daily_loss_pct=MLB_MAX_DAILY_LOSS_PCT),
                domain="mlb",
            )
            ks.restore_state(
                {
                    "triggered": False,
                    "peak_equity_cents": 100_000,
                    "current_equity_cents": 90_000,
                    "day_start_equity_cents": 100_000,
                    **({"current_day": stored_day} if stored_day else {}),
                }
            )
            before_day = ks.snapshot_state()["current_day"]
            assert (
                ks.rebase_baseline_scale(current_equity_cents=94_000, peak_equity_cents=100_000)
                is True
            )
            assert ks.status()["day_start_equity_cents"] == 100_000
            assert ks.snapshot_state()["current_day"] == before_day

    def test_the_apply_path_actually_rebases_the_drawdown_monitor(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Panel finding (two legs): deleting the monitor's rebase call from
        ``_restore_checkpoint`` left the whole suite green, because the only
        apply-path boot case restored a monitor whose values already equalled
        the plan's. Here the drawdown snapshot is ABSENT, so the monitor boots
        at bankroll and only the rebase can move it.
        """
        _tracker, risk_mgr, monitor = _boot(
            tmp_path,
            monkeypatch,
            kill_switch={
                "triggered": False,
                "trigger_reason": None,
                "peak_equity_cents": 1_577_165,
                "current_equity_cents": 1_000_000,
                "day_start_equity_cents": 1_000_000,
                "current_day": "2026-06-04@KALSHI_ET",
                "consecutive_errors": 0,
            },
            drawdown=None,  # no monitor snapshot at all
            initial_equity_cents=1_000_000,
            realized_pnl_cents=574_265,
        )
        assert risk_mgr.kill_switch.status()["peak_equity_cents"] == 1_577_165
        # Only rebase_baseline_scale can carry the kill switch's peak across.
        assert monitor.peak_equity_cents == 1_577_165
        assert monitor.current_equity_cents == 1_574_265
        assert monitor._last_day_equity == 1_574_265
        assert monitor.max_drawdown_pct == pytest.approx((1_577_165 - 1_574_265) / 1_577_165)

    def test_live_mode_is_never_rebased_at_all(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _tracker, risk_mgr, _monitor = _boot(
            tmp_path,
            monkeypatch,
            kill_switch={
                "triggered": False,
                "trigger_reason": None,
                "peak_equity_cents": 1_577_165,
                "current_equity_cents": 1_567_815,
                "day_start_equity_cents": 1_574_265,
                "current_day": "2026-06-04@KALSHI_ET",
                "consecutive_errors": 0,
            },
            drawdown=None,
            initial_equity_cents=1_000_000,
            realized_pnl_cents=0,
            paper=False,
        )
        status = risk_mgr.kill_switch.status()
        assert status["peak_equity_cents"] == 1_577_165
        assert status["day_start_equity_cents"] == 1_574_265


class TestRestartPreservesTheHighWaterMark:
    def test_snapshot_restore_round_trip_holds_peak_and_max_drawdown(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A clean restart (no desync) must carry the marks forward verbatim."""
        ks = KillSwitch(
            initial_equity_cents=MLB_BANKROLL,
            config=KillSwitchConfig(max_drawdown_pct=MLB_MAX_DRAWDOWN_PCT),
            domain="mlb",
        )
        ks.update_equity(120_000)  # new peak
        ks.update_equity(115_000)
        monitor = DrawdownMonitor(initial_equity_cents=MLB_BANKROLL)
        monitor.record_equity(120_000)
        monitor.record_equity(115_000)

        _tracker, risk_mgr_2, monitor_2 = _boot(
            tmp_path,
            monkeypatch,
            kill_switch=ks.snapshot_state(),
            drawdown=monitor.snapshot_state(),
            realized_pnl_cents=115_000 - MLB_BANKROLL,
        )
        assert risk_mgr_2.kill_switch.status()["peak_equity_cents"] == 120_000
        assert monitor_2.peak_equity_cents == 120_000
        assert monitor_2.max_drawdown_pct == pytest.approx(monitor.max_drawdown_pct)


# ─────────────────────────────────────────────────────────────────────
# The plan, as a pure decision
# ─────────────────────────────────────────────────────────────────────


class TestLedgerBaselineRebasePlan:
    _KS = {
        "triggered": False,
        "peak_equity_cents": 3085,
        "current_equity_cents": 3085,
        "day_start_equity_cents": 3085,
    }
    _DD = {"peak_equity_cents": 3085, "current_equity_cents": 3085, "max_drawdown_pct": 0.102}

    def _plan(self, ledger: int, **over) -> LedgerBaselinePlan | None:
        ks = dict(self._KS)
        ks.update(over.pop("kill_switch", {}))
        return _ledger_baseline_rebase_plan(
            paper=over.pop("paper", True),
            ledger_equity_cents=ledger,
            kill_switch_snapshot=ks,
            drawdown_snapshot=dict(self._DD),
            **over,
        )

    def test_downward_desync_is_refused(self) -> None:
        plan = self._plan(1684)
        assert plan is not None
        assert plan.apply is False
        assert plan.reason == "would_loosen"
        assert plan.peak_equity_cents == 3085
        assert plan.max_drawdown_pct == pytest.approx((3085 - 1684) / 3085)

    def test_latched_halt_is_refused_even_upward(self) -> None:
        plan = self._plan(9999, kill_switch={"triggered": True})
        assert plan is not None
        assert plan.apply is False
        assert plan.reason == "latched_halt"

    def test_a_latched_downward_desync_reports_the_halt_not_the_direction(self) -> None:
        """Both branches refuse, so ``apply`` cannot tell them apart — but
        ``reason`` is what the operator and the alert routing read, and the
        latch is the more actionable fact. Swapping the branch order was a
        surviving mutation until this assertion existed.
        """
        plan = self._plan(1684, kill_switch={"triggered": True})
        assert plan is not None
        assert plan.apply is False
        assert plan.reason == "latched_halt"

    def test_the_tolerance_is_one_percent_not_ten(self) -> None:
        """A 2% downward gap is a desync and must be refused. The only other
        tolerance case is a 0.5% no-op, and every refusal case is a >40% gap —
        so widening ``// 100`` to ``// 10`` survived them all.
        """
        plan = _ledger_baseline_rebase_plan(
            paper=True,
            ledger_equity_cents=980_000,
            kill_switch_snapshot={
                "current_equity_cents": 1_000_000,
                "peak_equity_cents": 1_000_000,
            },
            drawdown_snapshot=None,
        )
        assert plan is not None, "a 2% gap must be detected"
        assert plan.apply is False
        assert plan.reason == "would_loosen"

    def test_live_mode_is_none_in_the_upward_direction_too(self) -> None:
        """Both live cases were downward, so 'refuses downward' and 'never
        rebases' were indistinguishable.
        """
        assert self._plan(9999, paper=False) is None

    def test_upward_desync_applies_with_a_monotone_peak(self) -> None:
        plan = self._plan(9999)
        assert plan is not None
        assert plan.apply is True
        assert plan.reason == "tightening_rebase"
        assert plan.peak_equity_cents == 9999  # ledger above the old peak
        assert plan.max_drawdown_pct == pytest.approx(0.102)

    def test_peak_is_never_below_any_restored_peak(self) -> None:
        plan = _ledger_baseline_rebase_plan(
            paper=True,
            ledger_equity_cents=5000,
            kill_switch_snapshot={"current_equity_cents": 3085, "peak_equity_cents": 7000},
            drawdown_snapshot={"current_equity_cents": 3085, "peak_equity_cents": 8000},
        )
        assert plan is not None
        assert plan.peak_equity_cents == 8000

    def test_consistent_snapshot_is_noop(self) -> None:
        assert self._plan(3085) is None

    def test_within_tolerance_is_noop(self) -> None:
        # 1% default tolerance: a fee or a single fill between writes is real
        # P&L, not a scale desync.
        assert (
            _ledger_baseline_rebase_plan(
                paper=True,
                ledger_equity_cents=1_000_000,
                kill_switch_snapshot={"current_equity_cents": 1_005_000},
                drawdown_snapshot=None,
            )
            is None
        )

    def test_live_mode_is_none(self) -> None:
        assert self._plan(1684, paper=False) is None

    def test_zero_or_missing_equity_is_noop(self) -> None:
        assert self._plan(0) is None
        assert (
            _ledger_baseline_rebase_plan(
                paper=True,
                ledger_equity_cents=1_000_000,
                kill_switch_snapshot=None,
                drawdown_snapshot=None,
            )
            is None
        )

    def test_falls_back_to_the_drawdown_snapshot_equity(self) -> None:
        plan = _ledger_baseline_rebase_plan(
            paper=True,
            ledger_equity_cents=1_000_000,
            kill_switch_snapshot=None,
            drawdown_snapshot={"current_equity_cents": 1_567_815, "peak_equity_cents": 1_577_165},
        )
        assert plan is not None
        assert plan.snapshot_equity_cents == 1_567_815
        assert plan.apply is False


# ─────────────────────────────────────────────────────────────────────
# The primitives: the high-water mark cannot move down
# ─────────────────────────────────────────────────────────────────────


class TestPrimitivesAreMonotone:
    @pytest.mark.parametrize("proposed_peak", [1, 1684, 3084, 3085, 9999])
    def test_kill_switch_peak_never_moves_down(self, proposed_peak: int) -> None:
        ks = KillSwitch(
            initial_equity_cents=3085,
            config=KillSwitchConfig(max_drawdown_pct=MLB_MAX_DRAWDOWN_PCT),
            domain="mlb",
        )
        assert (
            ks.rebase_baseline_scale(current_equity_cents=1684, peak_equity_cents=proposed_peak)
            is True
        )
        assert ks.status()["peak_equity_cents"] == max(3085, proposed_peak)
        # The primitive adopts current equity itself — the caller's later
        # update_equity must not be what makes this true.
        assert ks.status()["current_equity_cents"] == 1684
        # The day anchor is not the rebase's to move, on any day.
        assert ks.status()["day_start_equity_cents"] == 3085

    def test_kill_switch_rebase_keeps_the_book_basis_day_key(self) -> None:
        # ADR-029 / #2163: the day key must name the calendar it came from.
        ks = KillSwitch(initial_equity_cents=3085, domain="mlb")
        ks.rebase_baseline_scale(current_equity_cents=3085, peak_equity_cents=3085)
        assert ks.snapshot_state()["current_day"].endswith("@KALSHI_ET")

    def test_kill_switch_rebase_rejects_non_positive(self) -> None:
        ks = KillSwitch(initial_equity_cents=3085, domain="mlb")
        with pytest.raises(ValueError):
            ks.rebase_baseline_scale(current_equity_cents=0, peak_equity_cents=3085)
        with pytest.raises(ValueError):
            ks.rebase_baseline_scale(current_equity_cents=3085, peak_equity_cents=0)

    @pytest.mark.parametrize("proposed_max_dd", [0.0, 0.05, 0.102, 0.99])
    def test_monitor_max_drawdown_never_shrinks(self, proposed_max_dd: float) -> None:
        """The fixture must let the monitor's OWN max dominate, or the test does
        not pin the property it is named for.

        The first version recorded 3085 -> 2900 (6.0%), which the implied
        drawdown (45.4%) dominates for every parameter — so dropping
        ``self._max_drawdown_pct`` from the max() left the whole suite green.
        Here the monitor carries 67.6% from a deeper trough it has since
        recovered from, which nothing else in the call can reach.
        """
        monitor = DrawdownMonitor(initial_equity_cents=3085)
        monitor.record_equity(1000)  # 67.6% — the worst this book ever was
        monitor.record_equity(3200)  # recovered to a NEW peak
        recorded = monitor.max_drawdown_pct
        assert recorded == pytest.approx((3085 - 1000) / 3085)
        monitor.rebase_baseline_scale(
            current_equity_cents=3100,
            peak_equity_cents=3100,
            max_drawdown_pct=proposed_max_dd,
        )
        assert monitor.peak_equity_cents == 3200
        implied = (3200 - 3100) / 3200
        assert implied < recorded, "fixture must let the monitor's own max dominate"
        assert monitor.max_drawdown_pct == pytest.approx(max(proposed_max_dd, recorded, implied))
        # Secondary state the rebase owns (unasserted until the panel asked).
        assert monitor.current_equity_cents == 3100
        assert monitor._last_day_equity == 3100
        assert monitor._trough_equity_cents <= 3100

    def test_monitor_rebase_rejects_non_positive(self) -> None:
        monitor = DrawdownMonitor(initial_equity_cents=3085)
        with pytest.raises(ValueError):
            monitor.rebase_baseline_scale(
                current_equity_cents=0, peak_equity_cents=3085, max_drawdown_pct=0.0
            )
