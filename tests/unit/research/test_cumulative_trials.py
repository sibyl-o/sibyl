"""Monotonic cumulative-trials counter (selection-bias multiple-testing count)."""
from __future__ import annotations

from sibyl.research.tournament import ChallengerSpec, EquityTournament, TournamentState


def test_register_increments_once_per_distinct_name(tmp_path):
    t = EquityTournament(state_path=tmp_path / "s.json")
    t.register_challenger(ChallengerSpec(name="a", parent_model_id="equities_v7"))
    t.register_challenger(ChallengerSpec(name="b", parent_model_id="equities_v7"))
    # Note: register_challenger raises ValueError on duplicate; instead verify
    # that two distinct names produce cumulative_trials == 2.
    assert t.state.cumulative_trials == 2  # distinct names only


def test_counter_survives_prune(tmp_path):
    t = EquityTournament(state_path=tmp_path / "s.json")
    for n in ("a", "b", "c"):
        t.register_challenger(ChallengerSpec(name=n, parent_model_id="equities_v7"))
    t.deactivate_challenger("a")
    assert t.state.cumulative_trials == 3  # never decremented


def test_legacy_state_defaults_zero(tmp_path):
    p = tmp_path / "legacy.json"
    p.write_text('{"challengers": {}, "rounds": [], "schema_version": 1}')
    st = TournamentState.load(p)
    assert st.cumulative_trials == 0
