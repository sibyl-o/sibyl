"""Tests for CopyTradeExecutor — direct Python execution for same-exchange copy trades."""

from __future__ import annotations

import pytest

from sibyl.domains.crypto.copy_trade_executor import (
    CopyExecutorConfig,
    CopyTradeExecutor,
    kelly_fraction,
)
from sibyl.domains.crypto.polymarket_wallet_monitor import LeaderSignal


def _make_signal(
    token_id: str = "tok1",
    side: str = "BUY",
    leader_price_cents: int = 42,
    current_yes_bid: int = 41,
    current_yes_ask: int = 43,
    leader_confidence: float = 0.65,
    convergence_count: int = 3,
    leader_rank: int = 1,
    leader_roi: float = 0.50,
    leader_bucket: str = "conviction",
) -> LeaderSignal:
    return LeaderSignal(
        leader_wallet="0xabc",
        leader_name="test",
        leader_rank=leader_rank,
        leader_roi=leader_roi,
        leader_bucket=leader_bucket,
        token_id=token_id,
        market_title="Test market",
        side=side,
        leader_price_cents=leader_price_cents,
        leader_size=1000,
        current_yes_bid=current_yes_bid,
        current_yes_ask=current_yes_ask,
        leader_confidence=leader_confidence,
        convergence_count=convergence_count,
        time_to_resolution_hours=480.0,
        detected_at="2026-03-19T15:00:00Z",
    )


# ── Kelly fraction ──────────────────────────────────────────────────


class TestKellyFraction:
    def test_positive_edge(self) -> None:
        f = kelly_fraction(model_prob=0.70, entry_price_cents=55, cap=0.12)
        assert f > 0.0
        assert f <= 0.12

    def test_no_edge(self) -> None:
        f = kelly_fraction(model_prob=0.50, entry_price_cents=50, cap=0.12)
        assert f == 0.0

    def test_capped(self) -> None:
        f = kelly_fraction(model_prob=0.95, entry_price_cents=10, cap=0.12)
        assert f == 0.12

    def test_invalid_price_zero(self) -> None:
        assert kelly_fraction(0.5, 0, 0.12) == 0.0

    def test_invalid_price_100(self) -> None:
        assert kelly_fraction(0.5, 100, 0.12) == 0.0

    def test_half_kelly(self) -> None:
        # Should be half of full Kelly
        f = kelly_fraction(model_prob=0.70, entry_price_cents=50, cap=1.0)
        # Full Kelly for p=0.7, b=1.0: (0.7*2 - 1)/1 = 0.4
        # Half Kelly: 0.2
        assert abs(f - 0.2) < 0.01


# ── Filter logic ────────────────────────────────────────────────────


class TestCopyExecutorFilters:
    def setup_method(self) -> None:
        self.executor = CopyTradeExecutor(
            config=CopyExecutorConfig(
                min_convergence=2,
                max_slippage_cents=3,
                max_simultaneous_positions=5,
                max_leader_rank=100,
                min_leader_roi=0.1,
            )
        )

    def test_passes_good_signal(self) -> None:
        signal = _make_signal(convergence_count=3, leader_roi=0.50)
        assert self.executor._filter_signal(signal) is None

    def test_rejects_low_convergence(self) -> None:
        signal = _make_signal(convergence_count=1)
        assert self.executor._filter_signal(signal) == "convergence_filter"

    def test_rejects_high_slippage(self) -> None:
        signal = _make_signal(leader_price_cents=42, current_yes_ask=50, side="BUY")
        assert "slippage" in self.executor._filter_signal(signal)

    def test_rejects_low_roi(self) -> None:
        signal = _make_signal(leader_roi=0.05)
        assert self.executor._filter_signal(signal) == "roi_filter"

    def test_rejects_bad_rank(self) -> None:
        signal = _make_signal(leader_rank=150)
        assert self.executor._filter_signal(signal) == "rank_filter"

    def test_rejects_bad_bucket(self) -> None:
        signal = _make_signal(leader_bucket="unknown_bucket")
        assert self.executor._filter_signal(signal) == "bucket_filter"

    def test_rejects_max_positions(self) -> None:
        # Fill up positions
        for i in range(5):
            self.executor._positions[f"tok_{i}"] = 10
        signal = _make_signal(token_id="tok_new")
        assert self.executor._filter_signal(signal) == "max_positions"

    def test_rejects_already_positioned(self) -> None:
        self.executor._positions["tok1"] = 10
        signal = _make_signal(token_id="tok1")
        assert self.executor._filter_signal(signal) == "already_positioned"

    def test_kill_switch_triggers(self) -> None:
        from datetime import UTC, datetime

        self.executor._daily_pnl_cents = -600
        self.executor._daily_pnl_reset_day = datetime.now(UTC).strftime("%Y-%m-%d")
        self.executor.config.max_daily_loss_cents = 500
        signal = _make_signal()
        assert self.executor._filter_signal(signal) == "kill_switch"


# ── Size computation ────────────────────────────────────────────────


class TestCopyExecutorSizing:
    def setup_method(self) -> None:
        self.executor = CopyTradeExecutor(
            config=CopyExecutorConfig(
                bankroll_cents=100_000,
                kelly_fraction_cap=0.12,
                max_position_per_market=10,
                convergence_weight=0.3,
            )
        )

    def test_positive_size(self) -> None:
        signal = _make_signal(leader_confidence=0.70, current_yes_ask=55)
        size = self.executor._compute_size(signal)
        assert size > 0
        assert size <= 10  # max_position_per_market

    def test_convergence_boost(self) -> None:
        s1 = _make_signal(leader_confidence=0.70, convergence_count=1, current_yes_ask=55)
        s3 = _make_signal(leader_confidence=0.70, convergence_count=3, current_yes_ask=55)
        size1 = self.executor._compute_size(s1)
        size3 = self.executor._compute_size(s3)
        # More convergence → bigger size (or at least not smaller)
        assert size3 >= size1

    def test_zero_edge_zero_size(self) -> None:
        signal = _make_signal(leader_confidence=0.50, current_yes_ask=50)
        size = self.executor._compute_size(signal)
        assert size == 0


# ── Execution (dry run) ─────────────────────────────────────────────


class TestCopyExecutorExecution:
    def setup_method(self) -> None:
        self.executor = CopyTradeExecutor(
            config=CopyExecutorConfig(
                dry_run=True,
                min_convergence=2,
                bankroll_cents=100_000,
            )
        )

    @pytest.mark.asyncio
    async def test_dry_run_execution(self) -> None:
        signal = _make_signal(convergence_count=3, leader_confidence=0.70)
        fill = await self.executor.execute_signal(signal)
        assert fill is not None
        assert fill["dry_run"] is True
        assert fill["token_id"] == "tok1"
        assert fill["side"] == "BUY"
        assert self.executor.active_position_count == 1

    @pytest.mark.asyncio
    async def test_rejected_signal_returns_none(self) -> None:
        signal = _make_signal(convergence_count=1)  # Below min_convergence
        fill = await self.executor.execute_signal(signal)
        assert fill is None

    @pytest.mark.asyncio
    async def test_batch_execution(self) -> None:
        signals = [
            _make_signal(token_id="tok1", convergence_count=3),
            _make_signal(token_id="tok2", convergence_count=3),
            _make_signal(token_id="tok3", convergence_count=1),  # rejected
        ]
        fills = await self.executor.execute_batch(signals)
        assert len(fills) == 2
        assert self.executor.active_position_count == 2

    @pytest.mark.asyncio
    async def test_no_client_live_mode(self) -> None:
        executor = CopyTradeExecutor(config=CopyExecutorConfig(dry_run=False))
        signal = _make_signal(convergence_count=3)
        fill = await executor.execute_signal(signal)
        assert fill is None  # No client configured


# ── IPC write ───────────────────────────────────────────────────────


class TestCopyExecutorIPC:
    def test_write_fills(self, tmp_path) -> None:
        import json

        executor = CopyTradeExecutor(config=CopyExecutorConfig(ipc_dir=str(tmp_path)))
        fills = [
            {
                "token_id": "tok1",
                "side": "BUY",
                "quantity": 5,
                "price_cents": 43,
                "leader": "test",
                "convergence": 3,
                "timestamp": "2026-03-19T15:00:00Z",
                "dry_run": True,
            }
        ]
        executor._positions["tok1"] = 5
        executor._orders_placed = 1
        executor.write_fills_ipc(fills)

        ipc_path = tmp_path / "copy_fills.json"
        assert ipc_path.exists()
        data = json.loads(ipc_path.read_text())
        assert len(data["fills"]) == 1
        assert data["positions"]["tok1"] == 5

    def test_empty_fills_no_write(self, tmp_path) -> None:
        executor = CopyTradeExecutor(config=CopyExecutorConfig(ipc_dir=str(tmp_path)))
        executor.write_fills_ipc([])
        assert not (tmp_path / "copy_fills.json").exists()


# ── Stats ───────────────────────────────────────────────────────────


class TestCopyExecutorStats:
    def test_stats(self) -> None:
        executor = CopyTradeExecutor()
        stats = executor.stats
        assert stats["active_positions"] == 0
        assert stats["orders_placed"] == 0
        assert stats["kill_switch_active"] is False
