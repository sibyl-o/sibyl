"""#2498: the incumbent is scored as the family's identity θ (ADR-026 amendment 2026-10-08).

``predict_event`` clips the family's inputs to [EPS, 1 − EPS] and renormalizes, so the
identity θ (1, 0) differed from the raw incumbent wherever the incumbent's p < EPS. Its
tiny gains have an se above ZERO_SE_TOL, so it entered G2's studentized max-stat, where
only their SHAPE matters. One or two net-negative clip gains put crit at inf and failed
every θ. The paired inputs now score the incumbent through the identity itself, so its
gains are exactly 0 and the gate excludes it as zero-se, as designed. Nothing else moves:
every θ's predictions (b_ch), the spec and the bar are byte-identical.

The rows are REAL (``tests/fixtures/weather_g2/``): round 1's 30 events, and subsets of
them. The G2a-rule matrix of the same rows is frozen beside them, as the "before".
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import Any

import pytest

from sibyl.models.registry import ModelRegistry
from sibyl.research import tournament as T
from sibyl.research import weather_fitness as wf
from sibyl.research import weather_live_gate as lg
from sibyl.research import weather_paired_gate as pg
from sibyl.research import weather_predictor as wp

from ..scripts.test_tournament_round_baseline_refusal import V3, env  # noqa: F401
from ..scripts.test_tournament_round_baseline_refusal import _main as _round_main
from .test_weather_challenger import _register, _setup
from .test_weather_g2_rest_cell import (
    FIX,
    REGISTERED,
    ROUND1_AT,
    _db,
    _load,
    _matrix,
    _maxstat,
    _round1,
)
from .test_weather_venue_fitness import AS_OF, _FakeDB

IDENTITY = wp.predictor_digest(wp.canonical_predictor(1.0, 0.0))
#: Round 1 under the G2a rule (b_base = the raw incumbent's Brier), frozen 2026-10-08.
G2A = json.loads((FIX / "round1_g2a_matrix_20261005.json").read_text())["matrix"]
#: The 10 clipped events of the 11 whose baseline moves on round 1 (an incumbent cell
#: below EPS); the 11th moves by roundoff only (2.78e-17).
CLIPPED = (
    "WX:DAILY_HIGH:2026-09-28:CHI", "WX:DAILY_HIGH:2026-09-29:MIA", "WX:DAILY_HIGH:2026-09-30:NY",
    "WX:DAILY_HIGH:2026-10-01:LAX", "WX:DAILY_HIGH:2026-10-02:CHI", "WX:DAILY_HIGH:2026-10-02:DEN",
    "WX:DAILY_HIGH:2026-10-02:MIA", "WX:DAILY_HIGH:2026-10-03:CHI", "WX:DAILY_HIGH:2026-10-03:LAX",
    "WX:DAILY_HIGH:2026-10-03:MIA",
)  # fmt: skip


@pytest.fixture(scope="module")
def round1() -> dict[str, Any]:
    return _matrix(_db(_round1()["events"]))


def _events(matrix: dict[str, Any]) -> dict[str, tuple[float, int]]:
    return {e[0]: (e[1], e[2]) for e in matrix["events"]}


def _identity_gains(matrix: dict[str, Any]) -> list[float]:
    return [e[1] - b for e, b in zip(matrix["events"], matrix["b_ch"][IDENTITY], strict=True)]


def _exact_zero_keys() -> list[str]:
    """Round 1's events whose G2a identity gain was exactly 0.0 (19 of 30)."""
    gains = dict(zip((e[0] for e in G2A["events"]), _identity_gains(G2A), strict=True))
    return sorted(k for k, g in gains.items() if g == 0.0)


# ── the frozen "before" is what it says ──────────────────────────────────────────────


def test_the_g2a_matrix_is_frozen():
    blob = json.dumps(G2A, sort_keys=True).encode()
    assert hashlib.sha256(blob).hexdigest() == (
        "9ea1ebe04a50960baf2f6d5a23f46890d4a6a9e3eeb9ff5cf0da22fd6600728a"
    )
    _b, crit = _maxstat(G2A)
    assert crit == pytest.approx(1.997284281371891, abs=1e-12)
    gains = _identity_gains(G2A)
    assert sum(1 for g in gains if g != 0.0) == 11 and len(_exact_zero_keys()) == 19


# ── the degenerate case: one or two net-negative clip gains (red on G2a) ─────────────


@pytest.mark.parametrize(
    "negatives",
    [
        ["WX:DAILY_HIGH:2026-10-03:MIA"],
        ["WX:DAILY_HIGH:2026-10-03:MIA", "WX:DAILY_HIGH:2026-10-03:LAX"],
        ["WX:DAILY_HIGH:2026-10-02:DEN", "WX:DAILY_HIGH:2026-10-02:CHI"],
    ],
    ids=["one", "two", "two-small"],
)
def test_one_or_two_negative_clip_gains_no_longer_fail_every_theta(negatives):
    # Under G2a these real-row rounds had crit = inf and every LB = -inf.
    events = _round1()["events"]
    m = _matrix(_db({k: events[k] for k in (*_exact_zero_keys(), *negatives)}))
    bounds, crit = _maxstat(m)
    assert crit < 10.0
    assert bounds[IDENTITY] is None  # zero-se: out of the max, and cannot pass
    assert all(b is not None and b > -1.0 for d, b in bounds.items() if d != IDENTITY)


# ── the identity is the incumbent, exactly ───────────────────────────────────────────


def test_the_identitys_gains_are_exactly_zero_on_every_event(round1):
    assert _identity_gains(round1) == [0.0] * 30


def test_the_identitys_row_is_the_baseline(round1):
    assert round1["b_ch"][IDENTITY] == [e[1] for e in round1["events"]]


def test_the_identity_is_excluded_from_the_max(round1):
    bounds, _crit = _maxstat(round1)
    assert bounds[IDENTITY] is None


# ── nothing else moves ───────────────────────────────────────────────────────────────


def test_every_thetas_row_is_byte_identical(round1):
    # CONTROL (passes on G2a too): predict_event and every θ are untouched.
    assert round1["b_ch"] == G2A["b_ch"]
    assert [(e[0], e[2]) for e in round1["events"]] == [(e[0], e[2]) for e in G2A["events"]]


def test_the_baseline_is_unchanged_where_the_identity_reproduced_the_incumbent(round1):
    # CONTROL (passes on G2a too): 19 events, the complete unclipped ones among them.
    now, then = _events(round1), _events(G2A)
    assert all(now[k] == then[k] for k in _exact_zero_keys())


def test_the_baseline_moves_only_on_the_identitys_events_and_only_to_its_row(round1):
    now, then = _events(round1), _events(G2A)
    moved = sorted(k for k in now if now[k] != then[k])
    assert len(moved) == 11 and set(CLIPPED) <= set(moved)
    i = {e[0]: n for n, e in enumerate(G2A["events"])}
    for k in moved:
        assert now[k][0] == G2A["b_ch"][IDENTITY][i[k]]  # the G2a identity row, bitwise
    assert max(abs(now[k][0] - then[k][0]) for k in moved) == pytest.approx(4.255e-5, rel=1e-3)


# ── round 1 under the rule (gmk measured the same: crit 1.949333, 9 θ) ─────────────


def test_round_1_under_the_rule(round1):
    bounds, crit = _maxstat(round1)
    assert crit == pytest.approx(1.949333, abs=5e-6)
    passing = sorted(
        d[:12] for d, lb in bounds.items() if lb is not None and lb > pg.PAIRED_GATE_V1.delta
    )
    assert passing == [
        "1cdc8ba5c14a", "1e314a4d55f0", "459dd56fdedc", "506eda588ff6", "58e1b99e8a07",
        "74a3c473293a", "9027e61fbd8b", "9890e3719f61", "e25364df4aa4",
    ]  # fmt: skip


# ── one helper: the record, the matrix and the live gate agree ───────────────────────


def test_a_challengers_record_and_the_matrix_carry_the_same_baseline(round1):
    pop = _load(_db(_round1()["events"]))
    events, _, _ = wf._challenger_events(pop, datetime.fromisoformat(REGISTERED))
    p = wp.canonical_predictor(*wp.FAMILY_THETAS_V1[3])
    record = [wf._paired_entry(p, k, rows)[0][1] for k, rows in events]
    assert record == [e[1] for e in round1["events"]]


class _AsOfDB(_FakeDB):
    """Round 1's rows, answering the live gate's AS-OF statements with every capture
    already known (the rows were all captured before the round)."""

    def fetch_all_dicts(self, query: Any, params: Any = None) -> Any:
        from sibyl.reality import determination_store as ds

        if query is wf._EVENT_LEGS_SQL_AS_OF:
            return super().fetch_all_dicts(wf._EVENT_LEGS_SQL, (params[0],))
        if query is ds._VERDICTS_FOR_TICKERS_AS_OF:
            return super().fetch_all_dicts(ds._VERDICTS_FOR_TICKERS, (params[0], params[1]))
        return super().fetch_all_dicts(query, params)


def test_the_live_gate_scores_the_identity_at_exactly_zero():
    # D2 = L1: one comparator; the live gate reads the same _paired_entry.
    db = _db(_round1()["events"])
    look = lg._measure(
        _AsOfDB(cohort=db.cohort, captures=db.captures),
        wp.canonical_predictor(1.0, 0.0),
        datetime.fromisoformat(REGISTERED),
        datetime.fromisoformat(ROUND1_AT),
    )
    assert not isinstance(look, str), look
    assert len(look.gains) == 30 and look.gains == [0.0] * 30


# ── an over-committed pass (S > 1) ───────────────────────────────────────────────────


def test_an_over_committed_pass_scores_the_identity_at_exactly_zero():
    # SYNTHETIC: no real S > 1 row exists (0 of 86 post-epoch events, gmk 2026-10-08).
    # predict_event rescales such a pass by 1/S; the comparator is that rescaled incumbent.
    rows = [
        wf.FitnessRow(
            contract_id=f"KXHIGHNY-26OCT01-B{n}", event_key="WX:DAILY_HIGH:2026-10-01:NY",
            predicted_at=datetime.fromisoformat(REGISTERED), p_yes=p, mid_yes=m, label=(n == 1),
        )
        for n, (p, m) in enumerate([(0.30, 0.25), (0.55, 0.60), (0.25, 0.15)])
    ]  # fmt: skip
    assert sum(r.p_yes for r in rows) > 1.0
    entry, _p, _cells = wf._paired_entry(wp.canonical_predictor(1.0, 0.0), rows[0].event_key, rows)
    assert entry[1] - entry[2] == 0.0


# ── the spec, the bar and the family do not move ─────────────────────────────────────


def test_the_spec_the_bar_and_the_family_are_unchanged():
    assert pg.PAIRED_GATE_V1.digest() == "5df25b41a17be1b2"
    assert T.WEATHER_PROMOTION_BAR_V3.digest() == "046a5e7c3cbda2db"
    spec = T.paired_gate_spec(T.WEATHER_PROMOTION_BAR_V3)
    assert spec is not None and spec.digest() == "5df25b41a17be1b2"
    assert pg.ZERO_SE_TOL == 1e-12
    assert pg.PAIRED_GATE_V1.delta == 0.02 and pg.PAIRED_GATE_V1.min_events_per_round == 10
    assert wp.EPS == 1e-4 and wp.FAMILY_BUDGET == 12
    assert wp.FAMILY_THETAS_V1_SHA == (
        "6c03f4b4f6f5d2a9101dcdb7c23d98fa3181c8c00577529bd1db073e3abaa3fa"
    )
    assert IDENTITY.startswith("727b7317c2db")
    assert wf._IDENTITY_THETA in wp.FAMILY_THETAS_V1  # the family's own identity, not a twin
    assert wp.predictor_digest(wp.canonical_predictor(*wf._IDENTITY_THETA)) == IDENTITY


# ── review round 1 fold ──────────────────────────────────────────────────────────────


def test_the_frozen_g2a_matrix_is_what_the_raw_rule_gives(monkeypatch):
    # The "before" verifies itself: this scorer with the raw incumbent reproduces it.
    monkeypatch.setattr(
        wf, "_incumbent_brier", lambda rows: wf._brier([(r.p_yes, r.label) for r in rows])
    )
    assert json.loads(json.dumps(_matrix(_db(_round1()["events"])))) == G2A


def test_the_baseline_rounds_own_score_stays_on_the_raw_incumbent():
    # The baseline challenger's ic (and so the leaderboard's bar) is NOT moved by #2498.
    result = wf.score_round_for_weather_venue(
        challenger_name="weather_v2_baseline", as_of=ROUND1_AT, window_days=7,
        db=_db(_round1()["events"]),
    )  # fmt: skip
    pop = _load(_db(_round1()["events"]))
    by: dict[str, list[Any]] = {}
    for r in pop.rows:
        by.setdefault(r.event_key, []).append(r)
    raw = wf._event_brier([[(r.p_yes, r.label) for r in ev] for ev in by.values()])
    assert result.ic == 1.0 - raw == 0.8251762253954197


def test_every_scorer_builds_the_same_cells():
    pop = _load(_db(_round1()["events"]))
    events, _, _ = wf._challenger_events(pop, datetime.fromisoformat(REGISTERED))
    key, rows = events[0]
    p = wp.canonical_predictor(*wp.FAMILY_THETAS_V1[3])
    assert wf._paired_entry(p, key, rows)[2] == wf._cells(rows)


def test_a_family_without_the_identity_fails_loudly(monkeypatch):
    rows = next(iter(_by_event().values()))
    monkeypatch.setattr(
        wp, "FAMILY_THETAS_V1", tuple(t for t in wp.FAMILY_THETAS_V1 if t != (1.0, 0.0))
    )
    with pytest.raises(wf.IdentityThetaError, match="no identity θ"):
        wf._incumbent_brier(rows)
    assert not issubclass(wf.IdentityThetaError, ValueError)  # no per-θ handler swallows it


def test_an_event_the_identity_cannot_transform_raises_named_from_the_matrix(monkeypatch):
    # SYNTHETIC: an event with no priced cell (no real event reaches this: the loader's
    # guards block it, 96 of 96 variants measured). The per-θ handler drops every θ's
    # row; the baseline, outside it, raises EventShapeError, named and catchable.
    real = wf._challenger_events

    def with_a_rest_only_event(pop: Any, registered: Any) -> Any:
        events, pre, unquoted = real(pop, registered)
        key, rows = events[0]
        rest = [wf.FitnessRow(
            contract_id=rows[0].contract_id, event_key=key, predicted_at=rows[0].predicted_at,
            p_yes=1.0, mid_yes=None, label=True, is_rest=True,
        )]  # fmt: skip
        return [(key, rest), *events[1:]], pre, unquoted

    monkeypatch.setattr(wf, "_challenger_events", with_a_rest_only_event)
    with pytest.raises(wp.EventShapeError, match="no priced cell"):
        _matrix(_db(_round1()["events"]))


def test_the_round_records_no_matrix_when_the_baseline_cannot_be_scored(
    tmp_path,
    monkeypatch,
    capsys,
    env,  # noqa: F811
):
    # The round script's family-matrix step catches the raise: no matrix, so G2 falls back
    # to Bonferroni over K (fail-closed), and the round's scores stand.
    (tmp_path / V3).parent.mkdir(parents=True)
    registry = ModelRegistry(path=tmp_path / "models" / "registry.json", backend="json")
    wpm, t, reg = _setup(tmp_path, monkeypatch, state=V3, registry=registry)
    _register(wpm, t, reg, tmp_path, 0.5, 0.5)

    def no_baseline(**_kw: Any) -> Any:
        raise wp.EventShapeError("an event with no priced cell has nothing to transform")

    monkeypatch.setattr(wf, "score_family_round", no_baseline)
    argv = ["--domain", "weather", "--all-active", "--window-days", "7", "--as-of", AS_OF]
    assert _round_main(monkeypatch, [*argv, "--scores-only"]) == 0
    assert "weather family matrix: FAILED EventShapeError" in capsys.readouterr().out
    state = T.TournamentState.load(tmp_path / V3)
    assert T._utc_round_at(AS_OF) not in state.family_matrices


def _by_event() -> dict[str, list[Any]]:
    by: dict[str, list[Any]] = {}
    for r in _load(_db(_round1()["events"])).rows:
        by.setdefault(r.event_key, []).append(r)
    return by
