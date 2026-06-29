"""Tournament multiple-testing count.

``cumulative_trials`` is retained as a monotonic registration tally (reporting),
but as of #58 the DSR / Šidák ``n_trials`` is the CAPPED CONCURRENT active count,
not the all-time cumulative (which ratcheted toward un-promotability)."""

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


def _seed_noisy_rounds(t, name: str) -> None:
    """6 rounds whose IC series gives a sample Sharpe < 1 so the DSR doesn't
    saturate at 1.0 (else the test can't detect the n_trials delta)."""
    from sibyl.research.tournament import RoundResult

    ics = [0.30, -0.20, 0.35, -0.25, 0.15, -0.05]  # mean ~0.083, IR ~0.36
    for i in range(6):
        t.record_round(
            RoundResult(
                challenger_name=name,
                round_at=f"2026-0{i + 1}-01",
                ic=ics[i],
                n_observations=100,
                n_tickers=100,
                label_horizon_days=None,
            )
        )


def test_dsr_ignores_cumulative_trials_ratchet(tmp_path):
    """#58: a large all-time ``cumulative_trials`` no longer tightens the DSR —
    n_trials is the concurrent active count. With one active challenger that
    count is 1, so the DSR is identical whether cumulative_trials is 1 or 200
    (pre-#58 the latter deflated it)."""
    t = EquityTournament(state_path=tmp_path / "s.json")
    t.register_challenger(ChallengerSpec(name="live", parent_model_id="equities_v7"))
    _seed_noisy_rounds(t, "live")

    t.state.cumulative_trials = 200
    dsr_ratchet = t.compute_leaderboard()[0].deflated_sharpe
    t.state.cumulative_trials = 1
    dsr_clean = t.compute_leaderboard()[0].deflated_sharpe

    assert dsr_ratchet is not None and dsr_clean is not None
    assert dsr_clean < 1.0, f"dsr_clean={dsr_clean} saturated; lower IC magnitudes"
    assert dsr_ratchet == dsr_clean, (
        f"cumulative_trials still affects DSR (ratchet not broken): "
        f"{dsr_ratchet:.6f} vs {dsr_clean:.6f}"
    )


def test_dsr_tightens_with_active_roster(tmp_path):
    """#58: the DSR still corrects for genuine multiple testing — a second
    ACTIVE challenger raises n_active (1 → 2) and deflates the DSR. The
    correction tracks the concurrent roster, just not the all-time history."""
    t = EquityTournament(state_path=tmp_path / "s.json")
    t.register_challenger(ChallengerSpec(name="live", parent_model_id="equities_v7"))
    _seed_noisy_rounds(t, "live")
    dsr_solo = next(
        e for e in t.compute_leaderboard() if e.challenger_name == "live"
    ).deflated_sharpe

    t.register_challenger(ChallengerSpec(name="rival", parent_model_id="equities_v7"))
    _seed_noisy_rounds(t, "rival")  # n_active is now 2
    dsr_pair = next(
        e for e in t.compute_leaderboard() if e.challenger_name == "live"
    ).deflated_sharpe

    assert dsr_solo is not None and dsr_pair is not None
    assert dsr_solo < 1.0, f"dsr_solo={dsr_solo} saturated; lower IC magnitudes"
    assert dsr_pair < dsr_solo, (
        f"a second active challenger should tighten the DSR: "
        f"pair={dsr_pair:.4f} not < solo={dsr_solo:.4f}"
    )


def test_sidak_uses_capped_board_size_not_cumulative(tmp_path, monkeypatch):
    """#58: auto_promote_eligible now feeds the ADR-016 posterior Šidák split the
    CAPPED CONCURRENT board size (the comparisons it actually models), NOT the
    all-time ``cumulative_trials`` ratchet (#35). So with one leaderboard entry
    and a huge cumulative_trials, posterior_confidence receives n_active=1, not
    500. We verify by intercepting the n_active argument into _posterior_floor.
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

    # A huge cumulative_trials must NOT leak into the Šidák count: the capped
    # board size is 1, so posterior_confidence must receive 1, not 500.
    captured["n_active"].clear()
    t.state.cumulative_trials = 500
    t.auto_promote_eligible(leaderboard, _DummyRegistry())
    n_active_seen = captured["n_active"]
    assert n_active_seen, "posterior_confidence was never called — posterior gate not firing?"
    assert all(v == 1 for v in n_active_seen), (
        f"expected n_active=1 (capped board size), got {n_active_seen}; "
        "cumulative_trials is still leaking into the Šidák count"
    )


def test_effective_n_trials_clamps_to_1_and_cap(tmp_path):
    """#58: n_trials = clamp(concurrent, 1, DSR_TRIALS_CAP)."""
    from sibyl.research.tournament import DSR_TRIALS_CAP

    t = EquityTournament(state_path=tmp_path / "s.json")
    assert t._effective_n_trials(0) == 1  # floor (no-correction degenerate)
    assert t._effective_n_trials(1) == 1
    assert t._effective_n_trials(7) == 7  # pass-through at realistic scale
    assert t._effective_n_trials(10_000) == DSR_TRIALS_CAP  # hard cap, no floor override
