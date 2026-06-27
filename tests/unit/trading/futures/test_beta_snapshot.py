"""Tests for the analytical beta-hedge snapshot writer (observability-only)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

import sibyl.trading.festina.sleeve_nav as sleeve_nav
from sibyl.domains.equities.data.store import EquityDataStore
from sibyl.markets.base import Side as MarketSide
from sibyl.monitoring.pnl_tracker import PnLTracker
from sibyl.positions.ledger import Position, PositionsLedger
from sibyl.trading.futures.beta_snapshot import (
    compute_and_write,
    index_price_cents,
    live_equity_positions,
    make_beta_fetcher,
    sleeve_equity_positions,
    trailing_beta,
)


# --------------------------------------------------------------------------- #
# fixtures / helpers
# --------------------------------------------------------------------------- #
def _price_df(closes: list[float]) -> pd.DataFrame:
    n = len(closes)
    dates = pd.date_range("2024-01-01", periods=n, freq="B", tz=UTC)
    return pd.DataFrame(
        {
            "date": dates,
            "open": closes,
            "high": [c * 1.001 for c in closes],
            "low": [c * 0.999 for c in closes],
            "close": closes,
            "volume": [1_000_000] * n,
            "vwap": closes,
        }
    )


def _spy_closes(n: int = 100, last: float = 528.0) -> list[float]:
    """A varying SPY close path that ends exactly at ``last``."""
    base = np.linspace(500.0, last, n)
    noise = 0.3 * np.sin(np.arange(n))
    closes = list(base + noise)
    closes[-1] = last  # pin the latest close so index_price_cents is deterministic
    return closes


def _mk_pos(
    *,
    contract_id: str,
    account: str,
    side: str = "BUY",
    qty: int = 100,
    basis_cents: int = 1_000_000,
    mark_cents: int | None = None,
    domain: str = "equities",
) -> Position:
    now = datetime(2026, 6, 20, tzinfo=UTC)
    return Position(
        id=1,
        domain=domain,
        account=account,
        broker="public",
        contract_id=contract_id,
        side=side,
        local_qty=qty,
        local_basis_cents=basis_cents,
        local_updated_ts=now,
        local_source="test",
        broker_qty=qty,
        broker_basis_cents=basis_cents,
        broker_reconciled_ts=now,
        drift_qty=0,
        drift_cents=0,
        version=1,
        extras={},
        created_at=now,
        mark_cents=mark_cents,
        mark_ts=now if mark_cents is not None else None,
    )


class _StubLedger(PositionsLedger):
    """PositionsLedger with snapshot() stubbed — no DB, no __init__ connect."""

    def __init__(self, rows: list[Position]) -> None:  # noqa: D107 — deliberately skip super
        self._rows = rows

    def snapshot(
        self,
        *,
        domain: str | None = None,
        account: str | None = None,
        open_only: bool = True,
    ) -> list[Position]:
        return [r for r in self._rows if domain is None or r.domain == domain]


# --------------------------------------------------------------------------- #
# trailing_beta
# --------------------------------------------------------------------------- #
def test_trailing_beta_identity_is_one() -> None:
    spy = pd.Series(_spy_closes())
    assert trailing_beta(spy.copy(), spy, min_obs=50) == pytest.approx(1.0, abs=1e-9)


def test_trailing_beta_double_returns_is_two() -> None:
    spy_closes = _spy_closes()
    spy = pd.Series(spy_closes)
    spy_ret = spy.pct_change().dropna().to_numpy()
    # Build a ticker whose daily return is exactly 2x SPY's → beta == 2.
    tkr = [100.0]
    for r in spy_ret:
        tkr.append(tkr[-1] * (1.0 + 2.0 * r))
    assert trailing_beta(pd.Series(tkr), spy, min_obs=50) == pytest.approx(2.0, abs=1e-9)


def test_trailing_beta_insufficient_history_returns_none() -> None:
    short = pd.Series([100.0, 101.0, 102.0])
    assert trailing_beta(short, short, min_obs=60) is None


def test_trailing_beta_zero_variance_market_returns_none() -> None:
    flat = pd.Series([100.0] * 80)
    tkr = pd.Series(_spy_closes(80))
    assert trailing_beta(tkr, flat, min_obs=50) is None


# --------------------------------------------------------------------------- #
# index_price_cents + beta fetcher (real EquityDataStore round-trip)
# --------------------------------------------------------------------------- #
def test_index_price_cents_from_spy(tmp_path: Path) -> None:
    store = EquityDataStore(tmp_path)
    store.save_prices("SPY", _price_df(_spy_closes(last=528.0)))
    assert index_price_cents(store) == 528_000


def test_index_price_cents_missing_spy_is_none(tmp_path: Path) -> None:
    assert index_price_cents(EquityDataStore(tmp_path)) is None


def test_make_beta_fetcher_computes_and_caches(tmp_path: Path) -> None:
    store = EquityDataStore(tmp_path)
    spy = _spy_closes()
    store.save_prices("SPY", _price_df(spy))
    store.save_prices("AAA", _price_df(spy))  # identical path → beta 1.0
    fetch = make_beta_fetcher(store, window=252, min_obs=50)
    assert fetch("AAA") == pytest.approx(1.0, abs=1e-9)
    assert fetch("AAA") == pytest.approx(1.0, abs=1e-9)  # cached, same answer
    assert fetch("NOPARQUET") is None  # unknown ticker → default-beta fallback


# --------------------------------------------------------------------------- #
# live_equity_positions
# --------------------------------------------------------------------------- #
def test_live_equity_positions_filters_and_maps() -> None:
    ledger = _StubLedger(
        [
            _mk_pos(contract_id="MU", account="live:public", qty=4, mark_cents=98_994),
            _mk_pos(contract_id="OLD", account="paper:equities_252d", qty=10),  # not live
            _mk_pos(contract_id="SHRT", account="live:public", side="SELL", qty=5),  # short
            _mk_pos(
                contract_id="NM", account="live:public", qty=2, basis_cents=200_000, mark_cents=None
            ),
        ]
    )
    out = live_equity_positions(ledger)
    by_id = {p.contract_id: p for p in out}
    assert set(by_id) == {"MU", "NM"}  # paper + short excluded
    assert by_id["MU"].avg_entry_cents == 98_994  # marked → uses mark
    assert by_id["NM"].avg_entry_cents == 100_000  # unmarked → basis / qty (200_000 / 2)
    assert all(p.multiplier == 1 and p.domain == "equities" for p in out)


def test_sleeve_equity_positions_missing_checkpoint_returns_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    missing = Path("/tmp/definitely_missing_sleeve_checkpoint.json")
    monkeypatch.setattr(sleeve_nav, "sleeve_checkpoint_path", lambda: missing)
    out, nav = sleeve_equity_positions()
    assert out == []
    assert nav is None


# --------------------------------------------------------------------------- #
# compute_and_write — end to end
# --------------------------------------------------------------------------- #
def test_compute_and_write_persists_real_target(tmp_path: Path) -> None:
    store = EquityDataStore(tmp_path / "equities")
    spy = _spy_closes(last=528.0)
    store.save_prices("SPY", _price_df(spy))
    store.save_prices("AAA", _price_df(spy))  # beta 1.0
    # value = 10_000¢ × 264 × β1.0 = 2_640_000¢; dollar_per_MES = 528_000 × 5 = 2_640_000¢
    # → raw target -1.0 → target_hedge_quantity == -1
    ledger = _StubLedger(
        [_mk_pos(contract_id="AAA", account="live:public", qty=264, mark_cents=10_000)]
    )
    state_dir = str(tmp_path / "data")

    res = compute_and_write(ledger=ledger, store=store, state_dir=state_dir)

    assert res.status == "written"
    assert res.index_price_cents == 528_000
    assert res.dollar_beta_cents == 2_640_000
    assert res.target_hedge_quantity == -1
    assert res.book_source == "live_ledger"
    assert res.sleeve_nav_cents is None
    written = json.loads((Path(state_dir) / "equity_index_beta_hedge.json").read_text())
    assert written["dollar_beta_cents"] == 2_640_000
    assert written["target_hedge_quantity"] == -1
    assert written["hedge_root"] == "MES"


def test_compute_and_write_no_equity_book(tmp_path: Path) -> None:
    store = EquityDataStore(tmp_path / "equities")
    store.save_prices("SPY", _price_df(_spy_closes()))
    res = compute_and_write(ledger=_StubLedger([]), store=store, state_dir=str(tmp_path / "data"))
    assert res.status == "no_equity_book"
    assert not (tmp_path / "data" / "equity_index_beta_hedge.json").exists()


def test_compute_and_write_no_index_price(tmp_path: Path) -> None:
    store = EquityDataStore(tmp_path / "equities")  # no SPY saved
    ledger = _StubLedger(
        [_mk_pos(contract_id="AAA", account="live:public", qty=10, mark_cents=10_000)]
    )
    res = compute_and_write(ledger=ledger, store=store, state_dir=str(tmp_path / "data"))
    assert res.status == "no_index_price"


def test_compute_and_write_prefers_festina_sleeve_checkpoint(tmp_path: Path) -> None:
    store = EquityDataStore(tmp_path / "equities")
    spy = _spy_closes(last=528.0)
    store.save_prices("SPY", _price_df(spy))
    store.save_prices("AAA", _price_df(spy))

    # live ledger has no equity rows; sleeve checkpoint should still drive sizing.
    ledger = _StubLedger([])

    ckpt = tmp_path / "festina_sleeve_pnl_checkpoint.json"
    tracker = PnLTracker(initial_equity_cents=1_000_000)
    tracker.record_fill("AAA", MarketSide.BUY, 10_000, 264)
    tracker.save_checkpoint(ckpt)

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(sleeve_nav, "sleeve_checkpoint_path", lambda: ckpt)
    try:
        res = compute_and_write(ledger=ledger, store=store, state_dir=str(tmp_path / "data"))
    finally:
        monkeypatch.undo()

    assert res.status == "written"
    assert res.book_source == "festina_sleeve_checkpoint"
    assert res.sleeve_nav_cents == tracker.total_equity_cents
