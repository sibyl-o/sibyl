"""Mechanism pins for the equities LambdaRank early-stopping question.

The VS-10 pre-registration (§5-d) records that the corrected-basis recipe stops
at 2-16 trees and that a delta-IC can therefore be a stopping-time artifact.
These tests do not judge the recipe — they PIN the four mechanical facts a
diagnosis of it rests on, so a silent change to any of them reddens here instead
of quietly moving what "the recipe" means:

1. the relevance grades the early stopper actually sees,
2. that ``fit(eval_at=...)`` is dead while ``ndcg_at`` sits in the params,
3. that the recipe's ``subsample`` is inert without ``subsample_freq``,
4. the split geometry that sizes the early-stopping set.

The end-to-end demonstration (planted signal, arm contrasts, seed dispersion)
lives in ``scripts/repro_equities_lambdarank_earlystop.py``; it trains real
models and is far too slow for a unit suite.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.equities.cross_sectional import build_regression_target
from sibyl.domains.equities.trainer import EquitiesModelTrainer, EquitiesTrainerConfig

N_NAMES = 431  # models/equities_v7/metadata.json: names_per_period


def _one_cross_section(seed: int = 0) -> pd.Series:
    """One 431-name cross-section's target, through the real target builder."""
    rng = np.random.default_rng(seed)
    return build_regression_target(
        pd.DataFrame(
            {
                "date": pd.Timestamp("2024-01-05", tz="UTC"),
                "ticker": [f"T{i:04d}" for i in range(N_NAMES)],
                "fwd_return": rng.standard_normal(N_NAMES),
            }
        ),
        sector_map=None,
        vol_series=None,
        winsor_pct=0.01,
    )


class TestRelevanceGrades:
    """What ``trainer.py`` L1716-1717 hands LightGBM as ranking labels."""

    def test_top_grade_is_unreachable_and_the_top_quartile_is_one_flat_bucket(self) -> None:
        """``(target * 4).astype(int)`` cannot emit grade 4, and grade 3 is ~25% of the field.

        Grade 4 needs the target to be exactly 1.0. ``build_regression_target``
        winsorizes at 1% BEFORE ranking, so the top names tie and
        ``rank(method="average")`` gives them all the same sub-1.0 rank. Even
        without ties only the single best name of 431 would reach it.

        The consequence is what makes NDCG@5 a poor early-stopping signal here:
        every one of the ~108 grade-3 names is an equally ideal top-5 pick, so
        the metric asks only "are your first five in the top quartile?" and is
        blind to ordering within it -- which is most of what rank IC measures.
        """
        target = _one_cross_section()
        grades = np.clip((target.to_numpy() * 4).astype(int), 0, 4)

        assert set(np.unique(grades)) == {0, 1, 2, 3}, "grade 4 is not reachable"
        assert float(target.max()) < 1.0, "winsorization ties the top names below 1.0"

        top_bucket = int((grades == 3).sum())
        assert top_bucket == pytest.approx(N_NAMES / 4, rel=0.05)
        assert top_bucket > 100, (
            "NDCG@5 has ~108 equally-ideal candidates for 5 slots, so its "
            "maximum is attainable by a model with no ordering skill inside "
            "the top quartile"
        )

    def test_grades_are_a_coarsening_that_discards_most_of_the_ordering(self) -> None:
        """431 distinct target values collapse to 4 grades."""
        target = _one_cross_section()
        grades = np.clip((target.to_numpy() * 4).astype(int), 0, 4)
        assert target.nunique() > 400
        assert len(np.unique(grades)) == 4


class TestEvalConfigurationTraps:
    """Two settings in ``_train_lambdarank`` that do not do what they read as."""

    def test_ndcg_at_in_params_silently_overrides_eval_at_in_fit(self) -> None:
        """``fit(eval_at=[5, 10])`` at L1752 is dead while ``ndcg_at`` is in the params.

        They agree today, so nothing is wrong at runtime. The trap is for the
        next editor: changing L1752 alone is a no-op that LightGBM reports only
        as a UserWarning. The load-bearing value is ``ndcg_at`` at L1722.
        """
        # importorskip, not a bare import: lightgbm lives in the `crypto-ml`
        # EXTRA, and CI's `domains` shard installs only `--extra dev`. A local
        # venv synced with more extras therefore passes while CI raises
        # ModuleNotFoundError — which is exactly how these two landed red.
        lgb = pytest.importorskip("lightgbm")

        rng = np.random.default_rng(0)
        X = rng.standard_normal((200, 4))
        y = rng.integers(0, 4, 200)
        X_val = rng.standard_normal((200, 4))
        y_val = rng.integers(0, 4, 200)
        # n_jobs=1: LightGBM's OpenMP pool crashes a pytest-xdist worker.
        model = lgb.LGBMRanker(
            objective="lambdarank",
            metric="ndcg",
            ndcg_at=[5],
            n_estimators=2,
            verbose=-1,
            n_jobs=1,
        )
        with pytest.warns(UserWarning, match="ndcg_at"):
            model.fit(
                X,
                y,
                group=[100, 100],
                eval_set=[(X_val, y_val)],
                eval_group=[[100, 100]],
                eval_metric="ndcg",
                eval_at=[50],  # ignored
                callbacks=[lgb.log_evaluation(0)],
            )
        reported = set(model.evals_result_["valid_0"])
        assert reported == {"ndcg@5"}, f"eval_at was honoured after all: {reported}"

    def test_subsample_is_inert_without_subsample_freq(self) -> None:
        """The recipe's ``subsample=0.8`` (L1726) performs no row bagging.

        LightGBM applies ``bagging_fraction`` only when ``bagging_freq > 0``,
        and the sklearn wrapper defaults ``subsample_freq`` to 0. So the
        deployed ranker trains on every row of every tree, and one of the two
        stochastic regularizers the config appears to set is absent.
        """
        # importorskip, not a bare import: lightgbm lives in the `crypto-ml`
        # EXTRA, and CI's `domains` shard installs only `--extra dev`. A local
        # venv synced with more extras therefore passes while CI raises
        # ModuleNotFoundError — which is exactly how these two landed red.
        lgb = pytest.importorskip("lightgbm")

        # n_jobs=1: LightGBM's OpenMP pool crashes a pytest-xdist worker.
        model = lgb.LGBMRanker(
            objective="lambdarank", subsample=0.8, n_estimators=2, verbose=-1, n_jobs=1
        )
        assert model.get_params()["subsample_freq"] == 0

        rng = np.random.default_rng(0)
        model.fit(rng.standard_normal((200, 4)), rng.integers(0, 4, 200), group=[100, 100])
        assert model.booster_.params.get("bagging_freq") in (None, 0)


class TestSplitGeometry:
    """How large the set early stopping reads actually is, for the v7 recipe."""

    @staticmethod
    def _panel() -> tuple[pd.DataFrame, pd.Series]:
        """A (ticker, date) panel on the recipe's calendar: 1433 business days,
        every 5th sampled, the last 252 trading days unlabelled."""
        cal = pd.bdate_range("2019-06-20", periods=1433, tz="UTC")
        # sample the FULL calendar every 5th day, THEN drop the tail whose
        # 252-trading-day label does not exist yet -- the order the trainer uses
        # (shared calendar first, unlabelled rows dropped after).
        sampled = cal[np.arange(0, 1433, 5)[np.arange(0, 1433, 5) < 1433 - 252]]
        tickers = [f"T{i:02d}" for i in range(20)]
        index = pd.MultiIndex.from_product([tickers, sampled], names=["ticker", "date"])
        frame = pd.DataFrame({"f000": np.zeros(len(index))}, index=index)
        return frame, pd.Series(0.5, index=index)

    def test_early_stopping_reads_about_31_overlapping_cross_sections(self) -> None:
        """The v7 recipe's val_es is ~31 dates, and its train window is ~1 year.

        ``train_years=2`` does NOT buy two years of training dates: the purge
        embargo for a 252-TRADING-day label is 353 CALENDAR days, and it is
        subtracted from the train tail, leaving 730 - 353 = 377 days. Train is
        then barely longer than the one label window it carries, and val_es is
        SHORTER than one, so the cross-sections inside each overlap almost
        completely -- the reason ~50 periods are worth ~2 independent
        observations (pre-registration §5-e).

        The counts are asserted as bands, not equalities: they depend on the
        exchange holiday calendar, which this panel (plain business days) does
        not own. On the live store the same split yields 52 train / 31 val_es /
        50 test dates -- the 50 that every corrected-basis metric reports; this
        holiday-free calendar yields 53 / 32 / 52. What IS calendar-independent,
        and is pinned exactly, is the embargo and the train-window arithmetic.
        """
        frame, target = self._panel()
        trainer = EquitiesModelTrainer(
            EquitiesTrainerConfig(
                mode="cross_sectional",
                model_type="lambdarank",
                target_horizon_days=252,
                sample_frequency_days=5,
                train_years=2,
                val_years=1,
                test_months=12,
            )
        )
        X_train, X_val_es, _, X_test, *_ = trainer._walk_forward_split(frame, target)

        def n_dates(frame_: pd.DataFrame) -> int:
            return frame_.index.get_level_values("date").nunique()

        assert trainer._purge_embargo_calendar_days() == 353

        n_val_es = n_dates(X_val_es)
        assert 28 <= n_val_es <= 35, (
            f"early stopping's entire evidence base is {n_val_es} cross-sections"
        )
        assert 46 <= n_dates(X_test) <= 54
        assert 48 <= n_dates(X_train) <= 56

        # The arithmetic, which no calendar can move: train_years * 365 - embargo.
        # Allow two sampling steps of slack for where the first/last sampled date
        # falls inside the window.
        expected_span = 2 * 365 - 353
        train_dates = X_train.index.get_level_values("date")
        span_days = (train_dates.max() - train_dates.min()).days
        assert abs(span_days - expected_span) <= 2 * 7, (
            f"train window is {span_days} calendar days, ~{expected_span} by "
            "construction -- not the 730 that train_years=2 reads as"
        )
        # Both windows are of the same order as the label horizon they carry, so
        # their cross-sections overlap almost completely. val_es -- the set early
        # stopping reads -- is SHORTER than one label window, so its ~31 dates
        # are close to a single independent observation.
        embargo = trainer._purge_embargo_calendar_days()
        assert span_days < 1.5 * embargo, (
            f"train spans {span_days}d against a {embargo}d label window: "
            "consecutive training cross-sections share most of their labels"
        )
        val_dates = X_val_es.index.get_level_values("date")
        val_span = (val_dates.max() - val_dates.min()).days
        assert val_span < embargo, (
            f"val_es spans {val_span}d, inside one {embargo}d label window: "
            "every early-stopping cross-section resolves over overlapping "
            "returns, so the NDCG averaged over them is ~one draw, not ~31"
        )
