"""Assembly-level regressions for "what did we know, when?" (DEFECTS 1 + 2).

``equity_feature_assembly.build_feature_row`` is the ONE builder the trainer and
the offline scorer both call, so a slice bug here is a training-set bug.

DEFECT 1 — the fundamentals slice keyed on the fiscal period-end, admitting a
10-K's numbers ~30-90 days before the filing existed. ~52 of v7's 97 trained
features read exclusively through that slice.

DEFECT 2 — ``uw_flow`` and ``uw_congressional`` parquet store RAW EVENT ROWS
(``premium``/``option_type``/``strike`` … ), but the assembly handed the last
raw row straight to the extractor, which looks up ``uw_flow_*`` /
``uw_congress_*`` keys. No key ever matched, so all 11 features were NaN in
TRAINING while the live path (``plugin.py`` → ``compute_flow_signals``) computed
them properly — a train/serve skew, not merely a missing feature.
"""

from __future__ import annotations

import math
from typing import Any

import numpy as np
import pandas as pd

import sibyl.domains.equities.equity_feature_assembly as efa
from sibyl.domains.equities.data.pit_availability import (
    AVAILABLE_DATE_COL,
    AVAILABLE_SOURCE_COL,
    SOURCE_VENDOR,
)
from sibyl.domains.equities.extractor import EquitiesFeatureExtractor

AS_OF = pd.Timestamp("2025-03-03", tz="UTC")

_UW_FLOW_KEYS = (
    "uw_flow_premium_zscore",
    "uw_flow_call_put_premium_ratio",
    "uw_flow_sweep_pct",
    "uw_flow_bullish_pct",
    "uw_flow_large_trade_pctile",
    "uw_flow_put_call_oi_zscore",
    "uw_flow_institutional_ratio",
)
_UW_CONGRESS_KEYS = (
    "uw_congress_net_buys_90d",
    "uw_congress_buyer_count",
    "uw_congress_senate_buyer_count",
    "uw_congress_filing_delay_avg",
)


# ── harness ──────────────────────────────────────────────────


class _FakeStore:
    """Store stub: every ``load_*`` returns an empty frame unless overridden."""

    def __init__(self, **frames: pd.DataFrame) -> None:
        self._frames = frames

    def __getattr__(self, name: str) -> Any:
        if not name.startswith("load_"):
            raise AttributeError(name)
        key = name[len("load_") :]

        def _loader(*_a: Any, **_k: Any) -> pd.DataFrame:
            return self._frames.get(key, pd.DataFrame())

        return _loader


def _empty_ctx() -> dict[str, Any]:
    return {
        "fred_macro": None,
        "regime_provider": None,
        "spy_prices": pd.DataFrame(),
        "sector_etf_dict": {},
        "altdata_bundle": None,
        "finnhub_earnings_by_ticker": {},
        "fmp_dividends_by_ticker": {},
        "fmp_splits_by_ticker": {},
        "uw_etf_passive_by_ticker": {},
        "uw_market_tide_df": pd.DataFrame(),
        "ticker_peers": {},
        "ticker_rets_1m": {},
        "ticker_rets_3m": {},
        "ticker_pe": {},
    }


def _prices(n: int = 300) -> pd.DataFrame:
    idx = pd.date_range(end=AS_OF, periods=n, freq="D", tz="UTC")
    close = np.linspace(90.0, 120.0, n)
    return pd.DataFrame(
        {
            "date": idx,
            "open": close,
            "high": close * 1.01,
            "low": close * 0.99,
            "close": close,
            "volume": np.full(n, 1_000_000.0),
            "vwap": close,
        }
    )


def _row(store: _FakeStore, as_of: pd.Timestamp = AS_OF) -> dict[str, Any]:
    frames = efa.load_ticker_frames(store, "AAA")
    out = efa.build_feature_row(
        store,
        _empty_ctx(),
        frames,
        "AAA",
        as_of,
        extractor=EquitiesFeatureExtractor(),
        prices=_prices(),
    )
    assert out is not None, "build_feature_row swallowed an exception"
    return out


# ── DEFECT 1: fundamentals availability ──────────────────────


def _fundamentals() -> pd.DataFrame:
    """One filing: FY2024 numbers, accepted by the SEC on 2025-02-14."""
    return pd.DataFrame(
        [
            {
                "date": pd.Timestamp("2024-12-31", tz="UTC"),
                AVAILABLE_DATE_COL: "2025-02-18",
                AVAILABLE_SOURCE_COL: SOURCE_VENDOR,
                "pe": 15.0,
                "pb": 3.0,
            }
        ]
    )


class TestFundamentalsPitSliceInAssembly:
    def test_filing_is_withheld_before_it_was_public(self, monkeypatch):
        monkeypatch.delenv("SIBYL_PIT_FUNDAMENTALS", raising=False)
        row = _row(
            _FakeStore(fundamentals=_fundamentals()),
            as_of=pd.Timestamp("2025-01-15", tz="UTC"),
        )
        assert math.isnan(row["pe_ratio"])

    def test_filing_is_admitted_once_public(self, monkeypatch):
        monkeypatch.delenv("SIBYL_PIT_FUNDAMENTALS", raising=False)
        row = _row(_FakeStore(fundamentals=_fundamentals()))
        assert row["pe_ratio"] == 15.0

    def test_legacy_panel_without_the_axis_still_builds(self, monkeypatch):
        monkeypatch.delenv("SIBYL_PIT_FUNDAMENTALS", raising=False)
        legacy = _fundamentals().drop(columns=[AVAILABLE_DATE_COL, AVAILABLE_SOURCE_COL])
        row = _row(_FakeStore(fundamentals=legacy))
        assert row["pe_ratio"] == 15.0

    def test_the_selected_row_is_the_last_one_FILED_not_the_last_PERIOD(self):
        """Once the slice is honest, the row picked out of it must be honest
        too: a late filer / restatement can make the later fiscal period the
        EARLIER filing, and re-sorting on the period-end picks the wrong one."""
        panel = pd.DataFrame(
            [
                {
                    "date": pd.Timestamp("2024-06-30", tz="UTC"),
                    AVAILABLE_DATE_COL: "2025-03-03",  # filed second
                    "pe": 11.0,
                },
                {
                    "date": pd.Timestamp("2024-12-31", tz="UTC"),
                    AVAILABLE_DATE_COL: "2025-02-18",  # filed first
                    "pe": 22.0,
                },
            ]
        )
        row = _row(_FakeStore(fundamentals=panel))
        assert row["pe_ratio"] == 11.0


class TestServeSideSlicesOnTheSameColumn:
    """The live serve path reads through ``plugin.py``, not the assembly. If it
    kept ordering on the fiscal period-end, the leak would simply become a
    train/serve skew — the defect class this repo has been removing all day."""

    def _store_with(self, tmp_path, available_date: str) -> None:
        from sibyl.domains.equities.data.store import EquityDataStore

        EquityDataStore(data_dir=str(tmp_path)).save_fundamentals(
            "AAA",
            pd.DataFrame(
                [
                    {
                        "date": "2020-12-31",
                        AVAILABLE_DATE_COL: "2021-04-01",
                        "pe": 9.0,
                        "roic": 0.30,
                        "current_ratio": 2.0,
                    },
                    {
                        "date": "2024-12-31",
                        AVAILABLE_DATE_COL: available_date,
                        "pe": 15.0,
                        "roic": 0.31,
                        "current_ratio": 2.1,
                    },
                ]
            ),
        )

    def _screened_pe(self, tmp_path) -> float | None:
        from sibyl.domains.equities.plugin import EquitiesDomainPlugin

        plugin = EquitiesDomainPlugin(config={"data_dir": str(tmp_path)})
        return plugin.screen_quality("AAA").get("details", {}).get("pe")

    def test_serve_withholds_a_filing_that_is_not_public_yet(self, tmp_path):
        # Newest row's numbers do not become public until 2261 → serve must fall
        # back to the older, actually-public filing.
        self._store_with(tmp_path, "2261-12-31")
        assert self._screened_pe(tmp_path) == 9.0

    def test_serve_uses_the_filing_once_public(self, tmp_path):
        self._store_with(tmp_path, "2025-02-18")
        assert self._screened_pe(tmp_path) == 15.0

    def _context_pe(self, tmp_path) -> float | None:
        from sibyl.domains.base import ContractMetadata
        from sibyl.domains.equities.plugin import EquitiesDomainPlugin

        plugin = EquitiesDomainPlugin(config={"data_dir": str(tmp_path)})
        ctx = plugin.get_prediction_context(
            ContractMetadata(
                domain="equities",
                contract_type="outperformance",
                raw_id="AAA",
                extra={"ticker": "AAA"},
            )
        )
        return ctx.get("fundamentals", {}).get("pe")

    def test_prediction_context_withholds_a_filing_that_is_not_public_yet(self, tmp_path):
        """The LIVE predict path: ``get_prediction_context`` -> model.predict."""
        self._store_with(tmp_path, "2261-12-31")
        assert self._context_pe(tmp_path) == 9.0

    def test_prediction_context_uses_the_filing_once_public(self, tmp_path):
        self._store_with(tmp_path, "2025-02-18")
        assert self._context_pe(tmp_path) == 15.0


# ── DEFECT 2: UW event rows → signals ────────────────────────


def _flow_events() -> pd.DataFrame:
    """Stored ``uw_flow`` shape: one row per option trade, not per signal."""
    rows: list[dict[str, Any]] = []
    # 25 days of history so the z-score / percentile paths (>=20 days) engage.
    for i in range(25):
        d = AS_OF - pd.Timedelta(days=8 + i)
        rows.append(
            {
                "date": d,
                "premium": 50_000.0 + 1_000.0 * i,
                "option_type": "call" if i % 2 else "put",
                "strike": 100.0,
                "expiry": "2025-06-20",
                "sentiment": "bullish",
                "is_sweep": bool(i % 3),
                "is_block": False,
                "ask_side_premium": 10_000.0,
                "bid_side_premium": 5_000.0,
                "is_bullish": bool(i % 2),
                "is_institutional": bool(i % 4),
            }
        )
    # Recent window (<=7 days before as_of).
    for i, opt in enumerate(("call", "call", "put")):
        rows.append(
            {
                "date": AS_OF - pd.Timedelta(days=i + 1),
                "premium": 250_000.0,
                "option_type": opt,
                "strike": 105.0,
                "expiry": "2025-06-20",
                "sentiment": "bullish",
                "is_sweep": True,
                "is_block": False,
                "ask_side_premium": 20_000.0,
                "bid_side_premium": 1_000.0,
                "is_bullish": True,
                "is_institutional": True,
            }
        )
    return pd.DataFrame(rows)


def _congress_events() -> pd.DataFrame:
    """Stored ``uw_congressional`` shape: one row per disclosed trade."""
    return pd.DataFrame(
        [
            {
                "date": AS_OF - pd.Timedelta(days=10),
                "ticker": "AAA",
                "representative": "Rep One",
                "chamber": "house",
                "transaction_type": "buy",
                "amount_range": "$15k-$50k",
                "party": "D",
                "transaction_date": "2025-02-01",
                "disclosure_date": "2025-02-21",
                "filing_delay_days": 20.0,
            },
            {
                "date": AS_OF - pd.Timedelta(days=30),
                "ticker": "AAA",
                "representative": "Sen Two",
                "chamber": "senate",
                "transaction_type": "buy",
                "amount_range": "$50k-$100k",
                "party": "R",
                "transaction_date": "2025-01-10",
                "disclosure_date": "2025-02-01",
                "filing_delay_days": 22.0,
            },
            {
                "date": AS_OF - pd.Timedelta(days=300),
                "ticker": "AAA",
                "representative": "Rep Stale",
                "chamber": "house",
                "transaction_type": "sell",
                "amount_range": "$1k-$15k",
                "party": "D",
                "transaction_date": "2024-05-01",
                "disclosure_date": "2024-05-20",
                "filing_delay_days": 19.0,
            },
        ]
    )


class TestUwFlowSignalsAtAsOf:
    def test_event_rows_produce_signal_keys(self):
        sig = efa.uw_flow_signals_at(_flow_events(), AS_OF)
        assert sig is not None
        assert sig["uw_flow_sweep_pct"] == 1.0  # all 3 recent trades are sweeps
        assert sig["uw_flow_bullish_pct"] == 1.0
        assert sig["uw_flow_institutional_ratio"] == 1.0
        assert sig["uw_flow_call_put_premium_ratio"] == 2.0  # 2 calls : 1 put

    def test_history_enables_the_zscore_lane(self):
        sig = efa.uw_flow_signals_at(_flow_events(), AS_OF)
        assert sig is not None
        assert not math.isnan(sig["uw_flow_premium_zscore"])
        assert not math.isnan(sig["uw_flow_large_trade_pctile"])

    def test_future_rows_are_not_visible(self):
        df = _flow_events()
        future = df.iloc[[-1]].copy()
        future["date"] = AS_OF + pd.Timedelta(days=1)
        future["premium"] = 10_000_000.0
        polluted = pd.concat([df, future], ignore_index=True)
        assert efa.uw_flow_signals_at(polluted, AS_OF) == efa.uw_flow_signals_at(df, AS_OF)

    def test_empty_frame_is_none(self):
        assert efa.uw_flow_signals_at(pd.DataFrame(), AS_OF) is None


class TestUwCongressionalSignalsAtAsOf:
    def test_event_rows_produce_signal_keys(self):
        sig = efa.uw_congressional_signals_at(_congress_events(), AS_OF)
        assert sig is not None
        assert sig["uw_congress_net_buys_90d"] == 2.0  # the 300d-old sell is out
        assert sig["uw_congress_buyer_count"] == 2.0
        assert sig["uw_congress_senate_buyer_count"] == 1.0
        assert sig["uw_congress_filing_delay_avg"] == 21.0

    def test_window_is_anchored_on_as_of_not_today(self):
        """The fetcher's own 90d filter anchors on ``datetime.now`` — using it
        unmodified at a historical as_of drops every trade."""
        old = AS_OF - pd.Timedelta(days=2100)
        df = _congress_events().assign(date=lambda d: d["date"] - pd.Timedelta(days=2100))
        sig = efa.uw_congressional_signals_at(df, old)
        assert sig is not None
        assert sig["uw_congress_buyer_count"] == 2.0

    def test_future_rows_are_not_visible(self):
        df = _congress_events()
        future = df.iloc[[0]].copy()
        future["date"] = AS_OF + pd.Timedelta(days=1)
        future["representative"] = "Rep Future"
        polluted = pd.concat([df, future], ignore_index=True)
        assert efa.uw_congressional_signals_at(polluted, AS_OF)["uw_congress_buyer_count"] == 2.0


def _tide_rows() -> pd.DataFrame:
    """Stored ``uw_market_tide`` shape: raw premium columns, not signals."""
    return pd.DataFrame(
        [
            {
                "date": AS_OF - pd.Timedelta(days=n),
                "market_tide": 1e8,
                "call_premium": 600_000.0 + 1_000.0 * n,
                "put_premium": 400_000.0,
                "institutional_flow": 900_000.0,
                "retail_flow": 300_000.0,
            }
            for n in range(30, -1, -1)
        ]
    )


class TestUwMarketTideSignalsAtAsOf:
    def test_event_rows_produce_signal_keys(self):
        sig = efa.uw_market_tide_signals_at(_tide_rows(), AS_OF)
        assert sig is not None
        assert sig["uw_market_tide"] == 0.2  # (600k - 400k) / 1.0m
        assert sig["uw_institutional_retail_ratio"] == 3.0
        assert not math.isnan(sig["uw_market_tide_zscore"])  # 30 history rows

    def test_future_rows_are_not_visible(self):
        df = _tide_rows()
        future = df.iloc[[-1]].copy()
        future["date"] = AS_OF + pd.Timedelta(days=1)
        future["call_premium"] = 9_000_000.0
        polluted = pd.concat([df, future], ignore_index=True)
        assert efa.uw_market_tide_signals_at(polluted, AS_OF) == efa.uw_market_tide_signals_at(
            df, AS_OF
        )

    def test_empty_frame_is_none(self):
        assert efa.uw_market_tide_signals_at(pd.DataFrame(), AS_OF) is None


class TestUwSignalsReachTheFeatureRow:
    """The regression that matters: raw event parquet in → populated
    ``uw_flow_*`` / ``uw_congress_*`` features out of the SHARED builder."""

    def test_flow_features_are_populated(self):
        row = _row(_FakeStore(uw_flow=_flow_events()))
        for key in _UW_FLOW_KEYS:
            assert not math.isnan(row[key]), key

    def test_congress_features_are_populated(self):
        row = _row(_FakeStore(uw_congressional=_congress_events()))
        for key in _UW_CONGRESS_KEYS:
            assert not math.isnan(row[key]), key

    def test_market_tide_features_are_populated(self):
        ctx = _empty_ctx()
        ctx["uw_market_tide_df"] = _tide_rows()
        frames = efa.load_ticker_frames(_FakeStore(), "AAA")
        row = efa.build_feature_row(
            _FakeStore(),
            ctx,
            frames,
            "AAA",
            AS_OF,
            extractor=EquitiesFeatureExtractor(),
            prices=_prices(),
        )
        assert row is not None
        assert row["uw_market_tide"] == 0.2
        assert not math.isnan(row["uw_market_tide_zscore"])
        assert row["uw_institutional_retail_ratio"] == 3.0

    def test_absent_lanes_stay_nan(self):
        row = _row(_FakeStore())
        for key in (*_UW_FLOW_KEYS, *_UW_CONGRESS_KEYS, "uw_market_tide"):
            assert math.isnan(row[key]), key
