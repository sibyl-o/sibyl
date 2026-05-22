"""Tests for covered_call_analyzer (task O2 / W6 / #36, substrate)."""

from __future__ import annotations

import asyncio
import json
import math
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from sibyl.trading.festina import covered_call_analyzer as cca

# ── Helpers ─────────────────────────────────────────────────────────────


def _write_conviction(path: Path, *items: tuple[str, str, float]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "run_id": 1,
                "updated_at": "2026-05-22T12:00:00.000Z",
                "tickers": [
                    {
                        "ticker": ticker,
                        "verdict": verdict,
                        "composite": composite,
                        "target_weight": 0.05,
                        "sector": "Information Technology",
                    }
                    for ticker, verdict, composite in items
                ],
            }
        )
    )


def _write_state(path: Path, **shares: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"positions": {t: {"qty": str(q)} for t, q in shares.items()}}))


def _write_spot(path: Path, **prices: float) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "as_of": "2026-05-22T12:00:00.000Z",
                "source": "test",
                "prices": prices,
            }
        )
    )


def _fake_contract(symbol: str, strike: float, expiry: str = "2026-06-20"):
    c = MagicMock()
    c.symbol = symbol
    c.strike_price = strike
    c.expiration_date = expiry
    c.option_type = "call"
    c.underlying_symbol = symbol.split("2")[0] if "2" in symbol else "AAPL"
    return c


def _fake_snapshot(iv: float = 0.30, bid: float = 1.00, ask: float = 1.10, delta: float = 0.30):
    s = MagicMock()
    s.bid_price = bid
    s.ask_price = ask
    s.last_price = (bid + ask) / 2
    s.implied_volatility = iv
    s.delta = delta
    s.theta = -0.05
    return s


# ── _pick_target_strike ─────────────────────────────────────────────────


def test_pick_target_strike_above_spot() -> None:
    """Target strike must be > spot for positive OTM factor."""
    target = cca._pick_target_strike(spot=200.0, iv=0.30, tau_days=30)
    assert target > 200.0
    # Sanity: at IV=0.30, 30d, half-sigma OTM ≈ spot * exp(0.50 * 0.30 * sqrt(30/365))
    # = 200 * exp(0.50 * 0.30 * 0.2867) = 200 * exp(0.043) ≈ 208.78
    expected = 200.0 * math.exp(0.50 * 0.30 * math.sqrt(30 / 365))
    assert target == pytest.approx(expected, rel=1e-6)


def test_pick_target_strike_zero_iv_defends_floor() -> None:
    """IV=0 collapses target to spot; ensure no NaN / negative."""
    target = cca._pick_target_strike(spot=100.0, iv=0.0, tau_days=30)
    # exp(0) = 1.0 → target == spot
    assert target == pytest.approx(100.0)


# ── _nearest_listed_strike ──────────────────────────────────────────────


def test_nearest_listed_strike_picks_closest() -> None:
    contracts = [
        _fake_contract("AAPL250620C00200000", 200.0),
        _fake_contract("AAPL250620C00210000", 210.0),
        _fake_contract("AAPL250620C00220000", 220.0),
    ]
    winner = cca._nearest_listed_strike(contracts, target=212.0)
    assert winner.strike_price == 210.0  # closer to 212 than 220


def test_nearest_listed_strike_tie_picks_lower() -> None:
    """Tie at distance 5 from target=210 → picks 205 (more conservative)."""
    contracts = [
        _fake_contract("AAPL250620C00205000", 205.0),
        _fake_contract("AAPL250620C00215000", 215.0),
    ]
    winner = cca._nearest_listed_strike(contracts, target=210.0)
    assert winner.strike_price == 205.0


def test_nearest_listed_strike_empty_returns_none() -> None:
    assert cca._nearest_listed_strike([], target=200.0) is None


# ── _load_holds_with_shares ─────────────────────────────────────────────


def test_load_holds_filters_to_hold_with_min_shares(tmp_path, monkeypatch) -> None:
    conviction = tmp_path / "festina_conviction.json"
    state = tmp_path / "paper_equities_state.json"
    _write_conviction(
        conviction,
        ("AAPL", "HOLD", 0.65),
        ("MSFT", "HOLD", 0.40),
        ("TSLA", "WATCH", 0.20),  # WATCH dropped
        ("NVDA", "HOLD", 0.55),  # too few shares
    )
    _write_state(state, AAPL=250, MSFT=99, NVDA=50)

    monkeypatch.setattr(cca, "CONVICTION_FILE", conviction)
    monkeypatch.setattr(cca, "EQUITIES_STATE_FILE", state)

    holds = cca._load_holds_with_shares()
    # AAPL 250 ≥ 100 → kept; MSFT 99 < 100 → dropped; TSLA WATCH → dropped;
    # NVDA 50 < 100 → dropped.
    assert set(holds.keys()) == {"AAPL"}
    assert holds["AAPL"] == (250, 0.65)


def test_load_holds_returns_empty_when_files_missing(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(cca, "CONVICTION_FILE", tmp_path / "absent_a")
    monkeypatch.setattr(cca, "EQUITIES_STATE_FILE", tmp_path / "absent_b")
    assert cca._load_holds_with_shares() == {}


def test_load_holds_returns_empty_on_malformed_json(tmp_path, monkeypatch) -> None:
    conv = tmp_path / "conv.json"
    state = tmp_path / "state.json"
    conv.write_text("{not valid")
    state.write_text("{}")
    monkeypatch.setattr(cca, "CONVICTION_FILE", conv)
    monkeypatch.setattr(cca, "EQUITIES_STATE_FILE", state)
    assert cca._load_holds_with_shares() == {}


# ── analyze() end-to-end with mocked client ─────────────────────────────


def test_analyze_emits_proposal_for_hold(tmp_path, monkeypatch) -> None:
    conviction = tmp_path / "festina_conviction.json"
    state = tmp_path / "paper_equities_state.json"
    spot = tmp_path / "spot_prices.json"
    _write_conviction(conviction, ("AAPL", "HOLD", 0.65))
    _write_state(state, AAPL=250)
    _write_spot(spot, AAPL=200.0)

    monkeypatch.setattr(cca, "CONVICTION_FILE", conviction)
    monkeypatch.setattr(cca, "EQUITIES_STATE_FILE", state)
    monkeypatch.setattr(cca, "SPOT_PRICES_FILE", spot)

    client = MagicMock()
    chain = [
        _fake_contract("AAPL250620C00200000", 200.0),
        _fake_contract("AAPL250620C00210000", 210.0),
        _fake_contract("AAPL250620C00220000", 220.0),
    ]
    client.get_options_chain = AsyncMock(return_value=chain)
    snaps = {
        "AAPL250620C00200000": _fake_snapshot(iv=0.30, bid=4.50, ask=4.70, delta=0.55),
        "AAPL250620C00210000": _fake_snapshot(iv=0.30, bid=2.00, ask=2.10, delta=0.35),
        "AAPL250620C00220000": _fake_snapshot(iv=0.30, bid=0.80, ask=0.90, delta=0.18),
    }
    client.get_options_snapshot = AsyncMock(return_value=snaps)

    proposals = asyncio.run(cca.analyze(client, now=datetime(2026, 5, 22, tzinfo=UTC)))
    assert len(proposals) == 1
    p = proposals[0]
    assert p.ticker == "AAPL"
    assert p.shares == 250
    assert p.contracts == 2  # 250 // 100
    assert p.spot == 200.0
    # K* at IV=0.30, tau=33d ≈ 200 * exp(0.50 * 0.30 * sqrt(33/365)) ≈ 208.74,
    # so the closest listed strike is 210.
    assert p.strike == 210.0
    assert p.target_strike == pytest.approx(
        200.0 * math.exp(0.50 * 0.30 * math.sqrt(33 / 365)),
        rel=1e-6,
    )
    assert p.iv == 0.30
    assert p.delta == 0.35
    assert p.conviction == 0.65


def test_analyze_skips_ticker_with_no_spot(tmp_path, monkeypatch) -> None:
    """spot_prices.json missing the ticker → skip without raising."""
    conviction = tmp_path / "festina_conviction.json"
    state = tmp_path / "paper_equities_state.json"
    spot = tmp_path / "spot_prices.json"
    _write_conviction(conviction, ("AAPL", "HOLD", 0.65))
    _write_state(state, AAPL=250)
    _write_spot(spot)  # empty prices

    monkeypatch.setattr(cca, "CONVICTION_FILE", conviction)
    monkeypatch.setattr(cca, "EQUITIES_STATE_FILE", state)
    monkeypatch.setattr(cca, "SPOT_PRICES_FILE", spot)

    client = MagicMock()
    client.get_options_chain = AsyncMock(return_value=[])
    client.get_options_snapshot = AsyncMock(return_value={})
    proposals = asyncio.run(cca.analyze(client))
    assert proposals == []
    client.get_options_chain.assert_not_called()


def test_analyze_continues_when_one_ticker_chain_errors(tmp_path, monkeypatch) -> None:
    """Per-ticker exception must not abort the whole batch."""
    conviction = tmp_path / "festina_conviction.json"
    state = tmp_path / "paper_equities_state.json"
    spot = tmp_path / "spot_prices.json"
    _write_conviction(conviction, ("AAPL", "HOLD", 0.65), ("MSFT", "HOLD", 0.55))
    _write_state(state, AAPL=250, MSFT=200)
    _write_spot(spot, AAPL=200.0, MSFT=400.0)

    monkeypatch.setattr(cca, "CONVICTION_FILE", conviction)
    monkeypatch.setattr(cca, "EQUITIES_STATE_FILE", state)
    monkeypatch.setattr(cca, "SPOT_PRICES_FILE", spot)

    async def _chain(underlying, **kwargs):
        if underlying == "AAPL":
            raise RuntimeError("synthetic chain failure")
        return [_fake_contract("MSFT250620C00410000", 410.0)]

    client = MagicMock()
    client.get_options_chain = _chain
    client.get_options_snapshot = AsyncMock(
        return_value={"MSFT250620C00410000": _fake_snapshot(iv=0.25, bid=3.0, ask=3.2, delta=0.40)}
    )

    proposals = asyncio.run(cca.analyze(client, now=datetime(2026, 5, 22, tzinfo=UTC)))
    # AAPL failed; MSFT succeeded.
    assert len(proposals) == 1
    assert proposals[0].ticker == "MSFT"


def test_append_jsonl_round_trip(tmp_path) -> None:
    out = tmp_path / "proposals.jsonl"
    p = cca.CoveredCallProposal(
        ts="2026-05-22T12:00:00+00:00",
        ticker="AAPL",
        shares=250,
        contracts=2,
        strike=210.0,
        target_strike=208.7,
        expiry="2026-06-20",
        occ_symbol="AAPL250620C00210000",
        mid_premium=2.05,
        iv=0.30,
        delta=0.35,
        theta=-0.05,
        conviction=0.65,
        spot=200.0,
        tau_days=33,
    )
    cca._append_jsonl(out, [p])
    cca._append_jsonl(out, [p])  # idempotent-ish: appends a second line
    lines = out.read_text().strip().splitlines()
    assert len(lines) == 2
    parsed = json.loads(lines[0])
    assert parsed["ticker"] == "AAPL"
    assert parsed["contracts"] == 2
    assert parsed["strike"] == 210.0
