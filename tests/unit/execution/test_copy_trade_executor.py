"""Tests for domain-agnostic CopyTradeExecutor in execution layer."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from sibyl.execution.copy_trade_executor import (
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
    domain: str = "crypto",
    source_exchange: str = "polymarket",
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
        domain=domain,
        source_exchange=source_exchange,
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


# ── Filter logic (without scorer) ─────────────────────────────────


class TestBasicFilters:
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
        for i in range(5):
            self.executor._positions[f"tok_{i}"] = 10
        signal = _make_signal(token_id="tok_new")
        assert self.executor._filter_signal(signal) == "max_positions"

    def test_rejects_already_positioned(self) -> None:
        self.executor._positions["tok1"] = 10
        signal = _make_signal(token_id="tok1")
        assert self.executor._filter_signal(signal) == "already_positioned"


# ── Filter with scorer integration ─────────────────────────────────


class TestScorerIntegration:
    def test_domain_affinity_gate(self, tmp_path: Path) -> None:
        from sibyl.execution.leader_scorer import LeaderScorer, LeaderTradeRecord
        from datetime import UTC, datetime, timedelta

        scorer = LeaderScorer(data_path=tmp_path / "trades.parquet")
        # Record poor performance in politics domain
        for i in range(15):
            scorer.record_trade(
                LeaderTradeRecord(
                    wallet="0xabc",
                    trade_id=f"t{i}",
                    token_id=f"tok{i}",
                    domain="politics",
                    side="BUY",
                    entry_price_cents=50,
                    entry_time=datetime.now(UTC) - timedelta(days=i + 1),
                    outcome=False,
                    pnl_cents=-50,
                )
            )

        executor = CopyTradeExecutor(
            config=CopyExecutorConfig(
                min_convergence=2,
                min_domain_affinity=0.55,
                min_quality_trades=10,
            ),
            scorer=scorer,
        )
        signal = _make_signal(domain="politics")
        rejection = executor._filter_signal(signal)
        assert rejection == "domain_affinity_filter"


# ── Filter with adversarial detection ──────────────────────────────


class TestAdversarialIntegration:
    def test_pump_and_dump_gate(self) -> None:
        from sibyl.execution.adversarial_detector import AdversarialDetector
        from datetime import UTC, datetime, timedelta

        adversarial = AdversarialDetector()
        now = datetime.now(UTC)
        # Create pump-and-dump pattern
        for i in range(6):
            entry_time = now - timedelta(hours=10 + i)
            exit_time = entry_time + timedelta(minutes=30)
            adversarial.record_entry("0xabc", f"tok{i}", "BUY", 40, entry_time)
            adversarial.record_exit("0xabc", f"tok{i}", 60, exit_time)

        executor = CopyTradeExecutor(
            config=CopyExecutorConfig(
                min_convergence=2,
                enable_adversarial_checks=True,
            ),
            adversarial=adversarial,
        )
        signal = _make_signal()
        rejection = executor._filter_signal(signal)
        assert rejection == "pump_and_dump"


# ── Sizing with quality scaling ────────────────────────────────────


class TestSizingWithQuality:
    def test_quality_scales_size(self, tmp_path: Path) -> None:
        from sibyl.execution.leader_scorer import LeaderScorer, LeaderTradeRecord
        from datetime import UTC, datetime, timedelta

        scorer = LeaderScorer(data_path=tmp_path / "trades.parquet")
        # Perfect leader
        for i in range(10):
            scorer.record_trade(
                LeaderTradeRecord(
                    wallet="0xabc",
                    trade_id=f"t{i}",
                    token_id=f"tok{i}",
                    domain="crypto",
                    side="BUY",
                    entry_price_cents=50,
                    entry_time=datetime.now(UTC) - timedelta(days=i + 1),
                    outcome=True,
                    pnl_cents=50,
                )
            )

        executor_with_scorer = CopyTradeExecutor(
            config=CopyExecutorConfig(bankroll_cents=100_000, kelly_fraction_cap=0.12),
            scorer=scorer,
        )
        executor_without = CopyTradeExecutor(
            config=CopyExecutorConfig(bankroll_cents=100_000, kelly_fraction_cap=0.12),
        )

        signal = _make_signal(leader_confidence=0.70, current_yes_ask=55)
        size_with = executor_with_scorer._compute_size(signal)
        size_without = executor_without._compute_size(signal)

        # With scorer, size should be scaled by composite_score (< 1.0)
        # but composite_score for perfect leader is > 0.7, so still positive
        assert size_with > 0
        assert size_without > 0


# ── Execution (dry run) ─────────────────────────────────────────────


class TestExecution:
    def setup_method(self) -> None:
        self.executor = CopyTradeExecutor(
            config=CopyExecutorConfig(
                dry_run=True,
                min_convergence=2,
                bankroll_cents=100_000,
                enable_jitter=False,  # disable jitter for test speed
            )
        )

    @pytest.mark.asyncio
    async def test_dry_run_execution(self) -> None:
        signal = _make_signal(convergence_count=3, leader_confidence=0.70)
        fill = await self.executor.execute_signal(signal)
        assert fill is not None
        assert fill["dry_run"] is True
        assert fill["domain"] == "crypto"
        assert fill["source_exchange"] == "polymarket"
        assert self.executor.active_position_count == 1

    @pytest.mark.asyncio
    async def test_rejected_signal_returns_none(self) -> None:
        signal = _make_signal(convergence_count=1)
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
    async def test_domain_in_fill(self) -> None:
        signal = _make_signal(domain="politics", convergence_count=3)
        fill = await self.executor.execute_signal(signal)
        assert fill is not None
        assert fill["domain"] == "politics"


# ── Domain-agnostic signals ───────────────────────────────────────


class TestDomainAgnostic:
    def setup_method(self) -> None:
        self.executor = CopyTradeExecutor(
            config=CopyExecutorConfig(
                dry_run=True,
                min_convergence=2,
                enable_jitter=False,
            )
        )

    @pytest.mark.asyncio
    async def test_politics_signal(self) -> None:
        signal = _make_signal(domain="politics", convergence_count=3)
        fill = await self.executor.execute_signal(signal)
        assert fill is not None
        assert fill["domain"] == "politics"

    @pytest.mark.asyncio
    async def test_economics_signal(self) -> None:
        signal = _make_signal(domain="economics", convergence_count=3)
        fill = await self.executor.execute_signal(signal)
        assert fill is not None
        assert fill["domain"] == "economics"

    @pytest.mark.asyncio
    async def test_general_signal(self) -> None:
        signal = _make_signal(domain="general", convergence_count=3)
        fill = await self.executor.execute_signal(signal)
        assert fill is not None
        assert fill["domain"] == "general"


# ── IPC write ───────────────────────────────────────────────────────


class TestIPC:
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
                "domain": "crypto",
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
        assert data["fills"][0]["domain"] == "crypto"

    def test_empty_fills_no_write(self, tmp_path) -> None:
        executor = CopyTradeExecutor(config=CopyExecutorConfig(ipc_dir=str(tmp_path)))
        executor.write_fills_ipc([])
        assert not (tmp_path / "copy_fills.json").exists()


# ── Stats ───────────────────────────────────────────────────────────


class TestStats:
    def test_stats(self) -> None:
        executor = CopyTradeExecutor()
        stats = executor.stats
        assert stats["active_positions"] == 0
        assert stats["orders_placed"] == 0
        assert stats["kill_switch_active"] is False
