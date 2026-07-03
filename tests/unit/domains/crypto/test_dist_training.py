"""Unit tests for dist_training: as-of leakage discipline, folds, proxy validation."""

from __future__ import annotations

from datetime import UTC, datetime

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.crypto.dist_training import (
    ProxyValidationResult,
    build_decision_row,
    fold_masks,
    make_walkforward_folds,
    validate_settle_proxy,
)


def _synthetic_prices(n_bars: int = 400, seed: int = 5) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    ts = pd.date_range("2026-01-01", periods=n_bars, freq="1h", tz="UTC")
    close = 100_000.0 * np.exp(np.cumsum(rng.normal(0, 0.004, n_bars)))
    return pd.DataFrame(
        {
            "timestamp": ts,
            "open": close * (1 + rng.normal(0, 0.0005, n_bars)),
            "high": close * 1.002,
            "low": close * 0.998,
            "close": close,
            "volume": rng.uniform(100, 1000, n_bars),
        }
    )


@pytest.fixture(scope="module")
def extractor():
    from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor

    return CryptoFeatureExtractor(interval="1h")


class TestLeakageDiscipline:
    def test_truncate_and_compare_byte_identical(self, extractor):
        """Features at t are identical whether or not future bars exist.

        The panel-required leakage test: build the feature row with the FULL
        price frame (future bars present) and with the frame truncated at t
        (no future bars) — every feature value must match exactly (bitwise;
        NaN == NaN). Only the target may differ (unresolvable when truncated).
        """
        prices = _synthetic_prices(400)
        t_idx = 300
        as_of = prices.iloc[t_idx]["timestamp"].to_pydatetime()
        truncated = prices.iloc[: t_idx + 1].copy()

        row_full = build_decision_row(
            extractor=extractor,
            prices=prices,
            asset="BTC",
            as_of=as_of,
            horizon_hours=24,
        )
        row_trunc = build_decision_row(
            extractor=extractor,
            prices=truncated,
            asset="BTC",
            as_of=as_of,
            horizon_hours=24,
        )
        assert row_full is not None and row_trunc is not None
        # Target resolvable only with future bars.
        assert row_full["y_log_return"] is not None
        assert row_trunc["y_log_return"] is None

        non_feature = {"y_log_return"}
        assert set(row_full) == set(row_trunc)
        for key in set(row_full) - non_feature:
            a, b = row_full[key], row_trunc[key]
            if isinstance(a, float) and isinstance(b, float):
                assert (a == b) or (np.isnan(a) and np.isnan(b)), (
                    f"feature {key!r} leaked future data: full={a!r} truncated={b!r}"
                )
            else:
                assert a == b, f"field {key!r} differs: full={a!r} truncated={b!r}"

    def test_supplementary_frames_sliced_as_of(self, extractor):
        """Funding data after as_of must not change the feature row."""
        prices = _synthetic_prices(300)
        t_idx = 250
        as_of = prices.iloc[t_idx]["timestamp"].to_pydatetime()
        past_funding = pd.DataFrame(
            {
                "timestamp": prices["timestamp"].iloc[:t_idx],
                "rate": np.linspace(1e-4, 5e-4, t_idx),
            }
        )
        future_rows = pd.DataFrame(
            {
                "timestamp": prices["timestamp"].iloc[t_idx + 1 :],
                "rate": np.full(len(prices) - t_idx - 1, 99.0),  # poison values
            }
        )
        with_future = pd.concat([past_funding, future_rows], ignore_index=True)

        row_a = build_decision_row(
            extractor=extractor,
            prices=prices,
            asset="BTC",
            as_of=as_of,
            horizon_hours=1,
            funding_rates=past_funding,
        )
        row_b = build_decision_row(
            extractor=extractor,
            prices=prices,
            asset="BTC",
            as_of=as_of,
            horizon_hours=1,
            funding_rates=with_future,
        )
        assert row_a is not None and row_b is not None
        for key in row_a:
            a, b = row_a[key], row_b[key]
            if isinstance(a, float) and isinstance(b, float):
                assert (a == b) or (np.isnan(a) and np.isnan(b)), key
            else:
                assert a == b, key

    def test_target_is_log_return_of_settle_close(self, extractor):
        prices = _synthetic_prices(300)
        t_idx = 200
        h = 6
        as_of = prices.iloc[t_idx]["timestamp"].to_pydatetime()
        row = build_decision_row(
            extractor=extractor, prices=prices, asset="BTC", as_of=as_of, horizon_hours=h
        )
        assert row is not None
        expected = float(np.log(prices.iloc[t_idx + h]["close"] / prices.iloc[t_idx]["close"]))
        assert row["y_log_return"] == pytest.approx(expected)
        assert row["spot"] == pytest.approx(float(prices.iloc[t_idx]["close"]))

    def test_no_spot_bar_returns_none(self, extractor):
        prices = _synthetic_prices(50)
        before_start = datetime(2025, 12, 1, tzinfo=UTC)
        assert (
            build_decision_row(
                extractor=extractor,
                prices=prices,
                asset="BTC",
                as_of=before_start,
                horizon_hours=1,
            )
            is None
        )


class TestWalkForwardFolds:
    def test_fold_geometry_and_embargo(self):
        t_min = pd.Timestamp("2026-01-01", tz="UTC")
        t_max = pd.Timestamp("2026-12-31", tz="UTC")
        folds = make_walkforward_folds(
            t_min,
            t_max,
            train_window_days=180,
            test_window_days=28,
            step_days=28,
            embargo_hours=24,
        )
        assert folds, "expected at least one fold in a year of data"
        for f in folds:
            assert f.test_start == f.train_end + pd.Timedelta(hours=24)
            assert f.test_end <= t_max
            assert f.train_end == f.train_start + pd.Timedelta(days=180)
        # Chronological, rolling forward by step_days.
        for a, b in zip(folds, folds[1:], strict=False):
            assert b.train_start == a.train_start + pd.Timedelta(days=28)

    def test_no_folds_when_window_exceeds_data(self):
        t_min = pd.Timestamp("2026-01-01", tz="UTC")
        assert (
            make_walkforward_folds(t_min, t_min + pd.Timedelta(days=30), train_window_days=180)
            == []
        )

    def test_settle_time_discipline_in_train_mask(self):
        """A row settling after train_end must NOT train (target leakage)."""
        t_min = pd.Timestamp("2026-01-01", tz="UTC")
        folds = make_walkforward_folds(
            t_min,
            t_min + pd.Timedelta(days=300),
            train_window_days=180,
            test_window_days=28,
            step_days=28,
            embargo_hours=24,
        )
        fold = folds[0]
        samples = pd.DataFrame(
            {
                "as_of": [
                    fold.train_end - pd.Timedelta(hours=30),  # settles pre-end → train
                    fold.train_end - pd.Timedelta(hours=10),  # settles post-end → excluded
                    fold.test_start + pd.Timedelta(hours=1),  # test row
                    fold.train_end + pd.Timedelta(hours=1),  # embargo gap → neither
                ],
                "horizon_hours": [24, 24, 24, 24],
            }
        )
        train_mask, test_mask = fold_masks(samples, fold)
        assert train_mask.tolist() == [True, False, False, False]
        assert test_mask.tolist() == [False, False, True, False]
        # No row is ever in both.
        assert not (train_mask & test_mask).any()


class TestProxyValidation:
    def _rows(self):
        settled = datetime(2026, 6, 1, 13, 0, tzinfo=UTC)
        return [
            # Proxy 100500 inside [100000, 101000] and outcome True → match.
            {
                "contract_id": "KXBTC-26JUN01-B100500",
                "strike_type": "between",
                "floor_strike": 100_000.0,
                "cap_strike": 101_000.0,
                "outcome": True,
                "settled_at": settled,
            },
            # Proxy inside bracket but outcome False → MISMATCH (tracking error).
            {
                "contract_id": "KXBTC-26JUN01-B100501",
                "strike_type": "between",
                "floor_strike": 100_000.0,
                "cap_strike": 101_000.0,
                "outcome": False,
                "settled_at": settled,
            },
            # greater bracket, proxy below floor, outcome False → match.
            {
                "contract_id": "KXBTC-26JUN01-T200000",
                "strike_type": "greater",
                "floor_strike": 200_000.0,
                "cap_strike": None,
                "outcome": False,
                "settled_at": settled,
            },
            # Unresolvable: unknown asset in contract id.
            {
                "contract_id": "KXFOO-26JUN01-B1",
                "strike_type": "less",
                "floor_strike": None,
                "cap_strike": 1.0,
                "outcome": True,
                "settled_at": settled,
            },
        ]

    def test_tracking_error_rate(self):
        result = validate_settle_proxy(self._rows(), lambda asset, ts: 100_500.0)
        assert result.n_checked == 3
        assert result.n_mismatch == 1
        assert result.n_unresolvable == 1
        assert result.tracking_error_rate == pytest.approx(1 / 3)

    def test_unresolvable_price_lookup(self):
        result = validate_settle_proxy(self._rows(), lambda asset, ts: None)
        assert result.n_checked == 0
        assert result.tracking_error_rate is None
        assert result.n_unresolvable == 4

    def test_to_dict_shape(self):
        d = ProxyValidationResult(10, 2, 1, note="x").to_dict()
        assert d["tracking_error_rate"] == pytest.approx(0.2)
        assert d["note"] == "x"
