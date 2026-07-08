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
        # BLOCK-STRUCTURE DISCRIMINATOR: with block_len >= n every replicate is
        # one full-circle rotation of the series, so each replicate mean equals
        # the true mean EXACTLY. An iid regression (per-element resampling)
        # produces varying replicate means and fails this instantly.
        assert np.allclose(means, v.mean())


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


class TestPairedBoundaries:
    """Reviewer-mandated regression pins on the statistical centerpiece."""

    def test_identical_series_p_value_is_one(self, tmp_path):
        """Zero-delta must count AGAINST the challenger (p == 1.0, H0: delta <= 0).

        A regression from `(means <= 0)` to `(means < 0)` would report p == 0.0
        for a do-nothing strategy — maximally significant, exactly backwards.
        """
        rows = _series([(f"2026-07-{d:02d}", 0.004) for d in range(1, 11)])
        a, b = tmp_path / "a.jsonl", tmp_path / "ctrl.jsonl"
        _write_returns(a, rows)
        _write_returns(b, rows)
        out = strategy_paired_daily(
            challenger_returns_path=a,
            control_returns_path=b,
            challenger_id="same",
        )
        assert out.p_value == 1.0
        assert out.mean_delta == 0.0

    def test_non_finite_return_pair_is_dropped(self, tmp_path):
        """A NaN return (json.loads accepts the bare literal) must drop the
        pair, not poison mean_delta / leak literal NaN into the artifact."""
        a, b = tmp_path / "a.jsonl", tmp_path / "ctrl.jsonl"
        good = [(f"2026-07-{d:02d}", 0.01) for d in range(1, 6)]
        _write_returns(a, _series(good))
        # Control has a NaN on 07-03 (raw literal — json.loads parses it).
        b.write_text(
            "\n".join(
                json.dumps({"date": d, "return": r})
                if d != "2026-07-03"
                else '{"date": "2026-07-03", "return": NaN}'
                for d, r in good
            )
            + "\n"
        )
        out = strategy_paired_daily(
            challenger_returns_path=a,
            control_returns_path=b,
            challenger_id="nanny",
        )
        assert out.n_matched == 4  # the NaN date dropped, honestly
