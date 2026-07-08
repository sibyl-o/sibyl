"""Phase-5 W1-E: circular block bootstrap + the strategy_paired_daily matcher."""

from __future__ import annotations

import json

import numpy as np

from sibyl.monitoring.scoreboard_metrics import circular_block_bootstrap_means
from sibyl.monitoring.scoreboard_pairs import (
    SELF_COMPARISON_REASON,
    PairedComparisonConfig,
    default_block_len,
    strategy_paired_daily,
)


def _write_returns(path, rows):
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")


def _series(dates_returns):
    return [{"date": d, "return": r} for d, r in dates_returns]


class TestCircularBlockBootstrap:
    def test_deterministic_via_seed(self):
        v = np.arange(20, dtype=float)
        a = circular_block_bootstrap_means(v, block_len=3, bootstrap_n=200, seed=7)
        b = circular_block_bootstrap_means(v, block_len=3, bootstrap_n=200, seed=7)
        assert a is not None and b is not None
        assert np.array_equal(a, b)

    def test_wraps_and_is_a_mean_of_real_values(self):
        v = np.array([1.0, 2.0, 3.0, 4.0, 5.0])
        means = circular_block_bootstrap_means(v, block_len=3, bootstrap_n=500, seed=1)
        assert means is not None and means.shape == (500,)
        # every replicate is a mean of n REAL (wrapped) values -> bounded
        assert means.min() >= v.min() and means.max() <= v.max()
        assert abs(float(means.mean()) - float(v.mean())) < 0.5

    def test_degenerate_is_none(self):
        assert circular_block_bootstrap_means(np.array([1.0]), block_len=3) is None
        assert circular_block_bootstrap_means(np.array([1.0, 2.0]), block_len=0) is None

    def test_block_len_longer_than_series_is_clamped(self):
        v = np.array([1.0, 2.0, 3.0])
        means = circular_block_bootstrap_means(v, block_len=99, bootstrap_n=50, seed=3)
        assert means is not None and means.shape == (50,)


class TestDefaultBlockLen:
    def test_panel_policy_max_3_cuberoot(self):
        assert default_block_len(8) == 3  # floored at 3
        assert default_block_len(27) == 3
        assert default_block_len(64) == 4
        assert default_block_len(1000) == 10


class TestStrategyPairedDaily:
    def _paths(self, tmp_path, chall, ctrl):
        cp = tmp_path / "ocaml_x.jsonl"
        kp = tmp_path / "control_1n.jsonl"
        _write_returns(cp, chall)
        _write_returns(kp, ctrl)
        return cp, kp

    def test_pairs_on_shared_dates_only(self, tmp_path):
        dates = [f"2026-06-{d:02d}" for d in range(1, 11)]
        cp, kp = self._paths(
            tmp_path,
            _series([(d, 0.01) for d in dates]),
            _series([(d, 0.0) for d in dates[2:]]),  # 2 challenger-only dates dropped
        )
        out = strategy_paired_daily(
            challenger_returns_path=cp, control_returns_path=kp, challenger_id="ocaml_x"
        )
        assert out.n_matched == 8
        assert out.match_key == ("date",)
        assert out.metric_kind == "daily_return"
        assert out.higher_is_better is True

    def test_positive_edge_has_small_one_sided_p(self, tmp_path):
        dates = [f"2026-{m:02d}-{d:02d}" for m in (3, 4) for d in range(1, 29)]  # 56 units
        cp, kp = self._paths(
            tmp_path,
            _series([(d, 0.01 + 0.001 * (i % 3)) for i, d in enumerate(dates)]),
            _series([(d, 0.0) for d in dates]),
        )
        out = strategy_paired_daily(
            challenger_returns_path=cp, control_returns_path=kp, challenger_id="ocaml_x"
        )
        assert out.sufficient is True
        assert out.mean_delta is not None and out.mean_delta > 0
        assert out.p_value is not None and out.p_value < 0.05
        assert out.delta_ci_low is not None and out.delta_ci_low > 0

    def test_below_min_n_is_recorded_but_insufficient(self, tmp_path):
        dates = [f"2026-06-{d:02d}" for d in range(1, 11)]  # 10 < 30
        cp, kp = self._paths(
            tmp_path, _series([(d, 0.01) for d in dates]), _series([(d, 0.0) for d in dates])
        )
        out = strategy_paired_daily(
            challenger_returns_path=cp, control_returns_path=kp, challenger_id="ocaml_x"
        )
        assert out.sufficient is False and out.low_sample is True
        assert out.mean_delta is not None  # descriptive stats still recorded
        assert out.p_value is not None

    def test_self_comparison_refused(self, tmp_path):
        dates = [f"2026-06-{d:02d}" for d in range(1, 11)]
        cp, kp = self._paths(
            tmp_path, _series([(d, 0.01) for d in dates]), _series([(d, 0.0) for d in dates])
        )
        out = strategy_paired_daily(
            challenger_returns_path=cp, control_returns_path=kp, challenger_id="control_1n"
        )
        assert out.sufficient is False
        assert out.verdict_inputs["reason"] == SELF_COMPARISON_REASON

    def test_block_len_config_override_and_default_policy(self, tmp_path):
        dates = [f"2026-{m:02d}-{d:02d}" for m in (3, 4) for d in range(1, 29)]  # n=56
        cp, kp = self._paths(
            tmp_path,
            _series([(d, 0.01) for d in dates]),
            _series([(d, 0.0) for d in dates]),
        )
        out = strategy_paired_daily(
            challenger_returns_path=cp, control_returns_path=kp, challenger_id="ocaml_x"
        )
        assert out.verdict_inputs["block_len"] == default_block_len(56)
        out5 = strategy_paired_daily(
            challenger_returns_path=cp,
            control_returns_path=kp,
            challenger_id="ocaml_x",
            config=PairedComparisonConfig(block_len=5),
        )
        assert out5.verdict_inputs["block_len"] == 5

    def test_missing_files_are_insufficient_not_a_crash(self, tmp_path):
        out = strategy_paired_daily(
            challenger_returns_path=tmp_path / "absent.jsonl",
            control_returns_path=tmp_path / "also_absent.jsonl",
            challenger_id="ocaml_x",
        )
        assert out.sufficient is False and out.n_matched == 0
