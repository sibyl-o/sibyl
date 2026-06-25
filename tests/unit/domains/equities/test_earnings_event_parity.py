"""Train/score parity + wiring tests for the earnings-EVENT features.

The 4 features produced by ``EarningsFetcher.compute_earnings_event_signals``
(``days_since_earnings``, ``earnings_drift_5d``, ``earnings_drift_20d``,
``surprise_vs_history``) are computed at TRAIN + tournament-score time via
``equity_feature_assembly.build_feature_row``, but the LIVE score paths
(``model._extract_features`` and the Festina ``score_equities_v7_impl`` batch
scorer) built feature vectors directly and never computed them — so a promoted
earnings challenger would serve them as NaN. The exact gkx-class
present-at-train / NaN-at-serve skew (#548/#559/#560).

CRITICAL: ``EquityDataStore._load_df`` loads every ``date`` column as tz-AWARE
UTC. These tests therefore run BOTH tz-naive (legacy fixture) and tz-AWARE UTC
(real store dtype) so a naive-only suite can't give false confidence that the
wire works while production (tz-aware) silently serves NaN. They also include a
FUTURE scheduled-earnings row (the FMP parquet carries the next scheduled date)
to pin that it's PIT-excluded from drift / days_since.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.equities.data.earnings_fetcher import EarningsFetcher

EVENT_KEYS = (
    "days_since_earnings",
    "earnings_drift_5d",
    "earnings_drift_20d",
    "surprise_vs_history",
)


def _earnings_fixture(tzmode: str = "naive", include_future: bool = False):
    """Prices with ≥21 post-earnings trading days + 3 quarters of earnings so all
    4 event features are non-NaN. ``tzmode`` ∈ {"naive","utc"} selects the date
    dtype — "utc" matches the real EquityDataStore loader. ``include_future`` adds
    a scheduled (post-as_of) earnings row that must be PIT-excluded.
    Returns (prices_df, earnings_df, as_of)."""
    tz = "UTC" if tzmode == "utc" else None
    rng = np.random.default_rng(7)
    dates = pd.bdate_range("2024-01-02", periods=120, tz=tz)
    close = 100.0 * np.cumprod(1 + rng.normal(0.0004, 0.016, 120))
    prices_df = pd.DataFrame(
        {
            "date": dates,
            "close": close,
            "high": close * (1 + rng.uniform(0, 0.02, 120)),
            "low": close * (1 - rng.uniform(0, 0.02, 120)),
            "volume": rng.integers(1_000_000, 20_000_000, 120).astype(float),
        }
    )
    earn_dates = ["2024-05-01", "2024-02-01", "2023-11-01"]
    surprises = [5.0, 2.0, -1.0]
    if include_future:
        # Next scheduled earnings — AFTER the last price (must be PIT-excluded).
        earn_dates = ["2024-08-01", *earn_dates]
        surprises = [99.0, *surprises]
    earnings_df = pd.DataFrame(
        {
            "date": pd.to_datetime(earn_dates, utc=(tz == "UTC")),
            "surprise_pct": surprises,
        }
    )
    as_of = dates[-1]
    return prices_df, earnings_df, as_of


def _golden(prices_df, earnings_df, as_of):
    """Producer reference on PIT-filtered earnings (the live path filters too)."""
    earn_pit = earnings_df[earnings_df["date"] <= as_of]
    return EarningsFetcher.compute_earnings_event_signals(
        earn_pit.to_dict("records"), prices_df, as_of=as_of
    )


class TestProducerGolden:
    def test_all_four_features_non_nan_on_dense_data(self):
        prices_df, earnings_df, as_of = _earnings_fixture()
        out = _golden(prices_df, earnings_df, as_of)
        for k in EVENT_KEYS:
            assert k in out
            assert not np.isnan(out[k]), f"{k} should be non-NaN on dense fixture data"
        assert out["surprise_vs_history"] == np.float64((5.0 - 0.5) / np.std([2.0, -1.0], ddof=1))


class TestModelScorePathParity:
    @pytest.mark.parametrize("tzmode", ["naive", "utc"])
    def test_extract_features_overwrites_nan_with_producer_values(self, tzmode):
        """The live model path must compute the 4 event features identically to
        the producer (train==score), overwriting the extractor's NaN — on BOTH
        tz-naive and the real tz-aware-UTC store dtype."""
        from sibyl.domains.equities.model import EquitiesPredictionModel

        prices_df, earnings_df, as_of = _earnings_fixture(tzmode)
        golden = _golden(prices_df, earnings_df, as_of)

        model = EquitiesPredictionModel()
        mock_extractor = MagicMock()
        mock_extractor.extract.return_value = {**{k: float("nan") for k in EVENT_KEYS}, "pe": 0.5}
        model._feature_extractor = mock_extractor

        context = {
            "prices": prices_df,
            "earnings": earnings_df,
            "fundamentals": {"pe": 15.0},
            "as_of": as_of,
        }
        result = model._extract_features("AAPL", context)

        for k in EVENT_KEYS:
            assert not np.isnan(result[k]), f"{k} NaN at live score ({tzmode}) — the gkx-class trap"
            np.testing.assert_allclose(result[k], golden[k], rtol=1e-12, atol=1e-12)

    def test_future_scheduled_earnings_is_pit_excluded(self):
        """The FMP parquet carries the next scheduled (future) earnings row; the
        live path must PIT-exclude it (else last_earn lands in the future → NaN
        drift / leak). tz-aware dtype + tz-aware as_of = the last price date, so
        the 2024-08-01 scheduled row is genuinely after as_of."""
        from sibyl.domains.equities.model import EquitiesPredictionModel

        prices_df, earnings_df, as_of = _earnings_fixture("utc", include_future=True)
        # golden PIT-filters with the same tz-aware as_of → 2024-08-01 excluded.
        golden = _golden(prices_df, earnings_df, as_of)

        model = EquitiesPredictionModel()
        mock_extractor = MagicMock()
        mock_extractor.extract.return_value = {k: float("nan") for k in EVENT_KEYS}
        model._feature_extractor = mock_extractor
        result = model._extract_features(
            "AAPL", {"prices": prices_df, "earnings": earnings_df, "as_of": as_of}
        )

        # Future row (surprise 99.0) excluded → drift reflects the 2024-05-01 print,
        # not the scheduled 2024-08-01 one (which would give NaN drift).
        for k in ("earnings_drift_5d", "earnings_drift_20d"):
            assert not np.isnan(result[k]), f"{k} NaN — future earnings not PIT-excluded"
            np.testing.assert_allclose(result[k], golden[k], rtol=1e-12, atol=1e-12)

    def test_no_earnings_context_leaves_features_as_extractor_returned(self):
        from sibyl.domains.equities.model import EquitiesPredictionModel

        model = EquitiesPredictionModel()
        mock_extractor = MagicMock()
        mock_extractor.extract.return_value = {"earnings_drift_5d": float("nan"), "pe": 0.5}
        model._feature_extractor = mock_extractor

        result = model._extract_features("AAPL", {"prices": "x"})  # no 'earnings'
        assert np.isnan(result["earnings_drift_5d"])
        assert result["pe"] == 0.5


class TestFestinaScorerGuard:
    @pytest.mark.parametrize("tzmode", ["naive", "utc"])
    def test_earnings_features_populated_in_batch(self, tmp_path, tzmode):
        """The production Festina batch scorer must compute the earnings-event
        features itself — on BOTH tz-naive and the real tz-aware-UTC store dtype."""
        from sibyl.cli.equities_cli import score_equities_v7_impl

        prices_df, earnings_df, _ = _earnings_fixture(tzmode)
        tickers = ["AAPL"]
        feature_names = ["pe", "earnings_drift_5d", "days_since_earnings", "surprise_vs_history"]

        store = MagicMock()
        store.load_prices.side_effect = lambda t: prices_df  # ticker + SPY
        store.load_fundamentals.return_value = pd.DataFrame(
            {"date": [pd.Timestamp("2024-01-01")], "pe": [15.0]}
        )
        store.load_earnings.return_value = earnings_df

        extractor = MagicMock()
        extractor.extract.return_value = {"pe": 0.5}

        model = MagicMock()
        model.feature_names = feature_names
        model.predict.return_value = np.array([0.7])

        universe = tmp_path / "universe.txt"
        universe.write_text("\n".join(tickers))

        with (
            patch("sibyl.domains.equities.data.store.EquityDataStore", return_value=store),
            patch(
                "sibyl.domains.equities.extractor.EquitiesFeatureExtractor",
                return_value=extractor,
            ),
            patch("sibyl.domains.equities.model.EquitiesPredictionModel", return_value=model),
        ):
            score_equities_v7_impl(
                universe_file=str(universe),
                out=str(tmp_path / "preds.json"),
                model_dir="models/equities_v7",
                data_dir=str(tmp_path),
                min_price_history=30,
            )

        batch_df = model.predict.call_args[0][0]
        for k in ("earnings_drift_5d", "days_since_earnings", "surprise_vs_history"):
            assert k in batch_df.columns
            assert not np.isnan(batch_df[k].iloc[0]), (
                f"{k} ({tzmode}) must be computed by the Festina scorer, not served as NaN"
            )
