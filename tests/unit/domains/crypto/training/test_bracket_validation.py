"""Tests for the Phase-B flywheel validation + auto-promote gate."""

from __future__ import annotations

import json
from pathlib import Path

from sibyl.domains.crypto.training.bracket_validation import (
    ChallengerScore,
    decide_promotion,
    score_cohort,
)

AS_OF = "2026-06-02T00:00:00+00:00"
SETTLED = "2026-06-01T12:00:00+00:00"


def _outcome(model_id: str, prob: float, outcome_yes: bool, *, cid: str) -> dict:
    return {
        "contract_id": cid,
        "domain": "crypto",
        "model_id": model_id,
        "settled_at": SETTLED,
        "side": "yes",
        "signal_predicted_prob": prob,
        # ADR-021 #24: the scorer reads yes_prob fail-closed.
        "yes_prob": prob,
        "actual_outcome_yes": outcome_yes,
    }


def _write(path: Path, rows: list[dict]) -> None:
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))


class TestScoreCohort:
    def test_scores_each_model_separately(self, tmp_path):
        outcomes = tmp_path / "outcomes.jsonl"
        rows = []
        # good model: confident + correct
        rows += [_outcome("good", 0.95, True, cid=f"KXBTC-{i}") for i in range(5)]
        rows += [_outcome("good", 0.05, False, cid=f"KXBTC-n{i}") for i in range(5)]
        # bad model: confident + wrong
        rows += [_outcome("bad", 0.95, False, cid=f"KXBTC-{i}") for i in range(5)]
        rows += [_outcome("bad", 0.05, True, cid=f"KXBTC-n{i}") for i in range(5)]
        _write(outcomes, rows)

        scores = score_cohort(model_ids=["good", "bad"], as_of=AS_OF, outcomes_path=str(outcomes))
        assert scores["good"].ic > scores["bad"].ic
        assert scores["good"].n_observations == 10
        # good (confident+correct) → low Brier → high IC; bad → high Brier → low IC
        assert scores["good"].ic > 0.9
        assert scores["bad"].ic < 0.2

    def test_missing_file_returns_none_ic(self, tmp_path):
        scores = score_cohort(
            model_ids=["x"], as_of=AS_OF, outcomes_path=str(tmp_path / "nope.jsonl")
        )
        assert scores["x"].ic is None
        assert scores["x"].n_observations == 0


class TestDecidePromotion:
    def test_insufficient_observations_blocks(self):
        cand = ChallengerScore("c", ic=0.9, n_observations=10, n_tickers=10)
        d = decide_promotion(cand, None, min_observations=100)
        assert d.promote is False
        assert "insufficient" in d.reason

    def test_none_ic_blocks(self):
        cand = ChallengerScore("c", ic=None, n_observations=200, n_tickers=200)
        d = decide_promotion(cand, None, min_observations=100)
        assert d.promote is False

    def test_below_floor_blocks(self):
        cand = ChallengerScore("c", ic=0.3, n_observations=200, n_tickers=200)
        d = decide_promotion(cand, None, min_observations=100, min_ic_floor=0.5)
        assert d.promote is False
        assert "floor" in d.reason

    def test_beats_incumbent_promotes(self):
        cand = ChallengerScore("c", ic=0.85, n_observations=150, n_tickers=150)
        inc = ChallengerScore("i", ic=0.80, n_observations=150, n_tickers=150)
        d = decide_promotion(cand, inc, min_observations=100, min_ic_improvement=0.005)
        assert d.promote is True
        assert d.candidate_ic == 0.85
        assert d.incumbent_ic == 0.80

    def test_does_not_beat_incumbent_blocks(self):
        cand = ChallengerScore("c", ic=0.801, n_observations=150, n_tickers=150)
        inc = ChallengerScore("i", ic=0.80, n_observations=150, n_tickers=150)
        d = decide_promotion(cand, inc, min_observations=100, min_ic_improvement=0.005)
        assert d.promote is False
        assert "does not beat" in d.reason

    def test_no_incumbent_promotes_on_floor(self):
        cand = ChallengerScore("c", ic=0.7, n_observations=120, n_tickers=120)
        d = decide_promotion(cand, None, min_observations=100, min_ic_floor=0.5)
        assert d.promote is True
        assert "no incumbent" in d.reason

    def test_incumbent_present_but_unscored_defers(self):
        # A data-sparse incumbent (ic=None) must NOT fall through to the
        # no-incumbent auto-promote branch — that silently drops the gate.
        cand = ChallengerScore("c", ic=0.85, n_observations=150, n_tickers=150)
        inc = ChallengerScore("i", ic=None, n_observations=40, n_tickers=40)
        d = decide_promotion(cand, inc, min_observations=100)
        assert d.promote is False
        assert "unscored" in d.reason or "cannot compare" in d.reason
