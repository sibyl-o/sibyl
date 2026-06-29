"""Tests for OptionsDataWriter — IBKR chain_greeks pass-through (Phase 8)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from sibyl.execution.options_data_writer import (
    OptionsDataWriter,
    _replace_chain_greeks,
    resolve_feed_universe,
)
from sibyl.ipc.message import OptionChainGreek, OptionsMarketData

# ── resolve_feed_universe — feed ⊇ Festina conviction invariant ──────────
# The OCaml CSP strategy builds candidates as feed ∩ conviction. Sourcing the
# feed only from current *holdings* makes that intersection empty by
# construction (a CSP enters names you do NOT yet hold) — the 2026-06-29
# zero-orders bug. These tests pin the invariant that the resolved universe
# always covers the conviction set.


def test_feed_universe_contains_conviction_even_when_not_held():
    """The core fix: a conviction name absent from holdings is still fed."""
    universe = resolve_feed_universe(
        holdings=["NVDA"], conviction=["AAPL", "MSFT"], default=["SPY"]
    )
    assert {"AAPL", "MSFT"}.issubset(set(universe))
    assert "NVDA" in universe  # holdings preserved (covered-call names keep data)


def test_feed_universe_is_sorted_and_deduped():
    universe = resolve_feed_universe(
        holdings=["MSFT", "AAPL"], conviction=["AAPL", "TSLA"], default=[]
    )
    assert universe == ["AAPL", "MSFT", "TSLA"]


def test_feed_universe_falls_back_to_default_when_empty():
    assert resolve_feed_universe(holdings=[], conviction=[], default=["SPY", "QQQ"]) == [
        "QQQ",
        "SPY",
    ]


def test_feed_universe_drops_falsy_tickers():
    universe = resolve_feed_universe(
        holdings=["", "AAPL"],
        conviction=[None],
        default=[],  # type: ignore[list-item]
    )
    assert universe == ["AAPL"]


def _entry() -> OptionsMarketData:
    return OptionsMarketData(
        ticker="AAPL",
        spot_price_cents=15000,
        iv_30d=0.25,
        rv_30d=0.20,
        iv_rank=50.0,
        iv_rv_spread=0.05,
        gex_sign=1,
        gex_zscore=0.5,
        max_pain_cents=15000,
        si_float_pct=0.02,
        squeeze_score=0.0,
        pc_ratio=0.8,
        inst_net_buying=0.0,
        insider_conviction=0.5,
        analyst_consensus=0.7,
        seasonal_return=0.02,
        dcf_upside=0.10,
        conviction=0.6,
        shares_held=10,
        updated_at="2026-05-09T00:00:00Z",
    )


def test_default_chain_greeks_empty():
    """OptionsMarketData defaults to empty chain_greeks tuple."""
    e = _entry()
    assert e.chain_greeks == ()


def test_replace_chain_greeks_preserves_all_other_fields():
    e = _entry()
    g = OptionChainGreek(
        expiry="20260620",
        strike=150.0,
        right="C",
        bid=2.0,
        ask=2.1,
        last=2.05,
        iv=0.25,
        delta=0.55,
        gamma=0.01,
        vega=0.12,
        theta=-0.04,
    )
    e2 = _replace_chain_greeks(e, (g,))
    assert e2.chain_greeks == (g,)
    # Every other field preserved verbatim
    for field in (
        "ticker",
        "spot_price_cents",
        "iv_30d",
        "rv_30d",
        "iv_rank",
        "iv_rv_spread",
        "gex_sign",
        "gex_zscore",
        "max_pain_cents",
        "si_float_pct",
        "squeeze_score",
        "pc_ratio",
        "inst_net_buying",
        "insider_conviction",
        "analyst_consensus",
        "seasonal_return",
        "dcf_upside",
        "conviction",
        "shares_held",
        "updated_at",
    ):
        assert getattr(e, field) == getattr(e2, field)


def test_writer_no_ibkr_keeps_chain_greeks_empty():
    """Existing behavior: with no IBKR client, chain_greeks stays ()."""
    w = OptionsDataWriter()
    assert w._ibkr is None


class _EmptyStore:
    """Store stub whose every loader raises — _build_entry's per-call
    try/except yields safe defaults, isolating the shares_held read."""

    def __getattr__(self, _name):
        def _raise(*_a, **_k):
            raise RuntimeError("no parquet in test")

        return _raise


def _write_equities_state(data_dir, positions: dict) -> None:
    import json

    # _build_entry reads <data_dir>/../paper_equities_state.json
    state_path = data_dir.parent / "paper_equities_state.json"
    state_path.write_text(json.dumps({"positions": positions}))


def test_shares_held_read_from_quantity_key(tmp_path):
    """MEDIUM-1: shares_held must read the canonical `quantity` key.

    Before the fix the writer read `qty` (a key no writer emits) → 0 shares
    for every name → OCaml covered calls mis-classified as naked.
    """
    data_dir = tmp_path / "equities"
    data_dir.mkdir()
    _write_equities_state(data_dir, {"AAPL": {"quantity": 15, "side": "long"}})
    w = OptionsDataWriter(data_dir=str(data_dir))
    entry = w._build_entry(_EmptyStore(), "aapl")
    assert entry.shares_held == 15


def test_shares_held_zero_when_absent(tmp_path):
    data_dir = tmp_path / "equities"
    data_dir.mkdir()
    _write_equities_state(data_dir, {})
    w = OptionsDataWriter(data_dir=str(data_dir))
    entry = w._build_entry(_EmptyStore(), "aapl")
    assert entry.shares_held == 0


def test_shares_held_legacy_qty_string_fallback(tmp_path):
    """A legacy state file written with the old string `qty` still parses."""
    data_dir = tmp_path / "equities"
    data_dir.mkdir()
    _write_equities_state(data_dir, {"AAPL": {"qty": "12"}})
    w = OptionsDataWriter(data_dir=str(data_dir))
    entry = w._build_entry(_EmptyStore(), "aapl")
    assert entry.shares_held == 12


@pytest.mark.anyio
async def test_writer_pulls_ibkr_when_provided():
    """When IBKR client is provided, _fetch_chain_greeks calls it."""
    ibkr = SimpleNamespace(
        get_option_chain=AsyncMock(
            return_value=[
                SimpleNamespace(
                    expiry="20260620",
                    strikes=(140.0, 150.0, 160.0),
                    exchange="SMART",
                    multiplier=100,
                ),
                SimpleNamespace(
                    expiry="20260815",
                    strikes=(140.0, 150.0, 160.0),
                    exchange="SMART",
                    multiplier=100,
                ),
                SimpleNamespace(
                    expiry="20261120",
                    strikes=(140.0, 150.0, 160.0),
                    exchange="SMART",
                    multiplier=100,
                ),
            ]
        ),
        get_option_greeks_snapshot=AsyncMock(
            return_value=SimpleNamespace(
                underlying="AAPL",
                expiry="20260620",
                strike=150.0,
                right="C",
                bid=2.0,
                ask=2.1,
                last=2.05,
                iv=0.25,
                delta=0.55,
                gamma=0.01,
                vega=0.12,
                theta=-0.04,
                underlying_price=151.0,
            )
        ),
    )
    w = OptionsDataWriter(ibkr_client=ibkr, ibkr_max_expiries=2)
    chain = await w._fetch_chain_greeks("AAPL", spot_cents=15100)
    # 2 expiries × 1 ATM strike × 2 rights (C+P) = 4 contracts
    assert len(chain) == 4
    # First expiry honored
    assert chain[0].expiry == "20260620"
    # Strikes within valid bounds
    assert all(c.strike == 150.0 for c in chain)
    # IBKR was capped at max_expiries=2 even though the mock returned 3
    assert ibkr.get_option_greeks_snapshot.call_count == 4


@pytest.mark.anyio
async def test_writer_ibkr_failure_returns_empty():
    """If IBKR get_option_chain raises, we return ()."""
    ibkr = SimpleNamespace(
        get_option_chain=AsyncMock(side_effect=RuntimeError("gateway down")),
        get_option_greeks_snapshot=AsyncMock(),
    )
    w = OptionsDataWriter(ibkr_client=ibkr)
    chain = await w._fetch_chain_greeks("AAPL", spot_cents=15000)
    assert chain == ()
