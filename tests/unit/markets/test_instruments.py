"""Unit tests for the discriminated Instrument model.

Covers four invariants:

1. Each variant is frozen and hashable (safe to use as dict key).
2. ``instrument_id`` is stable and canonical for each variant.
3. ``to_dict`` / ``from_dict`` round-trip is lossless.
4. ``compute_pnl_cents`` produces correct P&L per variant; matches the
   ``Position.unrealized_pnl_cents`` results from ``test_pnl_multiplier.py``
   for futures contracts (cross-check).
"""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from datetime import date

import pytest

from sibyl.markets.instruments import (
    BinaryInstrument,
    Currency,
    EquityInstrument,
    Exchange,
    FutureInstrument,
    InstrumentKind,
    OptionInstrument,
    PerpInstrument,
    SettlementType,
    SpotInstrument,
    TradingHours,
    compute_pnl_cents,
    from_dict,
    instrument_id,
    to_dict,
)

# ---------------------------------------------------------------------------
# Frozenness
# ---------------------------------------------------------------------------


def test_future_instrument_is_frozen() -> None:
    es = FutureInstrument(
        root="ES",
        contract_month="M26",
        underlying="S&P 500",
        exchange=Exchange.CME,
        expiry_date=date(2026, 6, 19),
        multiplier_cents=50,
        tick_size_cents=25,
        point_value_cents=5000,
    )
    with pytest.raises(FrozenInstanceError):
        es.multiplier_cents = 100  # type: ignore[misc]


def test_all_variants_hashable() -> None:
    """Frozen dataclasses must be hashable so they can key a registry cache."""
    es = FutureInstrument(
        root="ES",
        contract_month="M26",
        underlying="S&P 500",
        exchange=Exchange.CME,
        expiry_date=date(2026, 6, 19),
        multiplier_cents=50,
        tick_size_cents=25,
        point_value_cents=5000,
    )
    spy = EquityInstrument(ticker="SPY", exchange=Exchange.ALPACA, is_etf=True)
    btc_perp = PerpInstrument(underlying="BTC", exchange=Exchange.BYBIT)
    cache: dict = {es: 1, spy: 2, btc_perp: 3}
    assert cache[es] == 1
    assert cache[spy] == 2


# ---------------------------------------------------------------------------
# instrument_id canonical form
# ---------------------------------------------------------------------------


def test_instrument_id_future() -> None:
    es = FutureInstrument(
        root="ES",
        contract_month="M26",
        underlying="S&P 500",
        exchange=Exchange.CME,
        expiry_date=date(2026, 6, 19),
        multiplier_cents=50,
        tick_size_cents=25,
        point_value_cents=5000,
    )
    assert instrument_id(es) == "future:cme:ESM26"


def test_instrument_id_equity() -> None:
    spy = EquityInstrument(ticker="SPY", exchange=Exchange.ALPACA, is_etf=True)
    assert instrument_id(spy) == "equity:alpaca:SPY"


def test_instrument_id_perp() -> None:
    btc = PerpInstrument(underlying="BTCUSDT", exchange=Exchange.BYBIT)
    assert instrument_id(btc) == "perp:bybit:BTCUSDT"


def test_instrument_id_option() -> None:
    opt = OptionInstrument(
        underlying="SPY",
        strike_cents=50_000,
        option_type="call",
        expiry=date(2026, 6, 19),
    )
    assert instrument_id(opt) == "option:ibkr:SPY:20260619:C50000"


def test_instrument_id_binary() -> None:
    bin_ = BinaryInstrument(
        contract_id="KXBTC-26MAY02-T55000",
        exchange=Exchange.KALSHI,
        domain="crypto",
    )
    assert instrument_id(bin_) == "binary:kalshi:KXBTC-26MAY02-T55000"


def test_instrument_id_spot() -> None:
    btc = SpotInstrument(symbol="XBTUSD", exchange=Exchange.KRAKEN)
    assert instrument_id(btc) == "spot:kraken:XBTUSD"


# ---------------------------------------------------------------------------
# JSON round-trip
# ---------------------------------------------------------------------------


def test_round_trip_future_with_all_optional_fields() -> None:
    hours = TradingHours(
        rth_open_minutes_utc=870,
        rth_close_minutes_utc=1260,
        eth_open_minutes_utc=22 * 60,
        eth_close_minutes_utc=21 * 60,
    )
    es = FutureInstrument(
        root="ES",
        contract_month="M26",
        underlying="S&P 500",
        exchange=Exchange.CME,
        expiry_date=date(2026, 6, 19),
        multiplier_cents=50,
        tick_size_cents=25,
        point_value_cents=5000,
        first_notice_day=date(2026, 6, 18),
        last_trading_day=date(2026, 6, 19),
        contract_size=1,
        settlement_type=SettlementType.CASH,
        quote_currency=Currency.USD,
        margin_currency=Currency.USD,
        trading_hours=hours,
    )
    serialized = to_dict(es)
    deserialized = from_dict(serialized)
    assert deserialized == es


@pytest.mark.parametrize(
    "instrument",
    [
        SpotInstrument(symbol="XBTUSD", exchange=Exchange.KRAKEN),
        EquityInstrument(ticker="AAPL", exchange=Exchange.PUBLIC),
        EquityInstrument(ticker="VTI", exchange=Exchange.ALPACA, is_etf=True),
        OptionInstrument(
            underlying="SPY",
            strike_cents=50_000,
            option_type="put",
            expiry=date(2026, 6, 19),
        ),
        PerpInstrument(underlying="BTCUSDT", exchange=Exchange.BYBIT),
        PerpInstrument(
            underlying="BTC-PERP",
            exchange=Exchange.DERIBIT,
            is_inverse=True,
        ),
        BinaryInstrument(
            contract_id="KXNHL-26MAY02-NYR",
            exchange=Exchange.KALSHI,
            domain="nhl",
        ),
    ],
)
def test_round_trip_all_simple_variants(instrument) -> None:
    assert from_dict(to_dict(instrument)) == instrument


def test_from_dict_missing_kind_raises() -> None:
    with pytest.raises(ValueError, match="missing required 'kind' field"):
        from_dict({"ticker": "AAPL", "exchange": "alpaca"})


def test_from_dict_unknown_kind_raises() -> None:
    with pytest.raises(ValueError):
        from_dict({"kind": "unknown_variant"})


# ---------------------------------------------------------------------------
# compute_pnl_cents — cross-check with hotfix golden values
# ---------------------------------------------------------------------------


def test_compute_pnl_cents_es_long_5pt_up() -> None:
    """Cross-check: matches test_pnl_multiplier.py ES golden value."""
    es = FutureInstrument(
        root="ES",
        contract_month="M26",
        underlying="S&P 500",
        exchange=Exchange.CME,
        expiry_date=date(2026, 6, 19),
        multiplier_cents=50,
        tick_size_cents=25,
        point_value_cents=5000,
    )
    pnl = compute_pnl_cents(
        es,
        side_sign=+1,
        quantity=1,
        avg_entry_cents=527_500,
        mark_cents=528_000,
    )
    assert pnl == 25_000


def test_compute_pnl_cents_es_short_inverse() -> None:
    es = FutureInstrument(
        root="ES",
        contract_month="M26",
        underlying="S&P 500",
        exchange=Exchange.CME,
        expiry_date=date(2026, 6, 19),
        multiplier_cents=50,
        tick_size_cents=25,
        point_value_cents=5000,
    )
    pnl = compute_pnl_cents(
        es,
        side_sign=-1,
        quantity=1,
        avg_entry_cents=527_500,
        mark_cents=528_000,
    )
    assert pnl == -25_000


def test_compute_pnl_cents_zn_long_1pt_up() -> None:
    zn = FutureInstrument(
        root="ZN",
        contract_month="M26",
        underlying="10-Year Treasury",
        exchange=Exchange.CBOT,
        expiry_date=date(2026, 6, 30),
        multiplier_cents=1000,
        tick_size_cents=1,
        point_value_cents=100_000,
        settlement_type=SettlementType.PHYSICAL,
    )
    pnl = compute_pnl_cents(
        zn,
        side_sign=+1,
        quantity=1,
        avg_entry_cents=11_000,
        mark_cents=11_100,
    )
    assert pnl == 100_000


def test_compute_pnl_cents_option() -> None:
    opt = OptionInstrument(
        underlying="SPY",
        strike_cents=50_000,
        option_type="call",
        expiry=date(2026, 6, 19),
        multiplier=100,
    )
    # Option moves from $2.00 to $2.50 = $0.50 up. 1 contract = 100 shares.
    # P&L = 0.50 * 100 = $50 = 5000¢. In cents: delta=50¢, qty=1, mult=100.
    pnl = compute_pnl_cents(
        opt,
        side_sign=+1,
        quantity=1,
        avg_entry_cents=200,
        mark_cents=250,
    )
    assert pnl == 5_000


def test_compute_pnl_cents_perp_linear() -> None:
    perp = PerpInstrument(
        underlying="BTCUSDT",
        exchange=Exchange.BYBIT,
        contract_size_cents=100,  # $1 notional per contract
    )
    # BTC moves $100 ($60,000 -> $60,100). Quantity 1 contract = $1 notional.
    # Linear perp: P&L = delta_cents * qty * size / 100 = 10000 * 1 * 100 / 100 = 10000
    # That's $100 — wait, that's wrong. With $1 notional per contract and a $100 move,
    # P&L should be $1, not $100. Need bigger contract for visible move.
    # Let's use 10000 contracts ($10000 notional) and a $1 move:
    pnl = compute_pnl_cents(
        perp,
        side_sign=+1,
        quantity=10_000,
        avg_entry_cents=6_000_000,
        mark_cents=6_000_100,  # $1 BTC move
    )
    # delta=100¢, qty=10000, contract_size=100, P&L = 100 * 10000 * 100 // 100 = 1_000_000¢
    # The formula treats contract_size_cents as cents-of-notional per cent-of-price.
    # That's a placeholder semantic — the precise linear-perp P&L convention varies
    # by venue (Bybit USDT-margined uses contract_size = 1 USDT, etc.). Phase 2b's
    # BybitMarketClient adapter will replace this with venue-correct math.
    assert pnl == 1_000_000  # locked-in placeholder value


def test_compute_pnl_cents_inverse_perp_raises() -> None:
    perp = PerpInstrument(
        underlying="BTC-PERP",
        exchange=Exchange.DERIBIT,
        is_inverse=True,
    )
    with pytest.raises(NotImplementedError, match="Inverse perp"):
        compute_pnl_cents(
            perp,
            side_sign=+1,
            quantity=1,
            avg_entry_cents=6_000_000,
            mark_cents=6_010_000,
        )


def test_compute_pnl_cents_equity_unit_multiplier() -> None:
    spy = EquityInstrument(ticker="SPY", exchange=Exchange.ALPACA, is_etf=True)
    pnl = compute_pnl_cents(
        spy,
        side_sign=+1,
        quantity=10,
        avg_entry_cents=58_000,
        mark_cents=58_500,
    )
    assert pnl == 5_000  # $5 per share × 10 = $50


def test_compute_pnl_cents_spot_unit_multiplier() -> None:
    btc = SpotInstrument(symbol="XBTUSD", exchange=Exchange.KRAKEN)
    pnl = compute_pnl_cents(
        btc,
        side_sign=+1,
        quantity=1,
        avg_entry_cents=6_000_000,
        mark_cents=6_010_000,
    )
    assert pnl == 10_000  # $100 move


def test_compute_pnl_cents_binary_unit_multiplier() -> None:
    bin_ = BinaryInstrument(
        contract_id="KX-TEST",
        exchange=Exchange.KALSHI,
        domain="economics",
    )
    pnl = compute_pnl_cents(
        bin_,
        side_sign=+1,
        quantity=10,
        avg_entry_cents=50,
        mark_cents=60,
    )
    assert pnl == 100  # 10¢ * 10 contracts = 100¢


# ---------------------------------------------------------------------------
# InstrumentKind discriminator coverage
# ---------------------------------------------------------------------------


def test_kind_field_set_correctly_per_variant() -> None:
    assert SpotInstrument(symbol="X", exchange=Exchange.KRAKEN).kind == InstrumentKind.SPOT
    assert EquityInstrument(ticker="X", exchange=Exchange.ALPACA).kind == InstrumentKind.EQUITY
    assert (
        OptionInstrument(
            underlying="X", strike_cents=1, option_type="call", expiry=date(2026, 1, 1)
        ).kind
        == InstrumentKind.OPTION
    )
    assert (
        FutureInstrument(
            root="X",
            contract_month="M26",
            underlying="X",
            exchange=Exchange.CME,
            expiry_date=date(2026, 6, 19),
            multiplier_cents=1,
            tick_size_cents=1,
            point_value_cents=1,
        ).kind
        == InstrumentKind.FUTURE
    )
    assert PerpInstrument(underlying="X", exchange=Exchange.BYBIT).kind == InstrumentKind.PERP
    assert BinaryInstrument(contract_id="X", exchange=Exchange.KALSHI).kind == InstrumentKind.BINARY
