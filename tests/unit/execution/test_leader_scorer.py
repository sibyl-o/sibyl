"""Tests for LeaderScorer — rolling performance, domain affinity, composite scoring."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from sibyl.execution.leader_scorer import (
    LeaderScorer,
    LeaderTradeRecord,
)


def _make_record(
    wallet: str = "0xabc",
    token_id: str = "tok1",
    domain: str = "crypto",
    side: str = "BUY",
    entry_price_cents: int = 50,
    days_ago: int = 5,
    outcome: bool | None = None,
    pnl_cents: int | None = None,
) -> LeaderTradeRecord:
    return LeaderTradeRecord(
        wallet=wallet,
        trade_id=f"trade_{token_id}_{days_ago}",
        token_id=token_id,
        domain=domain,
        side=side,
        entry_price_cents=entry_price_cents,
        entry_time=datetime.now(UTC) - timedelta(days=days_ago),
        outcome=outcome,
        pnl_cents=pnl_cents,
    )


@pytest.fixture
def scorer(tmp_path: Path) -> LeaderScorer:
    return LeaderScorer(data_path=tmp_path / "test_trades.parquet")


# ── Record management ─────────────────────────────────────────────


class TestRecordManagement:
    def test_record_trade(self, scorer: LeaderScorer) -> None:
        scorer.record_trade(_make_record())
        assert scorer.total_records == 1

    def test_wallets_tracked(self, scorer: LeaderScorer) -> None:
        scorer.record_trade(_make_record(wallet="0x1"))
        scorer.record_trade(_make_record(wallet="0x2"))
        assert scorer.wallets_tracked == 2

    def test_save_and_reload(self, tmp_path: Path) -> None:
        path = tmp_path / "test_trades.parquet"
        scorer = LeaderScorer(data_path=path)
        scorer.record_trade(_make_record(outcome=True, pnl_cents=50))
        scorer.record_trade(_make_record(token_id="tok2", outcome=False, pnl_cents=-40))
        scorer.save()

        # Reload
        scorer2 = LeaderScorer(data_path=path)
        assert scorer2.total_records == 2


# ── Settlement updates ─────────────────────────────────────────────


class TestSettlementUpdates:
    def test_update_buy_win(self, scorer: LeaderScorer) -> None:
        scorer.record_trade(_make_record(entry_price_cents=40))
        updated = scorer.update_from_settlement("tok1", outcome=True)
        assert updated == 1
        assert scorer._records[0].outcome is True
        assert scorer._records[0].pnl_cents == 60  # 100 - 40

    def test_update_buy_loss(self, scorer: LeaderScorer) -> None:
        scorer.record_trade(_make_record(entry_price_cents=40))
        updated = scorer.update_from_settlement("tok1", outcome=False)
        assert updated == 1
        assert scorer._records[0].pnl_cents == -40

    def test_update_sell_win(self, scorer: LeaderScorer) -> None:
        scorer.record_trade(_make_record(side="SELL", entry_price_cents=60))
        updated = scorer.update_from_settlement("tok1", outcome=False)
        assert updated == 1
        assert scorer._records[0].pnl_cents == 60  # entry_price

    def test_update_sell_loss(self, scorer: LeaderScorer) -> None:
        scorer.record_trade(_make_record(side="SELL", entry_price_cents=60))
        updated = scorer.update_from_settlement("tok1", outcome=True)
        assert updated == 1
        assert scorer._records[0].pnl_cents == -40  # -(100 - 60)

    def test_no_double_update(self, scorer: LeaderScorer) -> None:
        scorer.record_trade(_make_record())
        scorer.update_from_settlement("tok1", outcome=True)
        updated = scorer.update_from_settlement("tok1", outcome=True)
        assert updated == 0  # already settled

    def test_update_unrelated(self, scorer: LeaderScorer) -> None:
        scorer.record_trade(_make_record(token_id="tok1"))
        updated = scorer.update_from_settlement("tok_other", outcome=True)
        assert updated == 0


# ── Win rate ───────────────────────────────────────────────────────


class TestWinRate:
    def test_all_wins(self, scorer: LeaderScorer) -> None:
        for i in range(5):
            scorer.record_trade(
                _make_record(token_id=f"t{i}", outcome=True, pnl_cents=50, days_ago=i + 1)
            )
        quality = scorer.score("0xabc")
        assert quality.win_rate_30d == 1.0

    def test_all_losses(self, scorer: LeaderScorer) -> None:
        for i in range(5):
            scorer.record_trade(
                _make_record(token_id=f"t{i}", outcome=False, pnl_cents=-50, days_ago=i + 1)
            )
        quality = scorer.score("0xabc")
        assert quality.win_rate_30d == 0.0

    def test_mixed_results(self, scorer: LeaderScorer) -> None:
        # 3 wins, 2 losses
        for i in range(3):
            scorer.record_trade(
                _make_record(token_id=f"w{i}", outcome=True, pnl_cents=50, days_ago=i + 1)
            )
        for i in range(2):
            scorer.record_trade(
                _make_record(token_id=f"l{i}", outcome=False, pnl_cents=-50, days_ago=i + 1)
            )
        quality = scorer.score("0xabc")
        assert abs(quality.win_rate_30d - 0.6) < 0.01

    def test_no_settled_trades_default(self, scorer: LeaderScorer) -> None:
        scorer.record_trade(_make_record())  # no outcome
        quality = scorer.score("0xabc")
        assert quality.win_rate_30d == 0.5  # prior

    def test_90d_vs_30d_window(self, scorer: LeaderScorer) -> None:
        # Old trade (45 days ago) — only in 90d window
        scorer.record_trade(_make_record(token_id="old", outcome=True, pnl_cents=50, days_ago=45))
        # Recent trade (5 days ago) — in both windows
        scorer.record_trade(_make_record(token_id="new", outcome=False, pnl_cents=-50, days_ago=5))
        quality = scorer.score("0xabc")
        assert quality.win_rate_30d == 0.0  # only the loss
        assert quality.win_rate_90d == 0.5  # 1 win, 1 loss


# ── Domain affinity ────────────────────────────────────────────────


class TestDomainAffinity:
    def test_domain_scores(self, scorer: LeaderScorer) -> None:
        # 2 crypto wins, 1 politics loss
        scorer.record_trade(
            _make_record(token_id="c1", domain="crypto", outcome=True, pnl_cents=50, days_ago=5)
        )
        scorer.record_trade(
            _make_record(token_id="c2", domain="crypto", outcome=True, pnl_cents=50, days_ago=3)
        )
        scorer.record_trade(
            _make_record(token_id="p1", domain="politics", outcome=False, pnl_cents=-50, days_ago=2)
        )
        quality = scorer.score("0xabc")
        assert quality.domain_scores["crypto"] == 1.0
        assert quality.domain_scores["politics"] == 0.0

    def test_domain_affinity_helper(self, scorer: LeaderScorer) -> None:
        scorer.record_trade(
            _make_record(token_id="c1", domain="crypto", outcome=True, pnl_cents=50, days_ago=5)
        )
        assert scorer.domain_affinity("0xabc", "crypto") == 1.0
        assert scorer.domain_affinity("0xabc", "unknown") == 0.5  # no data


# ── Composite score ────────────────────────────────────────────────


class TestCompositeScore:
    def test_composite_range(self, scorer: LeaderScorer) -> None:
        for i in range(10):
            scorer.record_trade(
                _make_record(
                    token_id=f"t{i}",
                    outcome=i % 3 != 0,
                    pnl_cents=50 if i % 3 != 0 else -50,
                    days_ago=i + 1,
                )
            )
        quality = scorer.score("0xabc")
        assert 0.0 <= quality.composite_score <= 1.0

    def test_perfect_leader_high_score(self, scorer: LeaderScorer) -> None:
        for i in range(10):
            scorer.record_trade(
                _make_record(token_id=f"t{i}", outcome=True, pnl_cents=50, days_ago=i + 1)
            )
        quality = scorer.score("0xabc")
        assert quality.composite_score > 0.7

    def test_terrible_leader_low_score(self, scorer: LeaderScorer) -> None:
        for i in range(10):
            scorer.record_trade(
                _make_record(token_id=f"t{i}", outcome=False, pnl_cents=-50, days_ago=i + 1)
            )
        quality = scorer.score("0xabc")
        assert quality.composite_score < 0.5

    def test_score_caching(self, scorer: LeaderScorer) -> None:
        scorer.record_trade(_make_record(outcome=True, pnl_cents=50))
        q1 = scorer.score("0xabc")
        q2 = scorer.score("0xabc")
        assert q1 is q2  # same object — cached

    def test_cache_invalidated_on_record(self, scorer: LeaderScorer) -> None:
        scorer.record_trade(_make_record(token_id="t1", outcome=True, pnl_cents=50))
        q1 = scorer.score("0xabc")
        scorer.record_trade(_make_record(token_id="t2", outcome=False, pnl_cents=-50))
        q2 = scorer.score("0xabc")
        assert q1 is not q2  # recalculated

    def test_cache_invalidated_on_settlement(self, scorer: LeaderScorer) -> None:
        scorer.record_trade(_make_record())
        q1 = scorer.score("0xabc")
        scorer.update_from_settlement("tok1", outcome=True)
        q2 = scorer.score("0xabc")
        assert q1 is not q2


# ── Sharpe ─────────────────────────────────────────────────────────


class TestSharpe:
    def test_insufficient_data(self, scorer: LeaderScorer) -> None:
        scorer.record_trade(_make_record(outcome=True, pnl_cents=50))
        quality = scorer.score("0xabc")
        assert quality.sharpe_30d == 0.0  # < 3 trades

    def test_positive_sharpe(self, scorer: LeaderScorer) -> None:
        # Varied PnL to get nonzero std
        pnls = [60, 40, 70, 30, 55, 45, 65, 35, 50, 80]
        for i, pnl in enumerate(pnls):
            scorer.record_trade(
                _make_record(token_id=f"t{i}", outcome=True, pnl_cents=pnl, days_ago=i + 1)
            )
        quality = scorer.score("0xabc")
        assert quality.sharpe_30d > 0.0


# ── Alpha decay ────────────────────────────────────────────────────


class TestAlphaDecay:
    def test_insufficient_data(self, scorer: LeaderScorer) -> None:
        scorer.record_trade(_make_record(outcome=True, pnl_cents=50))
        quality = scorer.score("0xabc")
        assert quality.alpha_decay_slope == 0.0

    def test_improving_leader(self, scorer: LeaderScorer) -> None:
        # Early losses, recent wins
        for i in range(6):
            outcome = i >= 3  # first 3 lose, last 3 win
            pnl = 50 if outcome else -50
            scorer.record_trade(
                _make_record(token_id=f"t{i}", outcome=outcome, pnl_cents=pnl, days_ago=20 - i * 3)
            )
        quality = scorer.score("0xabc")
        assert quality.alpha_decay_slope > 0  # improving


# ── Max drawdown ───────────────────────────────────────────────────


class TestMaxDrawdown:
    def test_no_drawdown(self, scorer: LeaderScorer) -> None:
        for i in range(5):
            scorer.record_trade(
                _make_record(token_id=f"t{i}", outcome=True, pnl_cents=50, days_ago=i + 1)
            )
        quality = scorer.score("0xabc")
        assert quality.max_drawdown_30d_pct == 0.0

    def test_full_drawdown(self, scorer: LeaderScorer) -> None:
        # Win then lose everything
        scorer.record_trade(_make_record(token_id="w", outcome=True, pnl_cents=100, days_ago=5))
        scorer.record_trade(_make_record(token_id="l", outcome=False, pnl_cents=-100, days_ago=3))
        quality = scorer.score("0xabc")
        assert quality.max_drawdown_30d_pct == 1.0

    def test_no_settled(self, scorer: LeaderScorer) -> None:
        scorer.record_trade(_make_record())
        quality = scorer.score("0xabc")
        assert quality.max_drawdown_30d_pct == 0.0


# ── Unknown wallet ─────────────────────────────────────────────────


class TestUnknownWallet:
    def test_unknown_wallet_defaults(self, scorer: LeaderScorer) -> None:
        quality = scorer.score("0xunknown")
        assert quality.composite_score > 0  # has prior-based defaults
        assert quality.n_trades_30d == 0


# ── Phase 3 GAP 5: Short-term drift detection ───────────────────


class TestShortTermDrift:
    def test_insufficient_outcomes_no_penalty(self, tmp_path: Path) -> None:
        """Fewer than short_term_window outcomes → no penalty."""
        scorer = LeaderScorer(data_path=tmp_path / "trades.parquet", short_term_window=5)
        # 3 settled losses (< 5)
        for i in range(3):
            scorer.record_trade(
                _make_record(token_id=f"t{i}", outcome=False, pnl_cents=-50, days_ago=i + 1)
            )
        scorer.update_from_settlement("t0", outcome=False)  # already settled, skipped
        quality = scorer.score("0xabc")
        # Without penalty, composite is whatever the 0% win rate gives
        # We just verify it runs without crash
        assert quality.composite_score >= 0

    def test_losing_streak_triggers_penalty(self, tmp_path: Path) -> None:
        """5 straight losses → short-term WR = 0 → penalty applies."""
        scorer = LeaderScorer(
            data_path=tmp_path / "trades.parquet",
            short_term_window=5,
            short_term_penalty=0.5,
        )
        # Record 10 wins (good 30d stats) then settle 5 losses
        for i in range(10):
            scorer.record_trade(
                _make_record(token_id=f"w{i}", outcome=True, pnl_cents=50, days_ago=i + 10)
            )
        for i in range(5):
            scorer.record_trade(_make_record(token_id=f"l{i}", outcome=None, days_ago=i + 1))
        # Settle the losses (populates _recent_outcomes)
        for i in range(5):
            scorer.update_from_settlement(f"l{i}", outcome=False)

        quality_drift = scorer.score("0xabc")

        # Compare with scorer without drift penalty
        scorer_no_penalty = LeaderScorer(
            data_path=tmp_path / "trades2.parquet",
            short_term_window=5,
            short_term_penalty=1.0,  # no penalty
        )
        for i in range(10):
            scorer_no_penalty.record_trade(
                _make_record(token_id=f"w{i}", outcome=True, pnl_cents=50, days_ago=i + 10)
            )
        for i in range(5):
            scorer_no_penalty.record_trade(
                _make_record(token_id=f"l{i}", outcome=None, days_ago=i + 1)
            )
        for i in range(5):
            scorer_no_penalty.update_from_settlement(f"l{i}", outcome=False)

        quality_no_penalty = scorer_no_penalty.score("0xabc")
        assert quality_drift.composite_score < quality_no_penalty.composite_score

    def test_winning_streak_no_penalty(self, tmp_path: Path) -> None:
        """5 straight wins → short-term WR = 1.0 → no penalty."""
        scorer = LeaderScorer(
            data_path=tmp_path / "trades.parquet",
            short_term_window=5,
            short_term_penalty=0.5,
        )
        for i in range(5):
            scorer.record_trade(_make_record(token_id=f"w{i}", outcome=None, days_ago=i + 1))
        for i in range(5):
            scorer.update_from_settlement(f"w{i}", outcome=True)

        quality = scorer.score("0xabc")
        assert quality.composite_score > 0.5  # good score, no penalty

    def test_short_term_win_rate_method(self, tmp_path: Path) -> None:
        """Direct test of _short_term_win_rate."""
        scorer = LeaderScorer(data_path=tmp_path / "trades.parquet", short_term_window=3)
        assert scorer._short_term_win_rate("0xabc") is None  # no data

        # Record 3 outcomes: 1 win, 2 losses
        for i in range(3):
            scorer.record_trade(_make_record(token_id=f"t{i}", outcome=None, days_ago=i + 1))
        scorer.update_from_settlement("t0", outcome=True)
        scorer.update_from_settlement("t1", outcome=False)
        scorer.update_from_settlement("t2", outcome=False)

        wr = scorer._short_term_win_rate("0xabc")
        assert wr is not None
        assert abs(wr - 1.0 / 3.0) < 0.01
