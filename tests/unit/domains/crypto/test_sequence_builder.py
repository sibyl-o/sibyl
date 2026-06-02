"""Tests for the shared per-contract feature-sequence builder."""

from __future__ import annotations

from datetime import UTC, datetime

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.base import ContractMetadata
from sibyl.domains.crypto.sequence_builder import build_contract_sequence


class _FakeExtractor:
    """Records each call and returns features derived from the window so tests
    can assert point-in-time truncation and column ordering."""

    def __init__(self):
        self.calls: list[dict] = []

    def extract(self, *, prices, metadata, as_of, **context):
        last_close = float(prices.iloc[-1]["close"])
        self.calls.append({"n_bars": len(prices), "as_of": as_of, "context": context})
        # feature value = the window's last close so we can verify each row maps
        # to a distinct truncated window (point-in-time).
        return {
            "close_feat": last_close,
            "moneyness": last_close / float(metadata.extra["strike"]),
        }


def _prices(n: int) -> pd.DataFrame:
    base = datetime(2026, 6, 1, tzinfo=UTC)
    return pd.DataFrame(
        {
            "timestamp": [base + pd.Timedelta(hours=i) for i in range(n)],
            "open": [100.0 + i for i in range(n)],
            "high": [100.0 + i for i in range(n)],
            "low": [100.0 + i for i in range(n)],
            "close": [100.0 + i for i in range(n)],
            "volume": [1.0] * n,
        }
    )


def _meta() -> ContractMetadata:
    return ContractMetadata(
        domain="crypto",
        contract_type="price_above",
        raw_id="KXBTC-260601-T100",
        extra={"asset": "BTC", "strike": 100},
    )


def test_shape_and_column_order():
    ex = _FakeExtractor()
    seq = build_contract_sequence(
        extractor=ex,
        prices=_prices(50),
        metadata=_meta(),
        as_of=datetime(2026, 6, 3, tzinfo=UTC),
        lookback=10,
        feature_names=["close_feat", "moneyness"],
    )
    assert seq is not None
    assert seq.shape == (10, 2)
    assert seq.dtype == np.float32


def test_point_in_time_each_row_distinct_window():
    """Each row must reflect prices truncated to its own bar (no look-ahead)."""
    ex = _FakeExtractor()
    prices = _prices(50)  # closes 100..149
    seq = build_contract_sequence(
        extractor=ex,
        prices=prices,
        metadata=_meta(),
        as_of=datetime(2026, 6, 3, tzinfo=UTC),
        lookback=5,
        feature_names=["close_feat"],
    )
    # last 5 bars => closes 145,146,147,148,149 (oldest-first)
    assert [float(x) for x in seq[:, 0]] == [145.0, 146.0, 147.0, 148.0, 149.0]
    # the extractor saw growing windows, not the full frame each time
    assert [c["n_bars"] for c in ex.calls] == [46, 47, 48, 49, 50]


def test_returns_none_when_insufficient_history():
    ex = _FakeExtractor()
    seq = build_contract_sequence(
        extractor=ex,
        prices=_prices(3),
        metadata=_meta(),
        as_of=datetime(2026, 6, 3, tzinfo=UTC),
        lookback=10,
        feature_names=["close_feat"],
    )
    assert seq is None
    assert ex.calls == []


def test_missing_feature_nan_filled():
    ex = _FakeExtractor()
    seq = build_contract_sequence(
        extractor=ex,
        prices=_prices(20),
        metadata=_meta(),
        as_of=datetime(2026, 6, 3, tzinfo=UTC),
        lookback=3,
        feature_names=["close_feat", "does_not_exist"],
    )
    assert np.isnan(seq[:, 1]).all()


def test_context_fn_called_per_bar():
    ex = _FakeExtractor()
    seen: list[datetime] = []

    def ctx_fn(bar_as_of):
        seen.append(bar_as_of)
        return {"implied_vol": 0.5}

    build_contract_sequence(
        extractor=ex,
        prices=_prices(20),
        metadata=_meta(),
        as_of=datetime(2026, 6, 3, tzinfo=UTC),
        lookback=4,
        feature_names=["close_feat"],
        context_fn=ctx_fn,
    )
    assert len(seen) == 4
    # each bar's as_of is distinct and ascending (point-in-time)
    assert seen == sorted(seen)
    assert all(c["context"] == {"implied_vol": 0.5} for c in ex.calls)


def test_context_and_context_fn_mutually_exclusive():
    with pytest.raises(ValueError, match="not both"):
        build_contract_sequence(
            extractor=_FakeExtractor(),
            prices=_prices(20),
            metadata=_meta(),
            as_of=datetime(2026, 6, 3, tzinfo=UTC),
            lookback=4,
            feature_names=["close_feat"],
            context={"implied_vol": 0.5},
            context_fn=lambda _t: {},
        )


def test_empty_prices_returns_none():
    assert (
        build_contract_sequence(
            extractor=_FakeExtractor(),
            prices=pd.DataFrame(),
            metadata=_meta(),
            as_of=datetime(2026, 6, 3, tzinfo=UTC),
            lookback=4,
            feature_names=["close_feat"],
        )
        is None
    )
