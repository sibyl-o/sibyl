"""Tests for CPCVSplitter — Combinatorial Purged Cross-Validation."""

from __future__ import annotations

import numpy as np
import pytest

from sibyl.domains.shared.cpcv import CPCVResult, CPCVSplit, CPCVSplitter

# ── Fixtures ──────────────────────────────────────────────────────────


@pytest.fixture
def timestamps():
    """100 sequential timestamps."""
    return np.arange(100, dtype=np.float64)


@pytest.fixture
def features():
    """100x10 random features."""
    rng = np.random.RandomState(42)
    return rng.randn(100, 10)


@pytest.fixture
def labels():
    """100 binary labels."""
    rng = np.random.RandomState(42)
    return (rng.rand(100) > 0.5).astype(int)


class _SimpleModel:
    """Trivial model for CPCV evaluation tests."""

    def fit(self, X, y):
        self._mean = y.mean()

    def predict(self, X):
        return (np.full(len(X), self._mean) > 0.5).astype(int)


# ── Constructor Validation ────────────────────────────────────────────


class TestCPCVSplitterInit:
    def test_defaults(self):
        s = CPCVSplitter()
        assert s.n_groups == 6
        assert s.n_test_groups == 2

    def test_custom_params(self):
        s = CPCVSplitter(n_groups=10, n_test_groups=3, purge_window=5, embargo_pct=0.05)
        assert s.n_groups == 10
        assert s.n_test_groups == 3

    def test_n_groups_too_small(self):
        with pytest.raises(ValueError, match="n_groups must be >= 3"):
            CPCVSplitter(n_groups=2)

    def test_n_test_groups_zero(self):
        with pytest.raises(ValueError, match="n_test_groups must be in"):
            CPCVSplitter(n_groups=6, n_test_groups=0)

    def test_n_test_groups_equals_n_groups(self):
        with pytest.raises(ValueError, match="n_test_groups must be in"):
            CPCVSplitter(n_groups=6, n_test_groups=6)

    def test_negative_purge_window(self):
        with pytest.raises(ValueError, match="purge_window must be >= 0"):
            CPCVSplitter(purge_window=-1)

    def test_embargo_pct_out_of_range(self):
        with pytest.raises(ValueError, match="embargo_pct must be in"):
            CPCVSplitter(embargo_pct=1.0)


# ── n_splits Property ────────────────────────────────────────────────


class TestNSplits:
    def test_c_6_2(self):
        assert CPCVSplitter(n_groups=6, n_test_groups=2).n_splits == 15

    def test_c_6_1(self):
        assert CPCVSplitter(n_groups=6, n_test_groups=1).n_splits == 6

    def test_c_5_3(self):
        assert CPCVSplitter(n_groups=5, n_test_groups=3).n_splits == 10

    def test_c_10_2(self):
        assert CPCVSplitter(n_groups=10, n_test_groups=2).n_splits == 45


# ── Split Generation ─────────────────────────────────────────────────


class TestSplit:
    def test_basic_splits(self, timestamps):
        s = CPCVSplitter(n_groups=5, n_test_groups=2, purge_window=0, embargo_pct=0.0)
        splits = s.split(timestamps)
        assert len(splits) == 10  # C(5, 2)

    def test_split_returns_cpcv_split(self, timestamps):
        s = CPCVSplitter(n_groups=5, n_test_groups=2, purge_window=0, embargo_pct=0.0)
        splits = s.split(timestamps)
        assert all(isinstance(sp, CPCVSplit) for sp in splits)

    def test_split_disjoint(self, timestamps):
        """Train and test indices must not overlap."""
        s = CPCVSplitter(n_groups=5, n_test_groups=2, purge_window=0, embargo_pct=0.0)
        splits = s.split(timestamps)
        for sp in splits:
            train_set = set(sp.train_indices)
            test_set = set(sp.test_indices)
            assert train_set.isdisjoint(test_set)

    def test_split_groups_partition(self, timestamps):
        """Train and test groups should partition all groups."""
        s = CPCVSplitter(n_groups=5, n_test_groups=2, purge_window=0, embargo_pct=0.0)
        splits = s.split(timestamps)
        for sp in splits:
            all_groups = set(sp.train_groups) | set(sp.test_groups)
            assert all_groups == set(range(5))
            assert set(sp.train_groups).isdisjoint(set(sp.test_groups))

    def test_split_sorted_indices(self, timestamps):
        """Returned indices should be sorted."""
        s = CPCVSplitter(n_groups=5, n_test_groups=2, purge_window=0, embargo_pct=0.0)
        splits = s.split(timestamps)
        for sp in splits:
            assert np.all(np.diff(sp.train_indices) >= 0)
            assert np.all(np.diff(sp.test_indices) >= 0)

    def test_too_few_samples(self):
        s = CPCVSplitter(n_groups=10)
        with pytest.raises(ValueError, match="at least 10 samples"):
            s.split(np.arange(5))

    def test_unsorted_timestamps(self):
        """Should work with unsorted timestamps."""
        rng = np.random.RandomState(42)
        ts = rng.permutation(100).astype(np.float64)
        s = CPCVSplitter(n_groups=5, n_test_groups=2, purge_window=0, embargo_pct=0.0)
        splits = s.split(ts)
        assert len(splits) == 10

    def test_labels_ignored(self, timestamps, labels):
        """Labels parameter should be accepted but ignored."""
        s = CPCVSplitter(n_groups=5, n_test_groups=2, purge_window=0, embargo_pct=0.0)
        splits = s.split(timestamps, labels=labels)
        assert len(splits) == 10


# ── Purge and Embargo ─────────────────────────────────────────────────


class TestPurgeEmbargo:
    def test_purge_reduces_train(self, timestamps):
        s_no_purge = CPCVSplitter(n_groups=5, n_test_groups=2, purge_window=0, embargo_pct=0.0)
        s_purge = CPCVSplitter(n_groups=5, n_test_groups=2, purge_window=3, embargo_pct=0.0)

        splits_no = s_no_purge.split(timestamps)
        splits_yes = s_purge.split(timestamps)

        for sn, sy in zip(splits_no, splits_yes):
            assert len(sy.train_indices) <= len(sn.train_indices)

    def test_embargo_reduces_train(self, timestamps):
        s_no_embargo = CPCVSplitter(n_groups=5, n_test_groups=2, purge_window=0, embargo_pct=0.0)
        s_embargo = CPCVSplitter(n_groups=5, n_test_groups=2, purge_window=0, embargo_pct=0.05)

        splits_no = s_no_embargo.split(timestamps)
        splits_yes = s_embargo.split(timestamps)

        for sn, sy in zip(splits_no, splits_yes):
            assert len(sy.train_indices) <= len(sn.train_indices)

    def test_purge_excludes_boundary(self, timestamps):
        """Purge should remove training samples adjacent to test boundaries."""
        s = CPCVSplitter(n_groups=5, n_test_groups=1, purge_window=2, embargo_pct=0.0)
        splits = s.split(timestamps)
        for sp in splits:
            test_min = sp.test_indices.min()
            test_max = sp.test_indices.max()
            for idx in sp.train_indices:
                # No training sample should be within purge_window of test
                if idx < test_min:
                    assert idx < test_min - 2 or idx in sp.test_indices
                if idx > test_max:
                    assert idx > test_max + 2 or idx in sp.test_indices


# ── Evaluate ──────────────────────────────────────────────────────────


class TestEvaluate:
    def test_evaluate_returns_result(self, timestamps, features, labels):
        s = CPCVSplitter(n_groups=4, n_test_groups=1, purge_window=0, embargo_pct=0.0)
        result = s.evaluate(timestamps, features, labels, _SimpleModel)
        assert isinstance(result, CPCVResult)
        assert result.n_splits == 4
        assert len(result.is_scores) == 4
        assert len(result.oos_scores) == 4

    def test_evaluate_pbo_bounded(self, timestamps, features, labels):
        s = CPCVSplitter(n_groups=4, n_test_groups=1, purge_window=0, embargo_pct=0.0)
        result = s.evaluate(timestamps, features, labels, _SimpleModel)
        assert 0.0 <= result.pbo <= 1.0

    def test_evaluate_custom_scorer(self, timestamps, features, labels):
        """Custom scorer should be used instead of default accuracy."""

        def neg_mse(model, X, y):
            preds = model.predict(X)
            return -float(np.mean((preds - y) ** 2))

        s = CPCVSplitter(n_groups=4, n_test_groups=1, purge_window=0, embargo_pct=0.0)
        result = s.evaluate(timestamps, features, labels, _SimpleModel, scorer=neg_mse)
        # All scores should be negative (negative MSE)
        assert all(score <= 0 for score in result.is_scores)
        assert all(score <= 0 for score in result.oos_scores)

    def test_evaluate_with_purge(self, timestamps, features, labels):
        s = CPCVSplitter(n_groups=4, n_test_groups=1, purge_window=3, embargo_pct=0.01)
        result = s.evaluate(timestamps, features, labels, _SimpleModel)
        assert result.n_splits == 4


# ── PBO Static Method ────────────────────────────────────────────────


class TestPBO:
    def test_pbo_no_overfit(self):
        """When IS and OOS ranks agree, PBO should be 0."""
        is_scores = [0.9, 0.7, 0.5, 0.3]
        oos_scores = [0.85, 0.65, 0.45, 0.25]
        pbo = CPCVSplitter.probability_of_backtest_overfit(is_scores, oos_scores)
        assert pbo == 0.0

    def test_pbo_perfect_overfit(self):
        """When IS and OOS ranks are exactly reversed, PBO should be 1."""
        is_scores = [0.9, 0.7, 0.5, 0.3]
        oos_scores = [0.25, 0.45, 0.65, 0.85]
        pbo = CPCVSplitter.probability_of_backtest_overfit(is_scores, oos_scores)
        assert pbo == 1.0

    def test_pbo_partial_overfit(self):
        """Mixed ranks should produce intermediate PBO."""
        is_scores = [0.9, 0.7, 0.5, 0.3]
        oos_scores = [0.6, 0.8, 0.4, 0.2]
        pbo = CPCVSplitter.probability_of_backtest_overfit(is_scores, oos_scores)
        assert 0.0 < pbo < 1.0

    def test_pbo_insufficient_data(self):
        assert CPCVSplitter.probability_of_backtest_overfit([0.5], [0.5]) == 0.0
        assert CPCVSplitter.probability_of_backtest_overfit([], []) == 0.0


# ── Deflated Sharpe Ratio ─────────────────────────────────────────────


class TestDeflatedSharpe:
    def test_dsr_high_sharpe(self):
        """High Sharpe with few trials should produce high DSR."""
        dsr = CPCVSplitter.deflated_sharpe_ratio(
            sharpe=2.5,
            n_trials=5,
            variance=0.1,
        )
        assert 0.0 < dsr <= 1.0

    def test_dsr_many_trials(self):
        """Same Sharpe with many trials should produce lower DSR."""
        dsr_few = CPCVSplitter.deflated_sharpe_ratio(
            sharpe=1.5,
            n_trials=5,
            variance=0.1,
        )
        dsr_many = CPCVSplitter.deflated_sharpe_ratio(
            sharpe=1.5,
            n_trials=100,
            variance=0.1,
        )
        assert dsr_many < dsr_few

    def test_dsr_zero_variance(self):
        dsr = CPCVSplitter.deflated_sharpe_ratio(
            sharpe=1.0,
            n_trials=5,
            variance=0.0,
        )
        assert dsr == 0.0

    def test_dsr_zero_trials(self):
        dsr = CPCVSplitter.deflated_sharpe_ratio(
            sharpe=1.0,
            n_trials=0,
            variance=0.1,
        )
        assert dsr == 0.0

    def test_dsr_bounded(self):
        """DSR should always be in [0, 1]."""
        for sharpe in [0.0, 0.5, 1.0, 2.0, 5.0]:
            for n_trials in [1, 5, 10, 50, 100]:
                dsr = CPCVSplitter.deflated_sharpe_ratio(
                    sharpe=sharpe,
                    n_trials=n_trials,
                    variance=0.1,
                )
                assert 0.0 <= dsr <= 1.0


# ── CPCVSplit Dataclass ───────────────────────────────────────────────


class TestCPCVSplit:
    def test_frozen(self):
        split = CPCVSplit(
            train_indices=np.array([0, 1, 2]),
            test_indices=np.array([3, 4]),
            train_groups=(0, 1),
            test_groups=(2,),
        )
        with pytest.raises(AttributeError):
            split.train_groups = (0,)  # type: ignore[misc]


# ── CPCVResult Dataclass ──────────────────────────────────────────────


class TestCPCVResult:
    def test_defaults(self):
        r = CPCVResult(pbo=0.3, n_splits=10)
        assert r.pbo == 0.3
        assert r.n_splits == 10
        assert r.is_scores == []
        assert r.oos_scores == []
        assert r.deflated_sharpe is None

    def test_with_scores(self):
        r = CPCVResult(
            pbo=0.2,
            n_splits=5,
            is_scores=[0.8, 0.7, 0.9, 0.6, 0.75],
            oos_scores=[0.7, 0.65, 0.85, 0.55, 0.7],
        )
        assert len(r.is_scores) == 5
