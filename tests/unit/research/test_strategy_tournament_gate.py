"""Wave-2 P0: the inherited D2 pred_std floor (0.05, tuned for prediction-
probability std) rejected EVERY healthy PnL sleeve (daily return vol
~0.005-0.02) as a 'hollow expert'. StrategyTournament must carry a
PnL-scale floor instead; the base Tournament keeps 0.05."""

import math

from sibyl.research.strategy_tournament import StrategyTournament, score_round_for_strategy_pnl
from sibyl.research.tournament import ChallengerSpec, LeaderboardEntry, Tournament


def _entry(pred_std: float | None) -> LeaderboardEntry:
    return LeaderboardEntry(
        challenger_name="kalman_trend",
        n_rounds=8,
        mean_ic=0.95,
        std_ic=0.01,
        ic_ir=2.0,
        deflated_sharpe=0.9,
        last_ic=0.95,
        consecutive_lead_rounds=6,
        eligible_for_shadow_soak=True,
        last_updated="2026-07-23T00:00:00+00:00",
        source_ticket_id=None,
        pred_std=pred_std,
    )


def test_pnl_floor_is_return_vol_scale():
    assert math.isclose(
        StrategyTournament.AUTO_PROMOTE_MIN_PRED_STD, 0.01 / math.sqrt(252), rel_tol=1e-9
    )


def test_healthy_daily_vol_passes_gate(tmp_path):
    t = StrategyTournament(domain="rstrat", state_path=tmp_path / "s.json")
    ok, reason = t.is_auto_promotable(_entry(pred_std=0.008))  # 0.8% daily vol — typical
    assert ok, reason


def test_flat_series_still_rejected(tmp_path):
    t = StrategyTournament(domain="rstrat", state_path=tmp_path / "s.json")
    ok, reason = t.is_auto_promotable(_entry(pred_std=0.0001))  # ~flat
    assert not ok
    assert "degenerate" in reason


def test_base_tournament_floor_unchanged():
    assert Tournament.AUTO_PROMOTE_MIN_PRED_STD == 0.05


def test_n_trials_floor_pins_deflation(tmp_path):
    t = StrategyTournament(domain="rstrat", state_path=tmp_path / "s.json", n_trials_floor=30)
    assert t._effective_n_trials(26) == 30  # ever-tried > concurrent → floor wins
    assert t._effective_n_trials(40) == 40  # concurrent > floor → concurrent wins


def test_n_trials_floor_default_is_no_op(tmp_path):
    t = StrategyTournament(domain="rstrat", state_path=tmp_path / "s.json")
    assert t._effective_n_trials(26) == 26


def _round(t, name, as_of, daily=0.004):
    t.record_round(
        score_round_for_strategy_pnl(
            challenger_name=name,
            as_of=as_of,
            domain="rstrat",
            returns=[daily + 0.01 * ((i % 5) - 2) / 2 for i in range(300)],
        )
    )


def test_unscored_week_pauses_streak(tmp_path):
    t = StrategyTournament(domain="rstrat", state_path=tmp_path / "s.json")
    t.register_challenger(ChallengerSpec(name="lead", parent_model_id=""))
    t.register_challenger(ChallengerSpec(name="other", parent_model_id=""))
    for wk in ("2026-06-01", "2026-06-08", "2026-06-15", "2026-06-22"):
        _round(t, "lead", wk, daily=0.006)
        _round(t, "other", wk, daily=0.0005)
    # Deploy-storm week: only `other` scores; `lead` timed out.
    _round(t, "other", "2026-06-29", daily=0.0005)
    # Base semantics would reset to 0 here; wave-2 semantics: pause → streak
    # still counts the 4 scored lead weeks.
    assert t._consecutive_lead_streak("lead") == 4


def test_streak_resumes_after_pause(tmp_path):
    """lead, absent, lead → both scored leads count (pause is transparent)."""
    t = StrategyTournament(domain="rstrat", state_path=tmp_path / "s.json")
    t.register_challenger(ChallengerSpec(name="lead", parent_model_id=""))
    t.register_challenger(ChallengerSpec(name="other", parent_model_id=""))
    _round(t, "lead", "2026-06-01", daily=0.006)
    _round(t, "other", "2026-06-01", daily=0.0005)
    _round(t, "other", "2026-06-08", daily=0.0005)  # lead absent this week
    _round(t, "lead", "2026-06-15", daily=0.006)
    _round(t, "other", "2026-06-15", daily=0.0005)
    assert t._consecutive_lead_streak("lead") == 2


def test_scored_loss_still_resets_streak(tmp_path):
    t = StrategyTournament(domain="rstrat", state_path=tmp_path / "s.json")
    t.register_challenger(ChallengerSpec(name="lead", parent_model_id=""))
    t.register_challenger(ChallengerSpec(name="other", parent_model_id=""))
    _round(t, "lead", "2026-06-01", daily=0.006)
    _round(t, "other", "2026-06-01", daily=0.0005)
    # Scored week where `lead` does NOT lead: hard reset.
    _round(t, "lead", "2026-06-08", daily=0.0001)
    _round(t, "other", "2026-06-08", daily=0.006)
    assert t._consecutive_lead_streak("lead") == 0
