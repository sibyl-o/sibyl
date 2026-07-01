"""Tests for the observe-only feature-starvation tripwire."""

from __future__ import annotations

import logging
import math

from sibyl.monitoring.feature_starvation import (
    FeatureStarvationCounter,
    StarvationVerdict,
    classify_prediction,
    get_counter,
)

_NAN = float("nan")


# --- classify_prediction: FLAGS real starvation -----------------------------


def test_flags_bare_stub_no_features() -> None:
    """MLB/NHL-style stub: prob 0.5, conf 0, no feature dict, only stub keys."""
    v = classify_prediction({"probability": 0.5, "confidence": 0.0}, 0.5, 0.0)
    assert v is not None
    assert isinstance(v, StarvationVerdict)


def test_flags_stub_model_type_marker() -> None:
    v = classify_prediction(
        {
            "probability": 0.5,
            "confidence": 0.0,
            "model_type": "weather_no_prediction",
            "city": "NYC",
        },
        0.5,
        0.0,
    )
    assert v is not None  # explicit stub marker overrides the extra 'city' key


def test_flags_degraded_features_economics_style() -> None:
    """Economics-style: prob 0.5, conf 0, but a feature dict that is all-NaN."""
    result = {
        "probability": 0.5,
        "confidence": 0.0,
        "features": {f"f{i}": _NAN for i in range(50)},
        "indicator": "CPI",
        "model_type": "rule_based",
    }
    v = classify_prediction(result, 0.5, 0.0)
    assert v is not None
    assert v.features is not None


def test_flags_crypto_underscore_features_key() -> None:
    result = {
        "probability": 0.5,
        "confidence": 0.0,
        "_features": {f"f{i}": _NAN for i in range(20)},
    }
    assert classify_prediction(result, 0.5, 0.0) is not None


def test_flags_sports_honest_stub_with_conformal_payload() -> None:
    """MLB/NHL no-data stub: prob 0.5, conf 0, but carrying the universal
    prob_lower/prob_upper/drift_scale payload. Before the _STUB_KEYS fix these
    keys read as a 'rich' result and escaped the tripwire (the #1095/#1101 gap)."""
    result = {
        "probability": 0.5,
        "confidence": 0.0,
        "prob_lower": None,
        "prob_upper": None,
        "drift_scale": 1.0,
    }
    v = classify_prediction(result, 0.5, 0.0)
    assert isinstance(v, StarvationVerdict)


def test_flags_all_nan_features_despite_recalibrated_prob() -> None:
    """Economics starved shape: FRED empty → all-NaN features, but the in-model
    recalibration (calibration_tracker / LaSCal) moves the 0.5 base to the EMA
    market prior (~0.36) with nonzero heuristic confidence — the neutral-stub
    gates never fire. The all-NaN path must flag it regardless of prob/conf."""
    result = {
        "probability": 0.360,
        "confidence": 0.28,
        "features": {f"f{i}": _NAN for i in range(65)},
        "indicator": "PAYROLLS",
        "model_type": "rule_based+bayesian",
        "bayesian_prob": 0.36,
    }
    v = classify_prediction(result, 0.360, 0.28)
    assert v is not None
    assert v.features is not None
    assert v.reason == "rule_based+bayesian"


def test_all_nan_features_counts_none_as_missing() -> None:
    result = {
        "probability": 0.42,
        "confidence": 0.16,
        "features": {"a": None, "b": _NAN},
    }
    assert classify_prediction(result, 0.42, 0.16) is not None


def test_does_not_flag_empty_feature_dict_with_confident_prob() -> None:
    """The all-NaN path requires a NON-empty dict — an empty dict on a confident
    result stays on the stub-shape path (which the prob gate rejects here)."""
    result = {"probability": 0.62, "confidence": 0.24, "features": {}}
    assert classify_prediction(result, 0.62, 0.24) is None


def test_does_not_flag_one_present_feature_with_confident_prob() -> None:
    """A single present value breaks the ALL-NaN condition — a confident
    prediction on partial features is not flagged by the new path."""
    result = {
        "probability": 0.62,
        "confidence": 0.24,
        "features": {**{f"f{i}": _NAN for i in range(10)}, "vix": 18.4},
    }
    assert classify_prediction(result, 0.62, 0.24) is None


# --- classify_prediction: does NOT flag (false-positive guards) -------------


def test_does_not_flag_sports_real_prediction_with_payload() -> None:
    """Same conformal payload keys, but a REAL prediction (conf > 0) is never
    flagged — the conf<=eps gate excludes it before _STUB_KEYS is consulted."""
    result = {
        "probability": 0.59,
        "confidence": 0.55,
        "prob_lower": 0.50,
        "prob_upper": 0.68,
        "drift_scale": 1.0,
    }
    assert classify_prediction(result, 0.59, 0.55) is None


def test_does_not_flag_healthy_confident_prediction() -> None:
    result = {
        "probability": 0.62,
        "confidence": 0.24,
        "model_type": "nfl_v4",
        "home_win_probability": 0.62,
    }
    assert classify_prediction(result, 0.62, 0.24) is None


def test_does_not_flag_coinflip_on_real_features() -> None:
    """prob 0.5 + conf 0 but features POPULATED == a genuine coin-flip, not starved."""
    result = {
        "probability": 0.5,
        "confidence": 0.0,
        "features": {f"f{i}": float(i) for i in range(50)},  # all present
        "indicator": "CPI",
    }
    assert classify_prediction(result, 0.5, 0.0) is None


def test_does_not_flag_rich_result_without_features() -> None:
    """No feature dict, conf 0, prob 0.5, but a RICH payload key → not a stub."""
    result = {"probability": 0.5, "confidence": 0.0, "spread_std": 4.5, "home_win_probability": 0.5}
    assert classify_prediction(result, 0.5, 0.0) is None


def test_does_not_flag_crypto_expired_intrinsic() -> None:
    """Crypto expired/intrinsic: confident (prob far from 0.5) → not starvation."""
    result = {
        "probability": 0.99,
        "confidence": 0.0,
        "should_trade": False,
        "_features": {"f": _NAN},
    }
    assert classify_prediction(result, 0.99, 0.0) is None


def test_does_not_flag_non_dict_or_nan_prob() -> None:
    assert classify_prediction("not a dict", 0.5, 0.0) is None
    assert classify_prediction({"probability": _NAN}, _NAN, 0.0) is None


# --- observer: counter + dedup + fail-soft ----------------------------------


def test_observe_dedups_warning_but_counts_each(caplog) -> None:
    counter = FeatureStarvationCounter()
    verdict = StarvationVerdict(reason="neutral_stub", prob=0.5, conf=0.0)
    with caplog.at_level(logging.WARNING):
        for _ in range(5):
            counter.observe("mlb", "KXMLB-X", verdict)
    warnings = [r for r in caplog.records if "feature_starvation" in r.getMessage()]
    assert len(warnings) == 1, "exactly one deduped warning within the cooldown window"
    assert counter.count_in_window("mlb") == 5, "counter bumps on every observation"


def test_observe_never_raises_on_bad_input() -> None:
    counter = FeatureStarvationCounter()
    # malformed verdict-ish / None domain / weird feature_groups must not raise
    counter.observe(None, "X", StarvationVerdict(reason="x", prob=0.5, conf=0.0))
    counter.observe(
        "mlb",
        "X",
        StarvationVerdict(reason="x", prob=0.5, conf=0.0, features={"a": _NAN}),
        feature_groups={
            "g": {"prefixes": ["a"], "min_count": 1, "critical": True, "source": "test"}
        },
    )


def test_enrichment_names_missing_critical_group(caplog) -> None:
    counter = FeatureStarvationCounter()
    verdict = StarvationVerdict(
        reason="degraded_features",
        prob=0.5,
        conf=0.0,
        features={"home_off_pts": _NAN, "home_off_yds": _NAN},
    )
    groups = {
        "base_offensive": {
            "prefixes": ["home_off_"],
            "min_count": 2,
            "critical": True,
            "source": "stats",
        }
    }
    with caplog.at_level(logging.WARNING):
        counter.observe("nfl", "KXNFL-X", verdict, feature_groups=groups)
    msg = next(r.getMessage() for r in caplog.records if "feature_starvation" in r.getMessage())
    assert "base_offensive" in msg


def test_snapshot_shape_and_color() -> None:
    counter = FeatureStarvationCounter()
    v = StarvationVerdict(reason="x", prob=0.5, conf=0.0)
    for _ in range(3):
        counter.observe("economics", "KXGDP-X", v)
    snap = counter.snapshot()
    assert len(snap) == 1
    row = snap[0]
    assert row["domain"] == "economics"
    assert row["stub_1h"] == 3
    assert row["color"] in ("green", "yellow", "red")


def test_get_counter_is_singleton() -> None:
    assert get_counter() is get_counter()


def test_features_degraded_threshold() -> None:
    from sibyl.monitoring.feature_starvation import _features_degraded

    assert _features_degraded({}) is True
    assert _features_degraded({f"f{i}": _NAN for i in range(10)}) is True
    assert _features_degraded({f"f{i}": float(i) for i in range(10)}) is False
    # 0.0 counts as PRESENT (legitimately-zero feature, not starvation)
    assert _features_degraded({f"f{i}": 0.0 for i in range(10)}) is False
    assert math.isnan(_NAN)  # sanity


# ---------------------------------------------------------------------------
# #1078 shadow "would-have-blocked" metric + gate read-path
# ---------------------------------------------------------------------------


def test_record_would_block_counts_per_domain() -> None:
    c = FeatureStarvationCounter()
    assert c.would_block_count("nfl") == 0
    assert c.record_would_block("nfl") == 1
    assert c.record_would_block("nfl") == 2
    assert c.record_would_block("mlb") == 1
    assert c.would_block_count("nfl") == 2
    assert c.would_block_count("mlb") == 1
    assert c.record_would_block(None) == 1  # None -> "unknown", fail-soft


def test_is_starved_recently_threshold_and_self_heal() -> None:
    import time

    c = FeatureStarvationCounter()
    now = time.time()
    for _ in range(4):
        c._buckets["nfl"].append(now)
    assert c.is_starved_recently("nfl") is False  # 4 < threshold 5
    c._buckets["nfl"].append(now)
    assert c.is_starved_recently("nfl") is True  # 5 >= threshold

    # events older than the 300s window are not counted -> self-heals
    stale = FeatureStarvationCounter()
    for _ in range(8):
        stale._buckets["nfl"].append(now - 1000.0)
    assert stale.is_starved_recently("nfl") is False


def test_would_block_appears_in_snapshot() -> None:
    c = FeatureStarvationCounter()
    c.record_would_block("nfl")
    c.record_would_block("nfl")
    row = c.snapshot(domains=["nfl"])[0]
    assert row["would_block"] == 2
