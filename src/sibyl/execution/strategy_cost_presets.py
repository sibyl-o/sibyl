"""Realistic transaction-cost presets per strategy (Track C.3).

Replaces the one-size-fits-all ``paper_spread_cents = 2`` default that
assumed Kalshi-like prediction-market prices. Each active strategy has
a different microstructure reality; backtests and paper attribution
should use the right one.

Numbers sourced from:
- **Crypto spot/perp (Kraken, Bybit)**: 3 bps taker fee each side, minimal
  queue-jump slippage on BTC/ETH/SOL (deep books).
- **SPX options (IBKR)**: 0.5% mid-spread on 30-DTE 10-delta puts (SPX
  is the most liquid options market, but the 10-delta tail is wider
  than ATM).
- **SPY options (Alpaca paper)**: 1.5% mid-spread — retail paper path,
  wider than SPX.
- **US large-cap equity (Alpaca/Public.com)**: 1 bp + PFOF drag
  (effective 2-3 bps round-trip) on S&P 500 names.
- **Prediction markets (Kalshi)**: 1¢ slippage + 1¢ exchange fee
  (existing default — preserved).

These presets are reference values, not rules. Backtest scripts should
use them; live execution tracks realized slippage via the
TransactionCostAnalyzer.
"""

from __future__ import annotations

from typing import Literal

from sibyl.execution.trade_executor import CostModel

StrategyKey = Literal[
    "crypto_spot",
    "crypto_perp",
    "spx_option",
    "spy_option",
    "us_equity",
    "prediction_market",
    "roth_fidelity_option",
]


def cost_model_for(strategy: StrategyKey, *, price_cents: int | None = None) -> CostModel:
    """Return a calibrated CostModel for the named strategy.

    For percentage-based strategies (crypto bps, SPX mid-spread), the
    slippage_cents is computed from an expected price point. Callers
    that know the working price pass it via ``price_cents`` to get a
    tighter estimate; absent that, the defaults below assume typical
    values ($50k BTC, $520 SPY strike, $150 equity).
    """
    if strategy == "crypto_spot":
        # 3 bps on a typical BTC spot price $50k → ~$15 slippage.
        # Stored as cents on a price-in-cents basis.
        ref_cents = price_cents or 5_000_000
        return CostModel(
            slippage_cents=max(1, int(ref_cents * 0.0003)),
            exchange_fee_cents=0,
            exchange_fee_pct=0.0026,  # Kraken maker/taker avg
        )
    if strategy == "crypto_perp":
        ref_cents = price_cents or 5_000_000
        return CostModel(
            slippage_cents=max(1, int(ref_cents * 0.0003)),
            exchange_fee_cents=0,
            exchange_fee_pct=0.00055,  # Bybit linear perp taker
        )
    if strategy == "spx_option":
        # 0.5% mid-spread on a 10-delta put; ref price $2.00 = 200 cents.
        ref_cents = price_cents or 200
        return CostModel(
            slippage_cents=max(1, int(ref_cents * 0.005)),
            exchange_fee_cents=65,  # IBKR ~$0.65/contract
            exchange_fee_pct=0.0,
        )
    if strategy == "spy_option":
        # 1.5% mid-spread on retail paper; ref price $2.00.
        ref_cents = price_cents or 200
        return CostModel(
            slippage_cents=max(1, int(ref_cents * 0.015)),
            exchange_fee_cents=0,  # Alpaca paper: no option commission
            exchange_fee_pct=0.0,
        )
    if strategy == "us_equity":
        # 1 bp + PFOF drag on S&P 500 names; ref $150.
        ref_cents = price_cents or 15_000
        return CostModel(
            slippage_cents=max(1, int(ref_cents * 0.0001)),
            exchange_fee_cents=0,  # commission-free
            exchange_fee_pct=0.0,
        )
    if strategy == "prediction_market":
        return CostModel(
            slippage_cents=1,
            exchange_fee_cents=1,
            exchange_fee_pct=0.0,
        )
    if strategy == "roth_fidelity_option":
        # Fidelity Roth IRA options: $0.65/contract + ~1% mid-spread on
        # retail quotes (Fidelity routes to best venue, slightly better
        # than Alpaca paper but worse than IBKR SMART). Good approximation
        # for the operator's planned Roth IRA put-write destination.
        ref_cents = price_cents or 200
        return CostModel(
            slippage_cents=max(1, int(ref_cents * 0.010)),
            exchange_fee_cents=65,
            exchange_fee_pct=0.0,
        )
    raise ValueError(f"unknown strategy key: {strategy}")
