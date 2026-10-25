"""Tests for the NFL XGBoost prediction model."""

from __future__ import annotations

from unittest.mock import MagicMock

import numpy as np
import pytest

from sibyl.domains.base import ContractMetadata
from sibyl.domains.nfl.model import NFLPredictionModel, _normal_cdf

# --- Helper ---


def _make_metadata(contract_type: str = "win", **extra) -> ContractMetadata:
    return ContractMetadata(
        domain="nfl",
        contract_type=contract_type,
        raw_id="KXNFL-26-TEST",
        extra=extra,
    )


# --- Normal CDF tests (math.erfc replacement for scipy) ---


class TestNormalCDF:
    def test_at_zero(self):
        assert _normal_cdf(0.0) == pytest.approx(0.5, abs=1e-10)

    def test_positive(self):
        # P(X < 1) ≈ 0.8413
        assert _normal_cdf(1.0) == pytest.approx(0.8413, abs=0.001)

    def test_negative(self):
        # P(X < -1) ≈ 0.1587
        assert _normal_cdf(-1.0) == pytest.approx(0.1587, abs=0.001)

    def test_far_positive(self):
        assert _normal_cdf(5.0) > 0.999

    def test_far_negative(self):
        assert _normal_cdf(-5.0) < 0.001

    def test_symmetry(self):
        assert _normal_cdf(1.5) + _normal_cdf(-1.5) == pytest.approx(1.0, abs=1e-10)

    def test_with_custom_loc_scale(self):
        # P(X < 3 | mean=3, std=1) = 0.5
        assert _normal_cdf(3.0, loc=3.0, scale=1.0) == pytest.approx(0.5, abs=1e-10)


# --- Model loading ---


class TestModelInit:
    def test_default_init(self):
        model = NFLPredictionModel()
        assert model._model_dir == ""
        assert model._loaded is False

    def test_predict_without_load_returns_default(self):
        model = NFLPredictionModel()
        meta = _make_metadata(home_team="KC", away_team="BAL")
        prob = model.predict("KXNFL-26-WIN-KC", meta)
        assert prob == 0.5

    def test_predict_full_without_load(self):
        model = NFLPredictionModel()
        meta = _make_metadata(home_team="KC", away_team="BAL")
        result = model.predict_full("KXNFL-26-WIN-KC", meta)
        assert result["probability"] == 0.5
        assert result["confidence"] == 0.0


class TestModelWithMocks:
    """Test model behavior with mocked XGBoost models."""

    @pytest.fixture
    def model_with_mocks(self):
        model = NFLPredictionModel()
        model._spread_model = MagicMock()
        model._total_model = MagicMock()
        model._win_prob_model = MagicMock()
        model._feature_names = [f"feat_{i}" for i in range(382)]
        model._spread_std = 13.5
        model._total_std = 13.1
        model._loaded = True

        # Mock predictions
        model._spread_model.predict.return_value = np.array([3.5])  # home favored by 3.5
        model._total_model.predict.return_value = np.array([45.0])  # total 45
        model._win_prob_model.predict_proba.return_value = np.array([[0.35, 0.65]])  # 65% home win

        # Mock feature extractor to avoid DB access
        model._feature_extractor = MagicMock()
        model._feature_extractor.extract.return_value = {f"feat_{i}": 0.0 for i in range(382)}

        return model

    def test_predict_win_contract(self, model_with_mocks):
        meta = _make_metadata("win", home_team="KC", away_team="BAL")
        result = model_with_mocks.predict_full("KXNFL-26-WIN-KC", meta, week=5)
        assert result["probability"] == pytest.approx(0.65, abs=0.01)
        assert result["home_win_probability"] == pytest.approx(0.65, abs=0.01)
        assert result["home_spread"] == pytest.approx(3.5, abs=0.1)
        assert result["total_points"] == pytest.approx(45.0, abs=0.1)

    def test_predict_spread_contract(self, model_with_mocks):
        meta = _make_metadata("spread", home_team="KC", away_team="BAL", line=-3.0)
        result = model_with_mocks.predict_full("KXNFL-26-SPREAD-KC", meta, week=5)
        # home_spread=3.5, line=-3.0 (read as home -3, a book line) → Phi(0.5/13.5) ≈ 0.51
        assert 0.01 <= result["probability"] <= 0.99

    def test_predict_total_contract(self, model_with_mocks):
        meta = _make_metadata("total", home_team="KC", away_team="BAL", line=44.5)
        result = model_with_mocks.predict_full("KXNFL-26-TOTAL-KC", meta, week=5)
        # total=45.0, line=44.5 → P(total > 44.5) = P(0.5/13.1) ≈ 0.51
        assert 0.01 <= result["probability"] <= 0.99

    def test_predict_unknown_type_returns_half(self, model_with_mocks):
        meta = _make_metadata("exotic", home_team="KC", away_team="BAL")
        result = model_with_mocks.predict_full("KXNFL-26-EXOTIC-KC", meta, week=5)
        assert result["probability"] == 0.5

    def test_missing_away_team_non_win_returns_default(self, model_with_mocks):
        """Non-WIN contracts with missing away_team should return default 0.5."""
        meta = _make_metadata("spread", home_team="KC")
        result = model_with_mocks.predict_full("KXNFL-26-SPREAD-KC", meta, week=5)
        assert result["probability"] == 0.5
        assert result["confidence"] == 0.0

    def test_missing_away_team_win_refuses(self, model_with_mocks):
        """A WIN ticker with no opponent is unscoreable — refuse, don't fabricate.

        Was ``test_missing_away_team_win_proceeds``, which asserted the exact
        behaviour that minted the 6,265-row alpha-ledger contamination: the
        opponent-less legacy ``KXNFL-{YY}-WIN-{TEAM}`` shape was exempted from
        the away-team guard, so a MATCHUP model scored a one-sided feature
        vector and returned a real-looking probability at confidence 0.325.
        """
        meta = _make_metadata("win", home_team="KC")
        result = model_with_mocks.predict_full("KXNFL-26-WIN-KC", meta, week=5)
        assert result["probability"] == 0.5
        assert result["confidence"] == 0.0

    def test_feature_vector_ordering(self, model_with_mocks):
        """Features must be passed in training order."""
        meta = _make_metadata("win", home_team="KC", away_team="BAL")
        model_with_mocks._feature_extractor = MagicMock()
        model_with_mocks._feature_extractor.extract.return_value = {
            f"feat_{i}": float(i) for i in range(382)
        }
        model_with_mocks.predict_full("KXNFL-26-WIN-KC", meta, week=5)
        # Verify spread model received correctly ordered features
        call_args = model_with_mocks._spread_model.predict.call_args[0][0]
        assert call_args.shape == (1, 382)

    def test_confidence_from_spread_std(self, model_with_mocks):
        meta = _make_metadata("win", home_team="KC", away_team="BAL")
        result = model_with_mocks.predict_full("KXNFL-26-WIN-KC", meta, week=5)
        expected_confidence = max(0.1, 1.0 - (13.5 / 20.0))
        assert result["confidence"] == pytest.approx(expected_confidence, abs=0.01)


class TestModelUnload:
    def test_unload(self):
        model = NFLPredictionModel()
        model._loaded = True
        model._spread_model = MagicMock()
        model.unload()
        assert model._loaded is False
        assert model._spread_model is None


class TestSetModel:
    def test_set_model_injection(self):
        model = NFLPredictionModel()
        mock_model = MagicMock()
        mock_model.predict.return_value = [0.0]
        mock_model.predict_proba.return_value = [[0.5, 0.5]]
        model.set_model(mock_model)
        assert model._spread_model is mock_model


class TestV5CalibrationPath:
    """v5 (panel-ruled): beta calibration is the FINAL win-prob transform —
    the 60/40 Bayesian blend is gone, so nothing uncalibrated mixes in after
    the calibrator and the calibration guarantee holds at serving time."""

    @pytest.fixture
    def model_with_mocks(self):
        model = NFLPredictionModel()
        model._spread_model = MagicMock()
        model._total_model = MagicMock()
        model._win_prob_model = MagicMock()
        model._feature_names = [f"feat_{i}" for i in range(382)]
        model._spread_std = 13.5
        model._total_std = 13.1
        model._loaded = True
        model._spread_model.predict.return_value = np.array([3.5])
        model._total_model.predict.return_value = np.array([45.0])
        model._win_prob_model.predict_proba.return_value = np.array([[0.35, 0.65]])
        model._feature_extractor = MagicMock()
        model._feature_extractor.extract.return_value = {f"feat_{i}": 0.0 for i in range(382)}
        return model

    def test_beta_cal_output_is_final_win_prob(self, model_with_mocks):
        # The calibrator's output must reach the result UNMIXED — pre-v5 a
        # 60/40 blend with an uncalibrated Bayesian posterior sat after it.
        beta = MagicMock()
        beta.transform.return_value = 0.7
        model_with_mocks._beta_cal = beta
        meta = _make_metadata("win", home_team="KC", away_team="BAL")
        result = model_with_mocks.predict_full("KXNFL-26-WIN-KC", meta, week=5)
        beta.transform.assert_called_once()
        assert result["home_win_probability"] == pytest.approx(0.7, abs=1e-9)
        assert result["probability"] == pytest.approx(0.7, abs=1e-9)

    def test_no_bayesian_blend_artifacts_in_result(self, model_with_mocks):
        meta = _make_metadata("win", home_team="KC", away_team="BAL")
        result = model_with_mocks.predict_full("KXNFL-26-WIN-KC", meta, week=5)
        assert "bayesian_prob" not in result

    def test_venn_abers_interval_from_raw_score_win_contracts_only(self, model_with_mocks):
        # VA is fit on RAW val-split scores: the interval must be computed
        # from the raw pre-calibration win prob (0.65 here), never the
        # beta-calibrated one (0.7) — and only for WIN contracts (spread/
        # total probs are CDF-transformed quantities VA never saw).
        beta = MagicMock()
        beta.transform.return_value = 0.7
        model_with_mocks._beta_cal = beta
        va = MagicMock()
        va.predict_interval.return_value = (0.6, 0.72)
        model_with_mocks._venn_abers = va

        meta = _make_metadata("win", home_team="KC", away_team="BAL")
        result = model_with_mocks.predict_full("KXNFL-26-WIN-KC", meta, week=5)
        va.predict_interval.assert_called_once_with(pytest.approx(0.65))
        assert result["prob_lower"] == 0.6
        assert result["prob_upper"] == 0.72

        va.reset_mock()
        meta = _make_metadata("spread", home_team="KC", away_team="BAL", line=-3.0)
        result = model_with_mocks.predict_full("KXNFL-26-SPREAD-KC", meta, week=5)
        va.predict_interval.assert_not_called()
        assert result["prob_lower"] is None
        assert result["prob_upper"] is None

    def test_model_has_no_bayesian_expert_field(self):
        # The blend path is removed structurally, not just disabled.
        assert not hasattr(NFLPredictionModel(), "_bayesian_expert")


# --- Canonical Kalshi game ticker (KXNFLGAME-* → contract_type "moneyline") ---


@pytest.fixture
def scoring_model():
    """A loaded model whose classifier says P(home wins) = 0.65."""
    model = NFLPredictionModel()
    model._spread_model = MagicMock()
    model._total_model = MagicMock()
    model._win_prob_model = MagicMock()
    model._feature_names = [f"feat_{i}" for i in range(382)]
    model._spread_std = 13.5
    model._total_std = 13.1
    model._loaded = True
    model._spread_model.predict.return_value = np.array([3.5])
    model._total_model.predict.return_value = np.array([45.0])
    model._win_prob_model.predict_proba.return_value = np.array([[0.35, 0.65]])
    model._feature_extractor = MagicMock()
    model._feature_extractor.extract.return_value = {f"feat_{i}": 0.0 for i in range(382)}
    return model


class TestMoneylineContractType:
    """``KXNFLGAME-{YY}{MON}{DD}{AWAY}{HOME}-{TEAM}`` — the CURRENT Kalshi NFL
    game ticker — parses to ``contract_type="moneyline"``.

    Before this class existed, ``_contract_probability`` had no ``moneyline``
    branch at all: every real NFL game contract fell through to the terminal
    ``return 0.5`` while ``confidence`` stayed at 0.325, so the trained
    classifier's output was silently discarded and the book would have traded a
    fabricated coin-flip on every game of the season. NHL already wires exactly
    this branch (``domains/nhl/model.py::_contract_probability``), and the NFL
    parser has always emitted the ``is_home`` flag nothing read.
    """

    def test_home_side_uses_home_win_probability(self, scoring_model):
        meta = _make_metadata("moneyline", home_team="BAL", away_team="KC", is_home=True)
        result = scoring_model.predict_full("KXNFLGAME-26SEP08KCBAL-BAL", meta, week=1)
        assert result["probability"] == pytest.approx(0.65, abs=1e-9)

    def test_away_side_is_the_complement(self, scoring_model):
        """Kalshi lists BOTH teams as separate YES contracts; the away-team
        contract's YES probability is 1 - P(home wins)."""
        meta = _make_metadata("moneyline", home_team="BAL", away_team="KC", is_home=False)
        result = scoring_model.predict_full("KXNFLGAME-26SEP08KCBAL-KC", meta, week=1)
        assert result["probability"] == pytest.approx(0.35, abs=1e-9)

    def test_home_and_away_sides_sum_to_one(self, scoring_model):
        home = scoring_model.predict_full(
            "KXNFLGAME-26SEP08KCBAL-BAL",
            _make_metadata("moneyline", home_team="BAL", away_team="KC", is_home=True),
            week=1,
        )["probability"]
        away = scoring_model.predict_full(
            "KXNFLGAME-26SEP08KCBAL-KC",
            _make_metadata("moneyline", home_team="BAL", away_team="KC", is_home=False),
            week=1,
        )["probability"]
        # Guard against the vacuous 0.5 + 0.5 pass the missing branch produced.
        assert home != pytest.approx(0.5, abs=1e-6)
        assert home + away == pytest.approx(1.0, abs=1e-9)

    def test_unknown_side_refuses_rather_than_guessing(self, scoring_model):
        """No ``is_home`` ⇒ we do not know which side YES pays. Fail closed —
        defaulting to the home side would silently invert half the book."""
        meta = _make_metadata("moneyline", home_team="BAL", away_team="KC")
        result = scoring_model.predict_full("KXNFLGAME-26SEP08KCBAL-BAL", meta, week=1)
        assert result["probability"] == 0.5
        assert result["confidence"] == 0.0

    def test_venn_abers_interval_flips_for_the_away_side(self, scoring_model):
        va = MagicMock()
        va.predict_interval.return_value = (0.60, 0.72)
        scoring_model._venn_abers = va
        meta = _make_metadata("moneyline", home_team="BAL", away_team="KC", is_home=False)
        result = scoring_model.predict_full("KXNFLGAME-26SEP08KCBAL-KC", meta, week=1)
        # VA is fit on raw P(home wins); the away contract's interval is the
        # reflected one, and must bracket the reported 0.35.
        assert result["prob_lower"] == pytest.approx(0.28, abs=1e-9)
        assert result["prob_upper"] == pytest.approx(0.40, abs=1e-9)


class TestMoneylineAttestsWhichEventItPrices:
    """prob_convention (PR-1): the model declares ``yes_prob_attested_by`` ONLY for the
    moneyline branch, whose value is traced as P(ticker team wins) = P(YES) via ``is_home``
    (``_contract_probability``). Spread, total, 'win' and futures are untraced, so they
    stay undeclared and their ledger rows land 'unknown'."""

    @pytest.mark.parametrize("is_home", [True, False])
    def test_a_moneyline_contract_attests(self, scoring_model, is_home):
        meta = _make_metadata("moneyline", home_team="BAL", away_team="KC", is_home=is_home)
        result = scoring_model.predict_full("KXNFLGAME-26SEP08KCBAL-BAL", meta, week=1)
        assert result["confidence"] > 0.0
        assert result.get("yes_prob_attested_by") == "nfl.moneyline_ticker_team", result

    def test_an_unknown_side_refuses_and_does_not_attest(self, scoring_model):
        meta = _make_metadata("moneyline", home_team="BAL", away_team="KC")
        result = scoring_model.predict_full("KXNFLGAME-26SEP08KCBAL-BAL", meta, week=1)
        assert "yes_prob_attested_by" not in result, result

    @pytest.mark.parametrize(
        ("contract_type", "extra"),
        [
            ("spread", {"line": 3.5}),
            ("total", {"line": 45.5}),
            ("win", {}),
        ],
    )
    def test_untraced_contract_types_do_not_attest(self, scoring_model, contract_type, extra):
        meta = _make_metadata(contract_type, home_team="BAL", away_team="KC", **extra)
        result = scoring_model.predict_full("KXNFL-26-TEST", meta, week=1)
        assert result["confidence"] > 0.0, "the untraced type must still price, or this is vacuous"
        assert "yes_prob_attested_by" not in result, result


class TestFuturesContractsRefuse:
    """NFL season futures have no trained model — the game classifier's
    P(home wins) is not P(team wins the Super Bowl).

    MLB already short-circuits its futures types to an honest zero-confidence
    stub (``domains/mlb/model.py``); NFL did not, so every futures ticker got
    ``confidence = max(0.1, 1 - 13.5/20) = 0.325`` on a hardcoded 0.5 — a
    fake-confident coin flip that the risk ladder happily sized.
    """

    @pytest.mark.parametrize(
        "contract_type",
        ["super_bowl", "afc_championship", "nfc_championship", "division", "mvp", "win_total"],
    )
    def test_futures_return_zero_confidence(self, scoring_model, contract_type):
        # A full matchup in ``extra`` deliberately DEFEATS the incidental
        # missing-away_team guard, so this asserts a real futures short-circuit
        # rather than passing for an unrelated reason.
        meta = _make_metadata(
            contract_type, team="KC", home_team="KC", away_team="BAL", season=2026, line=11.5
        )
        result = scoring_model.predict_full(f"KX-{contract_type}-KC", meta, week=1)
        assert result["probability"] == 0.5
        assert result["confidence"] == 0.0

    def test_futures_never_reach_the_feature_extractor(self, scoring_model):
        meta = _make_metadata("super_bowl", team="KC", home_team="KC", away_team="BAL", season=2026)
        scoring_model.predict_full("KXSB-26-KC", meta, week=1)
        scoring_model._feature_extractor.extract.assert_not_called()


class TestOpponentFromContext:
    """A caller that knows the matchup out-of-band (the legacy per-game
    ``KXNFL-{YY}-WIN-{TEAM}`` shape carries the opponent in its EVENT ticker,
    not its contract id) can supply it via ``**context`` — the same seam
    ``domains/mlb/model.py`` already offers. Without it the model refuses."""

    def test_context_away_team_is_used_for_feature_extraction(self, scoring_model):
        meta = _make_metadata("win", home_team="KC")
        result = scoring_model.predict_full("KXNFL-26-WIN-KC", meta, week=5, away_team="BAL")
        assert result["confidence"] > 0.0
        scoring_model._feature_extractor.extract.assert_called_once_with("KC", "BAL", 2026, 5)


class TestLoadFailsLoudOnExplicitModelDir:
    """A configured ``model_dir`` that cannot be loaded must RAISE.

    ``configs/paper_nfl.toml`` sets ``model_dir = "@production"``, so the
    artifact path is registry-controlled and changes the moment a promotion
    lands. ``load()`` used to treat a missing/unloadable artifact as a no-op
    (one INFO line, ``_loaded`` stays False), and ``predict_full`` then returned
    ``{"probability": 0.5, "confidence": 0.0}`` for every contract forever —
    the domain silently became a no-op and the alpha ledger stopped recording
    with no error anywhere. ``DomainRegistry.get_model`` already wraps
    ``load()`` in try/except and caches ``None``, so raising is loud AND safe.
    """

    def test_missing_explicit_model_dir_raises(self, tmp_path):
        from sibyl.domains.nfl.model import NFLModelLoadError

        model = NFLPredictionModel(model_dir=str(tmp_path / "nfl_lf4_20260711"))
        with pytest.raises(NFLModelLoadError, match="does not exist"):
            model.load()

    def test_unloadable_artifacts_raise(self, tmp_path):
        from sibyl.domains.nfl.model import NFLModelLoadError

        model_dir = tmp_path / "half_a_model"
        model_dir.mkdir()
        (model_dir / "spread_model.json").write_text("{}")  # dir exists, artifacts broken
        model = NFLPredictionModel(model_dir=str(model_dir))
        with pytest.raises(NFLModelLoadError):
            model.load()

    def test_no_model_dir_stays_fail_soft(self, monkeypatch, tmp_path):
        """The bundled-default path (dev/test, no config) keeps its fail-soft
        contract — only an EXPLICITLY configured dir is a misconfiguration."""
        import sibyl.domains.nfl.model as nfl_model

        monkeypatch.setattr(nfl_model, "_default_model_dir", lambda: tmp_path / "absent")
        model = NFLPredictionModel()
        model.load()  # must not raise
        assert model._loaded is False

    def test_domain_registry_absorbs_the_raise(self, tmp_path):
        """The raise must surface as a loud registry failure, never as a crash
        on the trade path."""
        from sibyl.domains.nfl.plugin import NFLDomainPlugin
        from sibyl.domains.registry import DomainRegistry

        registry = DomainRegistry()
        registry.register(NFLDomainPlugin(model_dir=str(tmp_path / "gone")))
        assert registry.get_model("nfl") is None
