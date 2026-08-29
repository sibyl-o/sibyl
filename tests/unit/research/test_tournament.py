"""Tests for EquityTournament + DSR + leaderboard math."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from sibyl.research.tournament import (
    DEFAULT_LEADERBOARD_PATH,
    MAX_ACTIVE_CHALLENGERS,
    ChallengerSpec,
    CryptoTournament,
    EquityTournament,
    RoundResult,
    TournamentState,
    aggregate_rounds,
    compute_round_ic,
    default_leaderboard_path,
    default_state_path,
    deflated_sharpe_ratio,
)

# ---- ChallengerSpec validation ---------------------------------------


class TestChallengerSpec:
    def test_basic_spec(self) -> None:
        spec = ChallengerSpec(name="v7-mom12-no-decay")
        assert spec.parent_model_id == "equities_v7"

    def test_empty_name_rejected(self) -> None:
        with pytest.raises(ValueError, match="name is required"):
            ChallengerSpec(name="")

    def test_invalid_chars_rejected(self) -> None:
        with pytest.raises(ValueError, match="invalid challenger name"):
            ChallengerSpec(name="bad name with spaces")

    def test_underscores_and_hyphens_allowed(self) -> None:
        ChallengerSpec(name="v7_alt_features-2026q2")  # should not raise


# ---- DSR math --------------------------------------------------------


class TestDeflatedSharpeRatio:
    def test_single_trial_recovers_normal_sharpe(self) -> None:
        # With n_trials=1, sr_zero=0; DSR is the prob the true Sharpe > 0.
        # Sample SR=2 with 100 obs should give DSR very near 1.0.
        dsr = deflated_sharpe_ratio(sample_sharpe=2.0, n_observations=100, n_trials=1)
        assert 0.99 < dsr <= 1.0

    def test_negative_sharpe_low_dsr(self) -> None:
        dsr = deflated_sharpe_ratio(sample_sharpe=-1.0, n_observations=100, n_trials=1)
        assert dsr < 0.05

    def test_more_trials_reduces_dsr(self) -> None:
        """Same sample SR, more trials → DSR drops (selection-bias penalty)."""
        dsr_1 = deflated_sharpe_ratio(sample_sharpe=1.5, n_observations=50, n_trials=1)
        dsr_100 = deflated_sharpe_ratio(sample_sharpe=1.5, n_observations=50, n_trials=100)
        assert dsr_100 < dsr_1

    def test_degenerate_n_obs(self) -> None:
        assert deflated_sharpe_ratio(sample_sharpe=2.0, n_observations=1, n_trials=1) == 0.0

    def test_zero_n_trials(self) -> None:
        assert deflated_sharpe_ratio(sample_sharpe=2.0, n_observations=100, n_trials=0) == 0.0


# ---- IC computation --------------------------------------------------


class TestComputeRoundIc:
    def test_perfect_correlation(self) -> None:
        ic, n = compute_round_ic([1, 2, 3, 4, 5], [10, 20, 30, 40, 50])
        assert ic is not None
        assert 0.999 <= ic <= 1.001
        assert n == 5

    def test_perfect_anticorrelation(self) -> None:
        ic, _ = compute_round_ic([1, 2, 3, 4, 5], [50, 40, 30, 20, 10])
        assert ic is not None
        assert -1.001 <= ic <= -0.999

    def test_length_mismatch_raises(self) -> None:
        with pytest.raises(ValueError, match="length mismatch"):
            compute_round_ic([1, 2], [1, 2, 3])

    def test_degenerate_returns_none(self) -> None:
        ic, _ = compute_round_ic([1.0], [2.0])
        assert ic is None  # n<2


# ---- aggregate_rounds ------------------------------------------------


class TestAggregateRounds:
    def _round(self, ic: float | None, name: str = "ch1", at: str = "2026-01-01") -> RoundResult:
        return RoundResult(
            challenger_name=name, round_at=at, ic=ic, n_observations=400, n_tickers=400
        )

    def test_all_none_when_fewer_than_2_valid(self) -> None:
        mean, std, ir = aggregate_rounds([self._round(None), self._round(0.1)])
        assert mean is None and std is None and ir is None

    def test_basic_aggregation(self) -> None:
        rounds = [self._round(0.10), self._round(0.12), self._round(0.14)]
        mean, std, ir = aggregate_rounds(rounds)
        assert mean is not None and abs(mean - 0.12) < 1e-9
        assert std is not None and std > 0
        assert ir is not None and ir > 0

    def test_skips_none_ic_rounds(self) -> None:
        rounds = [self._round(0.10), self._round(None), self._round(0.20)]
        mean, _, _ = aggregate_rounds(rounds)
        assert mean is not None and abs(mean - 0.15) < 1e-9


# ---- TournamentState persistence -------------------------------------


class TestTournamentState:
    def test_load_returns_empty_when_missing(self, tmp_path: Path) -> None:
        state = TournamentState.load(tmp_path / "missing.json")
        assert state.challengers == {}
        assert state.rounds == []

    def test_save_then_load_roundtrip(self, tmp_path: Path) -> None:
        path = tmp_path / "tournament.json"
        state = TournamentState(
            challengers={"ch1": {"name": "ch1", "parent_model_id": "equities_v7"}},
            rounds=[
                {
                    "challenger_name": "ch1",
                    "round_at": "2026-01-01",
                    "ic": 0.15,
                    "n_observations": 400,
                    "n_tickers": 400,
                    "cohort_label": "",
                    "notes": "",
                }
            ],
        )
        state.save(path)
        loaded = TournamentState.load(path)
        assert loaded.challengers == state.challengers
        assert loaded.rounds == state.rounds

    def test_save_atomic_via_tempfile(self, tmp_path: Path) -> None:
        path = tmp_path / "atomic.json"
        TournamentState().save(path)
        # No leftover .tmp file
        assert not (path.with_suffix(path.suffix + ".tmp")).exists()


# ---- EquityTournament ------------------------------------------------


@pytest.fixture
def tourney(tmp_path: Path) -> EquityTournament:
    return EquityTournament(state_path=tmp_path / "state.json")


class TestRegisterChallenger:
    def test_basic_registration(self, tourney: EquityTournament) -> None:
        tourney.register_challenger(ChallengerSpec(name="ch1"))
        challengers = tourney.list_challengers()
        assert len(challengers) == 1
        assert challengers[0].name == "ch1"

    def test_duplicate_rejected(self, tourney: EquityTournament) -> None:
        tourney.register_challenger(ChallengerSpec(name="ch1"))
        with pytest.raises(ValueError, match="already registered"):
            tourney.register_challenger(ChallengerSpec(name="ch1"))

    def test_max_active_enforced(self, tmp_path: Path) -> None:
        t = EquityTournament(state_path=tmp_path / "s.json", max_active=3)
        for i in range(3):
            t.register_challenger(ChallengerSpec(name=f"ch{i}"))
        with pytest.raises(ValueError, match="max_active=3"):
            t.register_challenger(ChallengerSpec(name="ch3"))

    def test_default_max_active_is_10(self) -> None:
        assert MAX_ACTIVE_CHALLENGERS == 10

    def test_deactivate_frees_slot(self, tmp_path: Path) -> None:
        t = EquityTournament(state_path=tmp_path / "s.json", max_active=2)
        t.register_challenger(ChallengerSpec(name="ch1"))
        t.register_challenger(ChallengerSpec(name="ch2"))
        t.deactivate_challenger("ch1")
        # Should now be able to register a third
        t.register_challenger(ChallengerSpec(name="ch3"))
        assert len(t.list_challengers(active_only=True)) == 2
        assert len(t.list_challengers(active_only=False)) == 3


class TestPruneUnderperformers:
    """Auto-deactivation that frees max_active slots (flywheel audit #2)."""

    @staticmethod
    def _losing_rounds(t: EquityTournament, name: str, n: int, ic: float, start_day: int) -> None:
        """Record n rounds for ``name`` with a below-baseline ic, distinct dates."""
        for i in range(n):
            t.record_round(
                RoundResult(
                    challenger_name=name,
                    round_at=f"2026-02-{start_day + 7 * i:02d}",  # weekly (#2006)
                    ic=ic,
                    n_observations=100,
                    n_tickers=50,
                )
            )

    def test_prunes_losers_after_min_rounds(self, tmp_path: Path) -> None:
        # baseline_ic default 0.139; both well below it after 4 rounds.
        t = EquityTournament(state_path=tmp_path / "s.json", max_active=10)
        t.register_challenger(ChallengerSpec(name="winner"))
        t.register_challenger(ChallengerSpec(name="loser"))
        # winner leads slightly higher but both below baseline; the current #1
        # is always protected, so only "loser" should be pruned.
        self._losing_rounds(t, "winner", 4, ic=0.05, start_day=1)
        self._losing_rounds(t, "loser", 4, ic=0.01, start_day=1)
        pruned = t.prune_underperformers()
        assert pruned == ["loser"]
        active = {c.name for c in t.list_challengers(active_only=True)}
        assert active == {"winner"}  # board never empties — best is kept

    def test_does_not_prune_before_min_rounds(self, tmp_path: Path) -> None:
        t = EquityTournament(state_path=tmp_path / "s.json", max_active=10)
        t.register_challenger(ChallengerSpec(name="a"))
        t.register_challenger(ChallengerSpec(name="b"))
        self._losing_rounds(t, "a", 2, ic=0.01, start_day=1)
        self._losing_rounds(t, "b", 2, ic=0.005, start_day=1)
        # Only 2 rounds each — under the 4-round fair-shot floor.
        assert t.prune_underperformers() == []
        assert len(t.list_challengers(active_only=True)) == 2

    def test_keeps_challenger_beating_baseline(self, tmp_path: Path) -> None:
        t = EquityTournament(state_path=tmp_path / "s.json", max_active=10)
        t.register_challenger(ChallengerSpec(name="strong"))
        t.register_challenger(ChallengerSpec(name="weak"))
        # strong beats baseline (0.139); weak is far below.
        self._losing_rounds(t, "strong", 4, ic=0.30, start_day=1)
        self._losing_rounds(t, "weak", 4, ic=0.01, start_day=1)
        pruned = t.prune_underperformers()
        assert pruned == ["weak"]
        assert {c.name for c in t.list_challengers(active_only=True)} == {"strong"}

    def test_protect_names_never_pruned(self, tmp_path: Path) -> None:
        t = EquityTournament(state_path=tmp_path / "s.json", max_active=10)
        t.register_challenger(ChallengerSpec(name="v7-baseline-smoke"))
        t.register_challenger(ChallengerSpec(name="cand"))
        self._losing_rounds(t, "v7-baseline-smoke", 4, ic=0.02, start_day=1)
        self._losing_rounds(t, "cand", 4, ic=0.05, start_day=1)
        # cand is the leaderboard #1 (higher ic) → protected as best; baseline
        # is protected by name. Nothing prunes even though both lose to baseline.
        pruned = t.prune_underperformers(protect_names=["v7-baseline-smoke"])
        assert pruned == []

    def test_empty_board_no_error(self, tmp_path: Path) -> None:
        t = EquityTournament(state_path=tmp_path / "s.json")
        assert t.prune_underperformers() == []

    def test_pruning_frees_a_slot(self, tmp_path: Path) -> None:
        t = EquityTournament(state_path=tmp_path / "s.json", max_active=2)
        t.register_challenger(ChallengerSpec(name="keep"))
        t.register_challenger(ChallengerSpec(name="drop"))
        self._losing_rounds(t, "keep", 4, ic=0.05, start_day=1)
        self._losing_rounds(t, "drop", 4, ic=0.01, start_day=1)
        with pytest.raises(ValueError, match="max_active"):
            t.register_challenger(ChallengerSpec(name="new"))
        t.prune_underperformers()
        # A slot is now free → the new challenger registers.
        t.register_challenger(ChallengerSpec(name="new"))
        assert "new" in {c.name for c in t.list_challengers(active_only=True)}

    def test_binary_domain_skips_prune_without_measured_baseline(self, tmp_path: Path) -> None:
        """A binary-domain tournament must NOT auto-prune against its static
        1−Brier baseline_ic (0.75) — that bar sits far above live skill (~0.51),
        so it would wrongly deactivate near-baseline challengers (re-audit
        2026-06-10). Without a measured baseline challenger, prune is a no-op."""
        from sibyl.research.tournament import CryptoTournament

        t = CryptoTournament(state_path=tmp_path / "s.json", max_active=10)
        t.register_challenger(ChallengerSpec(name="a"))
        t.register_challenger(ChallengerSpec(name="b"))
        self._losing_rounds(t, "a", 4, ic=0.55, start_day=1)
        self._losing_rounds(t, "b", 4, ic=0.50, start_day=1)
        # Both below the static 0.75 bar, but no measured baseline → skip.
        assert t.prune_underperformers() == []
        assert len(t.list_challengers(active_only=True)) == 2

    def test_binary_domain_prunes_against_measured_baseline(self, tmp_path: Path) -> None:
        """With a scored ``<parent>_baseline`` challenger, the bar is the
        MEASURED value (~0.51), so a genuine loser below it prunes."""
        from sibyl.research.tournament import CryptoTournament

        t = CryptoTournament(state_path=tmp_path / "s.json", max_active=10)
        t.register_challenger(ChallengerSpec(name="crypto_v16b_baseline"))
        t.register_challenger(ChallengerSpec(name="strong"))
        t.register_challenger(ChallengerSpec(name="weak"))
        self._losing_rounds(t, "crypto_v16b_baseline", 4, ic=0.51, start_day=1)
        self._losing_rounds(t, "strong", 4, ic=0.60, start_day=1)  # beats measured baseline
        self._losing_rounds(t, "weak", 4, ic=0.40, start_day=1)  # below measured baseline
        pruned = t.prune_underperformers()
        assert pruned == ["weak"]
        active = {c.name for c in t.list_challengers(active_only=True)}
        assert active == {"crypto_v16b_baseline", "strong"}


class TestRoundRecording:
    def test_record_for_unknown_challenger_raises(self, tourney: EquityTournament) -> None:
        r = RoundResult(
            challenger_name="ghost",
            round_at="2026-01-01",
            ic=0.1,
            n_observations=100,
            n_tickers=100,
        )
        with pytest.raises(KeyError, match="unknown challenger"):
            tourney.record_round(r)

    def test_record_persists(self, tourney: EquityTournament) -> None:
        tourney.register_challenger(ChallengerSpec(name="ch1"))
        tourney.record_round(
            RoundResult(
                challenger_name="ch1",
                round_at="2026-01-01",
                ic=0.15,
                n_observations=400,
                n_tickers=400,
            )
        )
        # Reload from disk to verify persistence
        fresh = EquityTournament(state_path=tourney.state_path)
        assert len(fresh.rounds_for("ch1")) == 1


class TestLeaderboard:
    def _setup_3_rounds(self, tourney: EquityTournament, name: str, ics: list[float]) -> None:
        tourney.register_challenger(ChallengerSpec(name=name))
        for i, ic in enumerate(ics):
            tourney.record_round(
                RoundResult(
                    challenger_name=name,
                    round_at=f"2026-01-{i + 1:02d}",
                    ic=ic,
                    n_observations=400,
                    n_tickers=400,
                )
            )

    def test_leaderboard_sorted_by_mean_ic_desc(self, tourney: EquityTournament) -> None:
        self._setup_3_rounds(tourney, "low", [0.05, 0.06, 0.07])
        self._setup_3_rounds(tourney, "high", [0.20, 0.18, 0.22])
        self._setup_3_rounds(tourney, "mid", [0.12, 0.13, 0.11])
        board = tourney.compute_leaderboard()
        names = [e.challenger_name for e in board]
        assert names == ["high", "mid", "low"]

    def test_promotion_eligibility_requires_ic_above_baseline(self, tmp_path: Path) -> None:
        t = EquityTournament(
            state_path=tmp_path / "s.json",
            baseline_ic=0.10,
            promotion_ic_delta=0.02,
            promotion_streak_required=2,
        )
        # Mean IC = 0.12, exactly baseline+delta — should NOT be eligible (strict >).
        # But we'll bump to 0.15 to clearly pass.
        t.register_challenger(ChallengerSpec(name="winner"))
        for i in range(3):
            t.record_round(
                RoundResult(
                    challenger_name="winner",
                    # WEEKLY (#2006): consecutive days no longer count as
                    # separate evidence toward the streak.
                    round_at=f"2026-01-{1 + 7 * i:02d}",
                    ic=0.15,
                    n_observations=400,
                    n_tickers=400,
                )
            )
        board = t.compute_leaderboard()
        winner = board[0]
        # Should be eligible: mean IC=0.15 > 0.10+0.02, streak=3>=2
        assert winner.eligible_for_shadow_soak is True

    def test_streak_resets_on_below_baseline_round(self, tmp_path: Path) -> None:
        t = EquityTournament(
            state_path=tmp_path / "s.json",
            baseline_ic=0.10,
            promotion_ic_delta=0.02,
            promotion_streak_required=2,
        )
        t.register_challenger(ChallengerSpec(name="leader"))
        # Round 1: leads
        t.record_round(
            RoundResult(
                challenger_name="leader",
                round_at="2026-01-01",
                ic=0.20,
                n_observations=400,
                n_tickers=400,
            )
        )
        # Round 2: drops below baseline+delta — breaks streak
        t.record_round(
            RoundResult(
                challenger_name="leader",
                round_at="2026-01-02",
                ic=0.05,
                n_observations=400,
                n_tickers=400,
            )
        )
        # Round 3: leads again
        t.record_round(
            RoundResult(
                challenger_name="leader",
                round_at="2026-01-03",
                ic=0.20,
                n_observations=400,
                n_tickers=400,
            )
        )
        board = t.compute_leaderboard()
        # Most-recent-streak from round 3 backward = 1 (round 2 broke it)
        assert board[0].consecutive_lead_rounds == 1
        assert board[0].eligible_for_shadow_soak is False  # streak < 2

    def test_deflated_sharpe_present_when_enough_obs(self, tourney: EquityTournament) -> None:
        self._setup_3_rounds(tourney, "ch1", [0.10, 0.12, 0.14])
        board = tourney.compute_leaderboard()
        assert board[0].deflated_sharpe is not None
        assert 0.0 <= board[0].deflated_sharpe <= 1.0

    def test_write_leaderboard_creates_file(
        self, tourney: EquityTournament, tmp_path: Path
    ) -> None:
        self._setup_3_rounds(tourney, "ch1", [0.10, 0.12, 0.14])
        board = tourney.compute_leaderboard()
        out = tmp_path / "leaderboard.json"
        tourney.write_leaderboard(board, out)
        assert out.exists()
        rows = json.loads(out.read_text())
        assert len(rows) == 1
        assert rows[0]["challenger_name"] == "ch1"

    def test_source_ticket_id_surfaced_when_present(self, tmp_path: Path) -> None:
        """P2-3: leaderboard exposes spec.source_ticket_id so operators
        can trace winning challengers back to their HYPOTHESIS ticket."""
        t = EquityTournament(state_path=tmp_path / "s.json")
        t.register_challenger(ChallengerSpec(name="hyp-42-x", source_ticket_id=42))
        t.record_round(
            RoundResult(
                challenger_name="hyp-42-x",
                round_at="2026-01-01",
                ic=0.18,
                n_observations=400,
                n_tickers=400,
            )
        )
        t.record_round(
            RoundResult(
                challenger_name="hyp-42-x",
                round_at="2026-01-02",
                ic=0.20,
                n_observations=400,
                n_tickers=400,
            )
        )
        board = t.compute_leaderboard()
        assert len(board) == 1
        assert board[0].source_ticket_id == 42

    def test_source_ticket_id_none_for_legacy_challenger(self, tourney: EquityTournament) -> None:
        """ChallengerSpec without source_ticket_id (legacy / hand-registered)
        carries None in the leaderboard, never raises."""
        self._setup_3_rounds(tourney, "legacy", [0.10, 0.12, 0.14])
        board = tourney.compute_leaderboard()
        assert board[0].source_ticket_id is None

    def test_source_ticket_id_round_trips_through_write(
        self, tourney: EquityTournament, tmp_path: Path
    ) -> None:
        """asdict() of a LeaderboardEntry with source_ticket_id round-
        trips through the JSON-write path so the dashboard can read it."""
        tourney.register_challenger(ChallengerSpec(name="hyp-7-x", source_ticket_id=7))
        for i in range(3):
            tourney.record_round(
                RoundResult(
                    challenger_name="hyp-7-x",
                    round_at=f"2026-01-{i + 1:02d}",
                    ic=0.15,
                    n_observations=400,
                    n_tickers=400,
                )
            )
        board = tourney.compute_leaderboard()
        out = tmp_path / "leaderboard.json"
        tourney.write_leaderboard(board, out)
        rows = json.loads(out.read_text())
        assert rows[0]["source_ticket_id"] == 7


# ---- per-domain leaderboard path namespacing (last-writer-wins fix) ----


class TestLeaderboardPathNamespacing:
    """The leaderboard path is per-domain (mirrors default_state_path), so two
    tournaments can never clobber one shared file. Equities keeps its legacy
    bare path for the digest readers; other domains get their own."""

    def test_equities_keeps_legacy_bare_path(self) -> None:
        assert default_leaderboard_path("equities") == DEFAULT_LEADERBOARD_PATH
        assert default_leaderboard_path("equities") == Path(
            "data/research/tournament_leaderboard.json"
        )

    def test_other_domains_are_namespaced(self) -> None:
        assert default_leaderboard_path("rstrat") == Path(
            "data/research/tournament_leaderboard_rstrat.json"
        )
        assert default_leaderboard_path("crypto") == Path(
            "data/research/tournament_leaderboard_crypto.json"
        )

    @pytest.mark.parametrize(
        "domain",
        # every domain that actually reaches the path helpers via a Tournament
        [
            "equities",
            "crypto",
            "rstrat",
            "futures",
            "commodity",
            "mlb",
            "nhl",
            "nfl",
            "weather",
            "economics",
            "options",
        ],
    )
    def test_all_real_domains_accepted(self, domain: str) -> None:
        # The guard must never reject a legitimate domain token.
        assert default_leaderboard_path(domain).name.endswith(".json")
        assert default_state_path(domain).name.endswith(".json")

    @pytest.mark.parametrize(
        "bad",
        ["", "..", "../etc", "a/b", "crypto/../equities", "x\\y", "UPPER", "has space", "dot.dot"],
    )
    def test_unsafe_domain_rejected(self, bad: str) -> None:
        # A path separator / traversal / unexpected char can never escape
        # data/research/ or collide via a separator — both helpers fail closed.
        with pytest.raises(ValueError, match="unsafe tournament domain"):
            default_leaderboard_path(bad)
        with pytest.raises(ValueError, match="unsafe tournament domain"):
            default_state_path(bad)

    def test_save_leaderboard_writes_domain_default_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # save_leaderboard writes a RELATIVE data/research/ path — chdir into a
        # tmp dir so the test never touches the real repo's data/.
        monkeypatch.chdir(tmp_path)
        t = CryptoTournament(state_path=tmp_path / "s.json")
        t.register_challenger(ChallengerSpec(name="c1", parent_model_id="crypto_v16b"))
        t.record_round(
            RoundResult(
                challenger_name="c1", round_at="2026-01-01", ic=0.6, n_observations=100, n_tickers=1
            )
        )
        out = t.save_leaderboard()
        assert out == Path("data/research/tournament_leaderboard_crypto.json")
        assert (tmp_path / out).exists()
        rows = json.loads((tmp_path / out).read_text())
        assert rows[0]["challenger_name"] == "c1"

    def test_two_domains_do_not_clobber(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The core regression: an equities save and a crypto save land in
        different files — neither overwrites the other."""
        monkeypatch.chdir(tmp_path)
        eq = EquityTournament(state_path=tmp_path / "eq.json")
        eq.register_challenger(ChallengerSpec(name="eq1"))
        eq.record_round(
            RoundResult(
                challenger_name="eq1",
                round_at="2026-01-01",
                ic=0.14,
                n_observations=400,
                n_tickers=400,
            )
        )
        cr = CryptoTournament(state_path=tmp_path / "cr.json")
        cr.register_challenger(ChallengerSpec(name="cr1", parent_model_id="crypto_v16b"))
        cr.record_round(
            RoundResult(
                challenger_name="cr1",
                round_at="2026-01-01",
                ic=0.6,
                n_observations=100,
                n_tickers=1,
            )
        )
        eq_out = eq.save_leaderboard()
        cr_out = cr.save_leaderboard()
        assert eq_out != cr_out
        # Both survive; the equities board is NOT the crypto challenger.
        assert json.loads((tmp_path / eq_out).read_text())[0]["challenger_name"] == "eq1"
        assert json.loads((tmp_path / cr_out).read_text())[0]["challenger_name"] == "cr1"

    def test_save_leaderboard_computes_when_not_supplied(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        cr = CryptoTournament(state_path=tmp_path / "s.json")
        cr.register_challenger(ChallengerSpec(name="c1", parent_model_id="crypto_v16b"))
        cr.record_round(
            RoundResult(
                challenger_name="c1", round_at="2026-01-01", ic=0.6, n_observations=100, n_tickers=1
            )
        )
        out = cr.save_leaderboard()  # no board passed → computed internally
        assert json.loads((tmp_path / out).read_text())[0]["challenger_name"] == "c1"


# ---- score_round_for_challenger (real backtest integration) ----------


class TestScoreRoundForChallenger:
    """Tests use heavy mocking — the real ValueScorer + DataStore are
    integration-tested elsewhere; here we verify the IC computation path
    + edge cases."""

    def _patch_universe_and_store(
        self,
        tickers: list[str],
        scores: dict[str, float | None],
        as_of_prices: dict[str, float],
        fwd_prices: dict[str, float],
    ):
        """Build mocks for ValueScorer + EquityDataStore + EquityUniverse."""
        from unittest.mock import MagicMock, patch

        import pandas as pd

        # Mock universe
        mock_universe = MagicMock()
        mock_universe.get_tickers.return_value = tickers
        mock_universe.sector_map = {}  # no sectors → cohort sr_* injection is a no-op here

        # Mock ValueScorer. The cohort two-pass splits scoring into build_features
        # (returns a ticker-tagged base feature dict) + predict_features. With an
        # empty sector_map the sr_* injection is a no-op, so predict_features maps
        # straight back to the test's ``scores``.
        mock_scorer = MagicMock()
        mock_scorer.build_features.side_effect = lambda t, *_a, **_k: {"_ticker": t}
        mock_scorer.predict_features.side_effect = lambda feats, allowed_features=None: scores.get(
            feats["_ticker"]
        )
        mock_scorer.score.side_effect = lambda t, *_a, **_k: scores.get(t)

        # Mock EquityDataStore — build a price frame per ticker
        def _load_prices(ticker, _start, _end):
            as_of_p = as_of_prices.get(ticker)
            fwd_p = fwd_prices.get(ticker)
            if as_of_p is None and fwd_p is None:
                return pd.DataFrame()
            rows = []
            if as_of_p is not None:
                rows.append({"date": pd.Timestamp("2024-01-01", tz="UTC"), "close": as_of_p})
            if fwd_p is not None:
                rows.append({"date": pd.Timestamp("2024-09-01", tz="UTC"), "close": fwd_p})
            return pd.DataFrame(rows)

        mock_store = MagicMock()
        mock_store.load_prices.side_effect = _load_prices

        return (
            patch("sibyl.domains.equities.backtest.ValueScorer", return_value=mock_scorer),
            patch("sibyl.domains.equities.data.store.EquityDataStore", return_value=mock_store),
            patch(
                "sibyl.domains.equities.data.universe.EquityUniverse", return_value=mock_universe
            ),
        )

    def test_perfect_correlation_returns_ic_close_to_one(self) -> None:
        from sibyl.research.tournament import score_round_for_challenger

        # Three tickers — scores ranked same as forward returns
        tickers = ["AAPL", "MSFT", "NVDA"]
        scores = {"AAPL": 1.0, "MSFT": 2.0, "NVDA": 3.0}
        as_of_prices = {"AAPL": 100.0, "MSFT": 100.0, "NVDA": 100.0}
        fwd_prices = {"AAPL": 110.0, "MSFT": 120.0, "NVDA": 130.0}  # 10%, 20%, 30%

        scorer_p, store_p, universe_p = self._patch_universe_and_store(
            tickers, scores, as_of_prices, fwd_prices
        )
        with scorer_p, store_p, universe_p:
            result = score_round_for_challenger(
                challenger_name="ch1",
                model_dir="models/equities_v7",
                as_of="2024-01-15",
                horizon_days=252,
            )

        assert result.challenger_name == "ch1"
        assert result.ic is not None
        assert result.ic > 0.99  # near-perfect rank correlation
        assert result.n_observations == 3
        assert result.n_tickers == 3

    def test_anticorrelation_returns_negative_ic(self) -> None:
        from sibyl.research.tournament import score_round_for_challenger

        tickers = ["A", "B", "C"]
        # Score order is A>B>C but realized order is C>B>A
        scores = {"A": 3.0, "B": 2.0, "C": 1.0}
        as_of_prices = {"A": 100.0, "B": 100.0, "C": 100.0}
        fwd_prices = {"A": 90.0, "B": 100.0, "C": 130.0}

        scorer_p, store_p, universe_p = self._patch_universe_and_store(
            tickers, scores, as_of_prices, fwd_prices
        )
        with scorer_p, store_p, universe_p:
            result = score_round_for_challenger(
                challenger_name="ch1",
                model_dir="models/equities_v7",
                as_of="2024-01-15",
            )

        assert result.ic is not None and result.ic < -0.99

    def test_skipped_tickers_excluded(self) -> None:
        from sibyl.research.tournament import score_round_for_challenger

        # AAPL has price data and a score; MSFT is missing forward data
        tickers = ["AAPL", "MSFT", "NVDA"]
        scores = {"AAPL": 1.0, "MSFT": 2.0, "NVDA": 3.0}
        as_of_prices = {"AAPL": 100.0, "MSFT": 100.0, "NVDA": 100.0}
        fwd_prices = {"AAPL": 110.0, "NVDA": 130.0}  # MSFT missing

        scorer_p, store_p, universe_p = self._patch_universe_and_store(
            tickers, scores, as_of_prices, fwd_prices
        )
        with scorer_p, store_p, universe_p:
            result = score_round_for_challenger(
                challenger_name="ch1",
                model_dir="models/equities_v7",
                as_of="2024-01-15",
            )

        assert result.n_observations == 2  # MSFT skipped
        assert "skipped=1" in result.notes

    def test_ic_none_when_universe_empty(self) -> None:
        from sibyl.research.tournament import score_round_for_challenger

        tickers = ["A"]  # Single ticker, can't compute correlation
        scores = {"A": 1.0}
        as_of_prices = {"A": 100.0}
        fwd_prices = {"A": 110.0}

        scorer_p, store_p, universe_p = self._patch_universe_and_store(
            tickers, scores, as_of_prices, fwd_prices
        )
        with scorer_p, store_p, universe_p:
            result = score_round_for_challenger(
                challenger_name="ch1",
                model_dir="models/equities_v7",
                as_of="2024-01-15",
            )

        # n_obs=1 → rank_correlation returns None
        assert result.ic is None
        assert result.n_observations == 1


class TestBaselineReferenceIc:
    """The gate bar derives from the in-roster <parent>_baseline challenger's
    measured rounds, not the static constant (flywheel audit #5 — crypto's
    hardcoded 0.75 was unbeatable vs the live ~0.51 baseline)."""

    def _round(self, t, name: str, ic: float, at: str) -> None:
        t.record_round(
            RoundResult(challenger_name=name, round_at=at, ic=ic, n_observations=50, n_tickers=25)
        )

    def test_falls_back_to_static_when_no_baseline_challenger(self, tmp_path: Path):
        t = EquityTournament(state_path=tmp_path / "s.json", baseline_ic=0.139)
        t.register_challenger(ChallengerSpec(name="cand"))
        assert t._baseline_reference_ic() == 0.139

    def test_derives_from_baseline_challenger_rounds(self, tmp_path: Path):
        from sibyl.research.tournament import CryptoTournament

        t = CryptoTournament(state_path=tmp_path / "s.json")  # static 0.75
        t.register_challenger(ChallengerSpec(name="crypto_v16b_baseline"))
        self._round(t, "crypto_v16b_baseline", 0.50, "2026-06-01")
        self._round(t, "crypto_v16b_baseline", 0.52, "2026-06-08")
        # Effective bar = measured mean (0.51), NOT the 0.75 constant.
        assert abs(t._baseline_reference_ic() - 0.51) < 1e-9
        assert t.baseline_ic == 0.75  # constant unchanged (now a fallback)

    def test_challenger_beats_measured_baseline_promotes(self, tmp_path: Path):
        """A v17-style expert scoring 0.55 beats the measured 0.51 baseline (it
        could never clear the phantom 0.75)."""
        from sibyl.research.tournament import CryptoTournament

        t = CryptoTournament(state_path=tmp_path / "s.json", promotion_ic_delta=0.005)
        t.register_challenger(ChallengerSpec(name="crypto_v16b_baseline"))
        t.register_challenger(ChallengerSpec(name="crypto_tft_v17"))
        for at, base, cand in [
            ("2026-05-04", 0.50, 0.55),
            ("2026-05-11", 0.51, 0.56),
            ("2026-05-18", 0.50, 0.55),
            ("2026-05-25", 0.52, 0.57),
        ]:
            self._round(t, "crypto_v16b_baseline", base, at)
            self._round(t, "crypto_tft_v17", cand, at)
        lb = {e.challenger_name: e for e in t.compute_leaderboard()}
        tft = lb["crypto_tft_v17"]
        # Beats the measured baseline (~0.51) by > delta across 4 rounds.
        ok, reason = t.is_auto_promotable(tft)
        assert ok, reason
        # And against the phantom 0.75 it would NOT be promotable.
        assert tft.mean_ic < 0.75
