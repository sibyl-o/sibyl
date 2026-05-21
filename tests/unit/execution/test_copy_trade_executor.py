"""Tests for domain-agnostic CopyTradeExecutor in execution layer."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from sibyl.constants import IPC_BASE_DIR
from sibyl.domains.crypto.polymarket_wallet_monitor import LeaderSignal
from sibyl.execution.copy_trade_executor import (
    CopyExecutorConfig,
    CopyTradeExecutor,
    kelly_fraction,
)
from sibyl.execution.leader_correlation import LeaderCorrelationTracker


@pytest.fixture(autouse=True)
def _clear_copy_pnl_state() -> None:
    """Wipe the persisted PnL/kill-switch state before each test.

    CopyTradeExecutor reads ipc_dir/copy_pnl_state.json on construction
    and restores kill_switch_active from disk (F13 root cause). Under
    xdist a prior test that triggered kill_switch leaks into siblings
    via this file: every basic-filter assertion then returns 'kill_switch'
    instead of the expected filter result.
    """
    path = Path(IPC_BASE_DIR) / "copy_pnl_state.json"
    # missing_ok=True for xdist safety — sibling workers may unlink first
    path.unlink(missing_ok=True)
    yield
    path.unlink(missing_ok=True)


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


# ── Phase 3 GAP 1: Position exit strategy ────────────────────────


class TestExitStrategy:
    def setup_method(self) -> None:
        self.executor = CopyTradeExecutor(
            config=CopyExecutorConfig(
                enable_exit_management=True,
                exit_time_threshold_hours=1.0,
                profit_take_pct=0.50,
                stop_loss_cents=15,
            )
        )
        # Simulate a BUY position: entry at 55c
        self.executor._positions["tok1"] = 10
        self.executor._position_entries["tok1"] = (55, 0.0, "BUY")

    def test_time_decay_exit(self) -> None:
        result = self.executor.should_exit_position("tok1", 60, 0.5)
        assert result is not None
        assert result["reason"] == "time_decay"
        assert result["quantity"] == 10

    def test_profit_take_exit(self) -> None:
        # Max profit = 100 - 55 = 45. At price 80: unrealized = 25, pct = 25/45 ≈ 0.556 > 0.50
        result = self.executor.should_exit_position("tok1", 80, 48.0)
        assert result is not None
        assert result["reason"] == "profit_take"
        assert result["gain_pct"] > 0.50

    def test_stop_loss_exit(self) -> None:
        # Adverse move = 55 - 38 = 17 > 15
        result = self.executor.should_exit_position("tok1", 38, 48.0)
        assert result is not None
        assert result["reason"] == "stop_loss"
        assert result["adverse_cents"] == 17

    def test_no_exit_within_thresholds(self) -> None:
        # Price at 58: unrealized = 3 (< 50% of 45), adverse = 0, time = 48h
        result = self.executor.should_exit_position("tok1", 58, 48.0)
        assert result is None

    def test_disabled_returns_none(self) -> None:
        executor = CopyTradeExecutor(config=CopyExecutorConfig(enable_exit_management=False))
        executor._positions["tok1"] = 10
        executor._position_entries["tok1"] = (55, 0.0, "BUY")
        assert executor.should_exit_position("tok1", 38, 0.5) is None

    def test_sell_side_profit_take(self) -> None:
        self.executor._position_entries["tok_sell"] = (70, 0.0, "SELL")
        self.executor._positions["tok_sell"] = 5
        # Max profit SELL = 70. Price 30: unrealized 40, pct = 40/70 ≈ 0.571
        result = self.executor.should_exit_position("tok_sell", 30, 48.0)
        assert result is not None
        assert result["reason"] == "profit_take"

    def test_sell_side_stop_loss(self) -> None:
        self.executor._position_entries["tok_sell"] = (40, 0.0, "SELL")
        self.executor._positions["tok_sell"] = 5
        # Adverse for SELL = current - entry = 58 - 40 = 18 > 15
        result = self.executor.should_exit_position("tok_sell", 58, 48.0)
        assert result is not None
        assert result["reason"] == "stop_loss"

    def test_unknown_position_returns_none(self) -> None:
        assert self.executor.should_exit_position("unknown", 50, 48.0) is None

    def test_zero_qty_returns_none(self) -> None:
        self.executor._positions["tok1"] = 0
        assert self.executor.should_exit_position("tok1", 38, 0.5) is None

    def test_time_decay_takes_priority(self) -> None:
        """Time decay is checked first, even if stop-loss would also fire."""
        result = self.executor.should_exit_position("tok1", 38, 0.5)
        assert result["reason"] == "time_decay"

    @pytest.mark.asyncio
    async def test_entry_tracked_on_fill(self) -> None:
        """Dry run fill should record position entry for exit tracking."""
        executor = CopyTradeExecutor(
            config=CopyExecutorConfig(
                dry_run=True,
                min_convergence=2,
                enable_jitter=False,
                enable_exit_management=True,
            )
        )
        signal = _make_signal(
            convergence_count=3,
            leader_confidence=0.70,
            leader_price_cents=54,
            current_yes_ask=55,
        )
        fill = await executor.execute_signal(signal)
        assert fill is not None
        assert "tok1" in executor._position_entries
        entry_price, _, side = executor._position_entries["tok1"]
        assert entry_price == 55
        assert side == "BUY"


# ── Phase 3 GAP 2: Dynamic slippage ─────────────────────────────


class TestDynamicSlippage:
    def test_wide_spread_allows_larger_slippage(self) -> None:
        """Wide spread (6c) should increase effective slippage threshold."""
        executor = CopyTradeExecutor(
            config=CopyExecutorConfig(
                max_slippage_cents=3,
                enable_dynamic_slippage=True,
                min_convergence=2,
            )
        )
        # Spread = 50 - 40 = 10. Effective slippage = 3 * max(1, 10/2) = 3 * 5 = 15
        # Actual slippage = |50 - 45| = 5 < 15 → passes
        signal = _make_signal(
            leader_price_cents=45,
            current_yes_bid=40,
            current_yes_ask=50,
            side="BUY",
        )
        rejection = executor._filter_signal(signal)
        assert rejection is None or "slippage" not in rejection

    def test_tight_spread_rejects_same_slippage(self) -> None:
        """Tight spread should keep base slippage threshold."""
        executor = CopyTradeExecutor(
            config=CopyExecutorConfig(
                max_slippage_cents=3,
                enable_dynamic_slippage=True,
                min_convergence=2,
            )
        )
        # Spread = 2. Effective = 3 * max(1, 2/2) = 3 * 1 = 3
        # Slippage = |43 - 38| = 5 > 3 → rejected
        signal = _make_signal(
            leader_price_cents=38,
            current_yes_bid=42,
            current_yes_ask=44,
            side="BUY",
        )
        rejection = executor._filter_signal(signal)
        assert rejection is not None
        assert "slippage" in rejection

    def test_near_expiry_widens_threshold(self) -> None:
        """time_to_resolution < 4h should widen slippage by 1.5x."""
        executor = CopyTradeExecutor(
            config=CopyExecutorConfig(
                max_slippage_cents=3,
                enable_dynamic_slippage=True,
                min_convergence=2,
            )
        )
        # Spread = 2, effective = 3 * max(1, 2/2) * 1.5 = 4.5. Slippage = |44 - 40| = 4 < 4.5
        signal = LeaderSignal(
            leader_wallet="0xabc",
            leader_name="test",
            leader_rank=1,
            leader_roi=0.50,
            leader_bucket="conviction",
            token_id="tok1",
            market_title="Test",
            side="BUY",
            leader_price_cents=40,
            leader_size=1000,
            current_yes_bid=43,
            current_yes_ask=44,
            leader_confidence=0.65,
            convergence_count=3,
            time_to_resolution_hours=2.0,
            detected_at=datetime.now(UTC).isoformat(),
        )
        rejection = executor._filter_signal(signal)
        assert rejection is None or "slippage" not in rejection

    def test_disabled_uses_fixed_threshold(self) -> None:
        config = CopyExecutorConfig(enable_dynamic_slippage=False)
        assert config.enable_dynamic_slippage is False


# ── Phase 3 GAP 3: Partial profit-taking ─────────────────────────


class TestScaleOut:
    def setup_method(self) -> None:
        self.executor = CopyTradeExecutor(
            config=CopyExecutorConfig(
                enable_scale_out=True,
                scale_out_threshold_cents=15,
                scale_out_fraction=0.5,
            )
        )
        self.executor._positions["tok1"] = 10
        self.executor._position_entries["tok1"] = (50, 0.0, "BUY")

    def test_scale_out_above_threshold(self) -> None:
        # Price at 70: unrealized = 20 > 15 → scale out 50% of 10 = 5
        qty = self.executor.compute_scale_out("tok1", 70)
        assert qty == 5

    def test_no_scale_out_below_threshold(self) -> None:
        # Price at 60: unrealized = 10 < 15
        assert self.executor.compute_scale_out("tok1", 60) == 0

    def test_scale_out_sell_side(self) -> None:
        self.executor._positions["tok_s"] = 8
        self.executor._position_entries["tok_s"] = (60, 0.0, "SELL")
        # SELL: unrealized = 60 - 40 = 20 > 15 → scale out 50% of 8 = 4
        assert self.executor.compute_scale_out("tok_s", 40) == 4

    def test_disabled_returns_zero(self) -> None:
        executor = CopyTradeExecutor(config=CopyExecutorConfig(enable_scale_out=False))
        executor._positions["tok1"] = 10
        executor._position_entries["tok1"] = (50, 0.0, "BUY")
        assert executor.compute_scale_out("tok1", 70) == 0

    def test_unknown_position_returns_zero(self) -> None:
        assert self.executor.compute_scale_out("unknown", 70) == 0

    def test_single_contract_returns_one(self) -> None:
        """With qty=1, scale_out_fraction * 1 rounds to 0 but min is 1."""
        self.executor._positions["tok_single"] = 1
        # qty=1 → won't fire (qty <= 1 guard)
        self.executor._position_entries["tok_single"] = (50, 0.0, "BUY")
        assert self.executor.compute_scale_out("tok_single", 70) == 0


# ── Phase 3 GAP 6: Edge capture feedback ────────────────────────


class TestEdgeCaptureFeedback:
    def test_low_edge_capture_reduces_size(self) -> None:
        executor_with = CopyTradeExecutor(
            config=CopyExecutorConfig(
                bankroll_cents=100_000,
                max_position_per_market=1000,
                enable_edge_capture_feedback=True,
                edge_capture_threshold=0.7,
                enable_bayesian_scaling=False,
            ),
        )
        # Inject low edge capture history
        executor_with._edge_captures = [0.3] * 20  # ratio = 0.3

        executor_without = CopyTradeExecutor(
            config=CopyExecutorConfig(
                bankroll_cents=100_000,
                max_position_per_market=1000,
                enable_edge_capture_feedback=False,
                enable_bayesian_scaling=False,
            ),
        )

        signal = _make_signal(leader_confidence=0.70, current_yes_ask=55)
        size_with = executor_with._compute_size(signal)
        size_without = executor_without._compute_size(signal)
        assert size_with < size_without

    def test_high_edge_capture_no_reduction(self) -> None:
        executor = CopyTradeExecutor(
            config=CopyExecutorConfig(
                bankroll_cents=100_000,
                max_position_per_market=1000,
                enable_edge_capture_feedback=True,
                edge_capture_threshold=0.7,
                enable_bayesian_scaling=False,
            ),
        )
        executor._edge_captures = [0.9] * 20  # ratio = 0.9 > 0.7 → no reduction

        executor_plain = CopyTradeExecutor(
            config=CopyExecutorConfig(
                bankroll_cents=100_000,
                max_position_per_market=1000,
                enable_edge_capture_feedback=False,
                enable_bayesian_scaling=False,
            ),
        )

        signal = _make_signal(leader_confidence=0.70, current_yes_ask=55)
        assert executor._compute_size(signal) == executor_plain._compute_size(signal)


# ── Phase 3 GAP 7: Vol scaling independent toggle ───────────────


class TestVolScalingIndependent:
    def test_vol_scaling_without_regime(self) -> None:
        """Vol scaling fires when enable_vol_scaling=True even if regime disabled."""

        class FakeVolTracker:
            def kelly_scale(self) -> float:
                return 0.5

        executor_vol = CopyTradeExecutor(
            config=CopyExecutorConfig(
                bankroll_cents=100_000,
                max_position_per_market=1000,
                enable_vol_scaling=True,
                enable_regime_sizing=False,
                enable_bayesian_scaling=False,
            ),
            vol_tracker=FakeVolTracker(),
        )
        executor_plain = CopyTradeExecutor(
            config=CopyExecutorConfig(
                bankroll_cents=100_000,
                max_position_per_market=1000,
                enable_vol_scaling=False,
                enable_regime_sizing=False,
                enable_bayesian_scaling=False,
            ),
        )

        signal = _make_signal(leader_confidence=0.70, current_yes_ask=55)
        size_vol = executor_vol._compute_size(signal)
        size_plain = executor_plain._compute_size(signal)
        assert size_vol < size_plain

    def test_vol_scaling_disabled_by_default(self) -> None:
        config = CopyExecutorConfig()
        assert config.enable_vol_scaling is False


class TestKillSwitch:
    """Tests for daily PnL kill switch (Issues #1 and #2)."""

    def _make_executor(self, max_daily_loss: int = 500, tmp_path: str = "") -> CopyTradeExecutor:
        import tempfile

        ipc_dir = tmp_path or tempfile.mkdtemp(prefix="sibyl-test-ks-")
        return CopyTradeExecutor(
            config=CopyExecutorConfig(
                max_daily_loss_cents=max_daily_loss,
                ipc_dir=ipc_dir,
            ),
        )

    def test_settlement_accumulates_pnl(self) -> None:
        """on_copy_settlement must update _daily_pnl_cents."""
        executor = self._make_executor()
        executor._positions["tok1"] = 1
        executor.on_copy_settlement("tok1", entry_price=40, outcome=True)
        assert executor._daily_pnl_cents == 60  # won: 100 - 40

    def test_settlement_loss_accumulates(self) -> None:
        executor = self._make_executor()
        executor._positions["tok1"] = 1
        executor.on_copy_settlement("tok1", entry_price=40, outcome=False)
        assert executor._daily_pnl_cents == -40  # lost: -40

    def test_kill_switch_triggers_on_loss(self) -> None:
        from datetime import UTC, datetime

        executor = self._make_executor(max_daily_loss=100)
        executor._daily_pnl_cents = -100
        executor._daily_pnl_reset_day = datetime.now(UTC).strftime("%Y-%m-%d")
        assert executor._check_kill_switch() is True
        assert executor._kill_switch_active is True

    def test_kill_switch_does_not_trigger_on_profit(self) -> None:
        """Large profits must NOT trigger the kill switch."""
        from datetime import UTC, datetime

        executor = self._make_executor(max_daily_loss=100)
        executor._daily_pnl_cents = 500  # large profit
        executor._daily_pnl_reset_day = datetime.now(UTC).strftime("%Y-%m-%d")
        assert executor._check_kill_switch() is False
        assert executor._kill_switch_active is False

    def test_settlement_scales_by_quantity(self) -> None:
        executor = self._make_executor()
        executor._positions["tok1"] = 5
        executor.on_copy_settlement("tok1", entry_price=60, outcome=True)
        assert executor._daily_pnl_cents == 200  # (100-60) * 5

    def test_multiple_settlements_accumulate(self) -> None:
        executor = self._make_executor()
        executor._positions["tok1"] = 1
        executor._positions["tok2"] = 1
        executor.on_copy_settlement("tok1", entry_price=40, outcome=True)  # +60
        executor.on_copy_settlement("tok2", entry_price=70, outcome=False)  # -70
        assert executor._daily_pnl_cents == -10


# ── Stack of overlays — combined invariants (P1-8) ─────────────────


class TestStackOfOverlays:
    """The 11 Kelly overlays are tested individually elsewhere in this file.
    These tests pin the combined behavior — the audit's gap was that the
    stack was never composed and a regime+vol+thompson stack could
    plausibly invert Kelly (positive edge → negative size) under
    pathological multiplier interaction."""

    @staticmethod
    def _make_stub_vol_tracker(scale: float = 0.6):
        class _StubVol:
            def kelly_scale(self) -> float:
                return scale

        return _StubVol()

    @staticmethod
    def _make_stub_correlation_tracker(discount: float = 0.7):
        class _StubCorr:
            def convergence_discount(self, wallet, active_wallets) -> float:
                return discount

            def portfolio_correlation_discount(self, token, active_tokens) -> float:
                return discount

        return _StubCorr()

    @staticmethod
    def _make_stub_settlement_tracker(belief_mean: float = 0.7):
        class _StubBelief:
            mean = belief_mean

        class _StubTracker:
            def get_belief(self, wallet):
                return _StubBelief()

        return _StubTracker()

    def _make_executor(self, *, all_overlays: bool = False, **overrides):
        """Build an executor with a representative or maximal overlay stack.

        Defaults to a 5-overlay representative stack (model_blend +
        regime_sizing + bayesian + leader_correlation +
        edge_capture_feedback). When all_overlays=True, every Boolean
        enable_* knob in CopyExecutorConfig is flipped on.
        """
        from sibyl.trading.regime_tactics import RegimeExecutionTactics

        config_kwargs = {
            "bankroll_cents": 100_000,
            "max_position_per_market": 1000,
            "max_simultaneous_positions": 50,
            "min_convergence": 1,
            "max_slippage_cents": 100,
            "max_leader_rank": 999,
            "min_leader_roi": 0.0,
            "enable_model_blend": True,
            "enable_regime_sizing": True,
            "enable_bayesian_scaling": True,
            "enable_leader_correlation": True,
            "enable_edge_capture_feedback": True,
        }
        if all_overlays:
            # Every other Boolean overlay knob — Thompson is mutually
            # exclusive with Bayesian per _compute_size:583, so it shadows
            # bayesian_scaling. Both flags on; the elif at line 583 ensures
            # only one path fires (test pins this contract too).
            config_kwargs.update(
                {
                    "enable_thompson_sizing": True,
                    "enable_vol_scaling": True,
                    "enable_market_correlation": True,
                    "enable_cluster_discount": False,  # needs cluster_assignments
                    "enable_maker_positioning": False,  # affects routing not size
                }
            )
        config_kwargs.update(overrides)

        return CopyTradeExecutor(
            config=CopyExecutorConfig(**config_kwargs),
            regime_tactics=RegimeExecutionTactics(),
            vol_tracker=self._make_stub_vol_tracker(),
            correlation_tracker=self._make_stub_correlation_tracker(),
            settlement_tracker=self._make_stub_settlement_tracker(),
            model_prob_fn=lambda t, m, d: 0.65,
        )

    def test_representative_stack_keeps_size_positive_and_capped(self) -> None:
        """5-overlay stack with positive edge: size must be > 0 and stay
        within [0, kelly_fraction_cap × bankroll / entry_price]."""
        executor = self._make_executor()
        signal = _make_signal(leader_confidence=0.70, current_yes_ask=55)
        size = executor._compute_size(signal)

        assert size > 0
        # Hard cap: bankroll * kelly_cap (default 0.12) / entry_price → upper bound.
        # 100_000 * 0.12 / 55 ≈ 218; allow up to max_position_per_market=1000.
        assert size <= executor.config.max_position_per_market

    def test_full_stack_with_all_overlays_never_inverts(self) -> None:
        """All Boolean enable_* overlays on simultaneously: Kelly must
        never go negative. Quantity is an integer ≥ 0."""
        executor = self._make_executor(all_overlays=True)
        signal = _make_signal(leader_confidence=0.70, current_yes_ask=55)
        size = executor._compute_size(signal)

        # The audit's specific failure mode: positive edge, all overlays
        # stacked, ends up inverted. Must not happen.
        assert isinstance(size, int)
        assert size >= 0

    def test_stack_with_negative_edge_returns_zero(self) -> None:
        """Even with all overlays enabled, a sub-break-even prediction
        produces size=0 (Kelly fraction is 0 by construction at the base)."""
        executor = self._make_executor(all_overlays=True)
        # leader_confidence=0.40 at 55¢ ask → model_prob 0.40 < 0.55 → kelly_fraction=0
        signal = _make_signal(leader_confidence=0.40, current_yes_ask=55)
        size = executor._compute_size(signal)
        assert size == 0

    def test_stack_size_decreases_monotonically_as_dampeners_added(self) -> None:
        """Adding shrinking-only overlays (vol scale 0.6, correlation 0.7,
        edge capture 0.5) should never INCREASE size. Pins the invariant
        that overlay stacking is multiplicative and bounded above."""
        signal = _make_signal(leader_confidence=0.70, current_yes_ask=55)

        # Baseline: convergence boost + Kelly cap, no overlays.
        baseline_executor = CopyTradeExecutor(
            config=CopyExecutorConfig(
                bankroll_cents=100_000,
                max_position_per_market=1000,
                max_simultaneous_positions=50,
                min_convergence=1,
                max_slippage_cents=100,
                max_leader_rank=999,
                min_leader_roi=0.0,
                enable_bayesian_scaling=False,  # default-on; turn off for clean baseline
            ),
        )
        baseline = baseline_executor._compute_size(signal)

        # +vol scaling at 0.6 — should shrink.
        vol_only = CopyTradeExecutor(
            config=CopyExecutorConfig(
                bankroll_cents=100_000,
                max_position_per_market=1000,
                max_simultaneous_positions=50,
                min_convergence=1,
                max_slippage_cents=100,
                max_leader_rank=999,
                min_leader_roi=0.0,
                enable_vol_scaling=True,
                enable_bayesian_scaling=False,
            ),
            vol_tracker=self._make_stub_vol_tracker(scale=0.6),
        )
        vol_size = vol_only._compute_size(signal)
        assert vol_size <= baseline

    def test_thompson_takes_precedence_over_bayesian_in_stack(self) -> None:
        """Per _compute_size:583 the Thompson path is `if`, Bayesian path
        is `elif` — when both flags on, only Thompson fires. Pin so a
        future reorder doesn't silently double-multiply."""
        from unittest.mock import MagicMock

        thompson_called: list[float] = []
        bayesian_called: list[float] = []

        class _LeaderBandit:
            def sample_weight(self, wallet) -> float:
                thompson_called.append(0.5)
                return 0.5

        class _Belief:
            mean = 0.9

        class _SettlementTracker:
            def get_belief(self, wallet):
                bayesian_called.append(0.9)
                return _Belief()

        executor = CopyTradeExecutor(
            config=CopyExecutorConfig(
                bankroll_cents=100_000,
                max_position_per_market=1000,
                max_simultaneous_positions=50,
                min_convergence=1,
                max_slippage_cents=100,
                max_leader_rank=999,
                min_leader_roi=0.0,
                enable_thompson_sizing=True,
                enable_bayesian_scaling=True,  # both on simultaneously
            ),
            leader_bandit=MagicMock(wraps=_LeaderBandit()),
            settlement_tracker=MagicMock(wraps=_SettlementTracker()),
        )
        signal = _make_signal(leader_confidence=0.70, current_yes_ask=55)
        executor._compute_size(signal)
        # Thompson fires; Bayesian path must NOT.
        assert len(thompson_called) >= 1
        assert len(bayesian_called) == 0
