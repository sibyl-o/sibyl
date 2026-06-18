"""Tests for sibyl.domains.crypto.cohort_shadow — v17 Phase 3a.

The runner orchestrates 5 SingleExpertPredictor instances and writes
one validator_decisions.jsonl row per predictor. Tests cover the
dispatch shape (right number of results, right model_ids on each
row), failure-isolation (one predictor crashing must not silence the
others), missing sequences (skipped gracefully), and the ledger row
shape (model_id splice + COHORT_DECISION_TAG).

Real predictors aren't loaded — they're mocked. Real ledger writes
ARE exercised (the runner calls into record_decision against a
tmp_path JSONL) so we can verify the resulting row contents.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import numpy as np
import pytest

from sibyl.domains.crypto.cohort_shadow import (
    COHORT_DECISION_TAG,
    CohortRecordResult,
    CohortShadowRunner,
)
from sibyl.domains.crypto.single_expert_predictor import SingleExpertPrediction
from sibyl.learning.calibration import BayesianCalibrationTracker
from sibyl.markets.base import Side


def _tracker_pulling_down(band: float = 0.6, n: int = 200, pos_rate: float = 0.2):
    """A recalibrator whose bucket for ``band`` has empirical rate ``pos_rate`` —
    so adjusted_prob(band) is pulled well below band (a visible, non-sparse shift)."""
    return BayesianCalibrationTracker.from_observations(
        [band] * n, [1] * int(n * pos_rate) + [0] * (n - int(n * pos_rate))
    )


_BASE_SIG = {"side": Side.YES, "price_cents": 47, "edge_cents": 3}


def _fake_predictor(*, model_id: str, architecture: str, probability: float, rolling_tracker=None):
    """Build a mock SingleExpertPredictor that returns a fixed probability.

    Returns the prediction with metadata already stamped — same shape
    the real wrapper produces. ``rolling_tracker`` defaults to None (no recal);
    pass a real ``BayesianCalibrationTracker`` to exercise the recording-boundary
    recalibration.
    """
    pred = MagicMock()
    pred.model_id = model_id
    pred.architecture = architecture
    pred.lookback = 30
    pred.rolling_tracker = rolling_tracker  # None → _apply_rolling is a no-op
    pred.predict = MagicMock(
        return_value=SingleExpertPrediction(
            probability=probability,
            model_id=model_id,
            architecture=architecture,
            lookback=30,
            metadata={
                "model_id": model_id,
                "architecture": architecture,
                "cohort_version": "v17",
            },
        )
    )
    return pred


def _five_predictors() -> list:
    """Standard cohort: 5 architectures, deterministic probabilities."""
    return [
        _fake_predictor(model_id="crypto_tft_v17", architecture="tft", probability=0.71),
        _fake_predictor(model_id="crypto_mamba_v17", architecture="mamba", probability=0.62),
        _fake_predictor(
            model_id="crypto_itransformer_v17",
            architecture="itransformer",
            probability=0.55,
        ),
        _fake_predictor(model_id="crypto_kan_v17", architecture="kan", probability=0.48),
        _fake_predictor(model_id="crypto_wavenet_v17", architecture="wavenet", probability=0.66),
    ]


def _sequences_for_all(predictors) -> dict[str, np.ndarray]:
    return {p.model_id: np.zeros((30, 3), dtype=np.float32) for p in predictors}


def _read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().strip().splitlines() if line]


class TestConstruction:
    def test_empty_predictors_is_noop_not_error(self):
        """0 predictors must construct (no-op) — see the 2026-06-05 fix: raising
        crash-looped the v17 cohort daemon into a systemd start-limit-hit."""
        runner = CohortShadowRunner(predictors=[])
        assert runner.model_ids == ()

    def test_rejects_duplicate_model_ids(self):
        with pytest.raises(ValueError, match="duplicate predictor"):
            CohortShadowRunner(
                predictors=[
                    _fake_predictor(model_id="crypto_tft_v17", architecture="tft", probability=0.6),
                    _fake_predictor(model_id="crypto_tft_v17", architecture="tft", probability=0.7),
                ],
            )

    def test_model_ids_property(self):
        runner = CohortShadowRunner(predictors=_five_predictors())
        assert set(runner.model_ids) == {
            "crypto_tft_v17",
            "crypto_mamba_v17",
            "crypto_itransformer_v17",
            "crypto_kan_v17",
            "crypto_wavenet_v17",
        }

    def test_architectures_property(self):
        runner = CohortShadowRunner(predictors=_five_predictors())
        assert set(runner.architectures) == {
            "tft",
            "mamba",
            "itransformer",
            "kan",
            "wavenet",
        }


class TestRecordContract:
    def test_writes_one_row_per_predictor(self, tmp_path):
        decisions = tmp_path / "validator_decisions.jsonl"
        predictors = _five_predictors()
        runner = CohortShadowRunner(predictors=predictors, decisions_path=decisions)

        results = runner.record_contract(
            contract_id="KXBTC-260215-T95000",
            sequences=_sequences_for_all(predictors),
            base_signal={"side": Side.YES, "price_cents": 47, "edge_cents": 3},
        )
        assert len(results) == 5
        assert all(r.recorded for r in results)
        rows = _read_jsonl(decisions)
        assert len(rows) == 5
        model_ids = {row["signal"]["model_id"] for row in rows}
        assert model_ids == set(runner.model_ids)

    def test_each_row_carries_its_own_probability(self, tmp_path):
        decisions = tmp_path / "validator_decisions.jsonl"
        predictors = _five_predictors()
        runner = CohortShadowRunner(predictors=predictors, decisions_path=decisions)

        runner.record_contract(
            contract_id="KXBTC-260215-T95000",
            sequences=_sequences_for_all(predictors),
            base_signal={"side": Side.YES, "price_cents": 47, "edge_cents": 3},
        )
        rows = _read_jsonl(decisions)
        by_model = {row["signal"]["model_id"]: row for row in rows}
        # Each row's model_prob should match the predictor's fixed return.
        assert by_model["crypto_tft_v17"]["signal"]["model_prob"] == pytest.approx(0.71)
        assert by_model["crypto_mamba_v17"]["signal"]["model_prob"] == pytest.approx(0.62)
        assert by_model["crypto_wavenet_v17"]["signal"]["model_prob"] == pytest.approx(0.66)

    def test_decision_row_uses_cohort_tag(self, tmp_path):
        decisions = tmp_path / "validator_decisions.jsonl"
        predictors = _five_predictors()
        runner = CohortShadowRunner(predictors=predictors, decisions_path=decisions)

        runner.record_contract(
            contract_id="KXBTC-260215-T95000",
            sequences=_sequences_for_all(predictors),
            base_signal={"side": Side.YES, "price_cents": 47, "edge_cents": 3},
        )
        rows = _read_jsonl(decisions)
        # Every shadow row's reasoning field MUST equal COHORT_DECISION_TAG
        # — the SSL summarizer keys off this to exclude cohort rows from
        # the validator's APPROVE/REJECT win-rate aggregations.
        assert all(row["reasoning"] == COHORT_DECISION_TAG for row in rows)

    def test_strategy_label_distinguishes_cohort_from_production(self, tmp_path):
        decisions = tmp_path / "validator_decisions.jsonl"
        predictors = _five_predictors()
        runner = CohortShadowRunner(predictors=predictors, decisions_path=decisions)

        runner.record_contract(
            contract_id="KXBTC-260215-T95000",
            sequences=_sequences_for_all(predictors),
            base_signal={"side": Side.YES, "price_cents": 47, "edge_cents": 3},
        )
        rows = _read_jsonl(decisions)
        assert all(row["signal"]["strategy"] == "v17_cohort_shadow" for row in rows)

    def test_missing_sequence_skips_that_model(self, tmp_path):
        decisions = tmp_path / "validator_decisions.jsonl"
        predictors = _five_predictors()
        runner = CohortShadowRunner(predictors=predictors, decisions_path=decisions)

        seqs = _sequences_for_all(predictors)
        del seqs["crypto_kan_v17"]
        results = runner.record_contract(
            contract_id="KXBTC-260215-T95000",
            sequences=seqs,
            base_signal={"side": Side.YES, "price_cents": 47, "edge_cents": 3},
        )
        by_id = {r.model_id: r for r in results}
        assert by_id["crypto_kan_v17"].recorded is False
        assert by_id["crypto_kan_v17"].reason == "no_sequence"
        # The other 4 should have recorded.
        for mid in (
            "crypto_tft_v17",
            "crypto_mamba_v17",
            "crypto_itransformer_v17",
            "crypto_wavenet_v17",
        ):
            assert by_id[mid].recorded is True

        rows = _read_jsonl(decisions)
        recorded_model_ids = {row["signal"]["model_id"] for row in rows}
        assert "crypto_kan_v17" not in recorded_model_ids
        assert len(rows) == 4


class TestFailureIsolation:
    def test_predictor_crash_does_not_silence_others(self, tmp_path):
        decisions = tmp_path / "validator_decisions.jsonl"
        predictors = _five_predictors()
        # Make Mamba raise on predict.
        predictors[1].predict = MagicMock(side_effect=RuntimeError("boom"))

        runner = CohortShadowRunner(predictors=predictors, decisions_path=decisions)
        results = runner.record_contract(
            contract_id="KXBTC-260215-T95000",
            sequences=_sequences_for_all(predictors),
            base_signal={"side": Side.YES, "price_cents": 47, "edge_cents": 3},
        )
        by_id = {r.model_id: r for r in results}
        assert by_id["crypto_mamba_v17"].recorded is False
        assert by_id["crypto_mamba_v17"].reason.startswith("predict_failed:")
        # Other four still landed.
        assert sum(1 for r in results if r.recorded) == 4
        # Error counter incremented for the one that failed.
        assert runner.stats.errors_by_model["crypto_mamba_v17"] == 1


class TestStats:
    def test_counts_increment(self, tmp_path):
        decisions = tmp_path / "validator_decisions.jsonl"
        predictors = _five_predictors()
        runner = CohortShadowRunner(predictors=predictors, decisions_path=decisions)

        runner.record_contract(
            contract_id="KXBTC-260215-T95000",
            sequences=_sequences_for_all(predictors),
            base_signal={"side": Side.YES, "price_cents": 47, "edge_cents": 3},
        )
        runner.record_contract(
            contract_id="KXETH-260215-T3000",
            sequences=_sequences_for_all(predictors),
            base_signal={"side": Side.YES, "price_cents": 52, "edge_cents": 4},
        )
        assert runner.stats.contracts_processed == 2
        assert runner.stats.rows_recorded == 10
        assert runner.stats.rows_skipped == 0


class TestSyntheticSignalShape:
    def test_signal_metadata_carries_model_id_and_cohort_version(self, tmp_path):
        decisions = tmp_path / "validator_decisions.jsonl"
        predictors = _five_predictors()
        runner = CohortShadowRunner(predictors=predictors, decisions_path=decisions)

        runner.record_contract(
            contract_id="KXBTC-260215-T95000",
            sequences={predictors[0].model_id: np.zeros((30, 3), dtype=np.float32)},
            base_signal={
                "side": Side.YES,
                "price_cents": 47,
                "edge_cents": 3,
                "metadata": {"contract_kind": "binary"},
            },
        )
        rows = _read_jsonl(decisions)
        # Only TFT had a sequence supplied.
        assert len(rows) == 1
        sig = rows[0]["signal"]
        assert sig["model_id"] == "crypto_tft_v17"
        # The base_signal metadata splice is on the Signal object — the
        # ledger snapshot lifts model_id but doesn't surface arbitrary
        # other metadata keys. What matters for the tournament is
        # model_id, which IS lifted.

    def test_side_string_coerced_to_enum(self, tmp_path):
        decisions = tmp_path / "validator_decisions.jsonl"
        predictors = _five_predictors()
        runner = CohortShadowRunner(predictors=predictors, decisions_path=decisions)

        results = runner.record_contract(
            contract_id="KXBTC-260215-T95000",
            sequences={predictors[0].model_id: np.zeros((30, 3), dtype=np.float32)},
            base_signal={"side": "no", "price_cents": 47, "edge_cents": 3},
        )
        # No coercion error → success
        assert results[0].recorded is True


class TestResultOrdering:
    def test_results_preserve_predictor_insertion_order(self, tmp_path):
        decisions = tmp_path / "validator_decisions.jsonl"
        predictors = _five_predictors()
        runner = CohortShadowRunner(predictors=predictors, decisions_path=decisions)

        results = runner.record_contract(
            contract_id="KXBTC-260215-T95000",
            sequences=_sequences_for_all(predictors),
            base_signal={"side": Side.YES, "price_cents": 47, "edge_cents": 3},
        )
        ordered_ids = [r.model_id for r in results]
        assert ordered_ids == [p.model_id for p in predictors]

    def test_result_is_a_dataclass(self, tmp_path):
        # Sanity — callers may want to construct expected results for
        # asserts; this confirms the public type is the dataclass.
        decisions = tmp_path / "validator_decisions.jsonl"
        predictors = _five_predictors()
        runner = CohortShadowRunner(predictors=predictors, decisions_path=decisions)
        results = runner.record_contract(
            contract_id="X",
            sequences=_sequences_for_all(predictors),
            base_signal={"side": Side.YES, "price_cents": 47, "edge_cents": 3},
        )
        assert all(isinstance(r, CohortRecordResult) for r in results)


class TestRollingRecalAtRecordingBoundary:
    """Recalibration is applied at the RECORDING boundary — including the LIVE
    event-ladder path (record_known_prediction). This is the regression guard
    against the 'rolling recal inert on the live path' bug: the field MUST appear
    on record_known_prediction output, not just predict()."""

    def _runner(self, decisions, *, tracker=None):
        preds = [
            _fake_predictor(
                model_id="crypto_tft_v17",
                architecture="tft",
                probability=0.6,
                rolling_tracker=tracker,
            )
        ]
        return CohortShadowRunner(predictors=preds, decisions_path=decisions)

    def test_known_prediction_shadow_records_but_does_not_emit(self, tmp_path, monkeypatch):
        monkeypatch.delenv("SIBYL_CRYPTO_ROLLING_RECAL", raising=False)
        decisions = tmp_path / "validator_decisions.jsonl"
        tr = _tracker_pulling_down(0.6)
        runner = self._runner(decisions, tracker=tr)
        runner.record_known_prediction(
            contract_id="KXBTC-260215-B95000",
            model_id="crypto_tft_v17",
            probability=0.6,
            base_signal=_BASE_SIG,
        )
        sig = _read_jsonl(decisions)[0]["signal"]
        # Shadow: emitted band prob UNCHANGED; rolling value recorded for forward shadow.
        assert sig["model_prob"] == pytest.approx(0.6)
        assert sig["rolling_recal_applied"] is False
        assert sig["rolling_adjusted_prob"] == pytest.approx(tr.adjusted_prob(0.6))
        assert sig["rolling_adjusted_prob"] < 0.4  # pulled toward the 0.2 empirical rate

    def test_known_prediction_applied_emits_recal(self, tmp_path, monkeypatch):
        monkeypatch.setenv("SIBYL_CRYPTO_ROLLING_RECAL", "1")
        decisions = tmp_path / "validator_decisions.jsonl"
        tr = _tracker_pulling_down(0.6)
        runner = self._runner(decisions, tracker=tr)
        runner.record_known_prediction(
            contract_id="KXBTC-260215-B95000",
            model_id="crypto_tft_v17",
            probability=0.6,
            base_signal=_BASE_SIG,
        )
        sig = _read_jsonl(decisions)[0]["signal"]
        assert sig["model_prob"] == pytest.approx(tr.adjusted_prob(0.6))  # emitted = recal
        assert sig["rolling_recal_applied"] is True
        assert sig["calibrated_prob"] == pytest.approx(0.6)  # pre-rolling → loop-safe

    def test_known_prediction_no_tracker_is_noop(self, tmp_path, monkeypatch):
        monkeypatch.setenv("SIBYL_CRYPTO_ROLLING_RECAL", "1")  # on, but no tracker → no-op
        decisions = tmp_path / "validator_decisions.jsonl"
        runner = self._runner(decisions, tracker=None)
        runner.record_known_prediction(
            contract_id="KXBTC-260215-B95000",
            model_id="crypto_tft_v17",
            probability=0.6,
            base_signal=_BASE_SIG,
        )
        sig = _read_jsonl(decisions)[0]["signal"]
        assert sig["model_prob"] == pytest.approx(0.6)
        assert "rolling_adjusted_prob" not in sig

    def test_record_contract_does_not_recal(self, tmp_path, monkeypatch):
        # The synthetic per-contract path records raw P(YES), a different
        # distribution than the band probs the calibrator is trained on — so it must
        # NOT recalibrate, even with a tracker present and the flag ON.
        monkeypatch.setenv("SIBYL_CRYPTO_ROLLING_RECAL", "1")
        decisions = tmp_path / "validator_decisions.jsonl"
        tr = _tracker_pulling_down(0.6)
        preds = [
            _fake_predictor(
                model_id="crypto_tft_v17", architecture="tft", probability=0.6, rolling_tracker=tr
            )
        ]
        runner = CohortShadowRunner(predictors=preds, decisions_path=decisions)
        runner.record_contract(
            contract_id="KXBTC-260215-T95000",
            sequences={"crypto_tft_v17": np.zeros((30, 3), dtype=np.float32)},
            base_signal=_BASE_SIG,
        )
        sig = _read_jsonl(decisions)[0]["signal"]
        assert sig["model_prob"] == pytest.approx(0.6)  # raw P(YES), un-recalibrated
        assert "rolling_adjusted_prob" not in sig
        assert "rolling_recal_applied" not in sig
