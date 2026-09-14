"""Automatic R-strategy promotion is structurally refused at the domain API."""

from dataclasses import dataclass
from datetime import date, timedelta

from sibyl.research.strategy_tournament import StrategyTournament, score_round_for_strategy_pnl
from sibyl.research.tournament import ChallengerSpec


@dataclass
class _Entry:
    status: str = "experimental"


class FakeRegistry:
    def __init__(self):
        self.rows = {}
        self.promotions = []

    def get(self, model_id):
        return self.rows.get(model_id)

    def promote(self, model_id, to_status):
        self.promotions.append((model_id, to_status))
        self.rows[model_id].status = to_status


def _winning_returns(week: int) -> list[float]:
    # Non-degenerate daily series (vol ~0.7%/day, mean ~0.07-0.12%/day —
    # per-day Sharpe ~0.1-0.17, deliberately modest). The week-dependent mean
    # term varies the per-round PSR (0.956 -> 0.998 across the 6 rounds): a
    # LARGER per-day Sharpe saturates every round's PSR to the exact same
    # 1.0 float, giving std_ic=0 -> ic_ir undefined -> sample_sharpe=0.0 ->
    # DSR≈0 for the wrong reason (a test-fixture artifact, not gate
    # behavior) — that was the first cut of this fixture, diagnosed via the
    # decisions' rejection reasons ("DSR 0.007 below floor 0.600").
    return [0.0007 + 0.0001 * week + 0.01 * ((i % 5) - 2) / 2 for i in range(300)]


def _flat_returns() -> list[float]:
    # Near-zero-Sharpe noise. NOTE: a SCALED copy of the winner would be a
    # trap — Sharpe (and so PSR) is scale-invariant; the loser must differ in
    # SHAPE, not amplitude.
    return [0.002 * ((i % 3) - 1) for i in range(300)]


def test_gate_passing_rstrat_board_is_rejected_and_registry_is_preserved(tmp_path):
    t = StrategyTournament(
        domain="rstrat", state_path=tmp_path / "s.json", model_id_prefix="rstrat_"
    )
    registry = FakeRegistry()
    registry.rows["rstrat_alpha"] = _Entry()
    registry.rows["rstrat_beta"] = _Entry()
    # R sleeves have NO parent model — empty lineage (never rstrat_<self>).
    t.register_challenger(ChallengerSpec(name="alpha", parent_model_id=""))
    t.register_challenger(ChallengerSpec(name="beta", parent_model_id=""))
    for week in range(6):
        # WEEKLY, not daily (#2006). This loop was named `week` while emitting
        # consecutive DAYS -- the bug in miniature. `_consecutive_lead_streak`
        # now requires counted rounds to be >= MIN_ROUND_SPACING_DAYS apart.
        as_of = (date(2026, 6, 1) + timedelta(days=7 * week)).isoformat()
        t.record_round(
            score_round_for_strategy_pnl(
                challenger_name="alpha",
                as_of=as_of,
                domain="rstrat",
                returns=_winning_returns(week),
            )
        )
        t.record_round(
            score_round_for_strategy_pnl(
                challenger_name="beta",
                as_of=as_of,
                domain="rstrat",
                returns=_flat_returns(),
            )
        )
    board = t.compute_leaderboard()
    decisions = t.auto_promote_eligible(board, registry)
    assert decisions
    assert all(not decision.promoted for decision in decisions)
    assert all("R strategy" in str(decision.reason) for decision in decisions)
    assert registry.promotions == []
    assert registry.rows["rstrat_alpha"].status == "experimental"
    assert registry.rows["rstrat_beta"].status == "experimental"


def test_base_tournament_model_id_is_identity(tmp_path):
    from sibyl.research.tournament import Tournament

    t = Tournament(domain="equities", state_path=tmp_path / "e.json")
    assert t.model_id_for("some_challenger") == "some_challenger"
