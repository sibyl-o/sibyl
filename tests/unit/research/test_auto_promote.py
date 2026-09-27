"""Tests for EquityTournament.is_auto_promotable + auto_promote_eligible.

Strict gates that auto-graduate challengers to shadow_production.
"""

from __future__ import annotations

import math
from unittest.mock import MagicMock

import pytest

from sibyl.research.tournament import (
    AutoPromoteDecision,
    EquityTournament,
    LeaderboardEntry,
    ReasonCode,
    deflated_sharpe_ratio,
)


def _entry(
    *,
    name: str = "v7-test",
    n_rounds: int = 4,
    mean_ic: float | None = 0.18,
    deflated_sharpe: float | None = 0.7,
    consecutive: int = 4,
    pred_std: float | None = None,
) -> LeaderboardEntry:
    return LeaderboardEntry(
        challenger_name=name,
        n_rounds=n_rounds,
        mean_ic=mean_ic,
        std_ic=0.05,
        ic_ir=2.0,
        deflated_sharpe=deflated_sharpe,
        last_ic=mean_ic,
        consecutive_lead_rounds=consecutive,
        eligible_for_shadow_soak=True,
        last_updated="2026-04-26T12:00:00+00:00",
        pred_std=pred_std,
    )


@pytest.fixture
def tournament(tmp_path):
    """Fresh tournament with v7 baseline."""
    return EquityTournament(
        state_path=tmp_path / "tournament.json",
        baseline_ic=0.139,
    )


# ── is_auto_promotable ───────────────────────────────────────────────


class TestIsAutoPromotable:
    def test_eligible_entry_passes(self, tournament):
        entry = _entry(mean_ic=0.18, deflated_sharpe=0.7, consecutive=4)
        eligible, reason = tournament.is_auto_promotable(entry)
        assert eligible is True
        assert reason == "auto:strict_gates"

    def test_dsr_below_floor_rejected(self, tournament):
        entry = _entry(deflated_sharpe=0.55)  # below 0.6 default
        eligible, reason = tournament.is_auto_promotable(entry)
        assert eligible is False
        assert "DSR" in reason

    def test_streak_below_required_rejected(self, tournament):
        entry = _entry(consecutive=3)  # below 4 default
        eligible, reason = tournament.is_auto_promotable(entry)
        assert eligible is False
        assert "streak" in reason

    def test_ic_below_baseline_plus_delta_rejected(self, tournament):
        # baseline_ic = 0.139, default delta = 0.02 → need >= 0.159
        entry = _entry(mean_ic=0.155)
        eligible, reason = tournament.is_auto_promotable(entry)
        assert eligible is False
        assert "mean_ic" in reason

    def test_no_mean_ic_rejected(self, tournament):
        entry = _entry(mean_ic=None)
        eligible, reason = tournament.is_auto_promotable(entry)
        assert eligible is False
        assert reason == "no_mean_ic"

    def test_no_dsr_rejected(self, tournament):
        entry = _entry(deflated_sharpe=None)
        eligible, reason = tournament.is_auto_promotable(entry)
        assert eligible is False
        assert "DSR" in reason

    def test_custom_thresholds_override(self, tournament):
        entry = _entry(mean_ic=0.155, deflated_sharpe=0.55, consecutive=3)
        # Default: rejected. Loosen thresholds → accepted.
        eligible, _ = tournament.is_auto_promotable(
            entry,
            dsr_floor=0.5,
            streak_required=3,
            ic_delta_required=0.01,
        )
        assert eligible is True

    # ── D2 degeneracy-guard ──────────────────────────────────────────

    def test_degenerate_pred_std_rejected(self, tournament):
        # IC/DSR/streak all pass, but predictions are pinned (hollow).
        entry = _entry(mean_ic=0.18, deflated_sharpe=0.7, consecutive=4, pred_std=0.012)
        eligible, reason = tournament.is_auto_promotable(entry)
        assert eligible is False
        assert "degenerate" in reason
        assert "pred_std" in reason

    def test_healthy_pred_std_passes(self, tournament):
        # A real expert spans std ~0.18-0.34; well above the 0.05 floor.
        entry = _entry(mean_ic=0.18, deflated_sharpe=0.7, consecutive=4, pred_std=0.23)
        eligible, reason = tournament.is_auto_promotable(entry)
        assert eligible is True
        assert reason == "auto:strict_gates"

    def test_none_pred_std_fails_open(self, tournament):
        # Unmeasured std (legacy / baseline challenger) must NOT block — the
        # IC/DSR gates already guard those; only a *measured* low std blocks.
        entry = _entry(mean_ic=0.18, deflated_sharpe=0.7, consecutive=4, pred_std=None)
        eligible, reason = tournament.is_auto_promotable(entry)
        assert eligible is True
        assert reason == "auto:strict_gates"

    def test_hollow_expert_with_deceptive_brier_ic_still_rejected(self, tournament):
        """The exact danger this guard exists for.

        A hollow expert pinned at p≈0.5 scores Brier IC = 1 - 0.25 = 0.75,
        which clears baseline+delta (0.139+0.02) AND can out-rank a real
        expert that is occasionally confidently wrong. Without the guard it
        would auto-promote. With it, the near-zero std rejects it.
        """
        entry = _entry(mean_ic=0.75, deflated_sharpe=0.95, consecutive=8, pred_std=0.013)
        eligible, reason = tournament.is_auto_promotable(entry)
        assert eligible is False
        assert "degenerate" in reason

    def test_custom_min_pred_std_override(self, tournament):
        entry = _entry(mean_ic=0.18, deflated_sharpe=0.7, consecutive=4, pred_std=0.08)
        # Passes at default floor 0.05...
        assert tournament.is_auto_promotable(entry)[0] is True
        # ...but a stricter caller-supplied floor rejects it.
        eligible, reason = tournament.is_auto_promotable(entry, min_pred_std=0.1)
        assert eligible is False
        assert "degenerate" in reason

    def test_strict_gates_stricter_than_soft(self, tournament):
        """An entry passing soft (_is_promotion_eligible) gates may fail
        strict (is_auto_promotable). Verifies the two gate sets aren't
        the same."""
        entry = _entry(
            mean_ic=0.155,  # > baseline + 0.01 (soft) but < baseline + 0.02 (strict)
            deflated_sharpe=0.55,  # >= 0.5 (soft) but < 0.6 (strict)
            consecutive=4,
        )
        # Soft gate: passes
        soft = tournament._is_promotion_eligible(
            mean_ic=entry.mean_ic,
            consecutive=entry.consecutive_lead_rounds,
            deflated_sharpe=entry.deflated_sharpe,
        )
        assert soft is True
        # Strict gate: rejected
        eligible, _ = tournament.is_auto_promotable(entry)
        assert eligible is False


# ── auto_promote_eligible ────────────────────────────────────────────


class TestAutoPromoteEligible:
    def test_eligible_entry_calls_registry_promote(self, tournament):
        # ADR-021 §0: the promotion target is the TRAINED CHALLENGER artifact
        # (its own name), NOT spec.parent_model_id (the incumbent). The parent
        # here ("equities_v7c") must never be promoted.
        from sibyl.research.tournament import ChallengerSpec

        tournament.register_challenger(
            ChallengerSpec(name="v7-strict", parent_model_id="equities_v7c")
        )
        leaderboard = [_entry(name="v7-strict")]
        registry = MagicMock()  # get() returns a truthy mock → artifact "registered"

        decisions = tournament.auto_promote_eligible(leaderboard, registry)

        assert len(decisions) == 1
        d = decisions[0]
        assert isinstance(d, AutoPromoteDecision)
        assert d.promoted is True
        assert d.model_id == "v7-strict"  # the challenger, NOT the parent
        assert d.reason == "auto:strict_gates"
        registry.promote.assert_called_once_with("v7-strict", to_status="shadow_production")
        # The incumbent parent must never be a promotion target.
        for call in registry.promote.call_args_list:
            assert call.args[0] != "equities_v7c"

    def test_ineligible_entry_skipped(self, tournament):
        leaderboard = [_entry(deflated_sharpe=0.5)]  # below 0.6 floor
        registry = MagicMock()
        decisions = tournament.auto_promote_eligible(leaderboard, registry)
        assert decisions[0].promoted is False
        registry.promote.assert_not_called()

    def test_registry_failure_recorded_not_propagated(self, tournament):
        from sibyl.research.tournament import ChallengerSpec

        tournament.register_challenger(
            ChallengerSpec(name="v7-fail", parent_model_id="equities_v7d")
        )
        leaderboard = [_entry(name="v7-fail")]
        registry = MagicMock()
        registry.promote.side_effect = RuntimeError("PG down")

        decisions = tournament.auto_promote_eligible(leaderboard, registry)

        # Decision recorded as promoted=False with the error in reason.
        assert decisions[0].promoted is False
        assert "PG down" in decisions[0].reason

    def test_challenger_name_is_the_target(self, tournament):
        from sibyl.research.tournament import ChallengerSpec

        # ADR-021 §0: model_id is ALWAYS the challenger's own name (the trained
        # artifact), regardless of parent_model_id. Empty parent here.
        tournament.register_challenger(ChallengerSpec(name="v7-orphan", parent_model_id=""))
        leaderboard = [_entry(name="v7-orphan")]
        registry = MagicMock()

        decisions = tournament.auto_promote_eligible(leaderboard, registry)

        assert decisions[0].model_id == "v7-orphan"
        registry.promote.assert_called_once_with("v7-orphan", to_status="shadow_production")

    def test_mixed_leaderboard_partial_promotion(self, tournament):
        from sibyl.research.tournament import ChallengerSpec

        tournament.register_challenger(ChallengerSpec(name="strong", parent_model_id="m_strong"))
        tournament.register_challenger(ChallengerSpec(name="weak", parent_model_id="m_weak"))
        leaderboard = [
            _entry(name="strong", mean_ic=0.18, deflated_sharpe=0.7),
            _entry(name="weak", mean_ic=0.155, deflated_sharpe=0.55),
        ]
        registry = MagicMock()

        decisions = tournament.auto_promote_eligible(leaderboard, registry)

        promoted = [d for d in decisions if d.promoted]
        assert len(promoted) == 1
        assert promoted[0].challenger_name == "strong"
        registry.promote.assert_called_once_with("strong", to_status="shadow_production")

    def test_threshold_overrides_pass_through(self, tournament):
        from sibyl.research.tournament import ChallengerSpec

        tournament.register_challenger(ChallengerSpec(name="loose", parent_model_id="m_loose"))
        # Default rejected: dsr=0.55 below 0.6 floor.
        leaderboard = [_entry(name="loose", deflated_sharpe=0.55)]
        registry = MagicMock()

        decisions = tournament.auto_promote_eligible(leaderboard, registry, dsr_floor=0.5)

        assert decisions[0].promoted is True


# ── ADR-021 §0: promotion target is the challenger, never the parent ──


class TestPromotionTargetIsChallenger:
    """The mis-key fix: a winning challenger promotes its OWN trained artifact
    to shadow_production — never re-promotes the incumbent parent (v7)."""

    def test_challenger_wins_promotes_challenger_not_parent(self, tournament):
        from sibyl.research.tournament import ChallengerSpec

        tournament.register_challenger(
            ChallengerSpec(name="v7-mom12", parent_model_id="equities_v7")
        )
        registry = MagicMock()
        # Challenger artifact IS registered (non-shadow status).
        registry.get.return_value = MagicMock(status="experimental")

        decisions = tournament.auto_promote_eligible([_entry(name="v7-mom12")], registry)

        assert decisions[0].promoted is True
        assert decisions[0].model_id == "v7-mom12"
        registry.promote.assert_called_once_with("v7-mom12", to_status="shadow_production")
        # The incumbent parent must NEVER be a promotion target.
        assert all(c.args[0] != "equities_v7" for c in registry.promote.call_args_list)

    def test_incumbent_wins_no_promotion(self, tournament):
        """An entry that IS the incumbent (challenger_name == parent_model_id)
        must not be promoted — that is the exact mis-key symptom."""
        from sibyl.research.tournament import ChallengerSpec

        tournament.register_challenger(
            ChallengerSpec(name="equities_v7", parent_model_id="equities_v7")
        )
        registry = MagicMock()

        decisions = tournament.auto_promote_eligible([_entry(name="equities_v7")], registry)

        assert decisions[0].promoted is False
        assert "incumbent" in decisions[0].reason
        registry.promote.assert_not_called()

    def test_winning_challenger_without_registered_artifact_hard_fails(self, tournament):
        """A challenger that clears every gate but has NO registered artifact
        must HARD FAIL — never silently fall through to promote the parent."""
        from sibyl.research.tournament import ChallengerSpec

        tournament.register_challenger(
            ChallengerSpec(name="v7-ghost", parent_model_id="equities_v7")
        )
        registry = MagicMock()
        registry.get.return_value = None  # artifact not registered

        decisions = tournament.auto_promote_eligible([_entry(name="v7-ghost")], registry)

        assert decisions[0].promoted is False
        assert "no_registered_artifact" in decisions[0].reason
        assert "v7-ghost" in decisions[0].reason
        # Nothing is promoted — and the parent is NEVER the fallback target.
        registry.promote.assert_not_called()

    def test_hard_fail_only_when_registry_queryable(self, tournament):
        """A promote-only (no get()) registry can't be queried, so it fails
        OPEN: registry.promote() is the backstop. The challenger (not the
        parent) is still the target."""
        from sibyl.research.tournament import ChallengerSpec

        tournament.register_challenger(
            ChallengerSpec(name="v7-noget", parent_model_id="equities_v7")
        )

        class _PromoteOnly:
            def __init__(self):
                self.calls = []

            def promote(self, model_id, to_status):
                self.calls.append((model_id, to_status))

        registry = _PromoteOnly()
        decisions = tournament.auto_promote_eligible([_entry(name="v7-noget")], registry)

        assert decisions[0].promoted is True
        assert registry.calls == [("v7-noget", "shadow_production")]


# ── ADR-005 §5 gate wiring (D2) ──────────────────────────────────────


class TestAdr005GateInAutoPromote:
    """dl_expert-tagged challengers are held when ADR-005 preconditions fail;
    plain challengers and bypassed sessions are unaffected."""

    @staticmethod
    def _patch_gate(monkeypatch, *, passed: bool, reason: str | None = None):
        from sibyl.learning.adr005_gate import Adr005PreconditionResult
        from sibyl.research.tournament import ChallengerSpec  # noqa: F401

        result = Adr005PreconditionResult(passed, reason, {})
        monkeypatch.setattr(
            "sibyl.learning.adr005_gate.evaluate_adr005_preconditions",
            lambda *a, **k: result,
        )

    def test_plain_challenger_not_gated(self, tournament, monkeypatch):
        """Challenger with no tags bypasses the ADR-005 gate entirely."""
        from sibyl.research.tournament import ChallengerSpec

        # Even if the gate would fail, a plain challenger must promote.
        self._patch_gate(monkeypatch, passed=False, reason="insufficient_dl_experts")
        tournament.register_challenger(ChallengerSpec(name="plain", parent_model_id="m_plain"))
        registry = MagicMock()

        decisions = tournament.auto_promote_eligible([_entry(name="plain")], registry)

        assert decisions[0].promoted is True
        registry.promote.assert_called_once_with("plain", to_status="shadow_production")

    def test_dl_challenger_held_when_gate_fails(self, tournament, monkeypatch):
        from sibyl.research.tournament import ChallengerSpec

        self._patch_gate(monkeypatch, passed=False, reason="insufficient_dl_experts")
        tournament.register_challenger(
            ChallengerSpec(name="dl", parent_model_id="m_dl", tags=["dl_expert"])
        )
        registry = MagicMock()

        decisions = tournament.auto_promote_eligible([_entry(name="dl")], registry)

        assert decisions[0].promoted is False
        assert "adr005_gate:insufficient_dl_experts" in decisions[0].reason
        registry.promote.assert_not_called()

    def test_dl_challenger_passes_when_gate_passes(self, tournament, monkeypatch):
        from sibyl.research.tournament import ChallengerSpec

        self._patch_gate(monkeypatch, passed=True, reason=None)
        tournament.register_challenger(
            ChallengerSpec(name="dlok", parent_model_id="m_dlok", tags=["dl_expert"])
        )
        registry = MagicMock()

        decisions = tournament.auto_promote_eligible([_entry(name="dlok")], registry)

        assert decisions[0].promoted is True
        registry.promote.assert_called_once_with("dlok", to_status="shadow_production")

    def test_bypass_env_skips_gate_for_dl_challenger(self, tournament, monkeypatch):
        from sibyl.research.tournament import ChallengerSpec

        monkeypatch.setenv("SIBYL_TOURNAMENT_BYPASS_ADR005_GATE", "1")
        self._patch_gate(monkeypatch, passed=False, reason="insufficient_dl_experts")
        tournament.register_challenger(
            ChallengerSpec(name="dlby", parent_model_id="m_dlby", tags=["dl_expert"])
        )
        registry = MagicMock()

        decisions = tournament.auto_promote_eligible([_entry(name="dlby")], registry)

        assert decisions[0].promoted is True
        registry.promote.assert_called_once()

    def test_gate_eval_error_holds_promotion(self, tournament, monkeypatch):
        from sibyl.research.tournament import ChallengerSpec

        monkeypatch.setattr(
            "sibyl.learning.adr005_gate.evaluate_adr005_preconditions",
            MagicMock(side_effect=RuntimeError("gate broken")),
        )
        tournament.register_challenger(
            ChallengerSpec(name="dlerr", parent_model_id="m_dlerr", tags=["dl_expert"])
        )
        registry = MagicMock()

        decisions = tournament.auto_promote_eligible([_entry(name="dlerr")], registry)

        assert decisions[0].promoted is False
        assert "adr005_gate:eval_error" in decisions[0].reason
        registry.promote.assert_not_called()

    def test_mixed_dl_and_plain_challengers(self, tournament, monkeypatch):
        """Only the dl_expert entry is gated; the plain entry promotes."""
        from sibyl.research.tournament import ChallengerSpec

        self._patch_gate(monkeypatch, passed=False, reason="insufficient_dl_experts")
        tournament.register_challenger(ChallengerSpec(name="p2", parent_model_id="m_p2"))
        tournament.register_challenger(
            ChallengerSpec(name="dl2", parent_model_id="m_dl2", tags=["dl_expert"])
        )
        registry = MagicMock()

        decisions = tournament.auto_promote_eligible(
            [_entry(name="p2"), _entry(name="dl2")], registry
        )

        promoted = [d for d in decisions if d.promoted]
        held = [d for d in decisions if not d.promoted]
        assert [d.challenger_name for d in promoted] == ["p2"]
        assert [d.challenger_name for d in held] == ["dl2"]
        registry.promote.assert_called_once_with("p2", to_status="shadow_production")


# ── idempotency + test-mode telemetry suppression (audit 2026-06-09 F#31) ──


class TestPromoteIdempotency:
    def test_already_shadow_production_skipped(self, tournament):
        """A model already in shadow_production is not re-promoted (the
        2026-06-04 double-burst re-promoted 8 models within 36s)."""
        registry = MagicMock()
        registry.get.return_value = MagicMock(status="shadow_production")

        decisions = tournament.auto_promote_eligible([_entry()], registry)

        assert decisions[0].promoted is False
        assert "idempotent skip" in decisions[0].reason
        registry.promote.assert_not_called()

    @pytest.mark.parametrize("status", ["experimental", "paper_active", "production"])
    def test_other_status_still_promotes(self, tournament, status):
        """CONTROL for RSI S3-pre: only WeatherTournament skips a challenger already in
        paper_active or production (test_weather_paired_gate). The base loop, which every
        other domain runs, is unchanged by it: it still promotes from any status but
        shadow_production."""
        registry = MagicMock()
        registry.get.return_value = MagicMock(status=status)

        decisions = tournament.auto_promote_eligible([_entry()], registry)

        assert decisions[0].promoted is True
        registry.promote.assert_called_once()

    def test_registry_without_get_fails_open(self, tournament):
        """Duck-typed registries that only implement promote() still work."""

        class _PromoteOnly:
            def __init__(self):
                self.calls = []

            def promote(self, model_id, to_status):
                self.calls.append((model_id, to_status))

        registry = _PromoteOnly()
        decisions = tournament.auto_promote_eligible([_entry()], registry)

        assert decisions[0].promoted is True
        assert registry.calls == [("v7-test", "shadow_production")]

    def test_registry_get_raising_fails_open(self, tournament):
        registry = MagicMock()
        registry.get.side_effect = RuntimeError("PG down")

        decisions = tournament.auto_promote_eligible([_entry()], registry)

        assert decisions[0].promoted is True
        registry.promote.assert_called_once()


class TestTestModeTelemetrySuppression:
    def test_no_lesson_or_chat_action_under_test_mode(self, tournament, monkeypatch):
        """SIBYL_TEST_MODE=1 (always set by tests/conftest.py) must suppress
        the best-effort LessonsStore/ChatActions writes — fixture runs on a
        dev box with prod DB env polluted prod PG with PROMOTE bursts."""
        monkeypatch.setenv("SIBYL_TEST_MODE", "1")
        lessons = MagicMock()
        actions = MagicMock()
        monkeypatch.setattr("sibyl.learning.lessons.LessonsStore", lessons)
        monkeypatch.setattr("sibyl.chat_ops.actions.ChatActions", actions)
        registry = MagicMock()
        # Registered (non-shadow) so the artifact-registration guard passes and
        # the idempotency guard does not skip — promotion proceeds.
        registry.get.return_value = MagicMock(status="experimental")

        decisions = tournament.auto_promote_eligible([_entry()], registry)

        assert decisions[0].promoted is True  # promotion itself still happens
        lessons.assert_not_called()
        actions.assert_not_called()

    def test_telemetry_emitted_outside_test_mode(self, tournament, monkeypatch):
        monkeypatch.setenv("SIBYL_TEST_MODE", "0")
        lessons = MagicMock()
        actions = MagicMock()
        monkeypatch.setattr("sibyl.learning.lessons.LessonsStore", lessons)
        monkeypatch.setattr("sibyl.chat_ops.actions.ChatActions", actions)
        registry = MagicMock()
        # Registered (non-shadow) so promotion proceeds and telemetry fires.
        registry.get.return_value = MagicMock(status="experimental")

        decisions = tournament.auto_promote_eligible([_entry()], registry)

        assert decisions[0].promoted is True
        lessons.assert_called_once()
        actions.assert_called_once()


# ── ADR-021 two-stage ENTRY gate (backtest confirm + T3 registration) ──


def _gate_report(*, passes: bool, reason: str = "test-verdict"):
    """A stand-in for gate_eval.ChallengerGateReport with just the fields the
    promotion path reads (`.promote_to_shadow`, `.verdict.reason`)."""
    from types import SimpleNamespace

    return SimpleNamespace(
        promote_to_shadow=passes,
        verdict=SimpleNamespace(reason=reason),
    )


class TestBacktestEntryGate:
    """`backtest_gate=True` inserts the fold-embargoed Δ-IC confirmation (stage 2)
    + T3 full-data registration between the cheap point gate and registry.promote.
    Default (`backtest_gate=False`) must preserve today's behaviour exactly."""

    def _register(self, tournament, name):
        from sibyl.research.tournament import ChallengerSpec

        tournament.register_challenger(ChallengerSpec(name=name, parent_model_id="equities_v7"))

    def test_default_off_never_calls_gate_or_register(self, tournament):
        """Opt-in: with backtest_gate unset, the heavy seams are NEVER touched —
        every legacy caller keeps today's behaviour."""
        self._register(tournament, "leg")
        registry = MagicMock()
        gate_fn = MagicMock()
        register_fn = MagicMock()

        tournament.auto_promote_eligible(
            [_entry(name="leg")], registry, _gate_fn=gate_fn, _register_fn=register_fn
        )

        gate_fn.assert_not_called()
        register_fn.assert_not_called()

    def test_gate_confirms_and_artifact_registered_promotes(self, tournament):
        self._register(tournament, "winner")
        registry = MagicMock()
        registry.get.return_value = MagicMock(status="experimental")  # already registered
        gate_fn = MagicMock(return_value=_gate_report(passes=True))

        decisions = tournament.auto_promote_eligible(
            [_entry(name="winner")], registry, backtest_gate=True, _gate_fn=gate_fn
        )

        assert decisions[0].promoted is True
        gate_fn.assert_called_once()
        registry.promote.assert_called_once_with("winner", to_status="shadow_production")

    def test_gate_holds_a_non_generalizing_winner(self, tournament):
        """Passes the cheap IC gate but the Δ-IC lower bound doesn't clear margin —
        held, not promoted."""
        self._register(tournament, "lucky")
        registry = MagicMock()
        registry.get.return_value = MagicMock(status="experimental")
        gate_fn = MagicMock(return_value=_gate_report(passes=False, reason="hold: ci_low 0.001"))

        decisions = tournament.auto_promote_eligible(
            [_entry(name="lucky")], registry, backtest_gate=True, _gate_fn=gate_fn
        )

        assert decisions[0].promoted is False
        assert "backtest_gate_hold" in decisions[0].reason
        registry.promote.assert_not_called()

    def test_gate_error_fails_closed(self, tournament):
        self._register(tournament, "boom")
        registry = MagicMock()
        registry.get.return_value = MagicMock(status="experimental")
        gate_fn = MagicMock(side_effect=RuntimeError("fold train exploded"))

        decisions = tournament.auto_promote_eligible(
            [_entry(name="boom")], registry, backtest_gate=True, _gate_fn=gate_fn
        )

        assert decisions[0].promoted is False
        assert "backtest_gate_error" in decisions[0].reason
        registry.promote.assert_not_called()

    def test_unregistered_winner_triggers_full_data_registration(self, tournament):
        """T3: a gate-confirmed winner with NO registered artifact gets one — the
        register seam is called and, once it registers, promotion proceeds (instead
        of the legacy no_registered_artifact HARD FAIL)."""
        self._register(tournament, "fresh")
        registry = MagicMock()
        registry.get.return_value = None  # no artifact yet

        def _register_fn(spec_obj, model_id, reg):
            # a real registry.register makes get() non-None — mirror that
            reg.get.return_value = MagicMock(status="experimental")

        register_fn = MagicMock(side_effect=_register_fn)

        decisions = tournament.auto_promote_eligible(
            [_entry(name="fresh")],
            registry,
            backtest_gate=True,
            _gate_fn=MagicMock(return_value=_gate_report(passes=True)),
            _register_fn=register_fn,
        )

        register_fn.assert_called_once()
        assert register_fn.call_args.args[1] == "fresh"  # model_id = challenger name
        assert decisions[0].promoted is True
        registry.promote.assert_called_once_with("fresh", to_status="shadow_production")

    def test_registration_failure_fails_closed(self, tournament):
        self._register(tournament, "regfail")
        registry = MagicMock()
        registry.get.return_value = None
        register_fn = MagicMock(side_effect=RuntimeError("disk full"))

        decisions = tournament.auto_promote_eligible(
            [_entry(name="regfail")],
            registry,
            backtest_gate=True,
            _gate_fn=MagicMock(return_value=_gate_report(passes=True)),
            _register_fn=register_fn,
        )

        assert decisions[0].promoted is False
        assert "register_error" in decisions[0].reason
        registry.promote.assert_not_called()

    def test_crypto_domain_uses_the_binary_gate(self, tmp_path):
        """crypto is gated too (2026-07-01) — it runs the binary Δ-Brier-skill gate over
        pre-logged validator_outcomes. An already-registered crypto challenger that clears
        the gate promotes (no equities-style full-data retrain — it's a real logged model)."""
        from sibyl.research.tournament import ChallengerSpec, Tournament

        t = Tournament(domain="crypto", state_path=tmp_path / "c.json", baseline_ic=0.55)
        t.register_challenger(ChallengerSpec(name="cwin", parent_model_id="crypto_v16b"))
        registry = MagicMock()
        registry.get.return_value = MagicMock(status="experimental")  # already registered
        gate_fn = MagicMock(return_value=_gate_report(passes=True))

        # IC must clear the crypto baseline (0.55 + 0.02) to reach the entry gate.
        decisions = t.auto_promote_eligible(
            [_entry(name="cwin", mean_ic=0.60)], registry, backtest_gate=True, _gate_fn=gate_fn
        )

        gate_fn.assert_called_once()  # the binary gate IS run for crypto now
        assert decisions[0].promoted is True

    def test_crypto_unregistered_challenger_fails_closed_no_retrain(self, tmp_path):
        """A crypto challenger with no registered artifact must NOT trigger the
        equities full-data retrain — it fails-closed (crypto models are pre-logged)."""
        from sibyl.research.tournament import ChallengerSpec, Tournament

        t = Tournament(domain="crypto", state_path=tmp_path / "c.json", baseline_ic=0.55)
        t.register_challenger(ChallengerSpec(name="cnew", parent_model_id="crypto_v16b"))
        registry = MagicMock()
        registry.get.return_value = None  # NOT registered
        decisions = t.auto_promote_eligible(
            [_entry(name="cnew", mean_ic=0.60)],
            registry,
            backtest_gate=True,
            _gate_fn=MagicMock(return_value=_gate_report(passes=True)),
        )
        assert decisions[0].promoted is False
        assert "non-equities needs prior registration" in decisions[0].reason
        registry.promote.assert_not_called()

    def test_ungated_domain_fails_open(self, tmp_path):
        """A domain with no backtest gate (e.g. mlb) fails-OPEN — the gate skips and it
        promotes on the cheap point metric (they have their own gating)."""
        from sibyl.research.tournament import ChallengerSpec, Tournament

        t = Tournament(domain="mlb", state_path=tmp_path / "m.json", baseline_ic=0.55)
        t.register_challenger(ChallengerSpec(name="mwin", parent_model_id="mlb_v1"))
        registry = MagicMock()
        registry.get.return_value = MagicMock(status="experimental")
        gate_fn = MagicMock()  # must NOT be called for an ungated domain
        decisions = t.auto_promote_eligible(
            [_entry(name="mwin", mean_ic=0.60)], registry, backtest_gate=True, _gate_fn=gate_fn
        )
        gate_fn.assert_not_called()
        assert decisions[0].promoted is True


# ── panel #2020: NaN was fail-OPEN on the one gate meant to refuse ──────────


class TestNonFiniteDsrFailsClosed:
    """`nan < dsr_floor` is False, so a NaN DSR PASSED the promotion gate.

    Reachable, not theoretical: one NaN daily return makes `statistics.stdev`
    NaN; `per_period_sharpe`'s `std <= 0` guard is NaN-blind so it returns NaN;
    `deflated_sharpe_ratio`'s `var_sr <= 0` guard is NaN-blind too, so it
    emitted NaN; and the gate's `<` comparison then let it through. Every guard
    on the chain was written with `<=`/`<`, and every one of them is False for
    NaN — the failure direction was OPEN at each link.
    """

    def test_the_estimator_never_emits_a_non_finite_dsr(self):
        for bad in (float("nan"), float("inf"), float("-inf")):
            dsr = deflated_sharpe_ratio(bad, 50, 10)
            assert math.isfinite(dsr), f"sample_sharpe={bad} -> non-finite DSR {dsr}"
            assert dsr == 0.0, "0.0 is the conservative pole: non-finite must REJECT"

    def test_the_gate_refuses_a_nan_dsr_on_its_own(self, tournament):
        """Defence in depth: the gate must not depend on its caller for a
        fail-CLOSED property."""
        entry = _entry(mean_ic=0.18, deflated_sharpe=float("nan"), consecutive=4)
        eligible, reason = tournament.is_auto_promotable(entry)
        assert eligible is False, "a NaN DSR must never be promotable"
        assert reason.code is ReasonCode.DSR_UNCOMPUTABLE

    def test_a_healthy_dsr_still_passes(self):
        """The control: the guard must not have made every DSR reject."""
        assert 0.0 < deflated_sharpe_ratio(3.0, 50, 2) <= 1.0
