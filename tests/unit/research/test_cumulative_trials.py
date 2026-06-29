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


def _seed_noisy_rounds(t, name: str) -> None:
    """6 rounds whose IC series gives a sample Sharpe < 1 so the DSR doesn't
    saturate at 1.0 (otherwise a test can't detect the n_trials delta)."""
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


def test_dsr_ignores_alltime_cumulative_trials_ratchet(tmp_path):
    """#58: a large all-time ``cumulative_trials`` (the #35 monotonic ratchet)
    must NOT tighten the DSR — the multiple-testing count now comes from the
    challenger's *lifetime* trial family, not the all-time graveyard. With a
    single challenger that family is 1, so the DSR is identical whether
    ``cumulative_trials`` is 1 or 200 (pre-#58 the latter deflated it)."""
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
        f"all-time cumulative_trials still affects DSR (ratchet not broken): "
        f"{dsr_ratchet:.6f} vs {dsr_clean:.6f}"
    )


def test_dsr_tightens_with_lifetime_trial_family(tmp_path):
    """#58: the DSR still corrects for genuine multiple testing — a rival that
    was under test DURING the challenger's lifetime enlarges the family (1 → 2)
    and deflates the DSR. This preserves #35's core insight (correct for more
    than the current snapshot) while dropping the unbounded ratchet."""
    t_solo = EquityTournament(state_path=tmp_path / "solo.json")
    t_solo.register_challenger(ChallengerSpec(name="live", parent_model_id="equities_v7"))
    _seed_noisy_rounds(t_solo, "live")
    dsr_solo = t_solo.compute_leaderboard()[0].deflated_sharpe  # family = 1

    t_pair = EquityTournament(state_path=tmp_path / "pair.json")
    t_pair.register_challenger(ChallengerSpec(name="live", parent_model_id="equities_v7"))
    t_pair.register_challenger(ChallengerSpec(name="rival", parent_model_id="equities_v7"))
    _seed_noisy_rounds(t_pair, "live")
    _seed_noisy_rounds(t_pair, "rival")  # rival tested in the SAME window → family = 2
    dsr_pair = next(
        e for e in t_pair.compute_leaderboard() if e.challenger_name == "live"
    ).deflated_sharpe

    assert dsr_solo is not None and dsr_pair is not None
    assert dsr_solo < 1.0, f"dsr_solo={dsr_solo} saturated; lower IC magnitudes"
    assert dsr_pair < dsr_solo, (
        f"a concurrent rival should tighten the DSR via the lifetime family: "
        f"pair={dsr_pair:.4f} not < solo={dsr_solo:.4f}"
    )


def test_sidak_ignores_alltime_cumulative_trials_ratchet(tmp_path, monkeypatch):
    """#58: auto_promote_eligible now passes the per-challenger LIFETIME trial
    family (floored at the board size, capped) to is_auto_promotable — NOT the
    all-time ``cumulative_trials`` ratchet (#35). So with a single challenger and
    a huge ``cumulative_trials``, the Šidák split count reaching
    ``posterior_confidence`` is the small lifetime family (1), not 500 — the
    posterior gate no longer ratchets toward un-promotability.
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

    # A huge all-time cumulative_trials must NOT leak into the Šidák count: the
    # solo challenger's lifetime family is 1 (only itself ran in its window), so
    # posterior_confidence must receive 1, not 500.
    captured["n_active"].clear()
    t.state.cumulative_trials = 500
    t.auto_promote_eligible(leaderboard, _DummyRegistry())
    n_active_seen = captured["n_active"]
    assert n_active_seen, "posterior_confidence was never called — posterior gate not firing?"
    assert all(v == 1 for v in n_active_seen), (
        f"expected n_active=1 (solo lifetime family), got {n_active_seen}; "
        "the all-time cumulative_trials ratchet is still leaking into the Šidák count"
    )


# ── #58: per-challenger lifetime trial family (supersedes the ratchet) ──


def _round(name: str, at: str):
    from sibyl.research.tournament import RoundResult

    return RoundResult(challenger_name=name, round_at=at, ic=0.1, n_observations=100, n_tickers=100)


def test_lifetime_trial_count_excludes_pre_existing_graveyard(tmp_path):
    """A challenger is NOT charged for models tested before it existed — the
    family is the distinct challengers with a round ON/AFTER its first round."""
    t = EquityTournament(state_path=tmp_path / "s.json")
    for n in ("old", "new", "rival"):
        t.register_challenger(ChallengerSpec(name=n, parent_model_id="equities_v7"))
    # "old" ran only in Jan; "new" + "rival" run together from June.
    t.record_round(_round("old", "2026-01-01"))
    t.record_round(_round("new", "2026-06-01"))
    t.record_round(_round("rival", "2026-06-01"))
    # new's window starts 2026-06-01 → only {new, rival} qualify; "old" excluded.
    assert t._lifetime_trial_count("new") == 2
    # old's window starts 2026-01-01 → everyone ran on/after that → 3.
    assert t._lifetime_trial_count("old") == 3


def test_lifetime_trial_count_none_without_rounds(tmp_path):
    t = EquityTournament(state_path=tmp_path / "s.json")
    t.register_challenger(ChallengerSpec(name="cold", parent_model_id="equities_v7"))
    assert t._lifetime_trial_count("cold") is None


def test_effective_n_trials_floors_at_concurrent_roster(tmp_path, monkeypatch):
    """Never looser than correcting for the board right now: result >= floor."""
    t = EquityTournament(state_path=tmp_path / "s.json")
    monkeypatch.setattr(t, "_lifetime_trial_count", lambda name: 2)
    assert t._effective_n_trials("x", floor=5) == 5  # floor wins
    monkeypatch.setattr(t, "_lifetime_trial_count", lambda name: None)
    assert t._effective_n_trials("x", floor=4) == 4  # None → floor


def test_effective_n_trials_capped(tmp_path, monkeypatch):
    """A pathologically long-lived challenger's family is capped (backstop)."""
    from sibyl.research.tournament import CUMULATIVE_TRIALS_CAP

    t = EquityTournament(state_path=tmp_path / "s.json")
    monkeypatch.setattr(t, "_lifetime_trial_count", lambda name: 10_000)
    assert t._effective_n_trials("x", floor=1) == CUMULATIVE_TRIALS_CAP


def test_lifetime_trial_count_fail_soft_on_one_corrupt_timestamp(tmp_path):
    """#58 fail-soft: a single unparseable own round_at must NOT wipe the whole
    lifetime (which would drop the challenger to the floor and under-deflate its
    DSR) — the count is computed from the VALID own timestamps."""
    t = EquityTournament(state_path=tmp_path / "s.json")
    t.register_challenger(ChallengerSpec(name="a", parent_model_id="equities_v7"))
    t.record_round(_round("a", "2026-01-01"))
    t.record_round(_round("a", "2026-02-01"))
    # Inject a corrupt round directly into state (record_round may type-check).
    t.state.rounds.append(
        {
            "challenger_name": "a",
            "round_at": "garbage",
            "ic": 0.1,
            "n_observations": 10,
            "n_tickers": 10,
        }
    )
    assert t._lifetime_trial_count("a") == 1  # valid rounds still counted


def test_lifetime_trial_count_mixed_tz_does_not_raise(tmp_path):
    """tz-aware and naive round_at must not raise on the >= comparison (#58)."""
    t = EquityTournament(state_path=tmp_path / "s.json")
    t.register_challenger(ChallengerSpec(name="a", parent_model_id="equities_v7"))
    t.record_round(_round("a", "2026-01-01T00:00:00+00:00"))  # tz-aware
    t.record_round(_round("a", "2026-02-01T00:00:00"))  # naive
    assert t._lifetime_trial_count("a") == 1
