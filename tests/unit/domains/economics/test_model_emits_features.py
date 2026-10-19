"""Economics predictions must carry ``_features`` so the NaN gate applies.

``risk/prediction_quality_gate.py`` Check 3 (feature_nan_ratio) reads
``prediction["_features"]`` and scopes the denominator with
``prediction["_model_feature_names"]``.  Only ``crypto/model.py`` ever emitted
those keys, so the NaN gate had **never** covered economics: a fully starved
FRED feature set sailed through the gate untouched.

``_model_feature_names`` is not optional decoration here.  The economics
extractor declares an 83-feature superset while any given estimator consumes
5-9 of them; without the model-scoped denominator the gate would compute a ~94%
NaN ratio on a *healthy* prediction and block economics permanently.  That is
the same pathology Stream D1 fixed for crypto (217 declared vs 65 used).

The gate itself is deliberately NOT modified by these tests — the point is that
the existing gate now receives what it always expected.
"""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta

import pandas as pd
import pytest

from sibyl.domains.base import ContractMetadata
from sibyl.domains.economics.model import EconomicsPredictionModel
from sibyl.risk.prediction_quality_gate import PredictionQualityGate

_AS_OF = datetime(2024, 2, 15, tzinfo=UTC)


def _make_macro(n: int = 60) -> dict[str, pd.DataFrame]:
    dates = [datetime(2024, 1, 1, tzinfo=UTC) + timedelta(days=i) for i in range(n)]
    ts = pd.to_datetime(dates, utc=True)
    return {
        "DFF": pd.DataFrame({"timestamp": ts, "value": [5.33] * n}),
        "DGS10": pd.DataFrame({"timestamp": ts, "value": [4.5] * n}),
        "DGS2": pd.DataFrame({"timestamp": ts, "value": [4.2] * n}),
        "VIXCLS": pd.DataFrame({"timestamp": ts, "value": [18.0] * n}),
        "DTWEXBGS": pd.DataFrame({"timestamp": ts, "value": [104.0] * n}),
    }


def _make_meta(indicator: str, **extra) -> ContractMetadata:
    return ContractMetadata(
        domain="economics",
        contract_type=indicator.lower(),
        raw_id=f"KXTEST-{indicator}",
        extra={"indicator": indicator, **extra},
    )


@pytest.fixture
def model():
    return EconomicsPredictionModel()


class TestFeaturesAreEmitted:
    @pytest.mark.parametrize(
        "indicator",
        # FED_DECISION gets no prediction at all (#2594), so it has no features to emit;
        # the refusal is pinned in test_fail_closed_2593_2594.py.
        ["RATE_CUTS", "CPI", "GDP", "PAYROLLS", "FED_COMBO", "CPI_MAX_YOY"],
    )
    def test_predict_full_emits_private_features_key(self, model, indicator):
        result = model.predict_full(
            f"KXTEST-{indicator}", _make_meta(indicator), macro=_make_macro(), as_of=_AS_OF
        )
        assert "_features" in result, f"{indicator} prediction is invisible to the NaN gate"
        assert isinstance(result["_features"], dict)
        assert result["_features"], "empty _features disables the gate check entirely"

    @pytest.mark.parametrize(
        "indicator",
        ["RATE_CUTS", "CPI", "GDP", "PAYROLLS", "CPI_MAX_YOY"],  # FED_DECISION: #2594
    )
    def test_predict_full_emits_model_scoped_feature_names(self, model, indicator):
        result = model.predict_full(
            f"KXTEST-{indicator}", _make_meta(indicator), macro=_make_macro(), as_of=_AS_OF
        )
        names = result.get("_model_feature_names")
        assert names, f"{indicator} has no model-scoped denominator for the gate"
        assert isinstance(names, tuple)
        # Must be a genuine subset of the declared extractor surface, not the
        # whole 83-feature superset (that would re-create the crypto D1 bug).
        assert len(names) < len(result["_features"])

    def test_features_key_does_not_displace_the_public_features_key(self, model):
        result = model.predict_full(
            "KXTEST-CPI", _make_meta("CPI"), macro=_make_macro(), as_of=_AS_OF
        )
        assert "features" in result
        assert result["_features"] == result["features"]


class TestGateNowCoversEconomics:
    """End-to-end: the *unmodified* gate must actually score economics."""

    def test_healthy_prediction_passes_the_nan_check(self, model):
        result = model.predict_full(
            "KXTEST-RATE_CUTS", _make_meta("RATE_CUTS"), macro=_make_macro(), as_of=_AS_OF
        )
        gate = PredictionQualityGate()
        decision = gate.check(result, context={})
        assert decision.details.get("nan_ratio") == "OK", (
            f"healthy economics prediction was flagged: {decision.reason}"
        )

    def test_starved_prediction_is_blocked_by_the_nan_check(self, model):
        """macro=None => every FRED-derived feature is NaN."""
        result = model.predict_full(
            "KXTEST-RATE_CUTS", _make_meta("RATE_CUTS"), macro=None, as_of=_AS_OF
        )
        # Precondition: the model's own inputs really are starved.
        names = result["_model_feature_names"]
        feats = result["_features"]
        nan_count = sum(
            1
            for n in names
            if n not in feats
            or feats[n] is None
            or (isinstance(feats[n], float) and math.isnan(feats[n]))
        )
        assert nan_count == len(names), "fixture no longer starves the model inputs"

        gate = PredictionQualityGate()
        decision = gate.check(result, context={})
        assert decision.details.get("nan_ratio") == "BLOCKED"
        assert "feature_nan_ratio" in decision.reason

    def test_gate_reports_model_scope_not_extractor_scope(self, model):
        result = model.predict_full(
            "KXTEST-RATE_CUTS", _make_meta("RATE_CUTS"), macro=None, as_of=_AS_OF
        )
        gate = PredictionQualityGate()
        decision = gate.check(result, context={})
        assert "feature_nan_ratio" in decision.reason, "no NaN reason emitted"
        assert "[model-scope]" in decision.reason, (
            "gate fell back to the 83-feature extractor denominator — "
            "_model_feature_names is not reaching it"
        )
