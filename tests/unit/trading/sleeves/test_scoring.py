"""tests/unit/trading/sleeves/test_scoring.py"""

import json

from sibyl.research.strategy_tournament import StrategyTournament
from sibyl.trading.sleeves.scoring import persist_sleeve_point, score_sleeve


def _returns_file(tmp_path, rows):
    p = tmp_path / "ocaml_csp.jsonl"
    p.write_text("\n".join(json.dumps(r) for r in rows) + ("\n" if rows else ""))
    return p


def test_score_sleeve_records_round(tmp_path):
    t = StrategyTournament(domain="options", state_path=str(tmp_path / "state.json"))
    rp = _returns_file(
        tmp_path,
        [
            {"date": "2026-07-01", "return": 0.001},
            {"date": "2026-07-02", "return": -0.0004},
            {"date": "2026-07-03", "return": 0.0007},
        ],
    )
    rr = score_sleeve(t, strategy="csp", returns_path=str(rp), as_of="2026-07-03", n_trials=5)
    assert rr is not None and rr.ic is not None  # PSR landed in .ic
    assert "ocaml_csp" in t.state.challengers


def test_score_sleeve_short_series_records_nothing(tmp_path):
    t = StrategyTournament(domain="options", state_path=str(tmp_path / "state.json"))
    rp = _returns_file(tmp_path, [{"date": "2026-07-01", "return": 0.001}])
    assert (
        score_sleeve(t, strategy="csp", returns_path=str(rp), as_of="2026-07-01", n_trials=5)
        is None
    )


class _FakeDb:
    def __init__(self):
        self.executed = []

    def execute(self, sql, params=None):
        self.executed.append((sql, params))


def test_persist_sleeve_point_below_floor_is_refused(tmp_path):
    from datetime import UTC, datetime

    from sibyl.research.strategy_tournament import score_round_for_strategy_pnl

    # RoundResult's actual constructor (src/sibyl/research/tournament.py) takes
    # challenger_name/round_at/n_tickers (required), not the brief's illustrative
    # challenger/as_of/pred_std-only shape — so build the fixture via the
    # guaranteed-correct score_round_for_strategy_pnl() helper instead of calling
    # RoundResult(...) directly.
    rr = score_round_for_strategy_pnl(
        challenger_name="ocaml_csp",
        as_of="2026-07-03",
        domain="options",
        returns=[0.001, -0.0004, 0.0007],
        n_trials=5,
    )
    assert rr.n_observations == 3 and rr.ic is not None

    out = persist_sleeve_point(
        _FakeDb(),
        strategy="csp",
        round_result=rr,
        window_anchor=datetime(2026, 7, 3, tzinfo=UTC),
        n_observations=3,
    )
    assert out is None  # 3 < min_observations=30 → refused, never faked (ADR-021)
