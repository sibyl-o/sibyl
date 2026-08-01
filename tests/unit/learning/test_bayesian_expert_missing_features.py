"""ABSENT-vs-NaN discrimination in ``BayesianExpert._build_feature_vector``.

Defect: ``_build_feature_vector`` substituted ``0.0`` for any declared feature
name that was *absent* from the input dict.  ``0.0`` is only a defensible
imputation for a **standardized** input that is genuinely present and genuinely
zero.  For an unstandardized level feature (economics: unemployment rate ~4.1,
payrolls ~119K) the substitution silently deletes the whole coefficient
contribution — see
``tests/unit/domains/economics/test_bayesian_nan_fail_closed.py`` for the
production reproduction (mu +1965 too high).

The fix is deliberately **opt-in per subclass** (``_require_declared_features``)
because the MLB and NHL adapters *document* their reliance on the 0.0 default:
their artifacts take ``home_minus_away`` diff features where 0.0 genuinely means
"no difference".  The default-lenient tests below pin that contract so the
strict-mode change cannot silently regress those domains.
"""

from __future__ import annotations

import numpy as np
import pytest

from sibyl.learning.bayesian_expert import BayesianExpert, MissingFeatureError


def _make_expert(cls: type[BayesianExpert] = BayesianExpert) -> BayesianExpert:
    rng = np.random.default_rng(0)
    return cls(
        model_type="test",
        domain="test",
        n_draws=50,
        feature_names=["a", "b", "c"],
        intercept_draws=rng.normal(0, 0.1, size=50),
        coef_draws=rng.normal(0, 0.1, size=(50, 3)),
    )


class _StrictExpert(BayesianExpert):
    """Subclass that opts in to declared-feature presence enforcement."""

    _require_declared_features = True


class TestLenientDefaultPreserved:
    """The MLB/NHL contract: absent key -> 0.0, no exception."""

    def test_absent_feature_defaults_to_zero(self):
        expert = _make_expert()
        vec = expert._build_feature_vector({"a": 1.0, "c": 3.0})
        assert vec.tolist() == [1.0, 0.0, 3.0]

    def test_predict_single_tolerates_partial_dict(self):
        expert = _make_expert()
        prob = expert.predict_single({"a": 1.0}, ["a", "b", "c"])
        assert 0.0 <= prob <= 1.0

    def test_default_flag_is_false(self):
        assert BayesianExpert._require_declared_features is False


class TestStrictModeFailsClosed:
    def test_absent_feature_raises(self):
        expert = _make_expert(_StrictExpert)
        with pytest.raises(MissingFeatureError) as exc:
            expert._build_feature_vector({"a": 1.0, "c": 3.0})
        # The message must name the offending feature so an operator can
        # act on it (this is a schema-drift alarm, not a generic failure).
        assert "b" in str(exc.value)

    def test_missing_feature_error_is_a_valueerror(self):
        # Callers already wrap Bayesian prediction in `except Exception` /
        # ValueError; keeping the hierarchy means no caller change is needed.
        assert issubclass(MissingFeatureError, ValueError)

    def test_all_features_present_still_works(self):
        expert = _make_expert(_StrictExpert)
        vec = expert._build_feature_vector({"a": 1.0, "b": 2.0, "c": 3.0})
        assert vec.tolist() == [1.0, 2.0, 3.0]

    def test_present_but_nan_is_NOT_a_missing_feature(self):
        """ABSENT != NaN — the whole point of the fix.

        A present-but-NaN value is a *data* problem that must propagate to the
        prediction layer's non-finite guard, not be reported as schema drift
        and not be laundered into 0.0.
        """
        expert = _make_expert(_StrictExpert)
        vec = expert._build_feature_vector({"a": 1.0, "b": float("nan"), "c": 3.0})
        assert np.isnan(vec[1]), "present NaN must stay NaN, not become 0.0"
        assert vec[0] == 1.0 and vec[2] == 3.0

    def test_strict_mode_reports_every_absent_name(self):
        expert = _make_expert(_StrictExpert)
        with pytest.raises(MissingFeatureError) as exc:
            expert._build_feature_vector({"b": 2.0})
        msg = str(exc.value)
        assert "a" in msg and "c" in msg
