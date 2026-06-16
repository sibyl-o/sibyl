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


def test_dsr_uses_cumulative_trials_not_just_active(tmp_path):
    from sibyl.research.tournament import RoundResult

    t = EquityTournament(state_path=tmp_path / "s.json")
    t.register_challenger(ChallengerSpec(name="live", parent_model_id="equities_v7"))
    # Noisy IC series — chosen so DSR doesn't saturate at 1.0.
    # Mean IC ~0.083, std ~0.23 → IR ~0.36 → sample SR ~0.36 — comfortably < 1.
    ics = [0.30, -0.20, 0.35, -0.25, 0.15, -0.05]
    for i in range(6):
        t.record_round(
            RoundResult(
                challenger_name="live",
                round_at=f"2026-0{i + 1}-01",
                ic=ics[i],
                n_observations=100,
                n_tickers=100,
                label_horizon_days=None,
            )
        )
    # Large cumulative_trials → stricter DSR (lower penalty floor)
    t.state.cumulative_trials = 200
    dsr_many = t.compute_leaderboard()[0].deflated_sharpe
    # Small cumulative_trials → lenient DSR (higher)
    t.state.cumulative_trials = 1
    dsr_few = t.compute_leaderboard()[0].deflated_sharpe
    assert dsr_many is not None and dsr_few is not None
    # Verify neither is saturated at 1.0 (otherwise the test can't detect the delta)
    assert dsr_few < 1.0, f"dsr_few={dsr_few} saturated; lower IC magnitudes"
    assert dsr_many < dsr_few, (
        f"expected dsr_many({dsr_many:.4f}) < dsr_few({dsr_few:.4f}): "
        "more cumulative trials => stricter (lower) DSR"
    )


def test_sidak_uses_cumulative_trials_not_just_active(tmp_path, monkeypatch):
    """auto_promote_eligible passes max(cumulative_trials, len(leaderboard)) to is_auto_promotable.

    When cumulative_trials is large and the ADR-016 posterior gate is on, the
    Šidák per-comparison confidence threshold tightens — so the n_active value
    flowing into _posterior_floor must come from max(cumulative, active), not
    len(leaderboard) alone.  We verify this by intercepting the n_active argument
    inside _posterior_floor.
    """
    from sibyl.research import tournament_posteriors as _tp
    from sibyl.research.tournament import RoundResult

    # Enable the ADR-016 posterior gate so the Šidák path fires.
    monkeypatch.setenv("SIBYL_TOURNAMENT_POSTERIOR_GATE", "1")

    # Use baseline_ic=0.0 so the IC gate is easy to clear (focus: Šidák path).
    t = EquityTournament(state_path=tmp_path / "s.json", baseline_ic=0.0)
    t.register_challenger(ChallengerSpec(name="chall", parent_model_id="equities_v7"))

    # 6 rounds with positive ICs → posterior WARM (MIN_POSTERIOR_ROUNDS = 2).
    # Mean IC ~0.225, well above baseline_ic(0.0) + AUTO_PROMOTE_IC_DELTA_REQUIRED(0.02).
    # Varied ICs give a non-zero std_ic → positive IR → high DSR.
    # 6 consecutive rounds above baseline_ic+delta satisfies AUTO_PROMOTE_STREAK_REQUIRED=4.
    ics_sidak = [0.20, 0.22, 0.25, 0.21, 0.23, 0.24]
    for i in range(6):
        t.record_round(
            RoundResult(
                challenger_name="chall",
                round_at=f"2026-0{i + 1}-01",
                ic=ics_sidak[i],
                n_observations=100,
                n_tickers=100,
                label_horizon_days=None,
            )
        )

    leaderboard = t.compute_leaderboard()
    assert len(leaderboard) == 1

    # Capture the n_active argument that reaches posterior_confidence.
    captured: dict[str, list[int]] = {"n_active": []}
    original_posterior_confidence = _tp.posterior_confidence

    def _spy_posterior_confidence(*args, n_active, **kwargs):
        captured["n_active"].append(n_active)
        return original_posterior_confidence(*args, n_active=n_active, **kwargs)

    monkeypatch.setattr(_tp, "posterior_confidence", _spy_posterior_confidence)

    class _DummyRegistry:
        def promote(self, model_id, to_status):
            pass

    # Case 1: cumulative_trials=500 > len(leaderboard)=1 → expect n_active=500
    captured["n_active"].clear()
    t.state.cumulative_trials = 500
    t.auto_promote_eligible(leaderboard, _DummyRegistry())
    # Before the fix: auto_promote_eligible passes n_active=len(leaderboard)=1,
    # so posterior_confidence receives 1, not 500.
    n_active_seen = captured["n_active"]
    assert n_active_seen, "posterior_confidence was never called — posterior gate not firing?"
    assert all(v == 500 for v in n_active_seen), (
        f"expected n_active=500 (from cumulative_trials), got {n_active_seen}; "
        "auto_promote_eligible is not passing max(cumulative_trials, len(leaderboard))"
    )
