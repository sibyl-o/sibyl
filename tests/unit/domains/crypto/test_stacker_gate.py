"""Unit tests for the DirichletStacker Brier-skill gate (B1).

Covers ``sibyl.domains.crypto.stacker_gate.evaluate_stacker_brier_gate``:

* Returns ``passed`` only when a v17 cohort member has
  ``mean_ic > baseline + min_brier_skill`` and ``n_observations >= min_settled``.
* Distinguishes ``insufficient_samples`` (everyone still warming up)
  from ``below_brier_threshold`` (warmed up but failing).
* Empty leaderboard ⇒ ``no_leaderboard``.
* No cohort members in the leaderboard ⇒ ``no_cohort_members``.
* ``SIBYL_CRYPTO_STACKER_BYPASS_GATE`` short-circuits to passed.
* Tournament load failure ⇒ ``gate_error`` (fail-safe).
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from sibyl.domains.crypto.stacker_gate import (
    COHORT_MEMBERS,
    evaluate_stacker_brier_gate,
)
from sibyl.research.tournament import (
    ChallengerSpec,
    CryptoTournament,
    LeaderboardEntry,
    RoundResult,
)

NOW_ISO = datetime(2026, 5, 23, 12, 0, 0, tzinfo=UTC).isoformat()


def _seed_member(
    t: CryptoTournament, name: str, ic_list: list[float], n_per_round: int = 50
) -> None:
    """Register one cohort member + record one round per ic value."""
    t.register_challenger(
        ChallengerSpec(name=name, parent_model_id="crypto_v16b", model_id_filter=name)
    )
    for idx, ic in enumerate(ic_list):
        t.record_round(
            RoundResult(
                challenger_name=name,
                round_at=f"2026-05-{idx + 1:02d}",
                ic=ic,
                n_observations=n_per_round,
                n_tickers=n_per_round,
            )
        )


class TestBypassFlag:
    def test_bypass_passes_without_inspecting_tournament(self, monkeypatch):
        monkeypatch.setenv("SIBYL_CRYPTO_STACKER_BYPASS_GATE", "1")
        # Pass a tournament that would normally fail (no leaderboard).
        t = CryptoTournament(state_path="/tmp/sibyl-test-empty.json")
        decision = evaluate_stacker_brier_gate(tournament=t)
        assert decision.passed is True
        assert decision.reason == "bypassed"


class TestEmptyTournament:
    def test_no_leaderboard(self, tmp_path, monkeypatch):
        monkeypatch.delenv("SIBYL_CRYPTO_STACKER_BYPASS_GATE", raising=False)
        t = CryptoTournament(state_path=str(tmp_path / "empty.json"))
        decision = evaluate_stacker_brier_gate(tournament=t)
        assert decision.passed is False
        assert decision.reason == "no_leaderboard"

    def test_only_non_cohort_members(self, tmp_path, monkeypatch):
        monkeypatch.delenv("SIBYL_CRYPTO_STACKER_BYPASS_GATE", raising=False)
        t = CryptoTournament(state_path=str(tmp_path / "noncohort.json"))
        # Register a non-cohort challenger with a winning IC — the gate
        # should still hold because the cohort members aren't there.
        _seed_member(t, "some_other_challenger", [0.80] * 10, n_per_round=50)
        decision = evaluate_stacker_brier_gate(tournament=t)
        assert decision.passed is False
        assert decision.reason == "no_cohort_members"


class TestInsufficientSamples:
    def test_under_min_settled_holds(self, tmp_path, monkeypatch):
        monkeypatch.delenv("SIBYL_CRYPTO_STACKER_BYPASS_GATE", raising=False)
        t = CryptoTournament(state_path=str(tmp_path / "warmup.json"))
        # IC above the 0.75 baseline but only 2×5 = 10 observations.
        _seed_member(t, "crypto_tft_v17", [0.80, 0.82], n_per_round=5)
        decision = evaluate_stacker_brier_gate(tournament=t, min_settled=30)
        assert decision.passed is False
        assert decision.reason == "insufficient_samples"
        assert decision.detail["members"]["crypto_tft_v17"]["n_observations"] == 10


class TestBelowThreshold:
    def test_warmed_up_but_failing(self, tmp_path, monkeypatch):
        monkeypatch.delenv("SIBYL_CRYPTO_STACKER_BYPASS_GATE", raising=False)
        t = CryptoTournament(state_path=str(tmp_path / "failing.json"))
        # IC sits below the 0.75 baseline despite a healthy sample count.
        _seed_member(t, "crypto_tft_v17", [0.70, 0.72], n_per_round=50)
        decision = evaluate_stacker_brier_gate(tournament=t, min_settled=30)
        assert decision.passed is False
        assert decision.reason == "below_brier_threshold"


class TestInsufficientRounds:
    def test_single_round_is_insufficient_rounds_not_below_threshold(self, tmp_path, monkeypatch):
        monkeypatch.delenv("SIBYL_CRYPTO_STACKER_BYPASS_GATE", raising=False)
        t = CryptoTournament(state_path=str(tmp_path / "oneround.json"))
        # ONE round, high IC + high obs. ``aggregate_rounds`` needs ≥2 valid
        # rounds, so mean_ic is None. The gate must report ``insufficient_rounds``
        # — NOT ``below_brier_threshold`` (which would read as "the cohort lost").
        # This is exactly the gmk v17-cohort state: one weekly round scored so far.
        _seed_member(t, "crypto_tft_v17", [0.80], n_per_round=50)
        decision = evaluate_stacker_brier_gate(tournament=t, min_settled=30)
        assert decision.passed is False
        assert decision.reason == "insufficient_rounds"
        assert decision.detail["members"]["crypto_tft_v17"]["mean_ic"] is None
        assert decision.detail["members"]["crypto_tft_v17"]["n_observations"] == 50

    def test_two_rounds_low_obs_is_insufficient_samples_not_rounds(self, tmp_path, monkeypatch):
        # Regression guard for the classification order: ≥2 rounds (mean_ic
        # computed) but thin obs → insufficient_samples, never insufficient_rounds.
        monkeypatch.delenv("SIBYL_CRYPTO_STACKER_BYPASS_GATE", raising=False)
        t = CryptoTournament(state_path=str(tmp_path / "thin.json"))
        _seed_member(t, "crypto_tft_v17", [0.80, 0.82], n_per_round=5)
        decision = evaluate_stacker_brier_gate(tournament=t, min_settled=30)
        assert decision.reason == "insufficient_samples"


class TestPassed:
    def test_single_winning_member_passes(self, tmp_path, monkeypatch):
        monkeypatch.delenv("SIBYL_CRYPTO_STACKER_BYPASS_GATE", raising=False)
        t = CryptoTournament(state_path=str(tmp_path / "winner.json"))
        # Two cohort members — one passes (high IC, enough obs), one
        # is still warming up. The gate should pass on the strength of
        # the winner alone.
        _seed_member(t, "crypto_tft_v17", [0.80, 0.82, 0.81], n_per_round=20)
        _seed_member(t, "crypto_mamba_v17", [0.78], n_per_round=10)
        decision = evaluate_stacker_brier_gate(tournament=t, min_settled=30)
        assert decision.passed is True
        assert decision.reason == "passed"
        assert "crypto_tft_v17" in decision.qualifying_members
        assert "crypto_mamba_v17" not in decision.qualifying_members

    def test_min_brier_skill_threshold(self, tmp_path, monkeypatch):
        monkeypatch.delenv("SIBYL_CRYPTO_STACKER_BYPASS_GATE", raising=False)
        t = CryptoTournament(state_path=str(tmp_path / "tighter.json"))
        # 0.76 mean is above baseline 0.75 but only by 0.01.
        # min_brier_skill=0.02 should hold the gate.
        _seed_member(t, "crypto_tft_v17", [0.76] * 3, n_per_round=20)
        decision = evaluate_stacker_brier_gate(tournament=t, min_brier_skill=0.02, min_settled=30)
        assert decision.passed is False
        assert decision.reason == "below_brier_threshold"


class TestGateError:
    def test_leaderboard_exception_is_fail_safe(self, monkeypatch):
        monkeypatch.delenv("SIBYL_CRYPTO_STACKER_BYPASS_GATE", raising=False)

        class _ExplodingTournament:
            baseline_ic = 0.75

            def compute_leaderboard(self) -> list[LeaderboardEntry]:
                raise RuntimeError("tournament file corrupt")

            def rounds_for(self, name: str) -> list[RoundResult]:  # pragma: no cover
                return []

        decision = evaluate_stacker_brier_gate(tournament=_ExplodingTournament())
        assert decision.passed is False
        assert decision.reason == "gate_error"


class TestDecisionPayload:
    def test_detail_records_per_member(self, tmp_path, monkeypatch):
        monkeypatch.delenv("SIBYL_CRYPTO_STACKER_BYPASS_GATE", raising=False)
        t = CryptoTournament(state_path=str(tmp_path / "detailed.json"))
        _seed_member(t, "crypto_tft_v17", [0.80] * 3, n_per_round=20)
        _seed_member(t, "crypto_mamba_v17", [0.74] * 3, n_per_round=20)
        decision = evaluate_stacker_brier_gate(tournament=t, min_settled=30)

        assert "crypto_tft_v17" in decision.detail["members"]
        assert "crypto_mamba_v17" in decision.detail["members"]
        assert decision.detail["members"]["crypto_tft_v17"]["passes"] is True
        assert decision.detail["members"]["crypto_mamba_v17"]["passes"] is False
        assert decision.detail["baseline_ic"] == pytest.approx(0.75)


class TestCohortMembersConstant:
    def test_all_five_v17_architectures_listed(self):
        assert set(COHORT_MEMBERS) == {
            "crypto_tft_v17",
            "crypto_mamba_v17",
            "crypto_itransformer_v17",
            "crypto_kan_v17",
            "crypto_wavenet_v17",
        }
