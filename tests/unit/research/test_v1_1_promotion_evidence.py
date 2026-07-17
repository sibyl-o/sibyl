"""Promotion events preserve every field needed for the v1.1 runtime proof."""

from __future__ import annotations

from unittest.mock import MagicMock

from sibyl.research.tournament import ChallengerSpec, EquityTournament, LeaderboardEntry


def test_auto_promotion_preserves_thresholds_and_registry_transition(tmp_path, monkeypatch):
    monkeypatch.delenv("SIBYL_TEST_MODE", raising=False)
    tournament = EquityTournament(state_path=tmp_path / "state.json", baseline_ic=0.139)
    tournament.register_challenger(
        ChallengerSpec(
            name="real-challenger",
            parent_model_id="equities_v7",
            source_ticket_id=303,
        )
    )
    entry = LeaderboardEntry(
        challenger_name="real-challenger",
        n_rounds=8,
        mean_ic=0.161,
        std_ic=0.01,
        ic_ir=2.0,
        deflated_sharpe=0.64,
        last_ic=0.162,
        consecutive_lead_rounds=4,
        eligible_for_shadow_soak=True,
        last_updated="2026-07-16T20:00:00+00:00",
        source_ticket_id=303,
        pred_std=0.12,
    )
    registry = MagicMock()
    registry.get.return_value = MagicMock(status="experimental")

    lessons = MagicMock()
    actions = MagicMock()
    monkeypatch.setattr("sibyl.learning.lessons.LessonsStore", lambda: lessons)
    monkeypatch.setattr("sibyl.chat_ops.actions.ChatActions", lambda: actions)

    decisions = tournament.auto_promote_eligible([entry], registry)

    assert decisions[0].promoted is True
    detail = lessons.write.call_args.kwargs["detail"]
    payload = actions.record_auto_executed.call_args.kwargs["payload"]
    required = {
        "parent_model_id": "equities_v7",
        "baseline_ic": 0.139,
        "ic_delta_required": 0.02,
        "dsr_floor": 0.6,
        "streak_required": 4,
        "n_active": 1,
        "registry_status_before": "experimental",
        "registry_status_after": "shadow_production",
    }
    assert required.items() <= detail.items()
    assert required.items() <= payload.items()

    # Audit integrity: the evidence trail is only trustworthy if the registry
    # label actually flipped. Assert the promote call happened and its target
    # matches what the evidence claims (no audit/reality split).
    registry.promote.assert_called_once()
    assert registry.promote.call_args.kwargs["to_status"] == "shadow_production"
    promoted_model_id = registry.promote.call_args.args[0]
    assert detail["model_id"] == promoted_model_id
    assert detail["registry_status_after"] == "shadow_production"
