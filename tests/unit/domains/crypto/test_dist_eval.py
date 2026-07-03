"""Unit tests for dist_eval: ladders, RPS, baselines, calibration, significance."""

from __future__ import annotations

import numpy as np
import pytest

from sibyl.domains.crypto.dist_eval import (
    DIFFICULTY_BANDS,
    N_BETWEEN,
    calibration_report,
    difficulty_band,
    event_rps,
    market_pmf_from_prices,
    naive_trailing_pmf,
    realized_bracket_index,
    sort_markets_ascending,
    summarize_rps,
    synthetic_ladder,
    wilcoxon_paired,
)


class TestSyntheticLadder:
    def test_shape_and_order(self):
        markets = synthetic_ladder(100_000.0, 1)
        assert len(markets) == N_BETWEEN + 2
        assert markets[0]["strike_type"] == "less"
        assert markets[-1]["strike_type"] == "greater"
        # Contiguous partition: each cap == next floor.
        for a, b in zip(markets[:-1], markets[1:], strict=True):
            cap = a.get("cap_strike")
            floor = b.get("floor_strike")
            assert cap == pytest.approx(floor)

    def test_width_scales_sqrt_horizon(self):
        m1 = synthetic_ladder(100_000.0, 1)
        m4 = synthetic_ladder(100_000.0, 4)
        w1 = m1[1]["cap_strike"] - m1[1]["floor_strike"]
        w4 = m4[1]["cap_strike"] - m4[1]["floor_strike"]
        assert w4 == pytest.approx(2 * w1)

    def test_rejects_bad_spot(self):
        with pytest.raises(ValueError):
            synthetic_ladder(0.0, 1)


class TestRealizedBracketIndex:
    def test_tails_and_body(self):
        markets = synthetic_ladder(100_000.0, 1)
        lo_cap = markets[0]["cap_strike"]
        hi_floor = markets[-1]["floor_strike"]
        assert realized_bracket_index(markets, lo_cap - 1) == 0
        assert realized_bracket_index(markets, hi_floor + 1) == len(markets) - 1
        assert realized_bracket_index(markets, 100_000.0) not in (None, 0, len(markets) - 1)

    def test_boundary_resolves_uniquely(self):
        markets = synthetic_ladder(100_000.0, 1)
        boundary = markets[1]["cap_strike"]  # shared edge of B00/B01
        idx = realized_bracket_index(markets, boundary)
        assert idx == 2  # half-open [floor, cap): boundary belongs to the upper bracket

    def test_sort_markets_ascending(self):
        markets = synthetic_ladder(100.0, 1)
        shuffled = [markets[3], markets[-1], markets[0], markets[1], *markets[4:-1], markets[2]]
        assert sort_markets_ascending(shuffled) == markets


class TestEventRps:
    def test_perfect_forecast_scores_zero(self):
        markets = synthetic_ladder(100.0, 1)
        probs = {str(m["ticker"]): 0.0 for m in markets}
        probs[str(markets[4]["ticker"])] = 1.0
        assert event_rps(probs, markets, 4) == pytest.approx(0.0)

    def test_near_miss_beats_far_miss(self):
        markets = synthetic_ladder(100.0, 1)
        near = {str(m["ticker"]): 0.0 for m in markets}
        far = dict(near)
        near[str(markets[5]["ticker"])] = 1.0  # one off from realized=4
        far[str(markets[10]["ticker"])] = 1.0  # six off
        assert event_rps(near, markets, 4) < event_rps(far, markets, 4)

    def test_missing_ticker_returns_none(self):
        markets = synthetic_ladder(100.0, 1)
        probs = {str(m["ticker"]): 1.0 / len(markets) for m in markets[:-1]}
        assert event_rps(probs, markets, 4) is None


class TestNaiveTrailingPmf:
    def test_sums_to_one_and_tracks_history(self):
        rng = np.random.default_rng(3)
        markets = synthetic_ladder(100_000.0, 1)
        trailing = rng.normal(0, 0.002, 500)
        pmf = naive_trailing_pmf(trailing, markets, 100_000.0)
        assert pmf is not None
        assert sum(pmf.values()) == pytest.approx(1.0)
        # Center brackets should carry more mass than the tails.
        assert pmf["B05"] > pmf["LESS"]
        assert pmf["B06"] > pmf["GREATER"]

    def test_empty_history_returns_none(self):
        markets = synthetic_ladder(100.0, 1)
        assert naive_trailing_pmf(np.array([]), markets, 100.0) is None
        assert naive_trailing_pmf(np.array([np.nan]), markets, 100.0) is None


class TestMarketPmf:
    def test_renormalizes_real_quotes(self):
        pmf = market_pmf_from_prices({"A": 30, "B": 50, "C": 30})
        assert pmf is not None
        assert sum(pmf.values()) == pytest.approx(1.0)
        assert pmf["B"] == pytest.approx(50 / 110)

    def test_missing_or_degenerate_quote_voids_event(self):
        assert market_pmf_from_prices({"A": 30, "B": None}) is None
        assert market_pmf_from_prices({"A": 0}) is None
        assert market_pmf_from_prices({"A": 100}) is None


class TestCalibration:
    def test_uniform_pit_has_nominal_coverage(self):
        pit = np.linspace(0.001, 0.999, 2000)
        rep = calibration_report(pit)
        assert rep.coverage[0.80] == pytest.approx(0.80, abs=0.01)
        assert rep.coverage[0.90] == pytest.approx(0.90, abs=0.01)
        d = rep.to_dict()
        assert d["n"] == 2000
        assert len(d["pit_histogram_10bin"]) == 10

    def test_overconfident_model_undercovers(self):
        # All outcomes land in the far tails of the predicted CDF.
        pit = np.concatenate([np.full(50, 0.01), np.full(50, 0.99)])
        rep = calibration_report(pit)
        assert rep.coverage[0.80] == 0.0


class TestDifficultyBands:
    def test_band_edges(self):
        # z = |y| / (vol·√(h/8760)); vol=0.8, h=24 → scale ≈ 0.0419
        scale = 0.8 * np.sqrt(24 / 8760)
        assert difficulty_band(0.1 * scale, 0.8, 24) == DIFFICULTY_BANDS[0][0]
        assert difficulty_band(1.0 * scale, 0.8, 24) == DIFFICULTY_BANDS[1][0]
        assert difficulty_band(2.0 * scale, 0.8, 24) == DIFFICULTY_BANDS[2][0]

    def test_degenerate_vol_returns_none(self):
        assert difficulty_band(0.01, float("nan"), 24) is None
        assert difficulty_band(0.01, 0.0, 24) is None
        assert difficulty_band(0.01, 0.8, 0) is None


class TestWilcoxon:
    def test_consistent_improvement_is_significant(self):
        pytest.importorskip("scipy")
        rng = np.random.default_rng(9)
        base = rng.uniform(0.05, 0.30, 200)
        better = base - rng.uniform(0.005, 0.02, 200)  # always lower RPS
        out = wilcoxon_paired(better, base)
        assert out["mean_delta"] < 0
        assert out["p_value"] is not None and out["p_value"] < 0.001

    def test_too_few_pairs_reports_none(self):
        out = wilcoxon_paired(np.array([0.1, 0.2]), np.array([0.2, 0.3]))
        assert out["p_value"] is None
        assert "note" in out

    def test_shape_mismatch_raises(self):
        with pytest.raises(ValueError):
            wilcoxon_paired(np.zeros(3), np.zeros(4))


def test_summarize_rps_skips_nonfinite():
    out = summarize_rps(np.array([0.1, np.nan, 0.3]))
    assert out["n_events"] == 2
    assert out["mean_rps"] == pytest.approx(0.2)
