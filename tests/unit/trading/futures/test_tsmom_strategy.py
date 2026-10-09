"""Tests for TSMOMStrategy — Time-Series Momentum signal generation.

Verifies:

1. No fetcher / insufficient series → empty signal list (graceful skip).
2. Strong uptrend → long signal with positive size and BUY side.
3. Strong downtrend → short signal with SELL side.
4. Below-magnitude signal → no signal (don't trade noise).
5. Already at target position → no signal (don't churn).
6. Position sign flip → emits a delta signal of magnitude 2x position.
7. Vol-targeted sizing scales with vol_target_leverage from the tracker.
8. Multi-family pass: signals emit per family, independent of each other.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta
from unittest.mock import MagicMock

from sibyl.markets.base import Position, Side
from sibyl.markets.continuous_series import ContinuousPoint
from sibyl.trading.futures.tsmom_strategy import TSMOMConfig, TSMOMStrategy

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _flat_series(price: int = 528_000, n: int = 260) -> list[ContinuousPoint]:
    """No trend — used as the baseline."""
    base = date(2025, 1, 1)
    return [
        ContinuousPoint(
            observation_date=base + timedelta(days=i),
            adjusted_settle_cents=price,
            raw_settle_cents=price,
            front_month="M26",
        )
        for i in range(n)
    ]


def _uptrending_series(
    start: int = 500_000,
    end: int = 600_000,
    n: int = 260,
) -> list[ContinuousPoint]:
    """Linear rise from start to end over n observations — ~+20% return."""
    base = date(2025, 1, 1)
    pts = []
    for i in range(n):
        price = start + (end - start) * i // (n - 1)
        pts.append(
            ContinuousPoint(
                observation_date=base + timedelta(days=i),
                adjusted_settle_cents=price,
                raw_settle_cents=price,
                front_month="M26",
            )
        )
    return pts


def _downtrending_series(
    start: int = 600_000,
    end: int = 500_000,
    n: int = 260,
) -> list[ContinuousPoint]:
    base = date(2025, 1, 1)
    pts = []
    for i in range(n):
        price = start + (end - start) * i // (n - 1)
        pts.append(
            ContinuousPoint(
                observation_date=base + timedelta(days=i),
                adjusted_settle_cents=price,
                raw_settle_cents=price,
                front_month="M26",
            )
        )
    return pts


def _make_strategy(
    fetcher=None,
    config_overrides: dict | None = None,
    vol_tracker=None,
    clock=None,
) -> TSMOMStrategy:
    config_kwargs = dict(
        enabled_roots=("ES",),
        base_capital_cents=10_000_000,
        max_contracts_per_family=10,
    )
    if config_overrides:
        config_kwargs.update(config_overrides)
    config = TSMOMConfig(**config_kwargs)
    return TSMOMStrategy(
        config=config,
        series_fetcher=fetcher,
        vol_tracker=vol_tracker,
        clock=clock,
    )


# ---------------------------------------------------------------------------
# Skip semantics
# ---------------------------------------------------------------------------


def test_no_fetcher_returns_empty() -> None:
    strat = _make_strategy(fetcher=None)
    signals = strat.generate_signals(positions=[], equity_cents=100_000_000)
    assert signals == []


def test_short_series_returns_empty() -> None:
    """Series shorter than lookback returns no signal."""
    strat = _make_strategy(fetcher=lambda root: _flat_series(n=10))
    assert strat.generate_signals(positions=[], equity_cents=100_000_000) == []


def test_below_magnitude_threshold_returns_empty() -> None:
    """Flat series → 0% return → no signal (below 2% threshold)."""
    strat = _make_strategy(fetcher=lambda root: _flat_series())
    assert strat.generate_signals(positions=[]) == []


# ---------------------------------------------------------------------------
# Signal direction
# ---------------------------------------------------------------------------


def test_uptrend_emits_long_signal() -> None:
    strat = _make_strategy(fetcher=lambda root: _uptrending_series())
    signals = strat.generate_signals(positions=[], equity_cents=100_000_000)
    assert len(signals) == 1
    sig = signals[0]
    assert sig.side == Side.BUY
    assert sig.quantity > 0
    assert sig.contract_id.startswith("ES")
    assert sig.metadata["tsmom_return"] > 0


def test_downtrend_emits_short_signal() -> None:
    strat = _make_strategy(fetcher=lambda root: _downtrending_series())
    signals = strat.generate_signals(positions=[], equity_cents=100_000_000)
    assert len(signals) == 1
    sig = signals[0]
    assert sig.side == Side.SELL
    assert sig.quantity > 0
    assert sig.metadata["tsmom_return"] < 0


# ---------------------------------------------------------------------------
# Position alignment
# ---------------------------------------------------------------------------


def test_already_at_target_no_signal() -> None:
    """If existing long matches the target quantity, emit nothing."""
    strat = _make_strategy(
        fetcher=lambda root: _uptrending_series(),
        config_overrides={"max_contracts_per_family": 1},
    )
    # Generate once with empty positions to learn the target qty
    initial_signals = strat.generate_signals(positions=[], equity_cents=100_000_000)
    assert len(initial_signals) == 1
    target_qty = initial_signals[0].quantity

    # Now feed a position matching that target
    held = Position(
        contract_id=initial_signals[0].contract_id,
        side=Side.BUY,
        quantity=target_qty,
        avg_entry_cents=599_000,
        multiplier=50,
    )
    follow_up = strat.generate_signals(positions=[held], equity_cents=100_000_000)
    assert follow_up == []


def test_position_sign_flip_emits_full_delta() -> None:
    """Held SHORT 1, signal says go LONG 2 → delta should be +3."""
    # ESM26's last trading day is 2026-06-19: date the cycle while it is still live
    # (after it, an expired month is not netted; test_tsmom_expired_months.py).
    strat = _make_strategy(
        fetcher=lambda root: _uptrending_series(),
        config_overrides={"max_contracts_per_family": 2},
        clock=lambda: datetime(2026, 6, 1, 16, 0, tzinfo=UTC),
    )
    held_short = Position(
        contract_id="ESM26",
        side=Side.SELL,
        quantity=1,
        avg_entry_cents=590_000,
        multiplier=50,
    )
    signals = strat.generate_signals(positions=[held_short], equity_cents=100_000_000)
    assert len(signals) == 1
    sig = signals[0]
    assert sig.side == Side.BUY
    # Target is +2 long, current is -1 → delta = +3
    assert sig.quantity == 3


# ---------------------------------------------------------------------------
# Vol-targeted sizing
# ---------------------------------------------------------------------------


def test_vol_target_leverage_scales_quantity() -> None:
    """Lower leverage from the vol tracker → smaller target quantity."""
    cheap_vol_tracker = MagicMock()
    cheap_vol_tracker.vol_target_leverage.return_value = 0.5

    expensive_vol_tracker = MagicMock()
    expensive_vol_tracker.vol_target_leverage.return_value = 2.0

    strat_low = _make_strategy(
        fetcher=lambda root: _uptrending_series(),
        vol_tracker=cheap_vol_tracker,
    )
    strat_high = _make_strategy(
        fetcher=lambda root: _uptrending_series(),
        vol_tracker=expensive_vol_tracker,
    )
    sig_low = strat_low.generate_signals(positions=[], equity_cents=100_000_000)[0]
    sig_high = strat_high.generate_signals(positions=[], equity_cents=100_000_000)[0]
    assert sig_high.quantity > sig_low.quantity


# ---------------------------------------------------------------------------
# Multi-family pass
# ---------------------------------------------------------------------------


def test_multi_family_emits_independent_signals() -> None:
    def _fetch(root: str) -> list[ContinuousPoint] | None:
        # ES uptrend at index-typical prices; ZN downtrend at Treasury-typical
        # prices (~$110). Different price scales × different multipliers ×
        # same equity produces sensible target quantities for both families.
        if root == "ES":
            return _uptrending_series()
        if root == "ZN":
            return _downtrending_series(start=11_500, end=11_000)
        return None

    config_overrides = {"enabled_roots": ("ES", "ZN"), "max_contracts_per_family": 5}
    strat = _make_strategy(fetcher=_fetch, config_overrides=config_overrides)
    signals = strat.generate_signals(positions=[], equity_cents=200_000_000)

    by_root = {sig.contract_id[:2]: sig for sig in signals}
    assert "ES" in by_root
    assert "ZN" in by_root
    assert by_root["ES"].side == Side.BUY
    assert by_root["ZN"].side == Side.SELL


# ---------------------------------------------------------------------------
# Cycle-driven LiveTrader integration hook
# ---------------------------------------------------------------------------


def test_generate_cycle_signals_delegates_to_generate_signals() -> None:
    """LiveTrader's per-cycle hook routes to the same TSMOM rebalance logic."""
    strat = _make_strategy(fetcher=lambda root: _uptrending_series())
    cycle_out = asyncio.run(strat.generate_cycle_signals(positions=[], equity_cents=100_000_000))
    sync_out = strat.generate_signals(positions=[], equity_cents=100_000_000)
    assert len(cycle_out) == len(sync_out) == 1
    assert cycle_out[0].side == sync_out[0].side == Side.BUY
    assert cycle_out[0].contract_id == sync_out[0].contract_id


def test_generate_cycle_signals_handles_none_positions() -> None:
    """LiveTrader may pass positions=None when get_positions() fails."""
    strat = _make_strategy(fetcher=lambda root: _uptrending_series())
    out = asyncio.run(strat.generate_cycle_signals(positions=None, equity_cents=100_000_000))
    assert len(out) == 1
    assert out[0].side == Side.BUY


def test_generate_cycle_signals_empty_on_no_fetcher() -> None:
    """Boot-smoke mode (no series_fetcher) — cycle hook returns [] cleanly."""
    strat = _make_strategy(fetcher=None)
    out = asyncio.run(strat.generate_cycle_signals(positions=[], equity_cents=100_000_000))
    assert out == []
