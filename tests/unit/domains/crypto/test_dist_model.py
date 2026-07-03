"""Unit tests for the S4 distributional challenger core (dist_model)."""

from __future__ import annotations

import numpy as np
import pytest

from sibyl.domains.crypto.dist_model import (
    BRACKET_PROB_FLOOR,
    COHERENCE_TOL,
    CROSSING_RATE_WARN,
    DIST_ARCHITECTURE,
    GEOMETRY_FEATURES,
    QUANTILE_GRID,
    CoherenceError,
    CryptoDistModel,
    DistCohortPredictor,
    QuantileCDF,
    bracket_pmf_from_cdf,
    log_return_to_strike,
    model_feature_names,
    pinball_loss,
    repair_quantile_crossings,
    strike_to_log_return,
)

# ── quantile grid ─────────────────────────────────────────────────────────


class TestQuantileGrid:
    def test_49_levels_sorted_unique(self):
        assert len(QUANTILE_GRID) == 49
        assert list(QUANTILE_GRID) == sorted(set(QUANTILE_GRID))
        assert QUANTILE_GRID[0] == 0.01
        assert QUANTILE_GRID[-1] == 0.99

    def test_denser_near_median(self):
        grid = np.asarray(QUANTILE_GRID)
        center = grid[(grid >= 0.35) & (grid <= 0.65)]
        # 0.01-step center: 31 levels from 0.35 to 0.65 inclusive.
        assert len(center) == 31
        assert np.allclose(np.diff(center), 0.01)
        # Tails present on both sides.
        for tau in (0.01, 0.02, 0.03, 0.97, 0.98, 0.99):
            assert tau in QUANTILE_GRID

    def test_symmetric(self):
        grid = set(np.round(QUANTILE_GRID, 4))
        mirrored = {round(1.0 - t, 4) for t in grid}
        assert grid == mirrored


# ── crossing repair ───────────────────────────────────────────────────────


class TestRepairQuantileCrossings:
    def test_monotone_input_untouched_zero_rate(self):
        v = np.array([-0.05, -0.01, 0.0, 0.01, 0.05])
        repaired, rate = repair_quantile_crossings(v)
        assert rate == 0.0
        np.testing.assert_array_equal(repaired, v)

    def test_crossings_repaired_and_counted(self):
        v = np.array([-0.05, 0.01, -0.01, 0.02, 0.015])  # 2 adjacent violations
        repaired, rate = repair_quantile_crossings(v)
        assert np.all(np.diff(repaired) >= 0)
        assert rate == pytest.approx(2 / 4)
        # Sort repair preserves the multiset of values.
        np.testing.assert_array_equal(np.sort(v), repaired)

    def test_instability_threshold_documented(self):
        assert CROSSING_RATE_WARN == 0.05

    def test_rejects_nonfinite(self):
        with pytest.raises(ValueError, match="non-finite"):
            repair_quantile_crossings(np.array([0.0, np.nan, 1.0]))

    def test_rejects_wrong_shape(self):
        with pytest.raises(ValueError):
            repair_quantile_crossings(np.array([[0.0, 1.0]]))


# ── CDF ───────────────────────────────────────────────────────────────────


def _simple_cdf(values=None, levels=None, crossing_rate=0.0) -> QuantileCDF:
    levels = np.asarray(levels if levels is not None else [0.05, 0.25, 0.5, 0.75, 0.95])
    values = np.asarray(
        values if values is not None else [-0.04, -0.01, 0.0, 0.01, 0.04], dtype=float
    )
    return QuantileCDF(levels=levels, values=values, crossing_rate=crossing_rate)


class TestQuantileCDF:
    def test_cdf_monotone_over_sweep(self):
        cdf = _simple_cdf()
        xs = np.linspace(-0.1, 0.1, 501)
        ys = [cdf.cdf(x) for x in xs]
        assert all(b >= a for a, b in zip(ys, ys[1:], strict=False))
        assert all(0.0 <= y <= 1.0 for y in ys)

    def test_bounded_support_clamps_0_and_1(self):
        cdf = _simple_cdf()
        assert cdf.cdf(-1.0) == 0.0
        assert cdf.cdf(1.0) == 1.0
        assert cdf.p_above(-1.0) == 1.0
        assert cdf.p_above(1.0) == 0.0

    def test_interior_interpolation(self):
        cdf = _simple_cdf()
        assert cdf.cdf(0.0) == pytest.approx(0.5)
        # Midpoint of the (0.0 → 0.01, 0.5 → 0.75) segment.
        assert cdf.cdf(0.005) == pytest.approx(0.625)

    def test_rejects_non_monotone_values(self):
        with pytest.raises(ValueError, match="non-decreasing"):
            _simple_cdf(values=[-0.04, 0.01, -0.01, 0.02, 0.04])

    def test_rejects_shape_mismatch(self):
        with pytest.raises(ValueError, match="mismatch"):
            QuantileCDF(levels=np.array([0.1, 0.9]), values=np.array([0.0]))

    def test_pit_equals_cdf(self):
        cdf = _simple_cdf()
        assert cdf.pit(0.0) == cdf.cdf(0.0)

    def test_central_interval(self):
        cdf = _simple_cdf()
        lo, hi = cdf.central_interval(0.90)
        assert lo == pytest.approx(-0.04)
        assert hi == pytest.approx(0.04)
        with pytest.raises(ValueError):
            cdf.central_interval(1.5)

    def test_unstable_flag(self):
        assert not _simple_cdf(crossing_rate=0.04).unstable
        assert _simple_cdf(crossing_rate=0.06).unstable


# ── log-return mapping ────────────────────────────────────────────────────


class TestLogReturnMapping:
    def test_round_trip(self):
        spot = 97_432.55
        for strike in (80_000.0, 97_432.55, 120_000.0):
            r = strike_to_log_return(strike, spot)
            assert log_return_to_strike(r, spot) == pytest.approx(strike, rel=1e-12)

    def test_at_the_money_is_zero(self):
        assert strike_to_log_return(100.0, 100.0) == 0.0

    def test_rejects_nonpositive(self):
        with pytest.raises(ValueError):
            strike_to_log_return(0.0, 100.0)
        with pytest.raises(ValueError):
            strike_to_log_return(100.0, -1.0)
        with pytest.raises(ValueError):
            log_return_to_strike(0.0, 0.0)


# ── bracket PMF ───────────────────────────────────────────────────────────


def _partition_markets(spot: float, width: float, n_between: int = 4) -> list[dict]:
    half = n_between // 2
    edges = [spot + (i - half) * width for i in range(n_between + 1)]
    markets = [{"ticker": "LESS", "strike_type": "less", "cap_strike": edges[0]}]
    for i in range(n_between):
        markets.append(
            {
                "ticker": f"B{i}",
                "strike_type": "between",
                "floor_strike": edges[i],
                "cap_strike": edges[i + 1],
            }
        )
    markets.append({"ticker": "GT", "strike_type": "greater", "floor_strike": edges[-1]})
    return markets


class TestBracketPMF:
    def test_partition_sums_to_one_within_tolerance(self):
        cdf = _simple_cdf()
        spot = 100_000.0
        markets = _partition_markets(spot, width=1_000.0)
        pmf = bracket_pmf_from_cdf(cdf, markets, spot)
        assert abs(sum(pmf.probs.values()) - 1.0) <= COHERENCE_TOL
        assert set(pmf.probs) == {"LESS", "B0", "B1", "B2", "B3", "GT"}
        assert all(p >= 0 for p in pmf.probs.values())

    def test_floor_lifts_far_otm_brackets(self):
        cdf = _simple_cdf()  # support ≈ ±4%
        spot = 100_000.0
        # Far-OTM between bracket well outside the CDF support gets ~0 raw mass.
        markets = _partition_markets(spot, width=1_000.0)
        markets.append(
            {
                "ticker": "FAR",
                "strike_type": "between",
                "floor_strike": spot * 1.5,
                "cap_strike": spot * 1.6,
            }
        )
        pmf = bracket_pmf_from_cdf(cdf, markets, spot)
        assert pmf.n_floored >= 1
        # Post-renormalization the floored bracket keeps ~floor-level mass.
        assert pmf.probs["FAR"] > 0
        assert pmf.probs["FAR"] == pytest.approx(BRACKET_PROB_FLOOR, rel=0.15)
        assert abs(sum(pmf.probs.values()) - 1.0) <= COHERENCE_TOL

    def test_alias_keys_floor_cap(self):
        cdf = _simple_cdf()
        spot = 100.0
        markets = [
            {"ticker": "L", "strike_type": "less", "cap": 99.0},
            {"ticker": "M", "strike_type": "between", "floor": 99.0, "cap": 101.0},
            {"ticker": "G", "strike_type": "greater", "floor": 101.0},
        ]
        pmf = bracket_pmf_from_cdf(cdf, markets, spot)
        assert abs(sum(pmf.probs.values()) - 1.0) <= COHERENCE_TOL
        # ATM bracket should dominate under a tight CDF.
        assert pmf.probs["M"] == max(pmf.probs.values())

    def test_refuses_empty_markets(self):
        with pytest.raises(CoherenceError, match="no markets"):
            bracket_pmf_from_cdf(_simple_cdf(), [], 100.0)

    def test_refuses_missing_ticker(self):
        with pytest.raises(CoherenceError, match="missing"):
            bracket_pmf_from_cdf(
                _simple_cdf(), [{"strike_type": "less", "cap_strike": 99.0}], 100.0
            )

    def test_refuses_inverted_between(self):
        with pytest.raises(CoherenceError, match="cap<=floor"):
            bracket_pmf_from_cdf(
                _simple_cdf(),
                [
                    {
                        "ticker": "X",
                        "strike_type": "between",
                        "floor_strike": 101.0,
                        "cap_strike": 99.0,
                    }
                ],
                100.0,
            )

    def test_refuses_unknown_strike_type(self):
        with pytest.raises(CoherenceError, match="cannot place"):
            bracket_pmf_from_cdf(_simple_cdf(), [{"ticker": "X", "strike_type": "weird"}], 100.0)

    def test_fail_closed_on_degenerate_mass(self):
        """All-zero raw mass with the floor disabled must refuse to emit."""
        cdf = _simple_cdf()  # support ≈ ±4%
        spot = 100.0
        far = [
            {
                "ticker": "FAR",
                "strike_type": "between",
                "floor_strike": 200.0,
                "cap_strike": 210.0,
            }
        ]
        with pytest.raises(CoherenceError, match="degenerate"):
            bracket_pmf_from_cdf(cdf, far, spot, prob_floor=0.0)


# ── pinball loss ──────────────────────────────────────────────────────────


class TestPinballLoss:
    def test_median_is_symmetric_mae(self):
        y = np.array([0.0, 1.0])
        pred = np.array([0.5, 0.5])
        assert pinball_loss(y, pred, 0.5) == pytest.approx(0.25)

    def test_asymmetric_penalty(self):
        y = np.array([1.0])
        under = pinball_loss(y, np.array([0.0]), 0.9)  # under-prediction, high tau
        over = pinball_loss(y, np.array([2.0]), 0.9)  # over-prediction, high tau
        assert under > over


# ── model fit / persistence (requires lightgbm) ───────────────────────────


@pytest.fixture(scope="module")
def trained_model(tmp_path_factory):
    pytest.importorskip("lightgbm")
    rng = np.random.default_rng(7)
    n = 1200
    x = rng.normal(size=(n, 3))
    # Heteroscedastic target: scale depends on feature 0.
    y = 0.01 * x[:, 1] + np.abs(0.02 + 0.01 * x[:, 0]) * rng.normal(size=n)
    feature_names = ["f_a", "f_b", "f_c"]
    extractor_names = ["f_a", "f_b", "moneyness", "f_c", "norm_distance"]
    model = CryptoDistModel.fit(
        x[:1000],
        y[:1000],
        x[1000:],
        y[1000:],
        feature_names=feature_names,
        extractor_feature_names=extractor_names,
        quantiles=(0.05, 0.25, 0.5, 0.75, 0.95),
        params={"min_data_in_leaf": 20, "num_leaves": 7},
        max_boost_rounds=50,
        early_stopping_rounds=10,
    )
    return model


class TestCryptoDistModel:
    def test_predict_quantiles_shape_and_order_tendency(self, trained_model):
        rng = np.random.default_rng(11)
        x = rng.normal(size=(20, 3))
        q = trained_model.predict_quantiles(x)
        assert q.shape == (20, 5)
        # After repair, every row is a valid quantile function.
        for row in q:
            repaired, rate = repair_quantile_crossings(row)
            assert np.all(np.diff(repaired) >= 0)
            assert 0.0 <= rate <= 1.0

    def test_predict_cdf_returns_monotone_cdf(self, trained_model):
        cdf = trained_model.predict_cdf(np.zeros(3))
        assert isinstance(cdf, QuantileCDF)
        assert np.all(np.diff(cdf.values) >= 0)
        assert cdf.cdf(-10.0) == 0.0
        assert cdf.cdf(10.0) == 1.0

    def test_rejects_wrong_feature_count(self, trained_model):
        with pytest.raises(ValueError, match="columns"):
            trained_model.predict_quantiles(np.zeros((2, 7)))

    def test_manifest_roundtrip(self, trained_model, tmp_path):
        model_dir = tmp_path / "crypto_dist_v1"
        trained_model.save(model_dir, extra_manifest={"git_sha": "deadbeef", "n_folds": 3})

        manifest_path = model_dir / "manifest.json"
        assert manifest_path.is_file()
        loaded = CryptoDistModel.load(model_dir)
        assert loaded.quantiles == trained_model.quantiles
        assert loaded.feature_names == trained_model.feature_names
        assert loaded.extractor_feature_names == trained_model.extractor_feature_names
        assert loaded.manifest["git_sha"] == "deadbeef"
        assert loaded.params["num_leaves"] == 7
        # Identical predictions after round-trip.
        x = np.random.default_rng(3).normal(size=(5, 3))
        np.testing.assert_allclose(loaded.predict_quantiles(x), trained_model.predict_quantiles(x))

    def test_load_rejects_wrong_architecture(self, trained_model, tmp_path):
        model_dir = tmp_path / "bad_arch"
        trained_model.save(model_dir)
        manifest_path = model_dir / "manifest.json"
        import json

        m = json.loads(manifest_path.read_text())
        m["architecture"] = "not_dist"
        manifest_path.write_text(json.dumps(m))
        with pytest.raises(ValueError, match="architecture"):
            CryptoDistModel.load(model_dir)

    def test_load_rejects_missing_booster(self, trained_model, tmp_path):
        model_dir = tmp_path / "missing_booster"
        trained_model.save(model_dir)
        (model_dir / "q_0.5000.txt").unlink()
        with pytest.raises(FileNotFoundError, match="booster"):
            CryptoDistModel.load(model_dir)


def test_model_feature_names_excludes_geometry():
    names = ["f_a", "moneyness", "f_b", "norm_distance", "tte_days"]
    kept = model_feature_names(names)
    assert kept == ["f_a", "f_b", "tte_days"]
    assert GEOMETRY_FEATURES == {"moneyness", "norm_distance"}


# ── cohort adapter duck-type ──────────────────────────────────────────────


class TestDistCohortPredictor:
    @pytest.fixture()
    def adapter(self, trained_model):
        return DistCohortPredictor(model_id="crypto_dist_v1", model=trained_model)

    def _sequence(self, moneyness: float) -> np.ndarray:
        # extractor order: ["f_a", "f_b", "moneyness", "f_c", "norm_distance"]
        row = np.array([0.1, -0.2, moneyness, 0.3, 0.0])
        return row[None, :]

    def test_duck_type_matches_single_expert_predictor(self, adapter):
        """The runner/daemon contract: attributes + predict() result shape."""
        from sibyl.domains.crypto.single_expert_predictor import SingleExpertPrediction

        assert adapter.model_id == "crypto_dist_v1"
        assert adapter.architecture == DIST_ARCHITECTURE
        assert adapter.lookback == 1
        # CohortShadowRunner reads this via getattr(..., "rolling_tracker", None).
        assert adapter.rolling_tracker is None

        pred = adapter.predict(self._sequence(moneyness=0.0))
        assert isinstance(pred, SingleExpertPrediction)
        assert 0.0 <= pred.probability <= 1.0
        assert pred.metadata["model_id"] == "crypto_dist_v1"
        assert pred.metadata["architecture"] == DIST_ARCHITECTURE
        assert "crossing_rate" in pred.metadata

    def test_p_above_consistent_with_cdf(self, adapter, trained_model):
        moneyness = 0.01  # ln(spot/strike) → boundary log-return −0.01
        pred = adapter.predict(self._sequence(moneyness))
        cdf = trained_model.predict_cdf(np.array([0.1, -0.2, 0.3]))
        assert pred.probability == pytest.approx(cdf.p_above(-moneyness))

    def test_p_above_monotone_in_boundary(self, adapter):
        """Higher strike (lower moneyness) ⇒ lower P(S>K): coherent ladder."""
        # moneyness = ln(spot/strike): decreasing moneyness = increasing strike.
        ms = [0.03, 0.01, 0.0, -0.01, -0.03]
        probs = [adapter.predict(self._sequence(m)).probability for m in ms]
        assert all(b <= a + 1e-12 for a, b in zip(probs, probs[1:], strict=False))

    def test_rejects_bad_shapes(self, adapter):
        with pytest.raises(ValueError, match="2D"):
            adapter.predict(np.zeros(5))
        with pytest.raises(ValueError, match="features"):
            adapter.predict(np.zeros((1, 9)))

    def test_rejects_nan_moneyness(self, adapter):
        seq = self._sequence(0.0)
        seq[0, 2] = np.nan
        with pytest.raises(ValueError, match="moneyness"):
            adapter.predict(seq)

    def test_validate_against_extractor_drift(self, adapter):
        class _FakeExtractor:
            def feature_names(self):
                return ["f_a", "f_b", "moneyness", "f_c"]  # one short → drift

        with pytest.raises(ValueError, match="drift"):
            adapter.validate_against_extractor(_FakeExtractor())

        class _GoodExtractor:
            def feature_names(self):
                return ["f_a", "f_b", "moneyness", "f_c", "norm_distance"]

        adapter.validate_against_extractor(_GoodExtractor())  # no raise
