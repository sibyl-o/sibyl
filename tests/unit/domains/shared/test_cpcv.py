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


# ── Group-Aware Splitting ────────────────────────────────────────────


class TestGroupAwareSplit:
    """Tests for group-aware CPCV splitting (groups parameter).

    Core invariant: all samples sharing a group value (e.g., same game_id)
    must be in the same fold — never split across train/test.
    """

    @pytest.fixture
    def grouped_data(self):
        """60 samples, 12 games (5 samples each), sequential timestamps."""
        n_games = 12
        samples_per_game = 5
        n = n_games * samples_per_game
        timestamps = np.arange(n, dtype=np.float64)
        groups = np.array(
            [f"game_{g:02d}" for g in range(n_games) for _ in range(samples_per_game)]
        )
        return timestamps, groups

    def test_groups_stay_together(self, grouped_data):
        """All samples from the same group must be in the same fold."""
        timestamps, groups = grouped_data
        s = CPCVSplitter(n_groups=4, n_test_groups=1, purge_window=0, embargo_pct=0.0)
        splits = s.split(timestamps, groups=groups)
        assert len(splits) == 4  # C(4, 1)

        for sp in splits:
            train_set = set(sp.train_indices)
            test_set = set(sp.test_indices)
            # For each unique group, all its indices must be entirely in
            # train or entirely in test
            for g in np.unique(groups):
                g_indices = set(np.where(groups == g)[0])
                in_train = g_indices & train_set
                in_test = g_indices & test_set
                assert in_train == g_indices or in_test == g_indices, (
                    f"Group {g} split across train ({len(in_train)}) "
                    f"and test ({len(in_test)})"
                )

    def test_group_temporal_ordering(self):
        """Groups should be assigned to blocks by earliest timestamp."""
        # 4 groups with deliberately shuffled earliest timestamps
        # group C (ts=0), group A (ts=5), group B (ts=10), group D (ts=15)
        timestamps = np.array([0.0, 1.0, 5.0, 6.0, 10.0, 11.0, 15.0, 16.0])
        groups = np.array(["C", "C", "A", "A", "B", "B", "D", "D"])

        s = CPCVSplitter(n_groups=4, n_test_groups=1, purge_window=0, embargo_pct=0.0)
        splits = s.split(timestamps, groups=groups)

        # With 4 groups and 4 unique groups, each block has exactly 1 group
        # Block 0: C (earliest=0), Block 1: A (earliest=5),
        # Block 2: B (earliest=10), Block 3: D (earliest=15)
        # When test_groups=(0,), test should contain C's indices [0, 1]
        first_split = [sp for sp in splits if sp.test_groups == (0,)][0]
        assert set(first_split.test_indices) == {0, 1}  # group C

    def test_no_group_leaks_across_folds(self, grouped_data):
        """No group should have members in both train and test."""
        timestamps, groups = grouped_data
        s = CPCVSplitter(n_groups=4, n_test_groups=2, purge_window=0, embargo_pct=0.0)
        splits = s.split(timestamps, groups=groups)

        for sp in splits:
            train_groups_set = set(groups[sp.train_indices])
            test_groups_set = set(groups[sp.test_indices])
            overlap = train_groups_set & test_groups_set
            assert not overlap, f"Groups {overlap} appear in both train and test"

    def test_groups_wrong_length(self):
        """groups array must match timestamps length."""
        ts = np.arange(10, dtype=np.float64)
        groups = np.array(["a", "b", "c"])
        s = CPCVSplitter(n_groups=3, n_test_groups=1)
        with pytest.raises(ValueError, match="groups length"):
            s.split(ts, groups=groups)

    def test_too_few_unique_groups(self):
        """Need at least n_groups unique group values."""
        ts = np.arange(10, dtype=np.float64)
        groups = np.array(["a"] * 5 + ["b"] * 5)  # only 2 unique
        s = CPCVSplitter(n_groups=4, n_test_groups=1)
        with pytest.raises(ValueError, match="at least 4 unique groups"):
            s.split(ts, groups=groups)

    def test_groups_none_backwards_compatible(self, timestamps):
        """groups=None should produce identical splits to the old behavior."""
        s = CPCVSplitter(n_groups=5, n_test_groups=2, purge_window=0, embargo_pct=0.0)
        splits_no_groups = s.split(timestamps, groups=None)
        splits_old = s.split(timestamps)
        assert len(splits_no_groups) == len(splits_old)
        for a, b in zip(splits_no_groups, splits_old):
            np.testing.assert_array_equal(a.train_indices, b.train_indices)
            np.testing.assert_array_equal(a.test_indices, b.test_indices)

    def test_unequal_group_sizes(self):
        """Groups can have different numbers of samples."""
        # Group A: 10 samples, Group B: 2, Group C: 3, Group D: 5
        timestamps = np.arange(20, dtype=np.float64)
        groups = np.array(
            ["A"] * 10 + ["B"] * 2 + ["C"] * 3 + ["D"] * 5
        )
        s = CPCVSplitter(n_groups=4, n_test_groups=1, purge_window=0, embargo_pct=0.0)
        splits = s.split(timestamps, groups=groups)
        assert len(splits) == 4

        # Verify integrity
        for sp in splits:
            train_g = set(groups[sp.train_indices])
            test_g = set(groups[sp.test_indices])
            assert not (train_g & test_g)

    def test_string_group_labels(self):
        """Group labels can be strings (e.g., game_id, event_slug)."""
        timestamps = np.arange(15, dtype=np.float64)
        groups = np.array(
            ["game_001"] * 5 + ["game_002"] * 5 + ["game_003"] * 5
        )
        s = CPCVSplitter(n_groups=3, n_test_groups=1, purge_window=0, embargo_pct=0.0)
        splits = s.split(timestamps, groups=groups)
        assert len(splits) == 3

    def test_integer_group_labels(self):
        """Group labels can be integers."""
        timestamps = np.arange(15, dtype=np.float64)
        groups = np.array([100] * 5 + [200] * 5 + [300] * 5)
        s = CPCVSplitter(n_groups=3, n_test_groups=1, purge_window=0, embargo_pct=0.0)
        splits = s.split(timestamps, groups=groups)
        assert len(splits) == 3

    def test_group_col_stored(self):
        """group_col constructor param should be accessible."""
        s = CPCVSplitter(group_col="game_id")
        assert s.group_col == "game_id"

    def test_group_col_none_default(self):
        s = CPCVSplitter()
        assert s.group_col is None

    def test_split_disjoint_with_groups(self, grouped_data):
        """Train and test indices must not overlap (group-aware path)."""
        timestamps, groups = grouped_data
        s = CPCVSplitter(n_groups=4, n_test_groups=2, purge_window=0, embargo_pct=0.0)
        splits = s.split(timestamps, groups=groups)
        for sp in splits:
            assert set(sp.train_indices).isdisjoint(set(sp.test_indices))

    def test_split_sorted_indices_with_groups(self, grouped_data):
        """Returned indices should be sorted (group-aware path)."""
        timestamps, groups = grouped_data
        s = CPCVSplitter(n_groups=4, n_test_groups=2, purge_window=0, embargo_pct=0.0)
        splits = s.split(timestamps, groups=groups)
        for sp in splits:
            assert np.all(np.diff(sp.train_indices) >= 0)
            assert np.all(np.diff(sp.test_indices) >= 0)


# ── Group-Aware Purge & Embargo ──────────────────────────────────────


class TestGroupPurgeEmbargo:
    """Tests for whole-group purge/embargo behavior."""

    def test_embargo_removes_entire_group(self):
        """If any sample in a group is in the embargo zone, the whole group goes."""
        # 4 groups of 5 samples each = 20 samples
        # Groups: A(0-4), B(5-9), C(10-14), D(15-19)
        timestamps = np.arange(20, dtype=np.float64)
        groups = np.array(["A"] * 5 + ["B"] * 5 + ["C"] * 5 + ["D"] * 5)

        # Large embargo (10%) on 20 samples = 2 samples
        s = CPCVSplitter(
            n_groups=4, n_test_groups=1, purge_window=0, embargo_pct=0.10
        )
        splits = s.split(timestamps, groups=groups)

        # When test is block 0 (group A, indices 0-4), embargo zone includes
        # indices 5-6 (2 samples). Group B has indices 5-9, and index 5 is
        # in the embargo zone, so ALL of group B should be excluded.
        a_test_split = [sp for sp in splits if sp.test_groups == (0,)][0]
        train_groups_in_split = set(groups[a_test_split.train_indices])
        assert "B" not in train_groups_in_split, (
            "Group B should be entirely excluded by embargo"
        )
        # Groups C and D should still be present
        assert "C" in train_groups_in_split
        assert "D" in train_groups_in_split

    def test_purge_removes_entire_group(self):
        """purge_window triggers whole-group exclusion."""
        timestamps = np.arange(20, dtype=np.float64)
        groups = np.array(["A"] * 5 + ["B"] * 5 + ["C"] * 5 + ["D"] * 5)

        # purge_window=3 around test boundary
        s = CPCVSplitter(
            n_groups=4, n_test_groups=1, purge_window=3, embargo_pct=0.0
        )
        splits = s.split(timestamps, groups=groups)

        # When test is block 0 (group A, indices 0-4), purge removes
        # training samples within 3 of any test sample. Test samples are
        # 0-4, so purge zone includes 5,6,7 (within 3 of index 4).
        # Group B (5-9) has samples 5,6,7 in the purge zone → excluded.
        a_test_split = [sp for sp in splits if sp.test_groups == (0,)][0]
        train_groups_in_split = set(groups[a_test_split.train_indices])
        assert "B" not in train_groups_in_split

    def test_embargo_with_groups_stricter_than_without(self):
        """Group-aware embargo should remove at least as many samples."""
        timestamps = np.arange(20, dtype=np.float64)
        groups = np.array(["A"] * 5 + ["B"] * 5 + ["C"] * 5 + ["D"] * 5)

        s_no_groups = CPCVSplitter(
            n_groups=4, n_test_groups=1, purge_window=0, embargo_pct=0.10
        )
        s_groups = CPCVSplitter(
            n_groups=4, n_test_groups=1, purge_window=0, embargo_pct=0.10
        )

        splits_no = s_no_groups.split(timestamps)
        splits_yes = s_groups.split(timestamps, groups=groups)

        # Group-aware should have fewer or equal training samples
        for sn, sy in zip(splits_no, splits_yes):
            assert len(sy.train_indices) <= len(sn.train_indices)

    def test_no_embargo_no_purge_no_exclusion(self):
        """With purge=0 and embargo=0, no groups should be excluded."""
        timestamps = np.arange(20, dtype=np.float64)
        groups = np.array(["A"] * 5 + ["B"] * 5 + ["C"] * 5 + ["D"] * 5)

        s = CPCVSplitter(
            n_groups=4, n_test_groups=1, purge_window=0, embargo_pct=0.0
        )
        splits = s.split(timestamps, groups=groups)

        for sp in splits:
            # All non-test samples should be in train
            total = len(sp.train_indices) + len(sp.test_indices)
            assert total == 20


# ── Group-Aware Evaluate ─────────────────────────────────────────────


class TestGroupAwareEvaluate:
    """Tests for evaluate() with groups parameter."""

    def test_evaluate_with_groups(self):
        """evaluate() should accept groups and pass through to split()."""
        rng = np.random.RandomState(42)
        n = 30
        timestamps = np.arange(n, dtype=np.float64)
        X = rng.randn(n, 5)
        y = (rng.rand(n) > 0.5).astype(int)
        groups = np.array([f"g{i // 5}" for i in range(n)])  # 6 groups of 5

        s = CPCVSplitter(
            n_groups=3, n_test_groups=1, purge_window=0, embargo_pct=0.0
        )
        result = s.evaluate(timestamps, X, y, _SimpleModel, groups=groups)
        assert isinstance(result, CPCVResult)
        assert result.n_splits == 3
        assert 0.0 <= result.pbo <= 1.0
