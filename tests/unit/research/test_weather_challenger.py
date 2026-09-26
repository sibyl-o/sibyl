"""RSI PR-4: an executable, replayable weather challenger.

The first family is p' = σ(a·logit(p_inc) + b·logit(mid_yes)), c = 0, with a and b in
[0, 1.5] (operator decision 2026-09-25). The rest-of-ladder cell stays at the incumbent's
mass, and the priced cells are renormalised to what is left (R1e). θ is committed as a
digest and the name is derived from it. Only events whose pass was predicted at or after
the challenger's server-stamped registration count. The 12-θ budget of a family version
is counted from the REGISTRY, so a fresh state epoch cannot reset it.

Everything here drives the real paths: the weather scorer adapter, the tournament's
registration, round and gate code, ``scripts/tournament_round.py``, and ``canary_check``
on the checked-in ``configs/autopilot.toml``. Each non-control test fails on b748d5a68,
RSI PR-3a's head. Test 18 also fails there until #2329 (the canary fix) is on the base.
"""

from __future__ import annotations

import dataclasses
import importlib.util
import json
import math
import re
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

import sibyl.research.verdicts as V
from sibyl.models.registry import ModelEntry, ModelRegistry, _scan_model_dir
from sibyl.research import weather_fitness as wf
from sibyl.research.tournament import (
    WEATHER_PROMOTION_BAR_V2,
    ChallengerSpec,
    EquityTournament,
    ReasonCode,
    RoundResult,
    Tournament,
    WeatherTournament,
)

from .test_weather_venue_fitness import AS_OF, _db_of, _event, _FakeDB, _ladder

REPO_ROOT = Path(__file__).resolve().parents[3]
BASE = "weather_v2_baseline"
#: After the fitness epoch (2026-09-20 16:28:15Z) and before every fixture pass (the
#: 09-21 pass is predicted at 2026-09-21 12:00Z).
REG = datetime(2026, 9, 20, 17, 0, tzinfo=UTC)

# A complete three-leg ladder, B69.5 the venue's YES; mids .10/.60/.30.
EV_A = _event(
    22,
    {"B67.5": 0.2, "B69.5": 0.5, "T70": 0.3},
    "B69.5",
    mids={"B67.5": 10, "B69.5": 60, "T70": 30},
)
LEGS_21 = tuple(f"KXHIGHNY-26SEP21-{leg}" for leg in ("B67.5", "B69.5", "T70"))


def _incomplete_21(mids: dict[str, int]) -> tuple[list[dict[str, Any]], dict[str, list[str]]]:
    """09-21: the pass prices B69.5 (.60) and T70 (.25); the venue's ladder also has
    B67.5, which becomes the rest cell (a PLAIN ticker) at 1 - .85 = .15. YES = T70."""
    cohort, _ = _event(21, {"B69.5": 0.6, "T70": 0.25}, "T70", mids=mids)
    return cohort, _ladder("KXHIGHNY-26SEP21-T70", legs=LEGS_21)


# Priced mids .60 + .35 leave the market .05 for the rest cell.
EV_B = _incomplete_21({"B69.5": 60, "T70": 35})


def _wp() -> Any:
    from sibyl.research import weather_predictor

    return weather_predictor


#: θ these tests register that are not in the committed v1 list (see ``_setup``).
_TEST_THETAS: tuple[tuple[float, float], ...] = (
    (0.25, 0.25),
    (1.5, 1.5),
    (1.4, 1.5),
    (0.37, 1.21),
    (0.5, 0.0),
    (0.0, 0.5),
)


def _setup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    at: datetime = REG,
    max_active: int = 10,
    state: str = "state.json",
    registry: ModelRegistry | None = None,
) -> tuple[Any, WeatherTournament, ModelRegistry]:
    wp = _wp()
    monkeypatch.setattr(wp, "_utcnow", lambda: at)
    t = WeatherTournament(state_path=tmp_path / state, max_active=max_active)
    t._current_regime = lambda: None  # type: ignore[method-assign]
    t.register_challenger(ChallengerSpec(name=BASE, parent_model_id="weather_v2"))
    reg = registry or ModelRegistry(path=tmp_path / "registry.json", backend="json")
    # The round's scoring guard reads the family rows from this same registry.
    monkeypatch.setattr(wp, "scoring_registry", lambda: reg)
    # RSI PR-5 admits only the committed list at the door. These tests exercise PR-4's
    # mechanics on θ outside it, so they commit a list that also holds those θ, under
    # that list's own sha. The door's membership and sha checks still run on it.
    committed = tuple(dict.fromkeys((*wp.FAMILY_THETAS_V1, *TWELVE, *_TEST_THETAS)))
    monkeypatch.setattr(wp, "FAMILY_THETAS_V1", committed)
    monkeypatch.setattr(wp, "FAMILY_THETAS_V1_SHA", wp.theta_list_sha(committed))
    return wp, t, reg


def _register(
    wp: Any, t: WeatherTournament, reg: ModelRegistry, tmp_path: Path, a: float, b: float
):
    return wp.register_weather_challenger(
        t, reg, a=a, b=b, models_root=tmp_path / "models", theta_list_sha=wp.FAMILY_THETAS_V1_SHA
    )


def _scorer(monkeypatch: pytest.MonkeyPatch, db: _FakeDB) -> Any:
    import sibyl.db as sibyl_db
    from sibyl.research import tournament_registry as tr

    monkeypatch.setattr(sibyl_db.SibylDatabase, "from_env", classmethod(lambda cls: db))
    tr.reset_registry()
    return tr.get_scorer("weather")


def _payload(t: Tournament, name: str) -> dict[str, Any]:
    """Exactly what ``score_active_challengers`` hands a scorer (S:392)."""
    spec = next(s for s in t.list_challengers(active_only=False) if s.name == name)
    return {**dataclasses.asdict(spec), "challenger_name": name, "domain": "weather"}


def _cells_brier(ps: list[float], ys: list[int]) -> float:
    return sum((p - y) ** 2 for p, y in zip(ps, ys, strict=True)) / len(ps)


def _round_script() -> Any:
    name = "tournament_round_pr4"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(
            name, REPO_ROOT / "scripts" / "tournament_round.py"
        )
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
    return sys.modules[name]


@pytest.fixture(autouse=True)
def _posterior_gate_dark(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SIBYL_TOURNAMENT_POSTERIOR_GATE", raising=False)


@pytest.fixture
def archive(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    monkeypatch.setattr(V, "record_verdict", lambda db, **kw: rows.append(kw))
    return rows


# ── 1-2: registration refuses a challenger that cannot run ──────────────────────────


def test_plan_control_a_weather_challenger_without_a_predictor_is_refused(tmp_path):
    """THE PLAN'S CONTROL. At b748d5a68 this registers, and the scorer then returns
    ``ic=None`` for it forever: a roster slot for a model that can never run."""
    t = WeatherTournament(state_path=tmp_path / "s.json")
    with pytest.raises(ValueError, match="no predictor"):
        t.register_challenger(ChallengerSpec(name="wx_x", parent_model_id="weather_v2"))
    assert "wx_x" not in t.state.challengers


def test_must_survive_the_baseline_and_other_domains_register_without_a_predictor(tmp_path):
    """MUST SURVIVE. The baseline IS the incumbent (seed_tournament_challengers.py
    registers it bare), and no other domain has a predictor to give."""
    t = WeatherTournament(state_path=tmp_path / "w.json")
    t.register_challenger(ChallengerSpec(name=BASE, parent_model_id="weather_v2"))
    assert BASE in t.state.challengers
    e = EquityTournament(state_path=tmp_path / "e.json")
    e.register_challenger(ChallengerSpec(name="v7-x", parent_model_id="equities_v7"))
    assert "v7-x" in e.state.challengers


def test_the_baseline_takes_no_predictor(tmp_path):
    """The baseline IS the incumbent. A predictor on it would score a transform under
    the bar's own name."""
    wp = _wp()
    t = WeatherTournament(state_path=tmp_path / "s.json")
    spec = ChallengerSpec(
        name=BASE, parent_model_id="weather_v2", predictor=wp.canonical_predictor(0.5, 0.5)
    )
    with pytest.raises(ValueError, match="baseline"):
        t.register_challenger(spec)
    assert t.state.challengers == {}


def test_must_survive_a_legacy_roster_entry_is_unscored_and_reads_nothing(monkeypatch):
    """MUST SURVIVE. A state file written before PR-4 can hold a predictor-less
    challenger. It stays unscored, says why, and never touches the ledger."""
    db = _db_of(EV_A, EV_B)
    r = _scorer(monkeypatch, db)({"challenger_name": "weather_challenger_a"}, AS_OF)
    assert r.ic is None and r.n_observations == 0
    assert r.notes.startswith("not scored")
    assert db.calls == []


def test_a_legacy_roster_entry_says_it_has_no_predictor(monkeypatch):
    """The pre-PR-4 note said a challenger had "no executable form yet (RSI PR-4)" —
    false once PR-4 exists. It now says which thing is missing."""
    r = _scorer(monkeypatch, _db_of(EV_A, EV_B))({"challenger_name": "weather_challenger_a"}, AS_OF)
    assert "no predictor" in r.notes
    assert "yet" not in r.notes


# ── 3-9: scoring ──────────────────────────────────────────────────────────────────


def test_a_registered_challenger_is_scored_on_the_baseline_rows(tmp_path, monkeypatch):
    wp, t, reg = _setup(tmp_path, monkeypatch)
    spec = _register(wp, t, reg, tmp_path, 0.5, 0.5)
    score = _scorer(monkeypatch, _db_of(EV_A, EV_B))
    base = score(_payload(t, BASE), AS_OF)
    ch = score(_payload(t, spec.name), AS_OF)
    assert ch.ic is not None and ch.n_observations == 2
    assert f"scored={spec.name} " in ch.notes
    assert f"predictor={spec.predictor_digest[:16]} " in ch.notes
    assert ch.predictor_digest == spec.predictor_digest
    # Every event forward and fully quoted: the paired set IS the baseline's cells.
    assert ch.universe_hash == base.universe_hash
    assert ch.paired["baseline_brier"] == pytest.approx(1.0 - base.ic, abs=1e-12)
    # Each pair names its cells, the rest cell included, for the climatology floor.
    assert {e[0]: e[3] for e in ch.paired["events"]} == {
        "WX:DAILY_HIGH:2026-09-22:NY": 3,
        "WX:DAILY_HIGH:2026-09-21:NY": 3,
    }


def test_identity_theta_reproduces_the_incumbent(tmp_path, monkeypatch):
    """(a, b) = (1, 0) on coherent passes with every input inside ε: σ(logit p) = p,
    and the priced cells already sum to 1 - rest. One event is incomplete."""
    wp, t, reg = _setup(tmp_path, monkeypatch)
    spec = _register(wp, t, reg, tmp_path, 1.0, 0.0)
    score = _scorer(monkeypatch, _db_of(EV_A, EV_B))
    base = score(_payload(t, BASE), AS_OF)
    ch = score(_payload(t, spec.name), AS_OF)
    assert ch.ic == pytest.approx(base.ic, abs=1e-12)
    for _key, b_base, b_ch, _cells in ch.paired["events"]:
        assert b_ch == pytest.approx(b_base, abs=1e-12)


def test_market_only_theta_prices_the_mids_rescaled_to_the_priced_mass(tmp_path, monkeypatch):
    """(a, b) = (0, 1). 09-22 is complete, so p' = the mids (.10 .60 .30). On 09-21 the
    mids .60/.35 are rescaled to the priced mass 1 - .15 = .85, and the rest cell stays
    .15. Scored against YES B69.5 (09-22) and YES T70 (09-21)."""
    wp, t, reg = _setup(tmp_path, monkeypatch)
    spec = _register(wp, t, reg, tmp_path, 0.0, 1.0)
    ch = _scorer(monkeypatch, _db_of(EV_A, EV_B))(_payload(t, spec.name), AS_OF)
    b22 = _cells_brier([0.10, 0.60, 0.30], [0, 1, 0])
    rest = 1.0 - (0.6 + 0.25)
    b21 = _cells_brier([0.85 * 0.60 / 0.95, 0.85 * 0.35 / 0.95, rest], [0, 1, 0])
    assert ch.ic == pytest.approx(1.0 - (b22 + b21) / 2, abs=1e-12)


def _cells(db: _FakeDB) -> dict[str, list[wf.FitnessRow]]:
    pop = wf.load_weather_fitness_rows(
        db,
        window_start=datetime(2026, 8, 25, tzinfo=UTC),
        window_end=datetime(2026, 9, 24, tzinfo=UTC),
    )
    out: dict[str, list[wf.FitnessRow]] = {}
    for r in pop.rows:
        out.setdefault(r.event_key, []).append(r)
    return out


@pytest.mark.parametrize(("a", "b"), [(0.0, 0.0), (1.0, 0.0), (0.0, 1.0), (1.5, 0.3), (0.2, 1.5)])
def test_every_event_is_a_partition_and_the_rest_cell_keeps_the_incumbent_mass(a, b):
    wp = _wp()
    events = _cells(_db_of(EV_A, EV_B))
    rest_rows = [r for rows in events.values() for r in rows if r.is_rest]
    assert [r.contract_id for r in rest_rows] == ["KXHIGHNY-26SEP21-B67.5"], (
        "a rest cell holding ONE unpriced leg has a plain ticker id: only the marker tells"
    )
    predictor = wp.canonical_predictor(a, b)
    for rows in events.values():
        cells = [wp.Cell(r.p_yes, r.mid_yes, r.is_rest) for r in rows]
        out = wp.predict_event(predictor, cells)
        assert sum(out) == pytest.approx(1.0, abs=1e-12)
        for r, p in zip(rows, out, strict=True):
            if r.is_rest:
                assert p == r.p_yes, "the rest cell is the incumbent's mass, exactly"


@pytest.mark.parametrize("rest_mid", [None, 0.0, 0.05, 0.5, 1.0])
def test_the_rest_cell_mid_is_never_an_input(rest_mid):
    """No quote carries the rest cell (it is legs the pass did not record), so its
    mid, whatever the loader derived for it, must not move the challenger."""
    wp = _wp()
    predictor = wp.canonical_predictor(0.4, 1.2)
    base = [wp.Cell(0.6, 0.60, False), wp.Cell(0.25, 0.35, False), wp.Cell(0.15, None, True)]
    varied = [*base[:2], wp.Cell(0.15, rest_mid, True)]
    assert wp.predict_event(predictor, varied) == wp.predict_event(predictor, base)


def test_a_priced_cell_without_a_quote_excludes_its_event_for_the_challenger(tmp_path, monkeypatch):
    """09-23 has a priced leg with no quote. The challenger never scores it at the
    incumbent's price: the event leaves the challenger's paired set and is counted.
    The baseline still scores all three events."""
    unquoted = _event(23, {"B67.5": 0.3, "B69.5": 0.7}, "B69.5", mids={"B69.5": 70})
    wp, t, reg = _setup(tmp_path, monkeypatch)
    spec = _register(wp, t, reg, tmp_path, 0.5, 0.5)
    score = _scorer(monkeypatch, _db_of(EV_A, EV_B, unquoted))
    base = score(_payload(t, BASE), AS_OF)
    ch = score(_payload(t, spec.name), AS_OF)
    assert base.n_observations == 3
    assert ch.n_observations == 2
    assert " events_unquoted=1 " in ch.notes
    assert all(":2026-09-23:" not in key for key, *_ in ch.paired["events"])


def test_an_event_missing_only_the_rest_cell_quote_is_still_scored(tmp_path, monkeypatch):
    """Priced mids .60 + .45 over-round, so the loader gives the rest cell no market
    price (mid None, RSI PR-3a). The rest cell is not an input, so this event is fully
    quoted for the challenger: keying the exclusion on ``mid is None`` would drop
    every over-rounded incomplete event."""
    over = _incomplete_21({"B69.5": 60, "T70": 45})
    assert [
        r.mid_yes for r in _cells(_db_of(over))["WX:DAILY_HIGH:2026-09-21:NY"] if r.is_rest
    ] == [None]
    wp, t, reg = _setup(tmp_path, monkeypatch)
    spec = _register(wp, t, reg, tmp_path, 0.5, 0.5)
    ch = _scorer(monkeypatch, _db_of(EV_A, over))(_payload(t, spec.name), AS_OF)
    assert ch.n_observations == 2
    assert " events_unquoted=0 " in ch.notes


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -0.1, 0.0])
def test_an_invalid_output_is_refused(monkeypatch, bad):
    """A share the renormalisation cannot turn into a distribution: not finite,
    negative, or a ladder of zeros. (A uniform share ABOVE 1 renormalises to a valid
    ladder, so it is not an invalid output.)"""
    wp = _wp()
    monkeypatch.setattr(wp, "_sigmoid", lambda z: bad)
    with pytest.raises(wp.PredictorOutputError):
        wp.predict_event(
            wp.canonical_predictor(1.0, 0.0), [wp.Cell(0.4, 0.4, False), wp.Cell(0.6, 0.6, False)]
        )


def test_an_invalid_output_fails_the_round_closed(tmp_path, monkeypatch):
    wp, t, reg = _setup(tmp_path, monkeypatch)
    spec = _register(wp, t, reg, tmp_path, 0.5, 0.5)
    monkeypatch.setattr(wp, "_sigmoid", lambda z: float("nan"))
    ch = _scorer(monkeypatch, _db_of(EV_A, EV_B))(_payload(t, spec.name), AS_OF)
    assert ch.ic is None and ch.n_observations == 0
    assert ch.notes.startswith("FAIL-CLOSED")


def test_a_fail_closed_round_is_recorded_not_dropped(tmp_path, monkeypatch):
    """A failed week stays on the record through the real round path. It carries no
    digest (it scored nothing), and ``record_round`` must still take it, so that it ENDS
    any lead streak instead of vanishing from one."""
    wp, t, reg = _setup(tmp_path, monkeypatch)
    spec = _register(wp, t, reg, tmp_path, 0.5, 0.5)
    monkeypatch.setattr(wp, "_sigmoid", lambda z: float("nan"))
    _round_script().score_active_challengers(
        domain="weather",
        tournament=t,
        scorer=_scorer(monkeypatch, _db_of(EV_A, EV_B)),
        as_of=AS_OF,
        dry_run=False,
    )
    (r,) = t.rounds_for(spec.name)
    assert r.ic is None and r.predictor_digest is None
    assert r.notes.startswith("FAIL-CLOSED")


# ── 10-11: θ provenance ───────────────────────────────────────────────────────────


def test_the_digest_moves_with_theta():
    wp = _wp()
    d = wp.predictor_digest(wp.canonical_predictor(0.5, 0.5))
    assert wp.predictor_digest(wp.canonical_predictor(0.5, 0.5)) == d
    assert wp.predictor_digest(wp.canonical_predictor(0.5 + 1e-9, 0.5)) != d
    assert wp.predictor_digest(wp.canonical_predictor(0.5, 0.5 + 1e-9)) != d
    # One θ, one name: an int and a float spelling of the same value are one digest.
    assert wp.predictor_digest(wp.canonical_predictor(1, 0)) == wp.predictor_digest(
        wp.canonical_predictor(1.0, 0.0)
    )
    assert wp.challenger_name(d) == f"weather_blend_{d[:12]}"


@pytest.mark.parametrize(
    ("module", "attr", "value"),
    [
        ("wp", "EPS", 1e-3),
        ("wp", "FAMILY_VERSION", 2),
        ("wp", "REST_RULE", "some_other_rule"),
        ("wp", "PARENT_MODEL_ID", "weather_v3"),
        ("wf", "WEATHER_FITNESS_EPOCH_UTC", datetime(2026, 10, 1, tzinfo=UTC)),
    ],
)
def test_the_digest_covers_every_family_constant(monkeypatch, module, attr, value):
    """The digest covers the family and its version, ε, the rest rule, the parent and
    the incumbent epoch. A new incumbent pricer (a new epoch) must orphan a challenger
    that was fitted to transform the old one, not silently re-base it."""
    wp = _wp()
    before = wp.predictor_digest(wp.canonical_predictor(0.5, 0.5))
    monkeypatch.setattr(wp if module == "wp" else wf, attr, value)
    assert wp.predictor_digest(wp.canonical_predictor(0.5, 0.5)) != before


def test_the_digest_ignores_the_deploy_sha(tmp_path, monkeypatch):
    """A deploy SHA inside an identity digest expires the reference on every deploy.
    It is recorded BESIDE the digest, in params.json, as provenance."""
    wp = _wp()
    monkeypatch.setenv("SIBYL_BUILD_SHA", "aaaaaaaaa")
    d1 = wp.predictor_digest(wp.canonical_predictor(0.5, 0.5))
    monkeypatch.setenv("SIBYL_BUILD_SHA", "bbbbbbbbb")
    assert wp.predictor_digest(wp.canonical_predictor(0.5, 0.5)) == d1
    wp2, t, reg = _setup(tmp_path, monkeypatch)
    spec = _register(wp2, t, reg, tmp_path, 0.5, 0.5)
    params = json.loads((tmp_path / "models" / spec.name / "params.json").read_text())
    assert params["code_sha"] == "bbbbbbbbb"


def test_a_changed_family_implementation_is_refused_at_scoring(tmp_path, monkeypatch):
    """The digest carries a behavioural probe of the family function. Code that moves
    the family's outputs no longer reproduces the registered θ's digest, and every
    round refuses rather than scoring a different model under the registered name."""
    wp, t, reg = _setup(tmp_path, monkeypatch)
    spec = _register(wp, t, reg, tmp_path, 0.5, 0.5)
    real = wp.predict_event
    monkeypatch.setattr(
        wp, "predict_event", lambda predictor, cells: list(reversed(real(predictor, cells)))
    )
    ch = _scorer(monkeypatch, _db_of(EV_A, EV_B))(_payload(t, spec.name), AS_OF)
    assert ch.ic is None
    assert ch.notes.startswith("FAIL-CLOSED predictor digest mismatch")


def test_a_change_only_at_the_registered_theta_is_refused(tmp_path, monkeypatch):
    """The probe runs the challenger's OWN θ as well as a fixed grid. A change that
    moves the family only at the registered θ, and nowhere on the grid, is still caught."""
    wp, t, reg = _setup(tmp_path, monkeypatch)
    spec = _register(wp, t, reg, tmp_path, 0.37, 1.21)
    real = wp.predict_event

    def moved_only_here(predictor: dict[str, Any], cells: Any) -> list[float]:
        out = real(predictor, cells)
        theta = predictor["theta"]
        return list(reversed(out)) if (theta["a"], theta["b"]) == (0.37, 1.21) else out

    monkeypatch.setattr(wp, "predict_event", moved_only_here)
    ch = _scorer(monkeypatch, _db_of(EV_A, EV_B))(_payload(t, spec.name), AS_OF)
    assert ch.ic is None
    assert ch.notes.startswith("FAIL-CLOSED predictor digest mismatch")


def _spec(wp: Any, a: float, b: float, **over: Any) -> ChallengerSpec:
    predictor = wp.canonical_predictor(a, b)
    digest = wp.predictor_digest(predictor)
    kw: dict[str, Any] = {
        "name": wp.challenger_name(digest),
        "parent_model_id": "weather_v2",
        "predictor": predictor,
        "predictor_digest": digest,
    }
    return ChallengerSpec(**(kw | over))


def _row(
    wp: Any, reg: ModelRegistry, tmp_path: Path, a: float, b: float, **over: Any
) -> ModelEntry:
    """The family's registry row for θ = (a, b), written directly (no roster entry)."""
    predictor = wp.canonical_predictor(a, b)
    digest = wp.predictor_digest(predictor)
    entry = wp.model_entry_for(
        wp.challenger_name(digest),
        predictor,
        digest,
        registered_at=REG.isoformat(),
        models_root=tmp_path / "models",
    )
    entry = dataclasses.replace(entry, **over)
    reg.register(entry)
    return entry


@pytest.mark.parametrize(
    ("over", "match"),
    [
        ({"predictor_digest": "0" * 64}, "digest"),
        ({"registered_at": "2026-09-01T00:00:00+00:00"}, "registered_at"),
        ({"name": "weather_blend_000000000000"}, "name"),
        ({"parent_model_id": "equities_v7"}, "parent"),
    ],
)
def test_registration_refuses_what_the_caller_may_not_decide(tmp_path, over, match):
    """With the θ's registry row in place, so each refusal is check_registrable's own."""
    wp = _wp()
    t = WeatherTournament(state_path=tmp_path / "s.json")
    reg = ModelRegistry(path=tmp_path / "registry.json", backend="json")
    _row(wp, reg, tmp_path, 0.5, 0.5)
    with pytest.raises(ValueError, match=match):
        t.register_challenger(_spec(wp, 0.5, 0.5, **over), registry=reg)
    assert t.state.challengers == {}


def test_registration_stamps_the_time_itself(tmp_path, monkeypatch):
    wp = _wp()
    monkeypatch.setattr(wp, "_utcnow", lambda: REG)
    t = WeatherTournament(state_path=tmp_path / "s.json")
    reg = ModelRegistry(path=tmp_path / "registry.json", backend="json")
    _row(wp, reg, tmp_path, 0.5, 0.5)
    spec = _spec(wp, 0.5, 0.5)
    t.register_challenger(spec, registry=reg)
    assert t.state.challengers[spec.name]["registered_at"] == REG.isoformat()


@pytest.mark.parametrize("axis", ["a", "b"])
@pytest.mark.parametrize(
    ("value", "ok"),
    [
        (0.0, True),
        (1.5, True),
        (-1e-9, False),
        (1.5 + 1e-9, False),
        (float("nan"), False),
        (float("inf"), False),
    ],
)
def test_the_box_is_pinned_from_both_sides(axis, value, ok):
    """Operator decision 2026-09-25: a, b in [0, 1.5]. Each bound is pinned from both
    sides: 0 and 1.5 are accepted, and one step outside either is refused."""
    wp = _wp()
    a, b = (value, 0.5) if axis == "a" else (0.5, value)
    if ok:
        wp.predictor_digest(wp.canonical_predictor(a, b))
    else:
        with pytest.raises(wp.PredictorError):
            wp.canonical_predictor(a, b)


@pytest.mark.parametrize("c", [0.1, -1e-9, 1e-9])
def test_c_is_fixed_at_zero(c):
    wp = _wp()
    predictor = wp.canonical_predictor(0.5, 0.5)
    predictor["theta"] = {**predictor["theta"], "c": c}
    with pytest.raises(wp.PredictorError, match="c"):
        wp.predictor_digest(predictor)


def test_a_bool_is_not_a_coefficient():
    wp = _wp()
    with pytest.raises(wp.PredictorError):
        wp.canonical_predictor(True, 0.5)


# ── 12: the ticket path cannot substitute a θ ──────────────────────────────────────


def test_a_ticket_cannot_substitute_a_theta(tmp_path, monkeypatch):
    """Ticket mode builds the payload from the TICKET and lifts spec fields only when it
    omits them (S:157-183). For the predictor the registered spec must win, or a ticket
    could score a θ nobody registered under a registered challenger's name."""
    wp, t, reg = _setup(tmp_path, monkeypatch)
    spec = _register(wp, t, reg, tmp_path, 0.5, 0.5)
    forged = wp.canonical_predictor(1.5, 1.5)
    ticket = MagicMock()
    ticket.ticket_id = 7
    ticket.payload = {
        "domain": "weather",
        "challenger_name": spec.name,
        "predictor": forged,
        "predictor_digest": wp.predictor_digest(forged),
        "registered_at": "2026-01-01T00:00:00+00:00",
    }
    mod = _round_script()
    out = mod.process_ticket(
        ticket,
        target_domain="weather",
        tournament=t,
        scorer=_scorer(monkeypatch, _db_of(EV_A, EV_B)),
        queue=MagicMock(),
        as_of=AS_OF,
        dry_run=False,
    )
    assert out.skipped is False, out.skip_reason
    (recorded,) = t.rounds_for(spec.name)
    assert recorded.predictor_digest == spec.predictor_digest
    assert f"predictor={spec.predictor_digest[:16]} " in recorded.notes


# ── 13-15: forward only, one θ per name ───────────────────────────────────────────


@pytest.mark.parametrize(
    ("offset", "ok"),
    [(timedelta(days=-1), False), (timedelta(0), False), (timedelta(seconds=1), True)],
)
def test_a_round_at_or_before_registration_is_refused(tmp_path, monkeypatch, offset, ok):
    wp, t, reg = _setup(tmp_path, monkeypatch)
    spec = _register(wp, t, reg, tmp_path, 0.5, 0.5)
    r = RoundResult(
        spec.name, (REG + offset).isoformat(), 0.8, 2, 6, predictor_digest=spec.predictor_digest
    )
    if ok:
        t.record_round(r)
        assert len(t.rounds_for(spec.name)) == 1
    else:
        with pytest.raises(ValueError, match="forward"):
            t.record_round(r)


def _inject_weekly(
    t: Tournament, name: str, start: datetime, ics: list[float], **extra: Any
) -> None:
    """Rounds written straight into the state, as a hand-edited file could hold them."""
    for i, ic in enumerate(ics):
        at = (start + timedelta(days=7 * i)).isoformat()
        t.state.rounds.append(dataclasses.asdict(RoundResult(BASE, at, 0.70, 50, 50)))
        t.state.rounds.append(dataclasses.asdict(RoundResult(name, at, ic, 50, 50, **extra)))


def test_injected_pre_registration_rounds_never_count(tmp_path, monkeypatch):
    wp, t, reg = _setup(tmp_path, monkeypatch)
    spec = _register(wp, t, reg, tmp_path, 0.5, 0.5)
    _inject_weekly(
        t, spec.name, REG - timedelta(days=40), [0.9] * 4, predictor_digest=spec.predictor_digest
    )
    assert t.rounds_for(spec.name) == []
    assert t._consecutive_lead_streak(spec.name) == 0


def test_control_the_same_injected_rounds_count_for_a_legacy_entry(tmp_path, monkeypatch):
    """CONTROL: the injection itself is a real four-round lead. Only the challenger's
    registration makes it not count. (Built without the PR-4 module: a control must
    pass on the code before the change.)"""
    t = WeatherTournament(state_path=tmp_path / "s.json")
    t._current_regime = lambda: None  # type: ignore[method-assign]
    t.register_challenger(ChallengerSpec(name=BASE, parent_model_id="weather_v2"))
    t.state.challengers["wx_legacy"] = dataclasses.asdict(
        ChallengerSpec(name="wx_legacy", parent_model_id="weather_v2")
    ) | {"active": True}
    _inject_weekly(t, "wx_legacy", REG - timedelta(days=40), [0.9] * 4)
    assert len(t.rounds_for("wx_legacy")) == 4
    assert t._consecutive_lead_streak("wx_legacy") == 4


def test_a_scored_round_under_a_foreign_digest_never_counts(tmp_path, monkeypatch):
    wp, t, reg = _setup(tmp_path, monkeypatch)
    spec = _register(wp, t, reg, tmp_path, 0.5, 0.5)
    _inject_weekly(t, spec.name, REG + timedelta(days=1), [0.9] * 4, predictor_digest="f" * 64)
    assert t.rounds_for(spec.name) == []
    assert t._consecutive_lead_streak(spec.name) == 0
    with pytest.raises(ValueError, match="digest"):
        t.record_round(RoundResult(spec.name, AS_OF, 0.8, 2, 6, predictor_digest="f" * 64))


def test_control_the_registered_digest_does_count(tmp_path, monkeypatch):
    wp, t, reg = _setup(tmp_path, monkeypatch)
    spec = _register(wp, t, reg, tmp_path, 0.5, 0.5)
    _inject_weekly(
        t, spec.name, REG + timedelta(days=1), [0.9] * 4, predictor_digest=spec.predictor_digest
    )
    assert len(t.rounds_for(spec.name)) == 4
    assert t._consecutive_lead_streak(spec.name) == 4


def test_an_unscored_round_still_breaks_the_streak(tmp_path, monkeypatch):
    """A FAIL-CLOSED round carries no digest (it scored nothing). It must still END a
    streak, not vanish from it: a failed week is not laundered."""
    wp, t, reg = _setup(tmp_path, monkeypatch)
    spec = _register(wp, t, reg, tmp_path, 0.5, 0.5)
    d = spec.predictor_digest
    start = REG + timedelta(days=1)
    _inject_weekly(t, spec.name, start, [0.9, 0.9], predictor_digest=d)
    at = (start + timedelta(days=14)).isoformat()
    t.state.rounds.append(dataclasses.asdict(RoundResult(BASE, at, 0.70, 50, 50)))
    t.state.rounds.append(dataclasses.asdict(RoundResult(spec.name, at, None, 0, 0)))
    _inject_weekly(t, spec.name, start + timedelta(days=21), [0.9], predictor_digest=d)
    assert t._consecutive_lead_streak(spec.name) == 1


def test_a_window_straddling_registration_scores_only_forward_events(tmp_path, monkeypatch):
    """Registered 2026-09-22 00:00Z: the 09-21 pass predates θ, the 09-22 and 09-23
    passes do not. The baseline's round in the same run is untouched."""
    ev23 = _event(23, {"B67.5": 0.1, "B69.5": 0.9}, "B69.5", mids={"B67.5": 12, "B69.5": 88})
    db = _db_of(EV_A, EV_B, ev23)
    wp, t, reg = _setup(tmp_path, monkeypatch, at=datetime(2026, 9, 22, tzinfo=UTC))
    spec = _register(wp, t, reg, tmp_path, 0.5, 0.5)
    score = _scorer(monkeypatch, db)
    base = score(_payload(t, BASE), AS_OF)
    ch = score(_payload(t, spec.name), AS_OF)
    assert base.n_observations == 3
    assert ch.n_observations == 2
    assert " n_events_pre_registration=1 " in ch.notes
    assert sorted(k for k, *_ in ch.paired["events"]) == [
        "WX:DAILY_HIGH:2026-09-22:NY",
        "WX:DAILY_HIGH:2026-09-23:NY",
    ]
    assert dataclasses.asdict(base) == dataclasses.asdict(
        _scorer(monkeypatch, _db_of(EV_A, EV_B, ev23))({"challenger_name": BASE}, AS_OF)
    )


def test_an_event_predicted_at_the_registration_instant_is_forward(tmp_path, monkeypatch):
    """The boundary, from the accept side: forward means predicted AT or after the
    registration. The 09-21 pass is predicted at exactly 2026-09-21 12:00Z."""
    wp, t, reg = _setup(tmp_path, monkeypatch, at=datetime(2026, 9, 21, 12, 0, tzinfo=UTC))
    spec = _register(wp, t, reg, tmp_path, 0.5, 0.5)
    ch = _scorer(monkeypatch, _db_of(EV_A, EV_B))(_payload(t, spec.name), AS_OF)
    assert ch.n_observations == 2
    assert " n_events_pre_registration=0 " in ch.notes


# ── 16: the registry row and the artifact ─────────────────────────────────────────


def test_the_model_entry_and_params_json(tmp_path, monkeypatch):
    wp, t, reg = _setup(tmp_path, monkeypatch)
    spec = _register(wp, t, reg, tmp_path, 0.5, 0.5)
    entry = reg.get(spec.name)
    assert isinstance(entry, ModelEntry)
    assert (entry.domain, entry.version, entry.status) == ("weather", 1, "experimental")
    assert entry.path == str(tmp_path / "models" / spec.name)
    assert entry.n_features == 2 and entry.features == ["incumbent_p_yes", "yes_mid"]
    assert entry.hyperparams == spec.predictor
    assert entry.metrics == {
        "config_hash": spec.predictor_digest,
        "theta_list_sha": wp.FAMILY_THETAS_V1_SHA,
    }
    assert entry.parent_version == "weather_v2"
    assert entry.tags == ["weather_challenger", "weather_logit_blend_v1"]
    assert entry.registered_at == entry.trained_at == REG.isoformat()
    d = tmp_path / "models" / spec.name
    params = json.loads((d / "params.json").read_text())
    assert params["predictor"] == spec.predictor
    assert params["predictor_digest"] == spec.predictor_digest == entry.metrics["config_hash"]
    assert sorted(p.name for p in d.iterdir()) == ["params.json"]
    assert _scan_model_dir(d) is None, "a metrics.json would be filed as crypto by the scanner"


def test_the_registry_row_is_written_before_the_state_entry(tmp_path, monkeypatch):
    """If the state registration fails, the row survives: an orphaned experimental row
    is harmless and counted, a state entry with no row would be unpromotable."""
    wp, t, reg = _setup(tmp_path, monkeypatch, max_active=1)
    with pytest.raises(ValueError, match="max_active"):
        _register(wp, t, reg, tmp_path, 0.5, 0.5)
    name = wp.challenger_name(wp.predictor_digest(wp.canonical_predictor(0.5, 0.5)))
    assert reg.get(name) is not None
    assert name not in t.state.challengers
    assert wp.family_trial_count(reg) == 1


# ── the durable 12-θ budget ───────────────────────────────────────────────────────

TWELVE = [(a, b) for a in (0.0, 0.5, 1.0, 1.5) for b in (0.0, 0.75, 1.5)]


def test_the_thirteenth_theta_of_a_family_is_refused(tmp_path, monkeypatch):
    wp, t, reg = _setup(tmp_path, monkeypatch, max_active=20)
    for a, b in TWELVE:
        _register(wp, t, reg, tmp_path, a, b)
    assert wp.family_trial_count(reg) == 12
    thirteenth = wp.challenger_name(wp.predictor_digest(wp.canonical_predictor(0.25, 0.25)))
    with pytest.raises(wp.BudgetExhausted):
        _register(wp, t, reg, tmp_path, 0.25, 0.25)
    assert reg.get(thirteenth) is None
    assert thirteenth not in t.state.challengers
    assert not (tmp_path / "models" / thirteenth).exists()


def test_the_budget_survives_a_fresh_state_epoch(tmp_path, monkeypatch):
    """ "Never reset": a new state file (PR-3a moved weather to _venue_v2.json; a bar
    v3 could move it again) starts its roster at zero. The count must not."""
    wp, t, reg = _setup(tmp_path, monkeypatch, max_active=20)
    for a, b in TWELVE:
        _register(wp, t, reg, tmp_path, a, b)
    _, fresh, _ = _setup(tmp_path, monkeypatch, max_active=20, state="state_v3.json", registry=reg)
    with pytest.raises(wp.BudgetExhausted):
        _register(wp, fresh, reg, tmp_path, 0.25, 0.25)
    # A θ already counted may be registered into the new epoch: it spends nothing,
    # and its registry row (it may hold shadow_production by then) is not rewritten.
    reg.promote(
        wp.challenger_name(wp.predictor_digest(wp.canonical_predictor(1.0, 0.0))),
        "shadow_production",
    )
    spec = _register(wp, fresh, reg, tmp_path, 1.0, 0.0)
    assert spec.name in fresh.state.challengers
    assert reg.get(spec.name).status == "shadow_production"
    assert wp.family_trial_count(reg) == 12


def test_the_trial_count_is_the_same_after_an_epoch_change(tmp_path, monkeypatch):
    """tau 2026-09-25: the multiple-testing correction (PR-3b) reads the same durable
    count, so it computed after an epoch change must equal it computed before."""
    wp, t, reg = _setup(tmp_path, monkeypatch, max_active=20)
    for a, b in TWELVE[:5]:
        _register(wp, t, reg, tmp_path, a, b)
    before = wp.family_trial_count(reg)
    _, fresh, _ = _setup(tmp_path, monkeypatch, max_active=20, state="state_v3.json", registry=reg)
    _register(wp, fresh, reg, tmp_path, *TWELVE[0])
    assert wp.family_trial_count(reg) == before == 5


def test_other_models_in_the_registry_do_not_spend_the_budget(tmp_path, monkeypatch):
    wp, t, reg = _setup(tmp_path, monkeypatch)
    now = REG.isoformat()
    reg.register(
        ModelEntry("weather_v2", "weather", 2, "models/weather_v2", "production", now, now, 30)
    )
    reg.register(
        ModelEntry(
            "crypto_x",
            "crypto",
            1,
            "m",
            "experimental",
            now,
            now,
            3,
            tags=["weather_logit_blend_v1"],
        )
    )
    assert wp.family_trial_count(reg) == 0


# ── 17-19: the path ends at shadow, and the baseline does not move ────────────────


def test_must_survive_a_gate_clearing_challenger_is_still_latched(tmp_path, monkeypatch, archive):
    """MUST SURVIVE: PR-4 makes a challenger scoreable, not promotable. Under v2 the latch
    (RSI PR-2) refused it; under v3 the paired gate does: these rounds carry no paired
    record, so they are no evidence (G1, PAIRED_MISSING). Either way nothing moves."""
    wp, t, reg = _setup(tmp_path, monkeypatch)
    spec = _register(wp, t, reg, tmp_path, 0.5, 0.5)
    for i, ic in enumerate([0.75, 0.76, 0.74, 0.75]):
        at = (REG + timedelta(days=8 + 7 * i)).isoformat()
        t.record_round(RoundResult(BASE, at, 0.70, 50, 50))
        t.record_round(
            RoundResult(spec.name, at, ic, 50, 50, predictor_digest=spec.predictor_digest)
        )
    e = next(x for x in t.compute_leaderboard() if x.challenger_name == spec.name)
    ok, reason = Tournament.is_auto_promotable(t, e)
    assert ok and reason.code == ReasonCode.STRICT_GATES_PASS, (
        "the probe must clear the strict gates"
    )
    decisions = t.auto_promote_eligible(t.compute_leaderboard(), reg, _verdict_db=object())
    d = next(x for x in decisions if x.challenger_name == spec.name)
    assert d.promoted is False and d.reason.code == ReasonCode.PAIRED_MISSING
    assert reg.get(spec.name).status == "experimental"


def test_a_pr4_shadow_is_held_from_production_by_the_checked_in_config(tmp_path, monkeypatch):
    """DEPENDENCY PIN on #2329. A PR-4 row at shadow_production, older than the soak
    and beating production on the canary metric, under the REAL configs/autopilot.toml
    (weather inherits [defaults] live_gate_mode = "mandatory"). Weather has no live
    gate, so there is no live verdict, and under mandatory that must HOLD. Before #2329
    the canary promoted a weather shadow on the metric alone."""
    from sibyl.autopilot.retrain_loop import AutopilotConfig, canary_check

    wp, t, reg = _setup(tmp_path, monkeypatch, at=datetime.now(UTC) - timedelta(weeks=5))
    spec = _register(wp, t, reg, tmp_path, 0.5, 0.5)
    old = (datetime.now(UTC) - timedelta(weeks=30)).isoformat()
    reg.register(ModelEntry("weather_v2", "weather", 2, str(tmp_path), "production", old, old, 30))
    reg.promote(spec.name, "shadow_production")
    cfg = AutopilotConfig.load(REPO_ROOT / "configs" / "autopilot.toml")
    cfg.audit_path = str(tmp_path / "audit.jsonl")
    assert cfg.for_domain("weather").live_gate_mode == "mandatory"
    result = canary_check(
        "weather",
        cfg,
        reg,
        metric_lookup=lambda domain, model_id, metric: 0.12 if model_id == spec.name else 0.10,
    )
    assert result["decision"] != "promoted", result
    assert reg.get_production("weather").model_id == "weather_v2"
    assert reg.get(spec.name).status == "shadow_production"


#: ``asdict`` of the baseline's round on test_the_event_rule_is_pinned_for_model_market_
#: and_base_rate's fixture, captured at b748d5a68 (RSI PR-3a, before PR-4).
BASELINE_GOLDEN = (
    '{"challenger_name": "weather_v2_baseline", "cohort_label": "", "ic": 0.8983333333333333, '
    '"label_horizon_days": null, "n_observations": 2, "n_tickers": 9, "notes": '
    '"label=venue_determination scored=weather_baseline window=[2026-08-25T00:00:00+00:00,'
    "2026-09-24T00:00:00+00:00) n_events=2 n_legs=9 brier=0.1017 incomplete_pass_events=1 "
    "unpriced_legs=4 incoherent_passes=0 unfinalized_labels=0 market_brier=0.0567 "
    'n_quoted_events=2 base_rate_brier=0.1875 pred_std=0.1474", "pred_distinct_frac": '
    '0.8888888888888888, "pred_std": 0.14740554623801777, "round_at": '
    '"2026-09-24T00:00:00+00:00", "universe_hash": "31960944fd407771"}'
)
#: PR-4 adds two RoundResult fields; on the baseline's round both stay None.
PR4_ROUND_FIELDS = ("predictor_digest", "paired")
#: ``weather-venue-bar-v2``'s digest at b748d5a68. PR-4 registered no new bar; PR-3b
#: registers v3 and leaves v2 byte-for-byte.
BAR_DIGEST_AT_PR3A = "d21713fb6c196f80"


def test_must_survive_the_baseline_round_is_byte_identical():
    """MUST SURVIVE. Every field the baseline's round had before PR-4 is byte-for-byte
    the same, and the two fields PR-4 adds are None on it. The bar does not move."""
    from .test_weather_venue_fitness import SIX, _score

    full = {"T62": 0.05, "B62.5": 0.15, "B64.5": 0.40, "B66.5": 0.25, "B68.5": 0.10, "T69": 0.05}
    full_mids = {"T62": 5, "B62.5": 10, "B64.5": 60, "B66.5": 15, "B68.5": 5, "T69": 5}
    part, _ = _event(21, {"B64.5": 0.30, "B66.5": 0.50}, "B66.5", mids={"B64.5": 20, "B66.5": 60})
    ladder = _ladder("KXHIGHNY-26SEP21-B66.5", legs=tuple(f"KXHIGHNY-26SEP21-{leg}" for leg in SIX))
    r = _score(_db_of(_event(22, full, "B64.5", mids=full_mids), (part, ladder)))
    d = dataclasses.asdict(r)
    added = {k: d.pop(k) for k in PR4_ROUND_FIELDS if k in d}
    assert json.dumps(d, sort_keys=True) == BASELINE_GOLDEN
    assert all(v is None for v in added.values())
    assert WEATHER_PROMOTION_BAR_V2.digest() == BAR_DIGEST_AT_PR3A


# ── the weekly round path, end to end ─────────────────────────────────────────────


def test_the_weekly_round_scores_the_baseline_and_the_challenger_from_the_same_rows(
    tmp_path, monkeypatch
):
    wp, t, reg = _setup(tmp_path, monkeypatch)
    spec = _register(wp, t, reg, tmp_path, 0.5, 0.5)
    mod = _round_script()
    outcomes = mod.score_active_challengers(
        domain="weather",
        tournament=t,
        scorer=_scorer(monkeypatch, _db_of(EV_A, EV_B)),
        as_of=AS_OF,
        dry_run=False,
    )
    assert sorted(o.challenger_name for o in outcomes if not o.skipped) == sorted([BASE, spec.name])
    (base,) = t.rounds_for(BASE)
    (ch,) = t.rounds_for(spec.name)
    assert ch.predictor_digest == spec.predictor_digest
    assert ch.paired["baseline_brier"] == pytest.approx(1.0 - base.ic, abs=1e-12)
    assert not math.isclose(ch.ic, base.ic), "θ=(.5, .5) is a different forecast"
    board = {e.challenger_name: e for e in t.compute_leaderboard()}
    assert board[spec.name].n_rounds == 1


# ── state files: the new fields only where set (tau's ruling 2026-09-25) ──────────

GOLDENS = Path(__file__).parent / "fixtures" / "pr4_state_goldens"


def _masked(path: Path) -> str:
    """The state file's text with its wall-clock ``last_updated`` masked."""
    return re.sub(r'"last_updated": "[^"]*"', '"last_updated": "<masked>"', path.read_text())


def test_must_survive_other_domains_state_files_are_byte_identical(tmp_path):
    """MUST SURVIVE. An equities state file and a weather BASELINE's state file,
    written through register_challenger and record_round, are byte-for-byte what they
    were at b748d5a68 (goldens captured there, identical at 66cd71a2c). RSI PR-4's
    fields are persisted only when set, so no other domain's file grows null keys."""
    e = EquityTournament(state_path=tmp_path / "e.json")
    e.register_challenger(
        ChallengerSpec(
            name="v7-golden",
            parent_model_id="equities_v7",
            created_at="2026-09-01T00:00:00+00:00",
            hyperparams={"num_leaves": 31},
            tags=["t"],
        )
    )
    e.record_round(
        RoundResult(
            "v7-golden",
            "2026-09-08T00:00:00+00:00",
            0.05,
            120,
            60,
            cohort_label="c",
            notes="n",
            pred_std=0.1,
            pred_distinct_frac=0.9,
            label_horizon_days=5,
            universe_hash="abcd",
        )
    )
    w = WeatherTournament(state_path=tmp_path / "w.json")
    w.register_challenger(
        ChallengerSpec(
            name=BASE, parent_model_id="weather_v2", created_at="2026-09-01T00:00:00+00:00"
        )
    )
    w.record_round(
        RoundResult(
            BASE,
            "2026-09-08T00:00:00+00:00",
            0.8,
            11,
            63,
            notes="n",
            pred_std=0.2,
            pred_distinct_frac=0.5,
            universe_hash="ef01",
        )
    )
    assert _masked(tmp_path / "e.json") == (GOLDENS / "equities_state_b748d5a68.json").read_text()
    assert (
        _masked(tmp_path / "w.json")
        == (GOLDENS / "weather_baseline_state_b748d5a68.json").read_text()
    )


def test_a_challengers_record_carries_its_fields_and_a_baselines_does_not(tmp_path, monkeypatch):
    wp, t, reg = _setup(tmp_path, monkeypatch)
    spec = _register(wp, t, reg, tmp_path, 0.5, 0.5)
    _round_script().score_active_challengers(
        domain="weather",
        tournament=t,
        scorer=_scorer(monkeypatch, _db_of(EV_A, EV_B)),
        as_of=AS_OF,
        dry_run=False,
    )
    state = json.loads((tmp_path / "state.json").read_text())
    new_spec_keys = {"predictor", "predictor_digest", "registered_at"}
    assert new_spec_keys <= set(state["challengers"][spec.name])
    assert not new_spec_keys & set(state["challengers"][BASE])
    rounds = {r["challenger_name"]: r for r in state["rounds"]}
    assert {"predictor_digest", "paired"} <= set(rounds[spec.name])
    assert not {"predictor_digest", "paired"} & set(rounds[BASE])


def test_loaders_take_records_with_or_without_the_new_fields(tmp_path, monkeypatch):
    """Tolerant both ways: a record an intermediate writer left with explicit nulls,
    and one from before PR-4 with no such keys, both load and read back."""
    _, t, _ = _setup(tmp_path, monkeypatch)
    with_nulls = dataclasses.asdict(
        RoundResult(BASE, (REG + timedelta(days=1)).isoformat(), 0.7, 50, 50)
    )
    without = dict(with_nulls, round_at=(REG + timedelta(days=8)).isoformat())
    del without["predictor_digest"], without["paired"]
    t.state.rounds += [with_nulls, without]
    t.state.save(tmp_path / "state.json")
    reloaded = WeatherTournament(state_path=tmp_path / "state.json")
    assert [r.ic for r in reloaded.rounds_for(BASE)] == [0.7, 0.7]
    assert [s.name for s in reloaded.list_challengers()] == [BASE]


class _PromoteSpy:
    def __init__(self) -> None:
        self.promoted: list[tuple[str, str]] = []

    def get(self, model_id: str) -> Any:
        return None

    def promote(self, model_id: str, to_status: str) -> None:
        self.promoted.append((model_id, to_status))


def test_a_legacy_entry_in_a_real_state_file_is_unscored_and_never_promotes(
    tmp_path, monkeypatch, archive
):
    """tau 2026-09-25: "legacy" must not become a bypass. A predictor-less challenger
    in a state file written BEFORE PR-4 (no PR-4 keys at all) is loaded, driven through
    the real weekly round path four times, and gated: every round is unscored, the
    decision is NO_MEAN_IC archived INSUFFICIENT, and nothing is promoted."""
    legacy = dataclasses.asdict(ChallengerSpec(name="wx_old", parent_model_id="weather_v2"))
    for key in ("predictor", "predictor_digest", "registered_at"):
        legacy.pop(key, None)
    base = {
        k: v
        for k, v in dataclasses.asdict(
            ChallengerSpec(name=BASE, parent_model_id="weather_v2")
        ).items()
        if k not in ("predictor", "predictor_digest", "registered_at")
    }
    (tmp_path / "old.json").write_text(
        json.dumps(
            {
                "challengers": {BASE: base | {"active": True}, "wx_old": legacy | {"active": True}},
                "rounds": [],
                "last_updated": "2026-09-20T00:00:00+00:00",
                "schema_version": 1,
                "cumulative_trials": 2,
            }
        )
    )
    t = WeatherTournament(state_path=tmp_path / "old.json")
    t._current_regime = lambda: None  # type: ignore[method-assign]
    scorer = _scorer(monkeypatch, _db_of(EV_A, EV_B))
    for i in range(4):
        as_of = (datetime.fromisoformat(AS_OF) + timedelta(days=7 * i)).isoformat()
        _round_script().score_active_challengers(
            domain="weather", tournament=t, scorer=scorer, as_of=as_of, dry_run=False
        )
    old_rounds = t.rounds_for("wx_old")
    assert len(old_rounds) == 4 and all(r.ic is None for r in old_rounds)
    assert all(r.ic is not None for r in t.rounds_for(BASE))
    spy = _PromoteSpy()
    decisions = t.auto_promote_eligible(t.compute_leaderboard(), spy, _verdict_db=object())
    d = next(x for x in decisions if x.challenger_name == "wx_old")
    assert d.promoted is False and d.reason.code == ReasonCode.NO_MEAN_IC
    assert next(r for r in archive if r["subject_id"] == "wx_old")["outcome"] == "INSUFFICIENT"
    assert spy.promoted == []


# ── PR-4 round 2: one door, one count ────────────────────────────────────────────


def test_a_direct_registration_without_a_registry_row_is_refused(tmp_path, monkeypatch):
    """Round 1 (Gemini, Grok, DeepSeek; confirmed at 45348360f): a valid θ called straight
    into register_challenger reached the roster with no registry row, so it escaped the
    12-θ budget and the trial count. Refused with no registry, and with one lacking the
    row; nothing written to either."""
    wp, t, reg = _setup(tmp_path, monkeypatch)
    spec = _spec(wp, 0.5, 0.5)
    with pytest.raises(ValueError, match="no registry to check"):
        t.register_challenger(spec)
    with pytest.raises(ValueError, match="no weather_logit_blend_v1 registry row"):
        t.register_challenger(spec, registry=reg)
    assert list(t.state.challengers) == [BASE]
    assert reg.list_all() == [] and wp.family_trial_count(reg) == 0


@pytest.mark.parametrize(
    "over",
    [{"metrics": {"config_hash": "0" * 64}}, {"tags": ["weather_challenger"]}],
    ids=["another-digest", "outside-the-family"],
)
def test_a_row_that_is_not_this_thetas_does_not_open_the_door(tmp_path, monkeypatch, over):
    """The row must be the FAMILY's, under the θ's own digest: a same-named row for
    another θ, or one the family does not count, is not a registration."""
    wp, t, reg = _setup(tmp_path, monkeypatch)
    _row(wp, reg, tmp_path, 0.5, 0.5, **over)
    with pytest.raises(ValueError, match="no weather_logit_blend_v1 registry row"):
        t.register_challenger(_spec(wp, 0.5, 0.5), registry=reg)
    assert list(t.state.challengers) == [BASE]


def test_a_state_entry_without_a_registry_row_is_never_adopted(tmp_path, monkeypatch):
    """A θ on the roster with no row (a state file written before the door, or edited)
    is not taken into the family by a later registration of the same θ: that would
    keep its OLD registration time, from before anyone counted it. Refused, and no row
    is written for it."""
    wp, t, reg = _setup(tmp_path, monkeypatch)
    spec = _spec(wp, 0.5, 0.5)
    off_book = dataclasses.asdict(spec) | {
        "registered_at": "2026-09-01T00:00:00+00:00",
        "active": True,
    }
    state = json.loads((tmp_path / "state.json").read_text())
    state["challengers"][spec.name] = off_book
    (tmp_path / "state.json").write_text(json.dumps(state))
    t2 = WeatherTournament(state_path=tmp_path / "state.json")
    with pytest.raises(ValueError, match="already registered"):
        _register(wp, t2, reg, tmp_path, 0.5, 0.5)
    assert reg.list_all() == []
    assert t2.state.challengers[spec.name]["registered_at"] == "2026-09-01T00:00:00+00:00"


@pytest.mark.parametrize("domain", ["weather", "equities"])
def test_a_foreign_row_under_the_thetas_name_is_never_overwritten(tmp_path, monkeypatch, domain):
    """A row the family does not own, under the name θ derives, is refused, not
    upserted over: the check runs under the lock, on every row in every domain."""
    wp, t, reg = _setup(tmp_path, monkeypatch)
    name = wp.challenger_name(wp.predictor_digest(wp.canonical_predictor(0.5, 0.5)))
    foreign = _row(wp, reg, tmp_path, 0.5, 0.5, domain=domain, tags=[], description="foreign")
    assert foreign.model_id == name
    with pytest.raises(ValueError, match="already exists"):
        _register(wp, t, reg, tmp_path, 0.5, 0.5)
    assert reg.get(name) == foreign
    assert list(t.state.challengers) == [BASE] and wp.family_trial_count(reg) == 0


def test_the_trial_count_is_distinct_digests_and_never_capped(tmp_path):
    """Round 1 (OpenAI): capping the count at the budget survived. 13 θ written
    straight into the registry are 13 trials, and the deflation must see all of them.
    A second row under the same digest is the same θ, and a row with no digest still
    counts."""
    wp = _wp()
    reg = ModelRegistry(path=tmp_path / "registry.json", backend="json")
    for i in range(13):
        _row(wp, reg, tmp_path, i / 10, 0.25)
    assert wp.family_trial_count(reg) == 13
    dup = _row(wp, reg, tmp_path, 0.0, 0.25, model_id="weather_blend_dup")
    assert (
        dup.metrics["config_hash"]
        == reg.get(wp.challenger_name(dup.metrics["config_hash"])).metrics["config_hash"]
    )
    assert wp.family_trial_count(reg) == 13
    _row(wp, reg, tmp_path, 0.0, 0.25, model_id="weather_blend_nohash", metrics={})
    assert wp.family_trial_count(reg) == 14


def test_the_budget_is_spent_by_distinct_theta_not_by_rows(tmp_path, monkeypatch):
    """11 distinct θ and a twelfth row repeating one of them leave ONE slot, not zero;
    once 12 distinct θ exist, the next is refused."""
    wp, t, reg = _setup(tmp_path, monkeypatch)
    for i in range(11):
        _row(wp, reg, tmp_path, i / 10, 0.75)
    _row(wp, reg, tmp_path, 0.0, 0.75, model_id="weather_blend_dup")
    _register(wp, t, reg, tmp_path, 1.5, 1.5)
    assert wp.family_trial_count(reg) == 12
    with pytest.raises(wp.BudgetExhausted):
        _register(wp, t, reg, tmp_path, 1.4, 1.5)
    assert wp.family_trial_count(reg) == 12


class _TxnDB:
    """A PG stand-in recording each statement and the transaction it ran in."""

    def __init__(self) -> None:
        self.log: list[tuple[int, str, Any]] = []
        self.committed: list[int] = []
        self._txn = 0
        #: What the INSERT reports: 1 row, or 0 when the id was already taken.
        self.inserted = 1

    def transaction(self) -> Any:
        import contextlib

        @contextlib.contextmanager
        def cm() -> Any:
            self._txn += 1
            n = self._txn
            yield _TxnConn(self, n)
            self.committed.append(n)

        return cm()


class _TxnConn:
    def __init__(self, db: _TxnDB, n: int) -> None:
        self.db, self.n = db, n

    def cursor(self) -> Any:
        return _TxnCursor(self.db, self.n)


class _TxnCursor:
    description = [("model_id",)]

    def __init__(self, db: _TxnDB, n: int) -> None:
        self.db, self.n = db, n
        self.rowcount = -1

    def __enter__(self) -> _TxnCursor:
        return self

    def __exit__(self, *exc: Any) -> None:
        return None

    def execute(self, sql: str, params: Any = None) -> None:
        self.db.log.append((self.n, " ".join(sql.split()), params))
        if sql.lstrip().startswith("INSERT"):
            self.rowcount = self.db.inserted

    def fetchall(self) -> list[tuple[Any, ...]]:
        return []


def test_the_count_and_the_insert_hold_one_advisory_lock(tmp_path):
    """Round 1 (OpenAI, DeepSeek, GLM, Kimi): the budget was checked then acted on.
    On PG the lock, the read, the check and the upsert run in ONE transaction, on the
    family's own key; a refusal writes nothing. (Two real writers against PG:
    tests/integration/test_weather_family_budget_pg.py.)

    The key is the GOLDEN literal, never recomputed with _advisory_key itself (round 2:
    Grok, DeepSeek, GLM). A per-process salted hash(name) passed a recomputed assert,
    and then the weekly unit and a manual run would lock DIFFERENT keys."""
    wp = _wp()
    db = _TxnDB()
    reg = ModelRegistry(backend="pg", db=db)
    entry = _row(wp, ModelRegistry(path=tmp_path / "r.json", backend="json"), tmp_path, 0.5, 0.5)
    seen: list[list[ModelEntry]] = []
    reg.register_counted(entry, lock_key=wp.FAMILY_TAG, admit=seen.append)
    assert [(n, sql.split(" (")[0]) for n, sql, _ in db.log] == [
        (1, "SELECT pg_advisory_xact_lock(%s)"),
        (1, "SELECT * FROM model_registry ORDER BY domain, version"),
        (1, "INSERT INTO model_registry"),
    ]
    assert db.log[0][2] == (2178430227379367816,)
    assert db.log[2][1].endswith("ON CONFLICT (model_id) DO NOTHING")
    assert "DO UPDATE" not in db.log[2][1]
    assert db.log[2][2][0] == entry.model_id and seen == [[]] and db.committed == [1]

    def refuse(rows: list[ModelEntry]) -> None:
        raise wp.BudgetExhausted("full")

    with pytest.raises(wp.BudgetExhausted):
        reg.register_counted(entry, lock_key=wp.FAMILY_TAG, admit=refuse)
    assert [sql[:6] for n, sql, _ in db.log if n == 2] == ["SELECT", "SELECT"]
    assert db.committed == [1]

    # Round 2 (OpenAI, DeepSeek): the lock serialises only the callers that take it.
    # An id some other writer took between the read and the insert inserts nothing,
    # and that is a refusal, never an overwrite.
    db.inserted = 0
    with pytest.raises(ValueError, match="already exists; register_counted never updates"):
        reg.register_counted(entry, lock_key=wp.FAMILY_TAG, admit=seen.append)
    assert db.committed == [1]


def test_the_lock_key_is_the_same_in_every_process():
    """The key two processes compute must agree whatever their hash seed. Two fresh
    interpreters under different PYTHONHASHSEEDs both print the golden literal."""
    import os
    import subprocess

    code = (
        "from sibyl.models.registry import _advisory_key as k; print(k('weather_logit_blend_v1'))"
    )
    keys = {
        subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            check=True,
            env={**os.environ, "PYTHONHASHSEED": seed},
        ).stdout.strip()
        for seed in ("1", "2")
    }
    assert keys == {"2178430227379367816"}


def test_a_json_registry_never_overwrites_a_row_taken_after_the_check(tmp_path):
    """JSON: the same insert-only contract. A row that appears under the id after the
    check passed is refused, not replaced."""
    wp = _wp()
    reg = ModelRegistry(path=tmp_path / "registry.json", backend="json")
    entry = _row(wp, ModelRegistry(path=tmp_path / "r.json", backend="json"), tmp_path, 0.5, 0.5)
    foreign = dataclasses.replace(entry, tags=[], description="foreign")

    def admit_then_someone_writes(rows: list[ModelEntry]) -> None:
        reg.register(foreign)

    with pytest.raises(ValueError, match="already exists; register_counted never updates"):
        reg.register_counted(entry, lock_key=wp.FAMILY_TAG, admit=admit_then_someone_writes)
    assert reg.get(entry.model_id) == foreign


def test_register_weather_challenger_counts_under_the_family_lock(tmp_path, monkeypatch):
    """The one door takes the family's lock and re-counts under it."""
    wp, t, reg = _setup(tmp_path, monkeypatch)
    calls: list[str] = []
    real = reg.register_counted

    def spy(entry: ModelEntry, *, lock_key: str, admit: Any) -> None:
        calls.append(lock_key)
        real(entry, lock_key=lock_key, admit=admit)

    monkeypatch.setattr(reg, "register_counted", spy)
    _register(wp, t, reg, tmp_path, 0.5, 0.5)
    assert calls == ["weather_logit_blend_v1"]


def _reshape(monkeypatch: pytest.MonkeyPatch, event_day: str, shape: str) -> None:
    """Hand every scorer one event the family cannot transform, through the loader:
    ``lone-rest`` keeps only its first cell and makes it the rest cell (no priced
    cell); ``two-rest`` makes its first two cells rest cells."""
    real = wf.load_weather_fitness_rows

    def load(db: Any, **kw: Any) -> Any:
        pop = real(db, **kw)
        hit = [i for i, r in enumerate(pop.rows) if event_day in r.contract_id]
        assert len(hit) == 3, "the three-leg event is in the population"
        for i in hit[:2]:
            pop.rows[i] = dataclasses.replace(pop.rows[i], is_rest=True)
        if shape == "lone-rest":
            pop.rows = [r for i, r in enumerate(pop.rows) if i not in hit[1:]]
        return pop

    monkeypatch.setattr(wf, "load_weather_fitness_rows", load)


@pytest.mark.parametrize("shape", ["lone-rest", "two-rest"])
def test_an_event_the_family_cannot_shape_fails_the_round_closed(tmp_path, monkeypatch, shape):
    """Round 1 (GLM, Kimi). predict_event's plain ValueError escaped the scorer, and
    the round script SKIPPED the challenger (scorer_failed), so its week was not
    recorded and could not end a lead streak. Through the real weekly path: the
    challenger's week is recorded FAIL-CLOSED, and the baseline's is recorded too."""
    wp, t, reg = _setup(tmp_path, monkeypatch)
    spec = _register(wp, t, reg, tmp_path, 0.5, 0.5)
    _reshape(monkeypatch, "26SEP22", shape)
    outcomes = _round_script().score_active_challengers(
        domain="weather",
        tournament=t,
        scorer=_scorer(monkeypatch, _db_of(EV_A, EV_B)),
        as_of=AS_OF,
        dry_run=False,
    )
    assert [o.skipped for o in outcomes] == [False, False], [o.skip_reason for o in outcomes]
    (ch,) = t.rounds_for(spec.name)
    assert ch.ic is None and ch.notes.startswith("FAIL-CLOSED predictor output: ")
    (base,) = t.rounds_for(BASE)
    assert base.ic is not None


def test_a_forged_ticket_cannot_arm_a_legacy_entry(tmp_path, monkeypatch):
    """Round 1 (DeepSeek, GLM). The lift must also CLEAR a ticket's predictor when the
    registered spec has none: a predictor-less legacy entry plus a ticket carrying a
    predictor, its digest and a registration time must not score as that θ."""
    wp = _wp()
    legacy = dataclasses.asdict(ChallengerSpec(name="wx_old", parent_model_id="weather_v2"))
    for key in ("predictor", "predictor_digest", "registered_at"):
        legacy.pop(key, None)
    (tmp_path / "old.json").write_text(
        json.dumps(
            {
                "challengers": {"wx_old": legacy | {"active": True}},
                "rounds": [],
                "last_updated": "2026-09-20T00:00:00+00:00",
                "schema_version": 1,
                "cumulative_trials": 1,
            }
        )
    )
    t = WeatherTournament(state_path=tmp_path / "old.json")
    forged = wp.canonical_predictor(1.5, 1.5)
    ticket = MagicMock()
    ticket.ticket_id = 8
    ticket.payload = {
        "domain": "weather",
        "challenger_name": "wx_old",
        "predictor": forged,
        "predictor_digest": wp.predictor_digest(forged),
        "registered_at": "2026-01-01T00:00:00+00:00",
    }
    out = _round_script().process_ticket(
        ticket,
        target_domain="weather",
        tournament=t,
        scorer=_scorer(monkeypatch, _db_of(EV_A, EV_B)),
        queue=MagicMock(),
        as_of=AS_OF,
        dry_run=False,
    )
    assert out.skipped is False, out.skip_reason
    (r,) = t.rounds_for("wx_old")
    assert r.ic is None and r.predictor_digest is None
    assert "no predictor" in r.notes


@pytest.mark.parametrize("axis", ["a", "b"])
def test_negative_zero_is_zero(tmp_path, monkeypatch, axis):
    """Round 1 (Kimi). -0.0 and 0.0 are one θ: one digest, one name, and the second
    spelling is refused as already registered rather than spending a second slot."""
    wp, t, reg = _setup(tmp_path, monkeypatch)
    pos = {"a": 0.5, "b": 0.5} | {axis: 0.0}
    neg = {"a": 0.5, "b": 0.5} | {axis: -0.0}
    d = wp.predictor_digest(wp.canonical_predictor(**pos))
    assert wp.predictor_digest(wp.canonical_predictor(**neg)) == d
    _register(wp, t, reg, tmp_path, **pos)
    with pytest.raises(ValueError, match="already registered"):
        _register(wp, t, reg, tmp_path, **neg)
    assert wp.family_trial_count(reg) == 1


def test_the_family_constants_are_pinned_whole():
    """Round 1 (Mistral): EPS "died" only because the perturbation test used the
    mutant's own value. Everything the digest and the budget read, whole, as the bar
    is pinned whole."""
    wp = _wp()
    Cell = wp.Cell
    assert {
        "FAMILY": wp.FAMILY,
        "FAMILY_VERSION": wp.FAMILY_VERSION,
        "FAMILY_TAG": wp.FAMILY_TAG,
        "CHALLENGER_TAG": wp.CHALLENGER_TAG,
        "PARENT_MODEL_ID": wp.PARENT_MODEL_ID,
        "EPS": wp.EPS,
        "REST_RULE": wp.REST_RULE,
        "THETA_BOUNDS": wp.THETA_BOUNDS,
        "C_FIXED": wp.C_FIXED,
        "FAMILY_BUDGET": wp.FAMILY_BUDGET,
        "NAME_PREFIX": wp.NAME_PREFIX,
        "incumbent_epoch": wf.WEATHER_FITNESS_EPOCH_UTC,
    } == {
        "FAMILY": "weather_logit_blend",
        "FAMILY_VERSION": 1,
        "FAMILY_TAG": "weather_logit_blend_v1",
        "CHALLENGER_TAG": "weather_challenger",
        "PARENT_MODEL_ID": "weather_v2",
        "EPS": 0.0001,
        "REST_RULE": "incumbent_fixed",
        "THETA_BOUNDS": {"a": (0.0, 1.5), "b": (0.0, 1.5)},
        "C_FIXED": 0.0,
        "FAMILY_BUDGET": 12,
        "NAME_PREFIX": "weather_blend_",
        "incumbent_epoch": datetime(2026, 9, 20, 16, 28, 15, tzinfo=UTC),
    }
    assert wp._PROBE_EVENTS == (
        (Cell(0.10, 0.12, False), Cell(0.55, 0.60, False), Cell(0.35, 0.30, False)),
        (Cell(0.05, 0.02, False), Cell(0.70, 0.81, False), Cell(0.25, None, True)),
        (Cell(0.00005, 0.0, False), Cell(0.99995, 1.0, False)),
    )
    assert wp._PROBE_GRID == ((1.0, 0.0), (0.0, 1.0), (0.5, 0.5), (1.5, 1.5), (0.0, 0.0))


def test_a_resumed_registration_restores_a_missing_params_json(tmp_path, monkeypatch):
    """Round 1 (Kimi, LOW). A crash between the registry row and params.json left the
    row without its artifact, and nothing ever wrote it. The next registration of the
    θ (a new state epoch) writes it exactly as the first would have."""
    wp, t, reg = _setup(tmp_path, monkeypatch)
    spec = _register(wp, t, reg, tmp_path, 0.5, 0.5)
    params = tmp_path / "models" / spec.name / "params.json"
    first = params.read_text()
    params.unlink()
    # A day later, so a rewrite stamped "now" instead of the row's own time is caught.
    _, t2, _ = _setup(
        tmp_path, monkeypatch, at=REG + timedelta(days=1), state="epoch2.json", registry=reg
    )
    _register(wp, t2, reg, tmp_path, 0.5, 0.5)
    assert params.read_text() == first


def test_a_resume_refuses_an_artifact_naming_another_theta(tmp_path, monkeypatch):
    wp, t, reg = _setup(tmp_path, monkeypatch)
    spec = _register(wp, t, reg, tmp_path, 0.5, 0.5)
    params = tmp_path / "models" / spec.name / "params.json"
    params.write_text(json.dumps({"predictor_digest": "0" * 64}))
    _, t2, _ = _setup(tmp_path, monkeypatch, state="epoch2.json", registry=reg)
    with pytest.raises(ValueError, match="names digest"):
        _register(wp, t2, reg, tmp_path, 0.5, 0.5)
    assert spec.name not in t2.state.challengers


# ── PR-4 round 3 ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("has_row", [False, True], ids=["unregistered", "control-registered"])
def test_an_unregistered_roster_entry_is_not_scored(tmp_path, monkeypatch, has_row):
    """Round 2 (OpenAI, DeepSeek). The door refuses to register a θ without its
    family row, but a hand-edited or pre-door state file could still hold one, and it
    was SCORED every week, outside K. It is refused before any ledger row is read, and
    its week is recorded unscored with the reason, through the real weekly path. The
    control is the same entry WITH its row: scored."""
    wp, t, reg = _setup(tmp_path, monkeypatch)
    spec = _spec(wp, 0.5, 0.5)
    if has_row:
        _row(wp, reg, tmp_path, 0.5, 0.5)
    state = json.loads((tmp_path / "state.json").read_text())
    state["challengers"][spec.name] = dataclasses.asdict(spec) | {
        "registered_at": REG.isoformat(),
        "active": True,
    }
    (tmp_path / "state.json").write_text(json.dumps(state))
    t2 = WeatherTournament(state_path=tmp_path / "state.json")
    t2._current_regime = lambda: None  # type: ignore[method-assign]
    db = _db_of(EV_A, EV_B)
    scorer = _scorer(monkeypatch, db)
    direct = scorer(_payload(t2, spec.name), AS_OF)
    if has_row:
        assert direct.ic is not None
        return
    assert direct.ic is None and db.calls == []
    assert direct.notes.startswith(
        f"UNREGISTERED (not scored): {spec.name!r} has no weather_logit_blend_v1 registry row"
    )
    outcomes = _round_script().score_active_challengers(
        domain="weather", tournament=t2, scorer=scorer, as_of=AS_OF, dry_run=False
    )
    assert [o.skipped for o in outcomes] == [False, False]
    (r,) = t2.rounds_for(spec.name)
    assert r.ic is None and r.notes == direct.notes
    (base,) = t2.rounds_for(BASE)
    assert base.ic is not None


def _psycopg2_outage() -> Exception:
    import psycopg2

    return psycopg2.OperationalError("server closed the connection unexpectedly")


class _Unforeseen(Exception):
    """An exception no one anticipated. A catch narrowed to any named list of types
    lets it escape (a carve-out re-raising some OTHER specific type still survives; no
    finite test closes that)."""


@pytest.mark.parametrize("where", ["build", "read"])
@pytest.mark.parametrize(
    "exc",
    [
        lambda: OSError("registry down"),
        lambda: RuntimeError("registry down"),
        lambda: ValueError("Expecting value: line 1 column 1 (char 0)"),
        _psycopg2_outage,
        lambda: _Unforeseen("nobody expected this"),
    ],
    ids=[
        "OSError",
        "RuntimeError",
        "read-time-ValueError",
        "psycopg2-OperationalError",
        "unforeseen",
    ],
)
def test_an_unreadable_registry_scores_nothing(tmp_path, monkeypatch, where, exc):
    """Unreadable is not unregistered, and it is no evidence either: FAIL-CLOSED, and no
    ledger row is read. Whether the registry fails to BUILD or builds and fails to
    READ (RSI PR-4 r3: the second read escaped the catch), and whatever it raises: a
    PG outage is psycopg2's OperationalError, which is not an OSError, and a corrupt
    JSON registry raises a ValueError that must not read as "unregistered". Through
    the weekly path the week is recorded unscored and the baseline is scored."""
    wp, t, reg = _setup(tmp_path, monkeypatch)
    spec = _register(wp, t, reg, tmp_path, 0.5, 0.5)
    err = exc()

    def fail(*a: Any, **kw: Any) -> Any:
        raise err

    if where == "build":
        monkeypatch.setattr(wp, "scoring_registry", fail)
    else:
        monkeypatch.setattr(reg, "list_all", fail)
    db = _db_of(EV_A, EV_B)
    scorer = _scorer(monkeypatch, db)
    r = scorer(_payload(t, spec.name), AS_OF)
    assert r.ic is None and db.calls == []
    assert r.notes == f"FAIL-CLOSED registry unreadable: {type(err).__name__}: {err}"
    outcomes = _round_script().score_active_challengers(
        domain="weather", tournament=t, scorer=scorer, as_of=AS_OF, dry_run=False
    )
    assert [o.skipped for o in outcomes] == [False, False]
    (ch,) = t.rounds_for(spec.name)
    assert ch.ic is None and ch.notes == r.notes
    (base,) = t.rounds_for(BASE)
    assert base.ic is not None


@pytest.mark.parametrize(
    "second",
    [lambda: OSError("registry went away"), lambda: ValueError("corrupt on re-read")],
    ids=["then-OSError", "then-ValueError"],
)
def test_the_registry_is_read_once(tmp_path, monkeypatch, second):
    """RSI PR-4 r3 read the registry TWICE: a probe inside the catch, then the row
    check's own read outside it. A backend that answers the first read and fails the
    second crashed the challenger's week (an OSError escaped) or mislabelled it
    UNREGISTERED (a ValueError). One read now decides it: this registered challenger
    is scored, and the backend was asked once."""
    wp, t, reg = _setup(tmp_path, monkeypatch)
    spec = _register(wp, t, reg, tmp_path, 0.5, 0.5)
    real = reg.list_all
    calls: list[int] = []

    def answers_once(*a: Any, **kw: Any) -> Any:
        calls.append(1)
        if len(calls) > 1:
            raise second()
        return real(*a, **kw)

    monkeypatch.setattr(reg, "list_all", answers_once)
    r = _scorer(monkeypatch, _db_of(EV_A, EV_B))(_payload(t, spec.name), AS_OF)
    assert r.ic is not None, r.notes
    assert len(calls) == 1


@pytest.mark.parametrize("where", ["build", "read"])
def test_an_interrupt_is_never_swallowed_as_unreadable(tmp_path, monkeypatch, where):
    """The catch is Exception, not BaseException: an operator's Ctrl-C stops the round."""
    wp, t, reg = _setup(tmp_path, monkeypatch)
    spec = _register(wp, t, reg, tmp_path, 0.5, 0.5)

    def interrupt(*a: Any, **kw: Any) -> Any:
        raise KeyboardInterrupt

    if where == "build":
        monkeypatch.setattr(wp, "scoring_registry", interrupt)
    else:
        monkeypatch.setattr(reg, "list_all", interrupt)
    with pytest.raises(KeyboardInterrupt):
        _scorer(monkeypatch, _db_of(EV_A, EV_B))(_payload(t, spec.name), AS_OF)


def test_the_scoring_registry_follows_the_process_environment(tmp_path, monkeypatch):
    """The hook itself, unpatched (RSI PR-4 r3: every other test replaces it). JSON: the
    registry in the weekly unit's cwd. PG: the backend is PG, built lazily, and no
    connection is made here."""
    wp = _wp()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SIBYL_REGISTRY_BACKEND", "json")
    on_disk = ModelRegistry(path=tmp_path / "models" / "registry.json", backend="json")
    row = _row(wp, on_disk, tmp_path, 0.5, 0.5)
    got = wp.scoring_registry()
    assert got._backend == "json"
    assert [e.model_id for e in got.list_all()] == [row.model_id]
    monkeypatch.setenv("SIBYL_REGISTRY_BACKEND", "pg")
    pg = wp.scoring_registry()
    assert pg._backend == "pg" and pg._db is None


@pytest.mark.parametrize(
    "cells",
    [
        [(0.2, 0.2, False), (0.3, None, True), (0.5, None, True)],
        [(1.0, None, True)],
        [(0.4, None, False), (0.6, 0.6, False)],
    ],
    ids=["two-rest-cells", "no-priced-cell", "unquoted-priced-cell"],
)
def test_every_event_shape_error_is_a_predictor_output_error(cells):
    """Round 2 (OpenAI). Each shape the family cannot transform raises EventShapeError,
    which every scorer catches as a PredictorOutputError (FAIL-CLOSED). The round path
    never reaches the UNQUOTED branch: the scorer drops such an event before calling
    predict_event (``events_unquoted``, pinned by
    test_a_priced_cell_without_a_quote_excludes_its_event_for_the_challenger). So the
    branch is pinned here, where a caller that skips that filter (PR-7's serving) meets
    it."""
    wp = _wp()
    with pytest.raises(wp.PredictorOutputError) as exc:
        wp.predict_event(wp.canonical_predictor(0.5, 0.5), [wp.Cell(*c) for c in cells])
    assert type(exc.value) is wp.EventShapeError


def test_two_hashless_rows_are_two_trials(tmp_path):
    """Round 2 (Kimi): a row without a digest counts ON ITS OWN, so two are two, not one."""
    wp = _wp()
    reg = ModelRegistry(path=tmp_path / "registry.json", backend="json")
    _row(wp, reg, tmp_path, 0.1, 0.25, model_id="weather_blend_nohash1", metrics={})
    _row(wp, reg, tmp_path, 0.2, 0.25, model_id="weather_blend_nohash2", metrics={})
    assert wp.family_trial_count(reg) == 2


def test_a_family_row_with_no_metrics_is_refused_cleanly(tmp_path, monkeypatch):
    """Round 2 (Mistral): a family row whose metrics are null is not this θ's row. The
    door refuses it with its own ValueError, not an AttributeError."""
    wp, t, reg = _setup(tmp_path, monkeypatch)
    _row(wp, reg, tmp_path, 0.5, 0.5, metrics=None)
    with pytest.raises(ValueError, match="no weather_logit_blend_v1 registry row"):
        t.register_challenger(_spec(wp, 0.5, 0.5), registry=reg)
    assert list(t.state.challengers) == [BASE]
