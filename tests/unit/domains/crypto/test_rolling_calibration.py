"""Per-model rolling recalibrator built from the settled-outcomes ledger."""

from __future__ import annotations

import json
from datetime import datetime, timedelta

from sibyl.domains.crypto.rolling_calibration import (
    ROLLING_SIDECAR,
    build_rolling_calibrator,
)
from sibyl.learning.calibration import BayesianCalibrationTracker


def _write_ledger(path, model_id, n, *, pos_rate=0.3, prob=0.65, day0="2026-06-10", model_id2=None):
    """n rows for model_id at prob with pos_rate, one settled day apart."""
    base = datetime.fromisoformat(day0 + "T00:00:00+00:00")
    lines = []
    for i in range(n):
        y = i < int(n * pos_rate)
        lines.append(
            json.dumps(
                {
                    "model_id": model_id,
                    "signal_predicted_prob": prob,
                    "actual_outcome_yes": y,
                    "settled_at": (base + timedelta(hours=i)).isoformat(),
                }
            )
        )
    if model_id2:  # noise rows for a different model, should be ignored
        lines.append(
            json.dumps(
                {
                    "model_id": model_id2,
                    "signal_predicted_prob": 0.9,
                    "actual_outcome_yes": True,
                    "settled_at": base.isoformat(),
                }
            )
        )
    path.write_text("\n".join(lines))


def test_builds_and_recalibrates_to_empirical_rate(tmp_path):
    led = tmp_path / "vo.jsonl"
    _write_ledger(
        led, "crypto_tft_v17", 400, pos_rate=0.30, prob=0.65, model_id2="crypto_mamba_v17"
    )
    t = build_rolling_calibrator("crypto_tft_v17", outcomes_path=str(led), window_days=365)
    assert isinstance(t, BayesianCalibrationTracker)
    # The model predicted 0.65 but only 30% settled YES → adjusted pulls toward 0.30.
    assert 0.26 < t.adjusted_prob(0.65) < 0.35


def test_insufficient_rows_returns_none(tmp_path):
    led = tmp_path / "vo.jsonl"
    _write_ledger(led, "crypto_tft_v17", 50)  # < MIN_ROWS
    assert (
        build_rolling_calibrator("crypto_tft_v17", outcomes_path=str(led), window_days=365) is None
    )


def test_window_excludes_old_rows(tmp_path):
    led = tmp_path / "vo.jsonl"
    # 400 rows spaced 1h apart spans ~17 days; a 1-day window keeps only the last ~24.
    _write_ledger(led, "crypto_tft_v17", 400)
    t = build_rolling_calibrator(
        "crypto_tft_v17", outcomes_path=str(led), window_days=1, min_rows=10
    )
    assert isinstance(t, BayesianCalibrationTracker)
    assert t.n_updates < 60  # windowed out the bulk


def test_prefers_calibrated_prob_when_present(tmp_path):
    # Loop-safety: a promoted (flag-on) cohort records the pre-rolling
    # calibrated_prob alongside the emitted signal_predicted_prob. The refit must
    # bucket on calibrated_prob, NOT the emitted (already-recalibrated) value —
    # else it recalibrates the recalibrated.
    led = tmp_path / "vo.jsonl"
    base = datetime.fromisoformat("2026-06-10T00:00:00+00:00")
    lines = [
        json.dumps(
            {
                "model_id": "crypto_tft_v17",
                "calibrated_prob": 0.30,  # pre-rolling → what we must bucket
                "signal_predicted_prob": 0.90,  # emitted (rolling) → must be ignored
                "actual_outcome_yes": (i % 3 == 0),
                "settled_at": (base + timedelta(hours=i)).isoformat(),
            }
        )
        for i in range(300)
    ]
    led.write_text("\n".join(lines))
    t = build_rolling_calibrator("crypto_tft_v17", outcomes_path=str(led), window_days=365)
    assert t is not None
    # The 0.30 bucket is populated (bucketed calibrated_prob); 0.90 stays sparse.
    assert t.adjusted_prob(0.30) != 0.30  # posterior mean for a populated bucket
    assert t.adjusted_prob(0.90) == 0.90  # sparse → raw, proving 0.90 was NOT bucketed


def test_missing_file_failsoft(tmp_path):
    assert build_rolling_calibrator("x", outcomes_path=str(tmp_path / "nope.jsonl")) is None


def test_writes_sidecar_when_model_dir_given(tmp_path):
    led = tmp_path / "vo.jsonl"
    _write_ledger(led, "crypto_tft_v17", 400)
    md = tmp_path / "models" / "crypto_tft_v17"
    t = build_rolling_calibrator(
        "crypto_tft_v17", outcomes_path=str(led), window_days=365, model_dir=md
    )
    assert t is not None
    sidecar = md / ROLLING_SIDECAR
    assert sidecar.exists()
    reloaded = BayesianCalibrationTracker.load(sidecar)
    assert reloaded.adjusted_prob(0.65) == t.adjusted_prob(0.65)


def test_bad_rows_skipped(tmp_path):
    led = tmp_path / "vo.jsonl"
    good = [
        json.dumps(
            {
                "model_id": "m",
                "signal_predicted_prob": 0.6,
                "actual_outcome_yes": (i % 3 == 0),
                "settled_at": "2026-06-10T00:00:00+00:00",
            }
        )
        for i in range(300)
    ]
    bad = [
        "not json",
        json.dumps({"model_id": "m", "signal_predicted_prob": None, "actual_outcome_yes": True}),
        json.dumps({"model_id": "m", "signal_predicted_prob": 0.5, "actual_outcome_yes": "x"}),
        json.dumps({"model_id": "m", "signal_predicted_prob": True, "actual_outcome_yes": True}),
    ]
    led.write_text("\n".join(good + bad))
    t = build_rolling_calibrator("m", outcomes_path=str(led), window_days=365)
    assert t is not None
    assert t.n_updates == 300  # only the 300 clean rows
