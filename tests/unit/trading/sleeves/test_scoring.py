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
    rr, degraded = score_sleeve(
        t, strategy="csp", returns_path=str(rp), as_of="2026-07-03", n_trials=5
    )
    assert rr is not None and rr.ic is not None  # PSR landed in .ic
    assert degraded is None
    assert "ocaml_csp" in t.state.challengers


def test_score_sleeve_short_series_records_nothing(tmp_path):
    t = StrategyTournament(domain="options", state_path=str(tmp_path / "state.json"))
    rp = _returns_file(tmp_path, [{"date": "2026-07-01", "return": 0.001}])
    rr, degraded = score_sleeve(
        t, strategy="csp", returns_path=str(rp), as_of="2026-07-01", n_trials=5
    )
    assert rr is None and degraded is None


def test_score_sleeve_full_board_scores_without_recording(tmp_path):
    """The 2026-08-04 crash class: a full board must DEGRADE the tournament
    bookkeeping, never abort the caller — measurement (PSR for kill-eval)
    survives, the board stays untouched, and the reason is surfaced."""
    from sibyl.research.tournament import ChallengerSpec

    t = StrategyTournament(domain="options", state_path=str(tmp_path / "state.json"), max_active=1)
    t.register_challenger(ChallengerSpec(name="ocaml_other", parent_model_id="ocaml_other"))
    rp = _returns_file(
        tmp_path,
        [
            {"date": "2026-07-01", "return": 0.001},
            {"date": "2026-07-02", "return": -0.0004},
            {"date": "2026-07-03", "return": 0.0007},
        ],
    )
    rr, degraded = score_sleeve(
        t, strategy="csp", returns_path=str(rp), as_of="2026-07-03", n_trials=5
    )
    assert rr is not None and rr.ic is not None  # kill-eval still gets its PSR
    assert degraded is not None and "max_active" in degraded
    assert "ocaml_csp" not in t.state.challengers  # board untouched, no partial write


def test_score_sleeve_unexpected_registration_error_degrades_not_raises(tmp_path, monkeypatch):
    t = StrategyTournament(domain="options", state_path=str(tmp_path / "state.json"))

    def boom(spec):
        raise RuntimeError("disk full")

    monkeypatch.setattr(t, "register_challenger", boom)
    rp = _returns_file(
        tmp_path,
        [
            {"date": "2026-07-01", "return": 0.001},
            {"date": "2026-07-02", "return": -0.0004},
            {"date": "2026-07-03", "return": 0.0007},
        ],
    )
    rr, degraded = score_sleeve(
        t, strategy="csp", returns_path=str(rp), as_of="2026-07-03", n_trials=5
    )
    assert rr is not None
    assert degraded is not None and "disk full" in degraded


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


def test_persist_sleeve_point_forwards_dsr_to_the_series_insert(tmp_path):
    from datetime import UTC, datetime

    from sibyl.research.strategy_tournament import score_round_for_strategy_pnl

    rets = [0.001, -0.0004, 0.0007] * 12  # 36 obs — above the 30 floor
    rr = score_round_for_strategy_pnl(
        challenger_name="ocaml_csp",
        as_of="2026-07-08",
        domain="options",
        returns=rets,
        n_trials=5,
    )
    db = _FakeDb()
    out = persist_sleeve_point(
        db,
        strategy="csp",
        round_result=rr,
        window_anchor=datetime(2026, 7, 8, tzinfo=UTC),
        n_observations=rr.n_observations,
        dsr=0.42,
        data_root=tmp_path,  # sidecar mirror stays in tmp, never the repo
    )
    assert out is not None
    sql, params = db.executed[0]
    assert "INSERT INTO model_performance_series" in sql
    # _STRATEGY_SERIES_INSERT column order: ... psr, psr_ci_low, psr_ci_high, dsr ...
    assert params[12] == 0.42


def test_persist_sleeve_point_dsr_defaults_to_null(tmp_path):
    from datetime import UTC, datetime

    from sibyl.research.strategy_tournament import score_round_for_strategy_pnl

    rr = score_round_for_strategy_pnl(
        challenger_name="ocaml_csp",
        as_of="2026-07-08",
        domain="options",
        returns=[0.001, -0.0004, 0.0007] * 12,
        n_trials=5,
    )
    db = _FakeDb()
    assert (
        persist_sleeve_point(
            db,
            strategy="csp",
            round_result=rr,
            window_anchor=datetime(2026, 7, 8, tzinfo=UTC),
            n_observations=rr.n_observations,
            data_root=tmp_path,
        )
        is not None
    )
    _, params = db.executed[0]
    assert params[12] is None  # dsr NULL — reported-not-gating, never fabricated
