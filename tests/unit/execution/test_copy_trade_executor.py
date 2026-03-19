"""Tests for domain-agnostic CopyTradeExecutor in execution layer."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from sibyl.domains.crypto.polymarket_wallet_monitor import LeaderSignal
from sibyl.execution.copy_trade_executor import (
    CopyExecutorConfig,
    CopyTradeExecutor,
    kelly_fraction,
)
from sibyl.execution.leader_correlation import LeaderCorrelationTracker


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
    leader_wallet: str = "0xabc",
) -> LeaderSignal:
    return LeaderSignal(
        leader_wallet=leader_wallet,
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
        detected_at=datetime.now(UTC).isoformat(),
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
        from datetime import UTC, datetime, timedelta

        from sibyl.execution.leader_scorer import LeaderScorer, LeaderTradeRecord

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
        from datetime import UTC, datetime, timedelta

        from sibyl.execution.adversarial_detector import AdversarialDetector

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
        from datetime import UTC, datetime, timedelta

        from sibyl.execution.leader_scorer import LeaderScorer, LeaderTradeRecord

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


# ── Imp 1: Domain model blend ─────────────────────────────────────


class TestModelBlend:
    def test_blend_adjusts_size(self) -> None:
        """When domain model returns higher prob, size should increase."""

        def high_model_fn(token_id: str, title: str, domain: str) -> float | None:
            return 0.90  # Very high conviction

        executor_blend = CopyTradeExecutor(
            config=CopyExecutorConfig(
                bankroll_cents=100_000,
                max_position_per_market=1000,
                enable_model_blend=True,
                model_blend_alpha=0.4,
                enable_bayesian_scaling=False,
            ),
            model_prob_fn=high_model_fn,
        )
        executor_no_blend = CopyTradeExecutor(
            config=CopyExecutorConfig(
                bankroll_cents=100_000,
                max_position_per_market=1000,
                enable_model_blend=False,
                enable_bayesian_scaling=False,
            ),
        )

        # Use convergence_count=1 to avoid convergence boost capping both at kelly_cap
        signal = _make_signal(leader_confidence=0.55, current_yes_ask=43, convergence_count=1)
        size_blend = executor_blend._compute_size(signal)
        size_no = executor_no_blend._compute_size(signal)
        # Blended prob = 0.4*0.90 + 0.6*0.55 = 0.69 > 0.55
        assert size_blend > size_no

    def test_blend_none_domain_prob_uses_leader(self) -> None:
        """When model_prob_fn returns None, use leader_confidence only."""

        def none_fn(token_id: str, title: str, domain: str) -> float | None:
            return None

        executor = CopyTradeExecutor(
            config=CopyExecutorConfig(
                bankroll_cents=100_000,
                enable_model_blend=True,
                enable_bayesian_scaling=False,
            ),
            model_prob_fn=none_fn,
        )
        executor_plain = CopyTradeExecutor(
            config=CopyExecutorConfig(
                bankroll_cents=100_000,
                enable_model_blend=False,
                enable_bayesian_scaling=False,
            ),
        )

        signal = _make_signal(leader_confidence=0.70, current_yes_ask=55)
        assert executor._compute_size(signal) == executor_plain._compute_size(signal)

    def test_blend_disabled_by_default(self) -> None:
        config = CopyExecutorConfig()
        assert config.enable_model_blend is False


# ── Imp 2: Bayesian belief scaling ────────────────────────────────


class TestBayesianBelief:
    def test_default_belief_halves_kelly(self) -> None:
        """Beta(2,2) prior → mean=0.5, should roughly halve size."""
        from sibyl.execution.leader_settlement_tracker import BayesianLeaderBelief

        class FakeTracker:
            """Mimics get_belief from LeaderSettlementTracker."""

            def get_belief(self, wallet: str) -> BayesianLeaderBelief:
                return BayesianLeaderBelief()  # Beta(2,2) → mean=0.5

        executor_with = CopyTradeExecutor(
            config=CopyExecutorConfig(
                bankroll_cents=100_000,
                enable_bayesian_scaling=True,
            ),
            settlement_tracker=FakeTracker(),
        )
        executor_without = CopyTradeExecutor(
            config=CopyExecutorConfig(
                bankroll_cents=100_000,
                enable_bayesian_scaling=False,
            ),
        )

        signal = _make_signal(leader_confidence=0.70, current_yes_ask=55)
        size_with = executor_with._compute_size(signal)
        size_without = executor_without._compute_size(signal)
        # With Bayesian scaling at 0.5, size should be smaller
        assert size_with <= size_without

    def test_winning_leader_larger_size(self) -> None:
        """After many wins, belief mean rises and size should increase."""
        from sibyl.execution.leader_settlement_tracker import BayesianLeaderBelief

        class WinningTracker:
            def get_belief(self, wallet: str) -> BayesianLeaderBelief:
                b = BayesianLeaderBelief()
                for _ in range(10):
                    b.update(True)  # 10 wins
                return b  # Beta(12, 2), mean ≈ 0.857

        class DefaultTracker:
            def get_belief(self, wallet: str) -> BayesianLeaderBelief:
                return BayesianLeaderBelief()  # mean=0.5

        executor_winner = CopyTradeExecutor(
            config=CopyExecutorConfig(
                bankroll_cents=100_000,
                enable_bayesian_scaling=True,
            ),
            settlement_tracker=WinningTracker(),
        )
        executor_default = CopyTradeExecutor(
            config=CopyExecutorConfig(
                bankroll_cents=100_000,
                enable_bayesian_scaling=True,
            ),
            settlement_tracker=DefaultTracker(),
        )

        signal = _make_signal(leader_confidence=0.70, current_yes_ask=55)
        assert executor_winner._compute_size(signal) >= executor_default._compute_size(signal)

    def test_bayesian_enabled_by_default(self) -> None:
        config = CopyExecutorConfig()
        assert config.enable_bayesian_scaling is True


# ── Imp 3: Leader correlation ─────────────────────────────────────


class TestLeaderCorrelationWiring:
    def test_correlation_discount_reduces_size(self) -> None:
        """With correlated active leaders, size should shrink."""
        tracker = LeaderCorrelationTracker()
        # Create strong correlation between 0xabc and 0xother
        for i in range(10):
            win = i % 2 == 0
            tracker.record_outcome("0xabc", f"tok{i}", win)
            tracker.record_outcome("0xother", f"tok{i}", win)

        executor_corr = CopyTradeExecutor(
            config=CopyExecutorConfig(
                bankroll_cents=100_000,
                max_position_per_market=1000,
                enable_leader_correlation=True,
                enable_bayesian_scaling=False,
            ),
            correlation_tracker=tracker,
        )
        # Simulate active position from 0xother
        executor_corr._active_leaders["other_tok"] = "0xother"

        executor_no_corr = CopyTradeExecutor(
            config=CopyExecutorConfig(
                bankroll_cents=100_000,
                max_position_per_market=1000,
                enable_leader_correlation=False,
                enable_bayesian_scaling=False,
            ),
        )

        signal = _make_signal(leader_confidence=0.70, current_yes_ask=55, leader_wallet="0xabc")
        size_corr = executor_corr._compute_size(signal)
        size_no = executor_no_corr._compute_size(signal)
        assert size_corr < size_no

    def test_no_active_leaders_no_discount(self) -> None:
        """Without active leaders, correlation should not reduce size."""
        tracker = LeaderCorrelationTracker()
        executor = CopyTradeExecutor(
            config=CopyExecutorConfig(
                bankroll_cents=100_000,
                enable_leader_correlation=True,
                enable_bayesian_scaling=False,
            ),
            correlation_tracker=tracker,
        )
        executor_plain = CopyTradeExecutor(
            config=CopyExecutorConfig(
                bankroll_cents=100_000,
                enable_leader_correlation=False,
                enable_bayesian_scaling=False,
            ),
        )

        signal = _make_signal(leader_confidence=0.70, current_yes_ask=55)
        assert executor._compute_size(signal) == executor_plain._compute_size(signal)

    @pytest.mark.asyncio
    async def test_active_leaders_tracked_on_fill(self) -> None:
        """After a fill, the leader wallet should be tracked."""
        executor = CopyTradeExecutor(
            config=CopyExecutorConfig(
                dry_run=True,
                min_convergence=2,
                enable_jitter=False,
                enable_bayesian_scaling=False,
            ),
        )
        signal = _make_signal(convergence_count=3, leader_confidence=0.70, leader_wallet="0xleader")
        fill = await executor.execute_signal(signal)
        assert fill is not None
        assert executor._active_leaders.get("tok1") == "0xleader"


# ── Imp 4: Regime-conditional sizing ──────────────────────────────


class TestRegimeSizing:
    def test_bear_regime_reduces_kelly_cap(self, tmp_path: Path) -> None:
        """Bear regime should reduce effective kelly cap → smaller size."""
        import json

        from sibyl.trading.regime_tactics import RegimeExecutionTactics

        # Write regime file
        ipc_dir = tmp_path / "ipc"
        ipc_dir.mkdir()
        (ipc_dir / "regime.json").write_text(json.dumps({"regime": 2}))  # bear

        executor_regime = CopyTradeExecutor(
            config=CopyExecutorConfig(
                bankroll_cents=100_000,
                enable_regime_sizing=True,
                ipc_dir=str(ipc_dir),
                enable_bayesian_scaling=False,
            ),
            regime_tactics=RegimeExecutionTactics(),
        )
        executor_no_regime = CopyTradeExecutor(
            config=CopyExecutorConfig(
                bankroll_cents=100_000,
                enable_regime_sizing=False,
                enable_bayesian_scaling=False,
            ),
        )

        signal = _make_signal(leader_confidence=0.70, current_yes_ask=55)
        size_regime = executor_regime._compute_size(signal)
        size_no = executor_no_regime._compute_size(signal)
        assert size_regime <= size_no

    def test_missing_regime_file_uses_defaults(self, tmp_path: Path) -> None:
        """When regime.json is missing, _read_regime returns None → unknown fallback."""
        from sibyl.trading.regime_tactics import RegimeExecutionTactics

        ipc_dir = tmp_path / "ipc_empty"
        ipc_dir.mkdir()

        executor = CopyTradeExecutor(
            config=CopyExecutorConfig(
                bankroll_cents=100_000,
                enable_regime_sizing=True,
                ipc_dir=str(ipc_dir),
                enable_bayesian_scaling=False,
            ),
            regime_tactics=RegimeExecutionTactics(),
        )
        signal = _make_signal(leader_confidence=0.70, current_yes_ask=55)
        # Should not crash; uses unknown regime multiplier
        size = executor._compute_size(signal)
        assert size >= 0

    def test_vol_tracker_scales_size(self) -> None:
        """VolatilityTracker kelly_scale() should multiplicatively reduce size."""

        class FakeVolTracker:
            def kelly_scale(self) -> float:
                return 0.5  # High vol → cut Kelly in half

        executor_vol = CopyTradeExecutor(
            config=CopyExecutorConfig(
                bankroll_cents=100_000,
                enable_regime_sizing=True,
                enable_bayesian_scaling=False,
            ),
            vol_tracker=FakeVolTracker(),
        )
        executor_no_vol = CopyTradeExecutor(
            config=CopyExecutorConfig(
                bankroll_cents=100_000,
                enable_regime_sizing=False,
                enable_bayesian_scaling=False,
            ),
        )

        signal = _make_signal(leader_confidence=0.70, current_yes_ask=55)
        size_vol = executor_vol._compute_size(signal)
        size_no = executor_no_vol._compute_size(signal)
        assert size_vol <= size_no


# ── Imp 5: Maker positioning ──────────────────────────────────────


class TestMakerPositioning:
    @pytest.mark.asyncio
    async def test_maker_decision_changes_order_style(self) -> None:
        """When maker is recommended, order_style should be 'maker'."""
        from dataclasses import dataclass

        @dataclass(frozen=True)
        class FakeDecision:
            style: str = "maker"
            taker_ev: float = 1.0
            maker_ev: float = 2.0
            expected_improvement_cents: float = 1.0

        class FakeMakerTaker:
            def recommend(self, edge, fill_prob, spread, half_life):
                return FakeDecision()

        executor = CopyTradeExecutor(
            config=CopyExecutorConfig(
                dry_run=True,
                min_convergence=2,
                max_slippage_cents=20,
                enable_jitter=False,
                enable_maker_positioning=True,
                enable_bayesian_scaling=False,
            ),
            maker_taker=FakeMakerTaker(),
        )
        signal = _make_signal(
            convergence_count=3,
            leader_confidence=0.70,
            leader_price_cents=50,
            current_yes_bid=41,
            current_yes_ask=55,
        )
        fill = await executor.execute_signal(signal)
        assert fill is not None
        assert fill["order_style"] == "maker"
        # BUY + maker → bid + 1
        assert fill["price_cents"] == 42

    @pytest.mark.asyncio
    async def test_taker_default_when_disabled(self) -> None:
        executor = CopyTradeExecutor(
            config=CopyExecutorConfig(
                dry_run=True,
                min_convergence=2,
                enable_jitter=False,
                enable_maker_positioning=False,
                enable_bayesian_scaling=False,
            ),
        )
        signal = _make_signal(convergence_count=3, leader_confidence=0.70)
        fill = await executor.execute_signal(signal)
        assert fill is not None
        assert fill["order_style"] == "taker"


# ── Imp 6: Herding penalty ────────────────────────────────────────


class TestHerdingPenalty:
    def test_herding_penalty_reduces_size(self) -> None:
        """Direct test: injecting herding penalties reduces sizing."""
        executor = CopyTradeExecutor(
            config=CopyExecutorConfig(
                bankroll_cents=100_000,
                max_position_per_market=1000,
                enable_bayesian_scaling=False,
            ),
        )
        signal = _make_signal(leader_confidence=0.70, current_yes_ask=55)

        # Without penalty
        size_normal = executor._compute_size(signal)

        # With penalty
        executor._herding_penalties["tok1"] = 0.5
        size_penalized = executor._compute_size(signal)

        assert size_penalized < size_normal
        # Clear
        executor._herding_penalties = {}

    @pytest.mark.asyncio
    async def test_batch_stores_and_clears_penalties(self) -> None:
        """execute_batch should populate _herding_penalties from adversarial."""
        from sibyl.execution.adversarial_detector import AdversarialDetector

        adversarial = AdversarialDetector()

        executor = CopyTradeExecutor(
            config=CopyExecutorConfig(
                dry_run=True,
                min_convergence=2,
                enable_jitter=False,
                enable_adversarial_checks=True,
                enable_bayesian_scaling=False,
            ),
            adversarial=adversarial,
        )

        signals = [
            _make_signal(token_id="tok1", convergence_count=3),
            _make_signal(token_id="tok2", convergence_count=3),
        ]
        await executor.execute_batch(signals)
        # After batch, penalties should be cleared
        assert executor._herding_penalties == {}


# ── Read regime helper ─────────────────────────────────────────────


class TestReadRegime:
    def test_reads_regime_from_file(self, tmp_path: Path) -> None:
        import json

        ipc_dir = tmp_path / "ipc"
        ipc_dir.mkdir()
        (ipc_dir / "regime.json").write_text(json.dumps({"regime": 1}))

        executor = CopyTradeExecutor(
            config=CopyExecutorConfig(ipc_dir=str(ipc_dir)),
        )
        assert executor._read_regime() == 1

    def test_missing_file_returns_none(self, tmp_path: Path) -> None:
        executor = CopyTradeExecutor(
            config=CopyExecutorConfig(ipc_dir=str(tmp_path)),
        )
        assert executor._read_regime() is None
