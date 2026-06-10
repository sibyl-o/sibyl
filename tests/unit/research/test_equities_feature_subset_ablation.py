"""Tests for per-challenger equities feature-subset ablation (flywheel audit #3).

Before this, every equities challenger scored the identical full-feature
``equities_v7`` artifact, so the leaderboard couldn't tell them apart
(byte-identical IC). Honoring ``ChallengerSpec.feature_subset`` as a score-time
ablation — non-subset model features fed as NaN — makes subset-bearing
challengers score their own restricted view.
"""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import patch

import pandas as pd

from sibyl.domains.equities.backtest import ValueScorer


class _SumModel:
    """Toy model: prediction = sum of non-NaN feature values, so the output
    changes when ablation NaNs out a feature."""

    def predict(self, df: pd.DataFrame):
        return [float(df.iloc[0].fillna(0.0).sum())]


def _scorer_with(feature_names: list[str]) -> ValueScorer:
    # Bypass __init__ (which loads a model from disk) — we only exercise
    # predict_features here.
    s = object.__new__(ValueScorer)
    s._model = _SumModel()
    s._feature_names = feature_names
    return s


class TestPredictFeaturesAblation:
    def test_full_feature_set_when_no_subset(self):
        s = _scorer_with(["a", "b", "c"])
        out = s.predict_features({"a": 1.0, "b": 2.0, "c": 3.0})
        assert out == 6.0

    def test_subset_ablates_others_to_nan(self):
        s = _scorer_with(["a", "b", "c"])
        # Only "a" allowed → b, c become NaN → sum = 1.0 (different from 6.0).
        out = s.predict_features({"a": 1.0, "b": 2.0, "c": 3.0}, allowed_features=["a"])
        assert out == 1.0

    def test_different_subsets_give_different_scores(self):
        s = _scorer_with(["a", "b", "c"])
        feats = {"a": 1.0, "b": 2.0, "c": 3.0}
        only_a = s.predict_features(feats, allowed_features=["a"])
        only_c = s.predict_features(feats, allowed_features=["c"])
        # This is the whole point: two challengers with different subsets must
        # NOT score identically.
        assert only_a != only_c

    def test_empty_subset_is_full_feature_set(self):
        s = _scorer_with(["a", "b"])
        # Falsy allowed_features = legacy behaviour (no ablation).
        assert s.predict_features({"a": 1.0, "b": 2.0}, allowed_features=[]) == 3.0

    def test_subset_feature_absent_from_dict_is_nan(self):
        s = _scorer_with(["a", "b"])
        # "a" allowed but missing from the dict → NaN → 0; b ablated → 0.
        assert s.predict_features({"b": 2.0}, allowed_features=["a"]) == 0.0

    def test_feature_names_property_is_a_copy(self):
        s = _scorer_with(["a", "b"])
        names = s.feature_names
        names.append("c")
        assert s.feature_names == ["a", "b"]  # internal list untouched


class TestEquitiesScorerForwardsSubset:
    """The registry adapter must forward feature_subset to the round scorer."""

    def _capture(self):
        captured: dict = {}

        def _fake_score_round(**kwargs):
            captured.update(kwargs)
            from sibyl.research.tournament import RoundResult

            return RoundResult(
                challenger_name=kwargs["challenger_name"],
                round_at=kwargs["as_of"],
                ic=0.1,
                n_observations=10,
                n_tickers=10,
            )

        return captured, _fake_score_round

    def test_forwards_feature_subset_from_payload(self):
        from sibyl.research import tournament_registry as reg

        captured, fake = self._capture()
        now = datetime(2026, 6, 1, tzinfo=UTC).isoformat()
        payload = {
            "challenger_name": "hyp-1-value-tilt",
            "domain": "equities",
            "feature_subset": ["pe_ratio", "book_to_market"],
        }
        with patch.object(reg, "score_round_for_challenger", fake):
            reg._equities_scorer(payload, now)
        assert captured["feature_subset"] == ["pe_ratio", "book_to_market"]

    def test_none_subset_when_absent(self):
        from sibyl.research import tournament_registry as reg

        captured, fake = self._capture()
        now = datetime(2026, 6, 1, tzinfo=UTC).isoformat()
        payload = {"challenger_name": "baseline", "domain": "equities"}
        with patch.object(reg, "score_round_for_challenger", fake):
            reg._equities_scorer(payload, now)
        assert captured["feature_subset"] is None

    def test_non_list_subset_coerced_to_none(self):
        from sibyl.research import tournament_registry as reg

        captured, fake = self._capture()
        now = datetime(2026, 6, 1, tzinfo=UTC).isoformat()
        payload = {"challenger_name": "x", "domain": "equities", "feature_subset": "oops"}
        with patch.object(reg, "score_round_for_challenger", fake):
            reg._equities_scorer(payload, now)
        assert captured["feature_subset"] is None


class TestScoreRoundAblationNote:
    """score_round_for_challenger overlap handling + RoundResult.notes."""

    def _patches(self, feature_names, allowed_capture):
        from unittest.mock import MagicMock

        tickers = ["AAPL", "MSFT", "NVDA"]
        scores = {"AAPL": 1.0, "MSFT": 2.0, "NVDA": 3.0}
        as_of_p = dict.fromkeys(tickers, 100.0)
        fwd_p = {"AAPL": 110.0, "MSFT": 120.0, "NVDA": 130.0}

        scorer = MagicMock()
        scorer.feature_names = feature_names
        scorer.build_features.side_effect = lambda t, *_a, **_k: {"_ticker": t}

        def _predict(feats, allowed_features=None):
            allowed_capture.append(allowed_features)
            return scores.get(feats["_ticker"])

        scorer.predict_features.side_effect = _predict

        def _load_prices(ticker, _s, _e):
            rows = [
                {"date": pd.Timestamp("2024-01-01", tz="UTC"), "close": as_of_p[ticker]},
                {"date": pd.Timestamp("2024-09-01", tz="UTC"), "close": fwd_p[ticker]},
            ]
            return pd.DataFrame(rows)

        store = MagicMock()
        store.load_prices.side_effect = _load_prices
        universe = MagicMock()
        universe.get_tickers.return_value = tickers
        universe.sector_map = {}
        return (
            patch("sibyl.domains.equities.backtest.ValueScorer", return_value=scorer),
            patch("sibyl.domains.equities.data.store.EquityDataStore", return_value=store),
            patch("sibyl.domains.equities.data.universe.EquityUniverse", return_value=universe),
        )

    def test_overlapping_subset_ablates_and_notes(self):
        from sibyl.research.tournament import score_round_for_challenger

        allowed: list = []
        sp, stp, up = self._patches(["pe_ratio", "momentum", "size"], allowed)
        with sp, stp, up:
            result = score_round_for_challenger(
                challenger_name="ch",
                model_dir="models/equities_v7",
                as_of="2024-01-15",
                horizon_days=252,
                feature_subset=["pe_ratio", "not_a_model_feature"],
            )
        # Only the overlapping feature is allowed; "not_a_model_feature" dropped.
        assert allowed and allowed[0] == ["pe_ratio"]
        assert "ablation: 1/2 subset features in model" in result.notes

    def test_no_overlap_falls_back_to_baseline_note(self):
        from sibyl.research.tournament import score_round_for_challenger

        allowed: list = []
        sp, stp, up = self._patches(["pe_ratio", "momentum"], allowed)
        with sp, stp, up:
            result = score_round_for_challenger(
                challenger_name="ch",
                model_dir="models/equities_v7",
                as_of="2024-01-15",
                horizon_days=252,
                feature_subset=["brand_new_feature"],  # not in model
            )
        # No overlap → baseline scoring (allowed_features None), explicit note.
        assert allowed and allowed[0] is None
        assert "no overlap with model features" in result.notes

    def test_no_subset_is_plain_baseline(self):
        from sibyl.research.tournament import score_round_for_challenger

        allowed: list = []
        sp, stp, up = self._patches(["pe_ratio", "momentum"], allowed)
        with sp, stp, up:
            result = score_round_for_challenger(
                challenger_name="ch",
                model_dir="models/equities_v7",
                as_of="2024-01-15",
                horizon_days=252,
            )
        assert allowed and allowed[0] is None
        assert "ablation" not in result.notes
