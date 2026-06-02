"""Tests for the serve-parity bracket training-sequence builder (Phase B)."""

from __future__ import annotations

from datetime import UTC, datetime

import numpy as np
import pandas as pd

from sibyl.domains.crypto.training.bracket_sequences import (
    build_training_sequences,
    generate_sample_points,
    label_horizon_bars,
)


class _FakeExtractor:
    """Returns features derived from the window + strike (so parity is checkable)."""

    def extract(self, *, prices, metadata, as_of, **context):
        last_close = float(prices.iloc[-1]["close"])
        strike = float(metadata.extra["strike"])
        return {
            "moneyness": last_close / strike,
            "close_feat": last_close,
        }

    def feature_names(self):
        return ["moneyness", "close_feat"]


def _prices(n: int) -> pd.DataFrame:
    base = datetime(2026, 5, 1, tzinfo=UTC)
    closes = [100.0 + i for i in range(n)]  # monotonic ramp
    return pd.DataFrame(
        {
            "timestamp": [base + pd.Timedelta(hours=i) for i in range(n)],
            "open": closes,
            "high": closes,
            "low": closes,
            "close": closes,
            "volume": [1.0] * n,
        }
    )


FEATS = ["moneyness", "close_feat"]


class TestGenerateSamplePoints:
    def test_respects_lookback_and_horizon_bounds(self):
        pts = generate_sample_points(100, lookback=10, horizon_bars=5, strike_pcts=(1.0,), stride=1)
        anchors = [a for a, _ in pts]
        assert min(anchors) == 9  # lookback-1
        assert max(anchors) == 100 - 5 - 1  # n - horizon - 1

    def test_stride_and_pcts(self):
        pts = generate_sample_points(
            50, lookback=5, horizon_bars=2, strike_pcts=(0.99, 1.01), stride=10
        )
        # 2 pcts per anchor
        assert all(pct in (0.99, 1.01) for _, pct in pts)
        anchors = sorted({a for a, _ in pts})
        assert anchors == list(range(4, 48, 10))


class TestBuildTrainingSequences:
    def test_shape_and_dtype(self):
        X, y, meta = build_training_sequences(
            prices=_prices(60),
            extractor=_FakeExtractor(),
            feature_names=FEATS,
            asset="BTC",
            lookback=10,
            horizon_bars=5,
            strike_pcts=(1.0,),
            stride=5,
        )
        assert X.ndim == 3 and X.shape[1:] == (10, 2)
        assert X.dtype == np.float32
        assert y.shape == (X.shape[0],)
        assert len(meta) == X.shape[0]

    def test_labels_are_p_above(self):
        # P(S>K): label = 1 iff close[anchor+horizon] > strike (= close[anchor]*pct).
        prices = _prices(60)
        closes = prices["close"].to_numpy()
        X, y, meta = build_training_sequences(
            prices=prices,
            extractor=_FakeExtractor(),
            feature_names=FEATS,
            asset="BTC",
            lookback=10,
            horizon_bars=5,
            strike_pcts=(0.99, 1.05),
            stride=3,
        )
        for row, label in zip(meta, y, strict=True):
            a = row["anchor_idx"]
            expected = 1.0 if closes[a + 5] >= row["strike"] else 0.0
            assert label == expected

    def test_strike_is_pct_of_anchor_close(self):
        prices = _prices(40)
        closes = prices["close"].to_numpy()
        _, _, meta = build_training_sequences(
            prices=prices,
            extractor=_FakeExtractor(),
            feature_names=FEATS,
            asset="BTC",
            lookback=8,
            horizon_bars=3,
            strike_pcts=(1.02,),
            stride=4,
        )
        for row in meta:
            assert row["strike"] == closes[row["anchor_idx"]] * 1.02

    def test_parity_with_serve_builder(self):
        # The training sequence for a sample must equal the serve build_contract_sequence
        # for the same anchor window + strike (same function, same metadata).
        from sibyl.domains.crypto.sequence_builder import build_contract_sequence
        from sibyl.domains.crypto.training.bracket_sequences import _threshold_metadata

        prices = _prices(40)
        ex = _FakeExtractor()
        X, _, meta = build_training_sequences(
            prices=prices,
            extractor=ex,
            feature_names=FEATS,
            asset="BTC",
            lookback=6,
            horizon_bars=3,
            sample_points=[(20, 1.0)],
        )
        assert X.shape[0] == 1
        strike = meta[0]["strike"]
        window = prices.iloc[:21]
        expiry_ts = prices.iloc[23]["timestamp"]
        serve_seq = build_contract_sequence(
            extractor=ex,
            prices=window,
            metadata=_threshold_metadata("BTC", strike, expiry_ts),
            as_of=window.iloc[-1]["timestamp"],
            lookback=6,
            feature_names=FEATS,
        )
        assert np.allclose(X[0], serve_seq)

    def test_moneyness_varies_across_window(self):
        # The whole point of parity: moneyness must MOVE across the lookback (fixed
        # strike, price ramps), unlike the old cross-sectional ~constant moneyness.
        X, _, _ = build_training_sequences(
            prices=_prices(40),
            extractor=_FakeExtractor(),
            feature_names=FEATS,
            asset="BTC",
            lookback=8,
            horizon_bars=3,
            sample_points=[(20, 1.0)],
        )
        moneyness_col = X[0, :, 0]
        assert len(set(np.round(moneyness_col, 6))) > 1  # genuinely varies

    def test_insufficient_history_drops_sample(self):
        # anchor too early (< lookback-1) or label beyond data → dropped.
        X, y, meta = build_training_sequences(
            prices=_prices(20),
            extractor=_FakeExtractor(),
            feature_names=FEATS,
            asset="BTC",
            lookback=8,
            horizon_bars=5,
            sample_points=[(2, 1.0), (10, 1.0), (18, 1.0)],
        )
        # (2,..) too early; (18,..) label_idx=23 >= 20 → both dropped; only (10,) kept
        assert [m["anchor_idx"] for m in meta] == [10]


def test_label_horizon_bars():
    assert label_horizon_bars("1h", days=1.0) == 24
    assert label_horizon_bars("1d", days=1.0) == 1
    assert label_horizon_bars("1h", days=0.5) == 12
