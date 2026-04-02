"""Tests for WalletProfiler — max_consecutive, profile computation, persistence."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from sibyl.execution.wallet_profiler import (
    WalletProfile,
    WalletProfileConfig,
    WalletProfiler,
    _max_consecutive,
)


# ── _max_consecutive helper ──────────────────────────────────────────


class TestMaxConsecutive:
    def test_all_wins(self) -> None:
        assert _max_consecutive([1, 1, 1, 1], 1) == 4

    def test_all_losses(self) -> None:
        assert _max_consecutive([0, 0, 0], 0) == 3

    def test_mixed(self) -> None:
        assert _max_consecutive([1, 1, 0, 1, 1, 1], 1) == 3

    def test_empty(self) -> None:
        assert _max_consecutive([], 1) == 0


# ── _compute_profile ─────────────────────────────────────────────────


def _make_trade(
    token_id: str = "tok1",
    side: str = "BUY",
    price: float = 0.50,
    size: float = 100.0,
    market_slug: str = "market-a",
    ts: datetime | None = None,
) -> dict:
    if ts is None:
        ts = datetime.now(UTC)
    return {
        "timestamp": ts.isoformat(),
        "asset": token_id,
        "side": side,
        "price": price,
        "size": size,
        "market_slug": market_slug,
    }


class TestComputeProfile:
    def test_empty_trades_returns_none(self) -> None:
        config = WalletProfileConfig(incremental=False)
        profiler = WalletProfiler.__new__(WalletProfiler)
        profiler.config = config
        result = profiler._compute_profile("0xabc", [])
        assert result is None

    def test_basic_profile(self) -> None:
        """10 trades (5 buys + 5 sells for same token) produce valid metrics."""
        config = WalletProfileConfig(incremental=False)
        profiler = WalletProfiler.__new__(WalletProfiler)
        profiler.config = config

        base = datetime(2024, 1, 1, tzinfo=UTC)
        trades: list[dict] = []
        # 5 buys at price 0.40
        for i in range(5):
            trades.append(
                _make_trade(
                    token_id="tok1",
                    side="BUY",
                    price=0.40,
                    size=100.0,
                    ts=base + timedelta(hours=i),
                )
            )
        # 5 sells at price 0.60 (profitable)
        for i in range(5):
            trades.append(
                _make_trade(
                    token_id="tok1",
                    side="SELL",
                    price=0.60,
                    size=100.0,
                    ts=base + timedelta(hours=24 + i),
                )
            )

        profile = profiler._compute_profile("0xabc", trades)
        assert profile is not None
        assert profile.total_trades == 10
        assert profile.win_rate == 1.0  # all 5 pairs profitable
        assert profile.avg_trade_size_usd > 0

    def test_holding_period(self) -> None:
        """Buys at t=0, sells at t=24h → avg_holding ~24.0 hours."""
        config = WalletProfileConfig(incremental=False)
        profiler = WalletProfiler.__new__(WalletProfiler)
        profiler.config = config

        base = datetime(2024, 1, 1, tzinfo=UTC)
        trades = [
            _make_trade(token_id="tok1", side="BUY", price=0.40, ts=base),
            _make_trade(
                token_id="tok1",
                side="SELL",
                price=0.60,
                ts=base + timedelta(hours=24),
            ),
        ]

        profile = profiler._compute_profile("0xabc", trades)
        assert profile is not None
        assert abs(profile.avg_holding_period_hours - 24.0) < 0.1

    def test_domain_concentration_single_market(self) -> None:
        """All trades in one market → HHI = 1.0."""
        config = WalletProfileConfig(incremental=False)
        profiler = WalletProfiler.__new__(WalletProfiler)
        profiler.config = config

        base = datetime(2024, 1, 1, tzinfo=UTC)
        trades = [
            _make_trade(market_slug="single-market", ts=base + timedelta(hours=i))
            for i in range(4)
        ]

        profile = profiler._compute_profile("0xabc", trades)
        assert profile is not None
        assert abs(profile.domain_concentration - 1.0) < 0.01

    def test_domain_concentration_even(self) -> None:
        """Trades split evenly across 4 markets → HHI = 0.25."""
        config = WalletProfileConfig(incremental=False)
        profiler = WalletProfiler.__new__(WalletProfiler)
        profiler.config = config

        base = datetime(2024, 1, 1, tzinfo=UTC)
        markets = ["market-a", "market-b", "market-c", "market-d"]
        trades = [
            _make_trade(market_slug=markets[i % 4], ts=base + timedelta(hours=i))
            for i in range(8)
        ]

        profile = profiler._compute_profile("0xabc", trades)
        assert profile is not None
        assert abs(profile.domain_concentration - 0.25) < 0.01

    def test_edge_consistency(self) -> None:
        """40 trades with alternating W/L → high consistency (low std)."""
        config = WalletProfileConfig(incremental=False)
        profiler = WalletProfiler.__new__(WalletProfiler)
        profiler.config = config

        base = datetime(2024, 1, 1, tzinfo=UTC)
        trades: list[dict] = []
        # 40 paired trades: alternating W/L
        for i in range(40):
            token = f"tok{i}"
            buy_price = 0.40
            # Alternate: even → profitable sell at 0.60, odd → loss sell at 0.30
            sell_price = 0.60 if i % 2 == 0 else 0.30
            trades.append(
                _make_trade(
                    token_id=token,
                    side="BUY",
                    price=buy_price,
                    ts=base + timedelta(hours=i * 2),
                )
            )
            trades.append(
                _make_trade(
                    token_id=token,
                    side="SELL",
                    price=sell_price,
                    ts=base + timedelta(hours=i * 2 + 1),
                )
            )

        profile = profiler._compute_profile("0xabc", trades)
        assert profile is not None
        # With alternating W/L, every rolling 20-trade window has ~10W/10L
        # so the std across windows should be very low
        assert profile.edge_consistency < 0.1


# ── Profile persistence ──────────────────────────────────────────────


class TestProfilePersistence:
    def test_save_and_load_roundtrip(self, tmp_path: Path) -> None:
        config = WalletProfileConfig(
            data_path=tmp_path / "profiles.parquet",
            incremental=False,
        )
        profiler = WalletProfiler.__new__(WalletProfiler)
        profiler.config = config

        profiles = {
            "0xabc": WalletProfile(
                wallet="0xabc",
                total_trades=100,
                win_rate=0.6,
                avg_holding_period_hours=48.0,
                trade_frequency_per_day=5.0,
                avg_trade_size_usd=500.0,
                domain_concentration=0.3,
                top_domains=["crypto", "politics"],
                max_consecutive_wins=5,
                max_consecutive_losses=3,
                edge_consistency=0.1,
                first_trade_ts="2024-01-01T00:00:00",
                last_trade_ts="2024-06-01T00:00:00",
                profiled_at="2024-06-02T00:00:00",
            ),
            "0xdef": WalletProfile(
                wallet="0xdef",
                total_trades=50,
                win_rate=0.45,
                avg_holding_period_hours=12.0,
                trade_frequency_per_day=2.0,
                avg_trade_size_usd=200.0,
                domain_concentration=0.5,
                top_domains=["politics"],
                max_consecutive_wins=3,
                max_consecutive_losses=4,
                edge_consistency=0.2,
                first_trade_ts="2024-02-01T00:00:00",
                last_trade_ts="2024-05-01T00:00:00",
                profiled_at="2024-06-02T00:00:00",
            ),
        }

        profiler.save(profiles)
        loaded = profiler.load()

        assert len(loaded) == 2
        assert "0xabc" in loaded
        assert "0xdef" in loaded
        assert loaded["0xabc"].win_rate == pytest.approx(0.6)
        assert loaded["0xabc"].total_trades == 100
        assert loaded["0xabc"].top_domains == ["crypto", "politics"]
        assert loaded["0xdef"].win_rate == pytest.approx(0.45)

    def test_load_nonexistent_returns_empty(self, tmp_path: Path) -> None:
        config = WalletProfileConfig(
            data_path=tmp_path / "no_such_file.parquet",
            incremental=False,
        )
        profiler = WalletProfiler.__new__(WalletProfiler)
        profiler.config = config

        loaded = profiler.load()
        assert loaded == {}
