"""RSI PR-5: the weather challenger family is registered from a committed list.

The generator registers exactly the 12 θ of ``weather_predictor.FAMILY_THETAS_V1``,
which is hash-committed before any score of them can exist (scoring is forward-only,
RSI PR-4). It is idempotent, it survives a new state epoch, and it never registers a
θ from anywhere else. The weather deflation (DSR n_trials, posterior Šidák) reads the
DURABLE family count from the registry, for weather only. Every other domain's board
and decisions are byte-identical to RSI PR-4's head, 1b72cfcf8.

The grid is the operator's decision (2026-09-25): the consensus of a 7-leg panel,
``adjudication_rsi_grid_consult.md``. It is defined once, as exact (w, s) fractions,
and the derivation to (a, b) is pinned here.
"""

from __future__ import annotations

import dataclasses
import json
import re
import sys
from datetime import UTC, datetime, timedelta
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

import sibyl.research.tournament as T
import sibyl.research.verdicts as V
from sibyl.models.registry import ModelRegistry
from sibyl.research.tournament import (
    DSR_TRIALS_CAP,
    ChallengerSpec,
    CryptoTournament,
    EquityTournament,
    NFLTournament,
    RoundResult,
    WeatherTournament,
)

from .test_weather_challenger import AS_OF, BASE, EV_A, EV_B, REG, _round_script, _scorer
from .test_weather_venue_fitness import _db_of

REPO_ROOT = Path(__file__).resolve().parents[3]
TEMPLATE = REPO_ROOT / "deploy" / "systemd-user" / "sibyl-tournament-round@.service"
DROP_IN = (
    REPO_ROOT
    / "deploy"
    / "systemd-user"
    / "sibyl-tournament-round@weather.service.d"
    / "rsi-weather-family.conf"
)
FAMILY_FLAGS = " --register-weather-family --models-root /home/sibyl/sibyl/models"


def _wp() -> Any:
    from sibyl.research import weather_predictor

    return weather_predictor


def _family(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, state: str = "state.json", registry=None
):
    """The factory's WeatherTournament (default max_active), with a baseline."""
    wp = _wp()
    monkeypatch.setattr(wp, "_utcnow", lambda: REG)
    t = WeatherTournament(state_path=tmp_path / state)
    t._current_regime = lambda: None  # type: ignore[method-assign]
    t.register_challenger(ChallengerSpec(name=BASE, parent_model_id="weather_v2"))
    reg = registry or ModelRegistry(path=tmp_path / "registry.json", backend="json")
    monkeypatch.setattr(wp, "scoring_registry", lambda: reg)
    return wp, t, reg


def _names(wp: Any, thetas: Any) -> set[str]:
    return {
        wp.challenger_name(wp.predictor_digest(wp.canonical_predictor(a, b))) for a, b in thetas
    }


@pytest.fixture(autouse=True)
def _posterior_gate_dark(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SIBYL_TOURNAMENT_POSTERIOR_GATE", raising=False)


@pytest.fixture
def archive(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    monkeypatch.setattr(V, "record_verdict", lambda db, **kw: rows.append(kw))
    return rows


# ── 4: the committed list ─────────────────────────────────────────────────────────


def _check_list_rules(wp: Any, thetas: Any) -> None:
    assert len(thetas) == wp.FAMILY_BUDGET == 12
    assert len(set(thetas)) == 12, "12 distinct points"
    for a, b in thetas:
        wp.canonical_predictor(a, b)  # the box and c = 0 are enforced here
    assert (1.0, 0.0) in thetas, "the incumbent itself: a built-in control"
    assert (0.0, 1.0) in thetas, "the market"


def test_the_list_rules_hold():
    wp = _wp()
    _check_list_rules(wp, wp.FAMILY_THETAS_V1)


def test_the_grid_is_the_operators_decision():
    """The operator's grid, 2026-09-25 (adjudication_rsi_grid_consult.md): an s = 1
    spine at seven weights, plus five s probes."""
    wp = _wp()
    spine = [
        Fraction(0),
        Fraction(1, 3),
        Fraction(1, 2),
        Fraction(2, 3),
        Fraction(3, 4),
        Fraction(5, 6),
        Fraction(1),
    ]
    probes = [
        (Fraction(1, 2), Fraction(5, 4)),
        (Fraction(3, 4), Fraction(3, 4)),
        (Fraction(3, 4), Fraction(5, 4)),
        (Fraction(1), Fraction(3, 4)),
        (Fraction(1), Fraction(5, 4)),
    ]
    assert list(wp.FAMILY_GRID_V1) == [(w, Fraction(1)) for w in spine] + probes


def test_theta_is_derived_from_the_grid_exactly_once():
    """(a, b) = ((1 − w)·s, w·s) in exact arithmetic, converted to float ONCE, so every θ
    has one representation. Float arithmetic would drift: (1 − 5/6)·1.0 is
    0.16666666666666663, not 1/6's 0.16666666666666666. A drifted θ is a different
    digest, and so a different challenger name."""
    wp = _wp()
    assert wp.FAMILY_THETAS_V1 == tuple(
        (float((1 - w) * s), float(w * s)) for w, s in wp.FAMILY_GRID_V1
    )
    assert wp.theta_from_grid(Fraction(5, 6), Fraction(1)) == (
        float(Fraction(1, 6)),
        float(Fraction(5, 6)),
    )
    assert (1 - 5 / 6) * 1.0 != float(Fraction(1, 6)), "the drift this derivation avoids"
    assert set(wp.FAMILY_THETAS_V1) == {
        (1.0, 0.0),
        (float(Fraction(2, 3)), float(Fraction(1, 3))),
        (0.5, 0.5),
        (float(Fraction(1, 3)), float(Fraction(2, 3))),
        (0.25, 0.75),
        (float(Fraction(1, 6)), float(Fraction(5, 6))),
        (0.0, 1.0),
        (0.625, 0.625),
        (0.1875, 0.5625),
        (0.3125, 0.9375),
        (0.0, 0.75),
        (0.0, 1.25),
    }


def test_the_commitment_is_the_literal():
    wp = _wp()
    assert wp.theta_list_sha(wp.FAMILY_THETAS_V1) == wp.FAMILY_THETAS_V1_SHA


def test_the_commitment_moves_with_any_point():
    wp = _wp()
    moved = (*wp.FAMILY_THETAS_V1[:-1], (0.4, 0.4))
    assert wp.theta_list_sha(moved) != wp.FAMILY_THETAS_V1_SHA
    assert wp.theta_list_sha(tuple(reversed(wp.FAMILY_THETAS_V1))) == wp.FAMILY_THETAS_V1_SHA, (
        "the commitment is to the SET: order is not part of it"
    )


def test_a_changed_family_registers_nothing(tmp_path, monkeypatch):
    """Code that moves the family's outputs moves every digest, so the committed list
    no longer describes what would run. The generator registers nothing at all."""
    wp, t, reg = _family(tmp_path, monkeypatch)
    real = wp.predict_event
    monkeypatch.setattr(wp, "predict_event", lambda p, cells: list(reversed(real(p, cells))))
    with pytest.raises(wp.FamilyCommitmentError):
        wp.register_family(t, reg, models_root=tmp_path / "models")
    assert wp.family_trial_count(reg) == 0
    assert list(t.state.challengers) == [BASE]
    assert not (tmp_path / "models").exists()


def test_the_budget_is_the_list():
    wp = _wp()
    assert wp.FAMILY_BUDGET == len(wp.FAMILY_THETAS_V1)


# ── 1, 2, 3, 5: the generator ─────────────────────────────────────────────────────


def test_register_family_registers_exactly_the_committed_twelve(tmp_path, monkeypatch):
    wp, t, reg = _family(tmp_path, monkeypatch)
    names = wp.register_family(t, reg, models_root=tmp_path / "models")
    want = _names(wp, wp.FAMILY_THETAS_V1)
    assert set(names) == want
    assert set(t.state.challengers) == want | {BASE}
    assert wp.family_trial_count(reg) == 12
    for name in want:
        assert reg.get(name).metrics["theta_list_sha"] == wp.FAMILY_THETAS_V1_SHA


def test_the_factory_tournament_holds_the_baseline_and_all_twelve(tmp_path):
    """The factory builds WeatherTournament() with its default max_active. The baseline
    counts as active, so a default of 10 could never hold the family."""
    from sibyl.research import tournament_registry as tr

    assert tr._FACTORIES["weather"] is WeatherTournament
    assert WeatherTournament(state_path=tmp_path / "s.json").max_active == _wp().FAMILY_BUDGET + 1


def test_a_rerun_registers_nothing_and_writes_nothing(tmp_path, monkeypatch):
    wp, t, reg = _family(tmp_path, monkeypatch)
    wp.register_family(t, reg, models_root=tmp_path / "models")
    registry_bytes = (tmp_path / "registry.json").read_bytes()
    state_masked = re.sub(r'"last_updated": "[^"]*"', "", (tmp_path / "state.json").read_text())
    assert wp.register_family(t, reg, models_root=tmp_path / "models") == []
    assert (tmp_path / "registry.json").read_bytes() == registry_bytes
    assert (
        re.sub(r'"last_updated": "[^"]*"', "", (tmp_path / "state.json").read_text())
        == state_masked
    )
    assert wp.family_trial_count(reg) == 12


def test_a_fresh_epoch_gets_the_twelve_back_and_nothing_more(tmp_path, monkeypatch):
    wp, t, reg = _family(tmp_path, monkeypatch)
    wp.register_family(t, reg, models_root=tmp_path / "models")
    registry_bytes = (tmp_path / "registry.json").read_bytes()
    _, fresh, _ = _family(tmp_path, monkeypatch, state="state_v3.json", registry=reg)
    assert set(wp.register_family(fresh, reg, models_root=tmp_path / "models")) == _names(
        wp, wp.FAMILY_THETAS_V1
    )
    assert (tmp_path / "registry.json").read_bytes() == registry_bytes, "no row rewritten"
    assert wp.family_trial_count(reg) == 12
    # A thirteenth θ cannot even reach the budget check: it is off the committed list.
    with pytest.raises(ValueError, match="not in weather_logit_blend_v1's committed list"):
        wp.register_weather_challenger(
            fresh, reg, a=0.25, b=0.25, models_root=tmp_path / "models",
            theta_list_sha=wp.FAMILY_THETAS_V1_SHA,
        )  # fmt: skip


def test_the_generator_takes_theta_only_from_the_list():
    """No adaptive replenishment: the generator has no θ parameter at all."""
    import inspect

    params = set(inspect.signature(_wp().register_family).parameters)
    assert params == {"tournament", "registry", "models_root"}


# ── 6: the first run ──────────────────────────────────────────────────────────────


def test_the_first_run_skips_the_new_thetas_as_not_yet_forward(tmp_path, monkeypatch):
    wp, t, reg = _family(tmp_path, monkeypatch)
    wp.register_family(t, reg, models_root=tmp_path / "models")
    before = (REG - timedelta(hours=1)).isoformat()
    outcomes = _round_script().score_active_challengers(
        domain="weather",
        tournament=t,
        scorer=_scorer(monkeypatch, _db_of(EV_A, EV_B)),
        as_of=before,
        dry_run=False,
    )
    skipped = {o.challenger_name: o.skip_reason for o in outcomes if o.skipped}
    assert set(skipped) == _names(wp, wp.FAMILY_THETAS_V1)
    assert set(skipped.values()) == {"not yet forward"}
    assert all(t.rounds_for(n) == [] for n in skipped)
    assert len(t.rounds_for(BASE)) == 1


# ── 7: the deflation reads the durable count, weather only ─────────────────────────


def test_weather_deflation_reads_the_durable_count_at_both_call_sites(
    tmp_path, monkeypatch, archive
):
    wp, t, reg = _family(tmp_path, monkeypatch)
    wp.register_family(t, reg, models_root=tmp_path / "models")
    t.trials_registry = reg
    seen: list[int] = []
    real = t._effective_n_trials

    def spy(concurrent: int) -> int:
        n = real(concurrent)
        seen.append(n)
        return n

    monkeypatch.setattr(t, "_effective_n_trials", spy)
    board = t.compute_leaderboard()
    dsr_calls = list(seen)
    seen.clear()
    t.auto_promote_eligible(
        board, SimpleNamespace(get=lambda m: None, promote=lambda *a: None), _verdict_db=object()
    )
    assert dsr_calls == [12] * len(board), "the DSR: once per board entry"
    assert seen == [12], "the posterior Šidák: once per decision pass"
    assert real(20) == 20, "never BELOW the concurrent count"


def test_an_unreadable_count_with_a_predictor_on_the_roster_fails_closed(tmp_path, monkeypatch):
    wp, t, reg = _family(tmp_path, monkeypatch)
    wp.register_family(t, reg, models_root=tmp_path / "models")
    t.trials_registry = None
    assert t._effective_n_trials(1) == DSR_TRIALS_CAP

    class _Broken:
        def list_all(self, **kw):
            raise RuntimeError("pg down")

    t.trials_registry = _Broken()
    assert t._effective_n_trials(1) == DSR_TRIALS_CAP


def test_must_survive_a_roster_without_predictors_keeps_the_base_count(tmp_path, monkeypatch):
    _, t, reg = _family(tmp_path, monkeypatch)
    t.trials_registry = None
    assert t._effective_n_trials(3) == 3
    t.trials_registry = reg
    assert t._effective_n_trials(3) == 3


# ── 8: MUST SURVIVE, every other domain byte-identical to 1b72cfcf8 ────────────────

BOARD_GOLDEN = Path(__file__).parent / "fixtures" / "pr5_goldens" / "boards_1b72cfcf8.json"
T0 = datetime(2026, 8, 3, 12, tzinfo=UTC)
BASE_ICS = [0.70, 0.71, 0.69, 0.70, 0.72]
CHAL_ICS = {"chal_a": [0.74, 0.76, 0.75, 0.77, 0.76], "chal_b": [0.68, 0.70, 0.71, 0.69, 0.70]}


class _Spy:
    def get(self, model_id):
        return SimpleNamespace(status="candidate", version=1)

    def promote(self, model_id, to_status):
        pass


def _board_golden(cls: Any, base_name: str, state_path: Path) -> dict[str, Any]:
    """Verbatim the builder that captured BOARD_GOLDEN at 1b72cfcf8."""
    t = cls(state_path=state_path)
    t._current_regime = lambda: None
    t.register_challenger(
        ChallengerSpec(name=base_name, parent_model_id="p", created_at="2026-08-01T00:00:00+00:00")
    )
    for name in CHAL_ICS:
        t.state.challengers[name] = dataclasses.asdict(
            ChallengerSpec(name=name, parent_model_id="p", created_at="2026-08-01T00:00:00+00:00")
        ) | {"active": True}
    for i, b in enumerate(BASE_ICS):
        at = (T0 + timedelta(days=7 * i)).isoformat()
        t.record_round(RoundResult(base_name, at, b, 50, 50, pred_std=0.2))
        for name, ics in CHAL_ICS.items():
            t.record_round(RoundResult(name, at, ics[i], 50, 50, pred_std=0.2))
    board = t.compute_leaderboard()
    decisions = t.auto_promote_eligible(board, _Spy(), _verdict_db=object(), backtest_gate=False)
    return {
        "board": [
            {k: v for k, v in dataclasses.asdict(e).items() if k != "last_updated"} for e in board
        ],
        "decisions": [
            [d.challenger_name, d.model_id, d.promoted, str(d.reason)] for d in decisions
        ],
    }


class _V2Bar(WeatherTournament):
    """RSI PR-3a's bar, which names no paired gate: every decision as before PR-3b."""

    PROMOTION_BAR = T.WEATHER_PROMOTION_BAR_V2


def test_must_survive_other_domains_boards_and_decisions_are_byte_identical(tmp_path, monkeypatch):
    """MUST SURVIVE. The DSR, the leaderboard and the promotion decisions of equities,
    crypto, nfl and a weather roster with NO predictor are exactly what they were at
    1b72cfcf8. The weather deflation override may not touch any of them. The weather
    roster runs under v2 (RSI PR-3b keys every change on the bar naming a paired gate);
    under v3 it is pinned by the test below."""
    monkeypatch.setattr(V, "record_verdict", lambda db, **kw: None)
    got = {
        "equities": _board_golden(EquityTournament, "equities_v7_baseline", tmp_path / "e.json"),
        "crypto": _board_golden(CryptoTournament, "crypto_v16b_baseline", tmp_path / "c.json"),
        "nfl": _board_golden(NFLTournament, "nfl_lf4_baseline", tmp_path / "n.json"),
        "weather_no_predictor": _board_golden(_V2Bar, "weather_v2_baseline", tmp_path / "w.json"),
    }
    assert json.dumps(got, indent=1, sort_keys=True) + "\n" == BOARD_GOLDEN.read_text()


def test_under_v3_the_same_roster_moves_only_the_latched_decision(tmp_path, monkeypatch):
    """The same weather roster under v3: the board is the golden's, and so is every
    decision but one. The golden's one latched pass (``chal_a``) now reaches the paired
    gate, which has no paired evidence for an entry with no predictor."""
    monkeypatch.setattr(V, "record_verdict", lambda db, **kw: None)
    want = json.loads(BOARD_GOLDEN.read_text())["weather_no_predictor"]
    got = json.loads(
        json.dumps(_board_golden(WeatherTournament, "weather_v2_baseline", tmp_path / "w.json"))
    )
    assert got["board"] == want["board"]
    latch = "strict gates pass; weather shadow promotion requires the paired gate (RSI PR-3b)"
    moved = [
        [n, m, p, "'chal_a' has no registered predictor: no paired evidence" if r == latch else r]
        for n, m, p, r in want["decisions"]
    ]
    assert [d[0] for d in want["decisions"] if d[3] == latch] == ["chal_a"]
    assert got["decisions"] == moved


# ── 10: retiring keeps the row, and K does not move ───────────────────────────────


def test_retiring_a_theta_keeps_its_row_counted_and_it_never_comes_back(
    tmp_path, monkeypatch, archive
):
    """A retired θ stays in K, so stopping a hypothesis early cannot inflate the
    false-positive rate. Since DESIGN D7 the prune never reaches a family θ (the D7
    section below), so a retirement is a deactivation called directly."""
    wp, t, reg = _family(tmp_path, monkeypatch)
    spec = wp.register_weather_challenger(
        t,
        reg,
        a=0.5,
        b=0.5,
        models_root=tmp_path / "models",
        theta_list_sha=wp.FAMILY_THETAS_V1_SHA,
    )
    k = wp.family_trial_count(reg)
    t.deactivate_challenger(spec.name, registry=reg)
    assert t.state.challengers[spec.name]["active"] is False, "the state entry stays"
    assert reg.get(spec.name).status == "deprecated", "the row stays, retired"
    assert wp.family_trial_count(reg) == k, "K counts the retired θ"
    with pytest.raises(ValueError):
        wp.register_weather_challenger(
            t,
            reg,
            a=0.5,
            b=0.5,
            models_root=tmp_path / "models",
            theta_list_sha=wp.FAMILY_THETAS_V1_SHA,
        )
    _, fresh, _ = _family(tmp_path, monkeypatch, state="state_v3.json", registry=reg)
    with pytest.raises(wp.RetiredTheta):
        wp.register_weather_challenger(
            fresh,
            reg,
            a=0.5,
            b=0.5,
            models_root=tmp_path / "models",
            theta_list_sha=wp.FAMILY_THETAS_V1_SHA,
        )


def test_a_retired_list_member_is_skipped_by_the_generator(tmp_path, monkeypatch):
    wp, t, reg = _family(tmp_path, monkeypatch)
    wp.register_family(t, reg, models_root=tmp_path / "models")
    retired = sorted(_names(wp, wp.FAMILY_THETAS_V1))[0]
    reg.deprecate(retired)
    _, fresh, _ = _family(tmp_path, monkeypatch, state="state_v3.json", registry=reg)
    back = wp.register_family(fresh, reg, models_root=tmp_path / "models")
    assert retired not in back and retired not in fresh.state.challengers
    assert len(back) == 11
    assert wp.family_trial_count(reg) == 12


def test_the_prune_threshold_is_four():
    assert WeatherTournament.AUTO_DEACTIVATE_MIN_ROUNDS == 4


# ── 11: the drop-in ───────────────────────────────────────────────────────────────


def _exec_starts(path: Path) -> list[str]:
    return [
        ln.split("=", 1)[1] for ln in path.read_text().splitlines() if ln.startswith("ExecStart=")
    ]


def test_the_weather_drop_in_is_the_template_plus_the_family_flags():
    """tau 2026-09-25: other than the added flags, the drop-in's ExecStart is
    byte-identical to the template's, so a template change cannot silently diverge
    from the weather instance. The reset line comes first, and models_root is absolute."""
    (template,) = _exec_starts(TEMPLATE)
    reset, cmd = _exec_starts(DROP_IN)
    assert reset == "", "ExecStart= must reset the template's command first"
    assert cmd == template.replace("%i", "weather") + FAMILY_FLAGS
    root = cmd.split("--models-root ", 1)[1].split()[0]
    assert Path(root).is_absolute()
    assert re.search(r"^\[Service\]$", DROP_IN.read_text(), re.M)


def test_only_the_weather_instance_registers_the_family():
    hits = [
        p
        for p in (REPO_ROOT / "deploy").rglob("*")
        if p.is_file() and "--register-weather-family" in p.read_text(errors="ignore")
    ]
    assert hits == [DROP_IN]


# ── 1 and 12: the CLI and the real weekly path ────────────────────────────────────


def _main(monkeypatch: pytest.MonkeyPatch, *argv: str) -> int:
    mod = _round_script()
    monkeypatch.setattr(sys, "argv", ["tournament_round.py", *argv])
    return mod.main()


def _seed_weather_baseline() -> None:
    """The weekly round refuses a state with no baseline challenger (the round script's
    ``baseline_refusal``), so a test of a later step starts from a seeded state, as
    gmk's does."""
    from sibyl.research import tournament_registry as tr

    tr._FACTORIES["weather"]().register_challenger(
        ChallengerSpec(name=BASE, parent_model_id="weather_v2")
    )


@pytest.mark.parametrize(
    ("argv", "why"),
    [
        (
            ("--domain", "weather", "--all-active", "--register-weather-family"),
            "requires --models-root",
        ),
        (
            (
                "--domain",
                "weather",
                "--all-active",
                "--register-weather-family",
                "--models-root",
                "models",
            ),
            "must be an absolute path",
        ),
        (
            (
                "--domain",
                "crypto",
                "--all-active",
                "--register-weather-family",
                "--models-root",
                "/abs",
            ),
            "only for --domain weather",
        ),
    ],
)
def test_the_flag_needs_an_absolute_models_root(tmp_path, monkeypatch, capsys, argv, why):
    """Each refusal names its reason. (An unknown flag also exits 2, so the exit code
    alone would pass on code that has no flag at all.)"""
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit) as exc:
        _main(monkeypatch, *argv)
    assert exc.value.code == 2
    assert why in capsys.readouterr().err
    assert list(tmp_path.iterdir()) == [], "nothing written under the cwd"


def test_the_weekly_main_registers_then_scores_the_family(tmp_path, monkeypatch, archive):
    """The real weekly path, twice. Week 1 registers the 12 (as_of precedes their
    registration, so each is skipped as not yet forward) and scores the baseline.
    Week 2 scores all 13; every challenger round carries its digest and its pairs,
    and the leaderboard's DSR is deflated for the 12 θ."""
    from sibyl.research import queue as rq
    from sibyl.research import tournament_registry as tr

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SIBYL_REGISTRY_BACKEND", "json")
    monkeypatch.setattr(rq, "ResearchQueue", MagicMock())
    monkeypatch.setattr(_wp(), "_utcnow", lambda: REG)
    _scorer(monkeypatch, _db_of(EV_A, EV_B))
    n_trials: list[int] = []
    real_dsr = T.deflated_sharpe_ratio
    monkeypatch.setattr(
        T,
        "deflated_sharpe_ratio",
        lambda **kw: (n_trials.append(kw["n_trials"]), real_dsr(**kw))[1],
    )
    monkeypatch.setattr(tr, "_INSTANCES", {})
    tr._FACTORIES["weather"]().register_challenger(
        ChallengerSpec(name=BASE, parent_model_id="weather_v2")
    )
    common = (
        "--domain",
        "weather",
        "--all-active",
        "--window-days",
        "7",
        "--register-weather-family",
    )
    root = str(tmp_path / "models")

    week1 = (REG - timedelta(hours=5)).isoformat()
    assert _main(monkeypatch, *common, "--models-root", root, "--as-of", week1) == 0
    monkeypatch.setattr(tr, "_INSTANCES", {})
    t = tr.get_tournament("weather")
    wp = _wp()
    names = _names(wp, wp.FAMILY_THETAS_V1)
    assert set(t.state.challengers) == names | {BASE}
    assert all(t.rounds_for(n) == [] for n in names)
    assert len(t.rounds_for(BASE)) == 1

    n_trials.clear()
    monkeypatch.setattr(tr, "_INSTANCES", {})
    assert _main(monkeypatch, *common, "--models-root", root, "--as-of", AS_OF) == 0
    monkeypatch.setattr(tr, "_INSTANCES", {})
    t = tr.get_tournament("weather")
    for n in names:
        (r,) = t.rounds_for(n)
        assert r.ic is not None and r.predictor_digest and r.paired
    assert n_trials and set(n_trials) == {12}
    registry = ModelRegistry(backend="json")
    assert wp.family_trial_count(registry) == 12


# ── gaps closed while planning the sweep ──────────────────────────────────────────


def test_a_list_that_is_not_the_budget_registers_nothing(tmp_path, monkeypatch):
    """Both literals edited CONSISTENTLY: an 11-point list with its own correct sha.
    The sha check passes then, so only the length check stands between that list
    and a family registered short of its pre-registered budget."""
    wp, t, reg = _family(tmp_path, monkeypatch)
    short = wp.FAMILY_THETAS_V1[:11]
    monkeypatch.setattr(wp, "FAMILY_THETAS_V1", short)
    monkeypatch.setattr(wp, "FAMILY_THETAS_V1_SHA", wp.theta_list_sha(short))
    with pytest.raises(wp.FamilyCommitmentError, match="budget"):
        wp.register_family(t, reg, models_root=tmp_path / "models")
    assert wp.family_trial_count(reg) == 0


def test_deactivating_a_challenger_with_no_registry_to_retire_it_is_an_error(
    tmp_path, monkeypatch, archive
):
    """Retiring the row is what keeps a pruned θ out of every later epoch, so a
    deactivation that cannot retire it says so rather than leave that gap silently.
    And it changes NOTHING (RSI PR-5 r1: retire first): the entry stays active, so the
    next prune retries rather than skipping an already-inactive entry forever."""
    wp, t, reg = _family(tmp_path, monkeypatch)
    spec = wp.register_weather_challenger(
        t,
        reg,
        a=0.5,
        b=0.5,
        models_root=tmp_path / "models",
        theta_list_sha=wp.FAMILY_THETAS_V1_SHA,
    )
    t.trials_registry = None
    state_before = (tmp_path / "state.json").read_text()
    with pytest.raises(RuntimeError, match="cannot be retired: no registry"):
        t.deactivate_challenger(spec.name, registry=None)
    assert t.state.challengers[spec.name]["active"] is True
    assert (tmp_path / "state.json").read_text() == state_before
    assert reg.get(spec.name).status == "experimental"


def test_the_promote_step_attaches_a_registry_for_weather(tmp_path, monkeypatch, archive):
    """maybe_auto_promote builds the registry BEFORE the leaderboard for weather, so
    the DSR is deflated for the family even when no generator step ran this round."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SIBYL_REGISTRY_BACKEND", "json")
    reg = ModelRegistry(path=tmp_path / "models" / "registry.json", backend="json")
    wp, t, _ = _family(tmp_path, monkeypatch, registry=reg)
    wp.register_family(t, reg, models_root=tmp_path / "models")
    t.trials_registry = None
    n_trials: list[int] = []
    real_dsr = T.deflated_sharpe_ratio
    monkeypatch.setattr(
        T,
        "deflated_sharpe_ratio",
        lambda **kw: (n_trials.append(kw["n_trials"]), real_dsr(**kw))[1],
    )
    _round_script().maybe_auto_promote(t, dry_run=False)
    assert n_trials and set(n_trials) == {12}


def test_a_round_at_the_registration_instant_is_not_yet_forward(tmp_path, monkeypatch):
    """The boundary, from the refuse side: record_round refuses round_at == registered_at,
    so the round script must skip it too."""
    wp, t, reg = _family(tmp_path, monkeypatch)
    spec = wp.register_weather_challenger(
        t,
        reg,
        a=0.5,
        b=0.5,
        models_root=tmp_path / "models",
        theta_list_sha=wp.FAMILY_THETAS_V1_SHA,
    )
    outcomes = _round_script().score_active_challengers(
        domain="weather",
        tournament=t,
        scorer=_scorer(monkeypatch, _db_of(EV_A, EV_B)),
        as_of=REG.isoformat(),
        dry_run=False,
    )
    (o,) = [x for x in outcomes if x.challenger_name == spec.name]
    assert o.skipped and o.skip_reason == "not yet forward"


def test_a_refused_family_fails_the_run_visibly(tmp_path, monkeypatch, archive, capsys):
    from sibyl.research import queue as rq
    from sibyl.research import tournament_registry as tr

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SIBYL_REGISTRY_BACKEND", "json")
    monkeypatch.setattr(rq, "ResearchQueue", MagicMock())
    wp = _wp()
    monkeypatch.setattr(wp, "_utcnow", lambda: REG)
    real = wp.predict_event
    monkeypatch.setattr(wp, "predict_event", lambda p, cells: list(reversed(real(p, cells))))
    _scorer(monkeypatch, _db_of(EV_A, EV_B))
    monkeypatch.setattr(tr, "_INSTANCES", {})
    _seed_weather_baseline()
    rc = _main(
        monkeypatch,
        "--domain", "weather", "--all-active", "--window-days", "7",
        "--register-weather-family", "--models-root", str(tmp_path / "models"),
        "--as-of", AS_OF,
    )  # fmt: skip
    assert rc == 1
    out = capsys.readouterr()
    assert "weather family REFUSED" in out.err
    assert '"weather_family": {"error"' in out.out


def test_retired_thetas_still_deflate_after_the_roster_shrinks(tmp_path, monkeypatch, archive):
    """The case the durable count exists for. Five of the twelve are retired, so the
    ACTIVE roster (the base count) is 7, and the family has still tried 12. Both
    deflation sites must see 12."""
    wp, t, reg = _family(tmp_path, monkeypatch)
    wp.register_family(t, reg, models_root=tmp_path / "models")
    t.trials_registry = reg
    for name in sorted(_names(wp, wp.FAMILY_THETAS_V1))[:5]:
        t.deactivate_challenger(name, registry=reg)
    assert t._promotable_active_count() == 7
    assert t._effective_n_trials(7) == 12
    assert wp.family_trial_count(reg) == 12


# ── RSI PR-4 r2's door, applied to the generator ─────────────────────────────────


def _off_book(t: WeatherTournament, wp: Any, a: float, b: float, **over: Any) -> str:
    """Put θ on ``t``'s roster the way a pre-door state file could: no registry row."""
    predictor = wp.canonical_predictor(a, b)
    digest = wp.predictor_digest(predictor)
    name = wp.challenger_name(digest)
    spec = ChallengerSpec(
        name=name, parent_model_id="weather_v2", predictor=predictor, predictor_digest=digest
    )
    t.state.challengers[name] = (
        dataclasses.asdict(spec) | {"registered_at": "2026-09-01T00:00:00+00:00", "active": True}
    ) | over
    t.state.save(t.state_path)
    return name


def test_the_generator_never_adopts_an_off_book_roster_entry(tmp_path, monkeypatch):
    """A committed θ already on the roster WITHOUT its registry row was skipped as
    "already registered", which adopted it with its OLD registration time. Now
    register_family refuses, and checks every such entry before writing anything:
    the off-book θ here is the LAST of the list, and no row is written for the others."""
    wp, t, reg = _family(tmp_path, monkeypatch)
    _off_book(t, wp, *wp.FAMILY_THETAS_V1[-1])
    with pytest.raises(ValueError, match="no weather_logit_blend_v1 registry row"):
        wp.register_family(t, reg, models_root=tmp_path / "models")
    assert reg.list_all() == [] and not (tmp_path / "models").exists()
    assert len(t.state.challengers) == 2


def test_the_generator_never_adopts_an_entry_under_another_digest(tmp_path, monkeypatch):
    wp, t, reg = _family(tmp_path, monkeypatch)
    wp.register_family(t, reg, models_root=tmp_path / "models")
    registry_bytes = (tmp_path / "registry.json").read_bytes()
    name = sorted(_names(wp, wp.FAMILY_THETAS_V1))[0]
    t.state.challengers[name]["predictor_digest"] = "0" * 64
    with pytest.raises(ValueError, match="on the roster under digest"):
        wp.register_family(t, reg, models_root=tmp_path / "models")
    assert (tmp_path / "registry.json").read_bytes() == registry_bytes


def test_control_a_rerun_after_pruning_adopts_the_retired_entry_already_there(
    tmp_path, monkeypatch
):
    """MUST SURVIVE. A pruned θ stays on its roster, inactive, with its row retired. A
    re-run of the generator on that roster is not a re-entry, and passes."""
    wp, t, reg = _family(tmp_path, monkeypatch)
    wp.register_family(t, reg, models_root=tmp_path / "models")
    retired = sorted(_names(wp, wp.FAMILY_THETAS_V1))[0]
    t.deactivate_challenger(retired, registry=reg)
    assert reg.get(retired).status == "deprecated"
    assert wp.register_family(t, reg, models_root=tmp_path / "models") == []


def test_the_door_refuses_a_retired_theta(tmp_path, monkeypatch):
    """The generator skips a retired θ, and register_weather_challenger refuses it.
    The door itself refuses it too, so a direct call cannot bring it back."""
    wp, t, reg = _family(tmp_path, monkeypatch)
    spec = wp.register_weather_challenger(
        t,
        reg,
        a=0.5,
        b=0.5,
        models_root=tmp_path / "models",
        theta_list_sha=wp.FAMILY_THETAS_V1_SHA,
    )
    reg.deprecate(spec.name)
    _, fresh, _ = _family(tmp_path, monkeypatch, state="state_v3.json", registry=reg)
    bare = ChallengerSpec(
        name=spec.name,
        parent_model_id="weather_v2",
        predictor=spec.predictor,
        predictor_digest=spec.predictor_digest,
    )
    with pytest.raises(wp.RetiredTheta):
        fresh.register_challenger(bare, registry=reg)
    assert spec.name not in fresh.state.challengers


def test_an_off_book_roster_fails_the_weekly_run_visibly_and_still_scores(
    tmp_path, monkeypatch, archive, capsys
):
    """A refusal other than a broken commitment (an off-book entry, a spent budget) was
    uncaught, so it aborted main() before the week's scoring. It is reported like any
    other refusal (rc 1), and the roster is still scored."""
    from sibyl.research import queue as rq
    from sibyl.research import tournament_registry as tr

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SIBYL_REGISTRY_BACKEND", "json")
    monkeypatch.setattr(rq, "ResearchQueue", MagicMock())
    wp = _wp()
    monkeypatch.setattr(wp, "_utcnow", lambda: REG)
    _scorer(monkeypatch, _db_of(EV_A, EV_B))
    monkeypatch.setattr(tr, "_INSTANCES", {})
    t = tr._FACTORIES["weather"]()
    t.register_challenger(ChallengerSpec(name=BASE, parent_model_id="weather_v2"))
    _off_book(t, wp, *wp.FAMILY_THETAS_V1[0])
    monkeypatch.setattr(tr, "_INSTANCES", {})
    rc = _main(
        monkeypatch,
        "--domain", "weather", "--all-active", "--window-days", "7",
        "--register-weather-family", "--models-root", str(tmp_path / "models"),
        "--as-of", AS_OF,
    )  # fmt: skip
    assert rc == 1
    out = capsys.readouterr()
    assert "weather family REFUSED: " in out.err and "registry row" in out.err
    monkeypatch.setattr(tr, "_INSTANCES", {})
    assert len(tr.get_tournament("weather").rounds_for(BASE)) == 1


# ── PR-5 round 2 ──────────────────────────────────────────────────────────────────


def _reg_theta(wp: Any, t: Any, reg: Any, tmp_path: Path, a: float, b: float, **kw: Any) -> Any:
    return wp.register_weather_challenger(t, reg, a=a, b=b, models_root=tmp_path / "models", **kw)


def test_an_off_grid_theta_is_refused_at_the_door(tmp_path, monkeypatch):
    """Round 1 (OpenAI): the door took any in-box θ, so a direct call could spend one
    of the 12 slots before the generator ran, leaving the committed family
    permanently incomplete. Refused, with nothing written."""
    wp, t, reg = _family(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="not in weather_logit_blend_v1's committed list"):
        _reg_theta(wp, t, reg, tmp_path, 0.25, 0.25, theta_list_sha=wp.FAMILY_THETAS_V1_SHA)
    assert reg.list_all() == [] and list(t.state.challengers) == [BASE]
    assert not (tmp_path / "models").exists()


@pytest.mark.parametrize("sha", [None, "0" * 64], ids=["none", "another-list"])
def test_the_door_requires_the_committed_lists_sha(tmp_path, monkeypatch, sha):
    """An ON-grid θ under no sha, or under another list's, is refused too: a θ exists
    only as a member of the committed family."""
    wp, t, reg = _family(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match=f"theta_list_sha={sha!r}"):
        _reg_theta(wp, t, reg, tmp_path, 0.5, 0.5, theta_list_sha=sha)
    assert reg.list_all() == []


def test_the_door_refuses_when_the_code_no_longer_reproduces_the_list(tmp_path, monkeypatch):
    wp, t, reg = _family(tmp_path, monkeypatch)
    real = wp.predict_event
    monkeypatch.setattr(wp, "predict_event", lambda p, cells: list(reversed(real(p, cells))))
    with pytest.raises(wp.FamilyCommitmentError, match="no longer hashes"):
        _reg_theta(wp, t, reg, tmp_path, 0.5, 0.5, theta_list_sha=wp.FAMILY_THETAS_V1_SHA)
    assert reg.list_all() == []


def test_a_family_row_outside_the_list_makes_the_generator_write_nothing(tmp_path, monkeypatch):
    """PREFLIGHT: a family row the committed list does not hold (written around the
    door) refuses the whole family before any write."""
    wp, t, reg = _family(tmp_path, monkeypatch)
    predictor = wp.canonical_predictor(0.25, 0.25)
    digest = wp.predictor_digest(predictor)
    stray = wp.model_entry_for(
        wp.challenger_name(digest), predictor, digest,
        registered_at=REG.isoformat(), models_root=tmp_path / "models",
    )  # fmt: skip
    reg.register(stray)
    with pytest.raises(wp.FamilyCommitmentError, match="rows outside the committed list"):
        wp.register_family(t, reg, models_root=tmp_path / "models")
    assert [e.model_id for e in reg.list_all()] == [stray.model_id]
    assert list(t.state.challengers) == [BASE] and not (tmp_path / "models").exists()


def test_a_failed_retirement_changes_nothing_and_the_next_deactivation_retires(
    tmp_path, monkeypatch, archive
):
    """Round 1 (OpenAI, GLM). Retire FIRST: when deprecate raises, the entry stays
    active and its row unretired, so the NEXT deactivation retries and retires.
    Deactivating first made the failure one-shot. (Driven directly since DESIGN D7:
    the prune no longer reaches a family θ.)"""
    wp, t, reg = _family(tmp_path, monkeypatch)
    spec = _reg_theta(wp, t, reg, tmp_path, 0.5, 0.5, theta_list_sha=wp.FAMILY_THETAS_V1_SHA)
    real = reg.deprecate

    def down(name: str) -> None:
        raise OSError("registry write failed")

    monkeypatch.setattr(reg, "deprecate", down)
    with pytest.raises(OSError, match="registry write failed"):
        t.deactivate_challenger(spec.name, registry=reg)
    assert t.state.challengers[spec.name]["active"] is True
    assert reg.get(spec.name).status == "experimental"
    monkeypatch.setattr(reg, "deprecate", real)
    t.deactivate_challenger(spec.name, registry=reg)
    assert t.state.challengers[spec.name]["active"] is False
    assert reg.get(spec.name).status == "deprecated"


def test_a_retired_theta_gets_no_params_json_write(tmp_path, monkeypatch):
    """Round 1 (OpenAI mutation): the retired check precedes the params restore, so a
    retired row's missing artifact is NOT rewritten before the refusal."""
    wp, t, reg = _family(tmp_path, monkeypatch)
    spec = _reg_theta(wp, t, reg, tmp_path, 0.5, 0.5, theta_list_sha=wp.FAMILY_THETAS_V1_SHA)
    params = tmp_path / "models" / spec.name / "params.json"
    params.unlink()
    reg.deprecate(spec.name)
    _, fresh, _ = _family(tmp_path, monkeypatch, state="state_v3.json", registry=reg)
    with pytest.raises(wp.RetiredTheta):
        _reg_theta(wp, fresh, reg, tmp_path, 0.5, 0.5, theta_list_sha=wp.FAMILY_THETAS_V1_SHA)
    assert not params.exists()


def test_a_registry_outage_fails_the_run_visibly_and_still_scores_the_baseline(
    tmp_path, monkeypatch, archive, capsys
):
    """Round 1 (Kimi). Only the commitment and ValueError refusals were caught, so a
    registry that raises on read crashed main() BEFORE the baseline's week was scored."""
    from sibyl.research import queue as rq
    from sibyl.research import tournament_registry as tr

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SIBYL_REGISTRY_BACKEND", "json")
    monkeypatch.setattr(rq, "ResearchQueue", MagicMock())
    monkeypatch.setattr(_wp(), "_utcnow", lambda: REG)
    _scorer(monkeypatch, _db_of(EV_A, EV_B))
    monkeypatch.setattr(tr, "_INSTANCES", {})
    tr._FACTORIES["weather"]().register_challenger(
        ChallengerSpec(name=BASE, parent_model_id="weather_v2")
    )

    def down(self: Any, *a: Any, **kw: Any) -> Any:
        raise ConnectionError("registry backend unreachable")

    monkeypatch.setattr(ModelRegistry, "list_all", down)
    monkeypatch.setattr(tr, "_INSTANCES", {})
    rc = _main(
        monkeypatch,
        "--domain", "weather", "--all-active", "--window-days", "7",
        "--register-weather-family", "--models-root", str(tmp_path / "models"),
        "--as-of", AS_OF,
    )  # fmt: skip
    assert rc == 1
    out = capsys.readouterr()
    assert "weather family REFUSED: registry backend unreachable" in out.err
    monkeypatch.setattr(tr, "_INSTANCES", {})
    assert len(tr.get_tournament("weather").rounds_for(BASE)) == 1


@pytest.mark.parametrize("registered_at", [None, "not-a-time"], ids=["missing", "unparseable"])
def test_an_entry_without_a_usable_registration_time_is_skipped(
    tmp_path, monkeypatch, registered_at
):
    """Round 1 (DeepSeek, Mistral). An unparseable or missing registration time was
    treated as "forward", so the entry was SCORED over events it may predate. It is
    skipped, with the reason, and its scorer is never called; the baseline is scored."""
    wp, t, reg = _family(tmp_path, monkeypatch)
    spec = _reg_theta(wp, t, reg, tmp_path, 0.5, 0.5, theta_list_sha=wp.FAMILY_THETAS_V1_SHA)
    t.state.challengers[spec.name]["registered_at"] = registered_at
    real = _scorer(monkeypatch, _db_of(EV_A, EV_B))
    called: list[str] = []

    def spy(payload: dict[str, Any], as_of: str) -> Any:
        called.append(payload["challenger_name"])
        return real(payload, as_of)

    outcomes = _round_script().score_active_challengers(
        domain="weather", tournament=t, scorer=spy, as_of=AS_OF, dry_run=False
    )
    by_name = {o.challenger_name: o for o in outcomes}
    assert by_name[spec.name].skipped is True
    assert by_name[spec.name].skip_reason == (
        f"no parseable registration time ({registered_at!r}): not scored"
    )
    assert called == [BASE] and t.rounds_for(spec.name) == []


def test_an_unparseable_as_of_is_refused_at_the_cli(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit) as exc:
        _main(monkeypatch, "--domain", "weather", "--all-active", "--as-of", "2026-13-45")
    assert exc.value.code == 2
    assert "--as-of '2026-13-45' is not an ISO-8601 timestamp" in capsys.readouterr().err


def test_a_dry_run_says_the_family_registration_is_skipped(tmp_path, monkeypatch, capsys):
    from sibyl.research import queue as rq
    from sibyl.research import tournament_registry as tr

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SIBYL_REGISTRY_BACKEND", "json")
    monkeypatch.setattr(rq, "ResearchQueue", MagicMock())
    monkeypatch.setattr(tr, "_INSTANCES", {})
    _seed_weather_baseline()
    _main(
        monkeypatch,
        "--domain", "weather", "--all-active", "--dry-run",
        "--register-weather-family", "--models-root", str(tmp_path / "models"),
        "--as-of", AS_OF,
    )  # fmt: skip
    assert "weather family: registration SKIPPED (--dry-run writes nothing)" in (
        capsys.readouterr().out
    )
    assert not (tmp_path / "models").exists()


# ── PR-5 round 3 ──────────────────────────────────────────────────────────────────


def _snapshot(tmp_path: Path) -> tuple[str, str, bool]:
    state = (tmp_path / "state.json").read_text() if (tmp_path / "state.json").exists() else ""
    registry = (tmp_path / "registry.json").read_text()
    return state, registry, (tmp_path / "models").exists()


@pytest.mark.parametrize("stored", [None, "0" * 64], ids=["no-stored-sha", "another-lists-sha"])
def test_a_row_counted_under_another_commitment_is_never_resumed(tmp_path, monkeypatch, stored):
    """Round 2 (OpenAI). The door checked the CALLER's sha, never the ROW's: an on-grid
    row counted under no list, or another list, would re-enter a fresh roster. Both the
    direct resume and the generator refuse it, and nothing changes: state, registry and
    models dir are byte-identical."""
    wp, t, reg = _family(tmp_path, monkeypatch)
    predictor = wp.canonical_predictor(0.5, 0.5)
    digest = wp.predictor_digest(predictor)
    row = wp.model_entry_for(
        wp.challenger_name(digest), predictor, digest,
        registered_at=REG.isoformat(), models_root=tmp_path / "models",
        theta_list_sha=stored,
    )  # fmt: skip
    reg.register(row)
    before = _snapshot(tmp_path)
    with pytest.raises(ValueError, match="refusing to resume it"):
        _reg_theta(wp, t, reg, tmp_path, 0.5, 0.5, theta_list_sha=wp.FAMILY_THETAS_V1_SHA)
    assert _snapshot(tmp_path) == before
    with pytest.raises(wp.FamilyCommitmentError, match="counted under another list's sha"):
        wp.register_family(t, reg, models_root=tmp_path / "models")
    assert _snapshot(tmp_path) == before


def test_a_registry_that_cannot_be_built_fails_the_run_visibly_and_still_scores(
    tmp_path, monkeypatch, archive, capsys
):
    """Round 2 (OpenAI, Kimi): the registry was built ABOVE the try, so a constructor
    that raised still escaped main() before the baseline's week was scored."""
    from sibyl.research import queue as rq
    from sibyl.research import tournament_registry as tr

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SIBYL_REGISTRY_BACKEND", "json")
    monkeypatch.setattr(rq, "ResearchQueue", MagicMock())
    monkeypatch.setattr(_wp(), "_utcnow", lambda: REG)
    _scorer(monkeypatch, _db_of(EV_A, EV_B))
    monkeypatch.setattr(tr, "_INSTANCES", {})
    tr._FACTORIES["weather"]().register_challenger(
        ChallengerSpec(name=BASE, parent_model_id="weather_v2")
    )

    def cannot_build(self: Any, *a: Any, **kw: Any) -> None:
        raise RuntimeError("registry backend misconfigured")

    monkeypatch.setattr(ModelRegistry, "__init__", cannot_build)
    monkeypatch.setattr(tr, "_INSTANCES", {})
    rc = _main(
        monkeypatch,
        "--domain", "weather", "--all-active", "--window-days", "7",
        "--register-weather-family", "--models-root", str(tmp_path / "models"),
        "--as-of", AS_OF,
    )  # fmt: skip
    assert rc == 1
    assert "weather family REFUSED: registry backend misconfigured" in capsys.readouterr().err
    monkeypatch.setattr(tr, "_INSTANCES", {})
    assert len(tr.get_tournament("weather").rounds_for(BASE)) == 1


def test_an_offset_timestamp_is_converted_not_relabelled(tmp_path, monkeypatch):
    """Round 2 (OpenAI; a real survivor). 01:00+02:00 is 23:00Z the day BEFORE a
    registration at 00:00Z, so the round is not yet forward. Relabelling the offset
    as UTC made it 01:00Z, after the registration, and scored it."""
    wp, t, reg = _family(tmp_path, monkeypatch)
    spec = _reg_theta(wp, t, reg, tmp_path, 0.5, 0.5, theta_list_sha=wp.FAMILY_THETAS_V1_SHA)
    t.state.challengers[spec.name]["registered_at"] = "2026-09-01T00:00:00+00:00"
    outcomes = _round_script().score_active_challengers(
        domain="weather",
        tournament=t,
        scorer=_scorer(monkeypatch, _db_of(EV_A, EV_B)),
        as_of="2026-09-01T01:00:00+02:00",
        dry_run=False,
    )
    by_name = {o.challenger_name: o for o in outcomes}
    assert (by_name[spec.name].skipped, by_name[spec.name].skip_reason) == (True, "not yet forward")


def test_a_retired_row_with_an_active_entry_is_not_scored(tmp_path, monkeypatch):
    """Pruning retires the row BEFORE it deactivates the entry, so a failed state save
    in between leaves the entry active with its row retired. A retired θ is never
    evidence again: its week is recorded unscored, and no ledger row is read. (PR-4 r4's
    one-read guard validated without the retired check the door applies.)"""
    wp, t, reg = _family(tmp_path, monkeypatch)
    spec = _reg_theta(wp, t, reg, tmp_path, 0.5, 0.5, theta_list_sha=wp.FAMILY_THETAS_V1_SHA)
    reg.deprecate(spec.name)
    assert t.state.challengers[spec.name]["active"] is True
    db = _db_of(EV_A, EV_B)
    payload = {**dataclasses.asdict(spec), "challenger_name": spec.name, "domain": "weather"}
    r = _scorer(monkeypatch, db)(payload, AS_OF)
    assert r.ic is None and db.calls == []
    assert r.notes == f"RETIRED (not scored): {spec.name!r} was retired"


def test_an_interrupt_during_the_family_step_stops_the_run(tmp_path, monkeypatch):
    """The family step catches Exception so a refusal cannot sink the baseline's week.
    It must not catch BaseException: an operator's Ctrl-C stops the run (RSI PR-5 r3)."""
    from sibyl.research import queue as rq
    from sibyl.research import tournament_registry as tr

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SIBYL_REGISTRY_BACKEND", "json")
    monkeypatch.setattr(rq, "ResearchQueue", MagicMock())
    wp = _wp()

    def interrupt(*a: Any, **kw: Any) -> Any:
        raise KeyboardInterrupt

    monkeypatch.setattr(wp, "register_family", interrupt)
    monkeypatch.setattr(tr, "_INSTANCES", {})
    _seed_weather_baseline()
    with pytest.raises(KeyboardInterrupt):
        _main(
            monkeypatch,
            "--domain", "weather", "--all-active", "--window-days", "7",
            "--register-weather-family", "--models-root", str(tmp_path / "models"),
            "--as-of", AS_OF,
        )  # fmt: skip


# ── DESIGN D7: the family is never auto-pruned ────────────────────────────────────
#
# The operator's decision (2026-09-25, 7/7): WeatherTournament never auto-prunes a θ of
# the challenger family. The base rule's lead streak is the lead over EVERY challenger,
# and its mean is compared unpaired against the baseline's all-round mean: the two tests
# the paired gate rules out for promotion. A pruned θ is retired for good, and pruning
# frees nothing, since weather_max_active() holds the baseline and all 12.

#: A pre-PR-4 roster entry (no predictor, no family row), named as a family θ would be.
#: It meets every base prune criterion too, so a run that prunes it shows the prune RAN,
#: and a family identified by name would wrongly exempt it.
DECOY = "weather_blend_000000000000"


def _legacy(t: Any, name: str) -> None:
    """A roster entry without a predictor, as a state file from before RSI PR-4 holds one."""
    t.state.challengers[name] = dataclasses.asdict(
        ChallengerSpec(name=name, parent_model_id="weather_v2")
    ) | {"active": True}
    t.state.save(t.state_path)


def _four_losing_weeks(t: Any, entries: dict[str, str | None]) -> None:
    """Four weekly rounds after REG: the baseline scores 0.80 and each entry 0.70, under
    its digest (None for a legacy entry)."""
    for i in range(4):
        at = (REG + timedelta(days=1 + 7 * i)).isoformat()
        t.record_round(RoundResult(BASE, at, 0.80, 50, 50))
        for name, digest in entries.items():
            t.record_round(RoundResult(name, at, 0.70, 50, 50, predictor_digest=digest))


def _meets_every_prune_criterion(t: Any, name: str) -> None:
    """The base rule's criteria, read off the board the prune itself reads: at least
    AUTO_DEACTIVATE_MIN_ROUNDS scored rounds, a lead streak of 0, a mean below the bar,
    and not leaderboard #1."""
    board = t.compute_leaderboard()
    (entry,) = [e for e in board if e.challenger_name == name]
    assert entry.n_rounds >= t.AUTO_DEACTIVATE_MIN_ROUNDS
    assert entry.consecutive_lead_rounds == 0
    assert entry.mean_ic is not None and entry.mean_ic < t._baseline_reference_ic()
    assert board[0].challenger_name != name


def _exempt_setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, ...]:
    """A family θ and the decoy, both meeting every base prune criterion."""
    wp, t, reg = _family(tmp_path, monkeypatch)
    spec = _reg_theta(wp, t, reg, tmp_path, 0.5, 0.5, theta_list_sha=wp.FAMILY_THETAS_V1_SHA)
    _legacy(t, DECOY)
    _four_losing_weeks(t, {spec.name: spec.predictor_digest, DECOY: None})
    for name in (spec.name, DECOY):
        _meets_every_prune_criterion(t, name)
    return wp, t, reg, spec


def test_the_weekly_main_never_prunes_a_family_theta(tmp_path, monkeypatch, capsys, archive):
    """RED on 516b700c5. The real weekly path, with the template's argv: the prune is
    tournament_round.py's ``prune_underperformers(registry=...)`` call. A family θ that
    meets EVERY base criterion stays active and its row unretired. The same run prunes
    the decoy, which meets them too, so the prune ran. The week has nothing settled (as
    on gmk, 2026-09-25), so the prune judges the four weeks already on the board."""
    from sibyl.research import queue as rq
    from sibyl.research import tournament_registry as tr

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SIBYL_REGISTRY_BACKEND", "json")
    monkeypatch.setattr(rq, "ResearchQueue", MagicMock())
    wp = _wp()
    monkeypatch.setattr(wp, "_utcnow", lambda: REG)
    _scorer(monkeypatch, _db_of())
    monkeypatch.setattr(tr, "_INSTANCES", {})
    t = tr._FACTORIES["weather"]()
    t.register_challenger(ChallengerSpec(name=BASE, parent_model_id="weather_v2"))
    reg = ModelRegistry(backend="json")
    spec = _reg_theta(wp, t, reg, tmp_path, 0.5, 0.5, theta_list_sha=wp.FAMILY_THETAS_V1_SHA)
    _legacy(t, DECOY)
    _four_losing_weeks(t, {spec.name: spec.predictor_digest, DECOY: None})
    for name in (spec.name, DECOY):
        _meets_every_prune_criterion(t, name)

    as_of = (REG + timedelta(days=29)).isoformat()
    rc = _main(
        monkeypatch, "--domain", "weather", "--all-active", "--window-days", "7", "--as-of", as_of
    )
    assert rc == 0
    pruned = [ln for ln in capsys.readouterr().out.splitlines() if "PRUNED" in ln]
    assert pruned == [f"[tour-round] PRUNED underperformer challenger={DECOY}"]
    monkeypatch.setattr(tr, "_INSTANCES", {})
    after = tr.get_tournament("weather")
    assert after.state.challengers[DECOY]["active"] is False
    assert after.state.challengers[spec.name]["active"] is True
    assert ModelRegistry(backend="json").get(spec.name).status == "experimental"
    assert after.state.challengers[BASE]["active"] is True


def test_a_family_theta_is_exempt_and_the_decoy_is_pruned(tmp_path, monkeypatch, archive):
    wp, t, reg, spec = _exempt_setup(tmp_path, monkeypatch)
    baseline_before = dict(t.state.challengers[BASE])
    assert t.prune_underperformers(registry=reg) == [DECOY]
    assert t.state.challengers[spec.name]["active"] is True
    assert reg.get(spec.name).status == "experimental"
    assert t.state.challengers[BASE] == baseline_before, "the baseline is untouched"


def test_the_exemption_is_the_family_row_not_the_name_nor_the_predictor(
    tmp_path, monkeypatch, archive
):
    """A θ is exempt exactly when ``family_trial_count`` counts its row: a weather row
    tagged FAMILY_TAG. Here a legacy entry (no predictor) WITH such a row is exempt; one
    whose row is not the family's, and the decoy (a family θ's name, no row), are
    pruned."""
    wp, t, reg = _family(tmp_path, monkeypatch)
    predictor = wp.canonical_predictor(0.25, 0.25)
    digest = wp.predictor_digest(predictor)
    tagged = wp.model_entry_for(
        "wx_tagged", predictor, digest, registered_at=REG.isoformat(),
        models_root=tmp_path / "models",
    )  # fmt: skip
    reg.register(tagged)
    reg.register(dataclasses.replace(tagged, model_id="wx_untagged", tags=[wp.CHALLENGER_TAG]))
    for name in ("wx_tagged", "wx_untagged", DECOY):
        _legacy(t, name)
    _four_losing_weeks(t, {"wx_tagged": None, "wx_untagged": None, DECOY: None})
    k = wp.family_trial_count(reg)
    assert set(t.prune_underperformers(registry=reg)) == {"wx_untagged", DECOY}
    assert t.state.challengers["wx_tagged"]["active"] is True
    assert wp.family_trial_count(reg) == k == 1, "the exempt entry is the one K counts"


def test_a_retired_row_on_an_active_entry_is_still_exempt(tmp_path, monkeypatch, archive):
    """Round 1 (DeepSeek, m5). Exempt means counted in K, and K counts RETIRED rows. The
    reachable case: a deactivation retired the row and its state save then failed, so the
    entry is still active. Meeting every prune criterion, it is exempt, not pruned."""
    wp, t, reg, spec = _exempt_setup(tmp_path, monkeypatch)
    reg.deprecate(spec.name)
    assert reg.get(spec.name).status == "deprecated" and wp.family_trial_count(reg) == 1
    _meets_every_prune_criterion(t, spec.name)
    assert t.prune_underperformers(registry=reg) == [DECOY]
    assert t.state.challengers[spec.name]["active"] is True


def test_the_archive_gets_the_registry_the_family_was_read_from(tmp_path, monkeypatch, archive):
    """Round 1 (Kimi). When the round passes no registry (ModelRegistry() failed) and
    trials_registry is set, the pruned entry's verdict goes to trials_registry. Given
    the caller's None, the base archive would silently write nowhere."""
    wp, t, reg, spec = _exempt_setup(tmp_path, monkeypatch)
    t.trials_registry = reg
    seen: list[Any] = []
    real = t._record_verdicts
    monkeypatch.setattr(
        t,
        "_record_verdicts",
        lambda *a, **kw: (seen.append(kw.get("_registry")), real(*a, **kw))[1],
    )
    assert t.prune_underperformers(registry=None) == [DECOY]
    assert seen == [reg]
    other = ModelRegistry(path=tmp_path / "other.json", backend="json")
    for row in reg.list_all():
        other.register(row)
    seen.clear()
    _legacy(t, "wx_second")
    _four_losing_weeks(t, {"wx_second": None})
    assert t.prune_underperformers(registry=other) == ["wx_second"]
    assert seen == [other], "a registry the caller passes is the one used"


def test_the_family_is_read_from_trials_registry_when_none_is_passed(
    tmp_path, monkeypatch, archive
):
    wp, t, reg, spec = _exempt_setup(tmp_path, monkeypatch)
    t.trials_registry = reg
    assert t.prune_underperformers() == [DECOY]
    assert t.state.challengers[spec.name]["active"] is True


def test_with_no_registry_to_read_the_family_nothing_is_pruned(
    tmp_path, monkeypatch, archive, caplog
):
    """Which entries are exempt is unknown, so NOTHING is pruned, the decoy included: a
    missed prune costs nothing here, and a wrong one is permanent."""
    wp, t, reg, spec = _exempt_setup(tmp_path, monkeypatch)
    t.trials_registry = None
    assert t.prune_underperformers() == []
    assert t.state.challengers[spec.name]["active"] is True
    assert t.state.challengers[DECOY]["active"] is True
    assert "prune REFUSED for weather: no registry" in caplog.text


class _Unforeseen(Exception):
    """Neither an OSError nor any type a narrowed catch would name."""


@pytest.mark.parametrize("exc", [OSError("pg down"), _Unforeseen("?")])
def test_an_unreadable_family_prunes_nothing(tmp_path, monkeypatch, archive, caplog, exc):
    wp, t, reg, spec = _exempt_setup(tmp_path, monkeypatch)

    def down(*a: Any, **kw: Any) -> Any:
        raise exc

    monkeypatch.setattr(reg, "list_all", down)
    assert t.prune_underperformers(registry=reg) == []
    assert t.state.challengers[spec.name]["active"] is True
    assert t.state.challengers[DECOY]["active"] is True
    (record,) = [
        r for r in caplog.records if "the challenger family is unreadable" in r.getMessage()
    ]
    assert record.getMessage().startswith("prune REFUSED for weather")
    assert record.exc_info is not None and record.exc_info[1] is exc, "the traceback is logged"


def test_an_interrupt_reading_the_family_propagates(tmp_path, monkeypatch, archive):
    wp, t, reg, spec = _exempt_setup(tmp_path, monkeypatch)

    def interrupt(*a: Any, **kw: Any) -> Any:
        raise KeyboardInterrupt

    monkeypatch.setattr(reg, "list_all", interrupt)
    with pytest.raises(KeyboardInterrupt):
        t.prune_underperformers(registry=reg)


def test_the_callers_protect_names_and_min_rounds_still_apply(tmp_path, monkeypatch, archive):
    wp, t, reg, spec = _exempt_setup(tmp_path, monkeypatch)
    assert t.prune_underperformers(registry=reg, protect_names=[DECOY]) == []
    assert t.prune_underperformers(registry=reg, min_rounds=5) == []
    assert t.state.challengers[DECOY]["active"] is True
    assert t.prune_underperformers(registry=reg) == [DECOY]


def test_control_the_leaderboard_top_is_still_protected(tmp_path, monkeypatch, archive):
    """MUST SURVIVE (passes on 516b700c5). With the baseline off the board (its rounds
    still set the bar), the top entry is kept though below the bar, and the next is
    pruned."""
    wp, t, reg = _family(tmp_path, monkeypatch)
    _legacy(t, "wx_top")
    _legacy(t, DECOY)
    for i in range(4):
        at = (REG + timedelta(days=1 + 7 * i)).isoformat()
        t.record_round(RoundResult(BASE, at, 0.80, 50, 50))
        t.record_round(RoundResult("wx_top", at, 0.75, 50, 50))
        t.record_round(RoundResult(DECOY, at, 0.70, 50, 50))
    t.state.challengers[BASE]["active"] = False
    assert t._baseline_reference_ic() == pytest.approx(0.80)
    assert t.compute_leaderboard()[0].challenger_name == "wx_top"
    assert t.prune_underperformers(registry=reg) == [DECOY]
    assert t.state.challengers["wx_top"]["active"] is True


def test_control_no_other_domain_resolves_the_weather_prune():
    """MUST SURVIVE. Every other tournament keeps the base rule, byte for byte: each
    resolves ``prune_underperformers`` to the base class's own function."""
    stack, seen = list(T.Tournament.__subclasses__()), set()
    while stack:
        cls = stack.pop()
        if cls.__module__.startswith("sibyl."):
            seen.add(cls)
        stack.extend(cls.__subclasses__())
    others = {c for c in seen if not issubclass(c, WeatherTournament)}
    assert {c.__name__ for c in others} >= {
        "EquityTournament", "EconomicsTournament", "CryptoTournament", "NFLTournament",
    }  # fmt: skip
    assert all(c.prune_underperformers is T.Tournament.prune_underperformers for c in others)


def test_a_subclass_may_not_override_the_prune(tmp_path):
    """The exemption is WeatherTournament's own method, and final: a subclass that could
    replace it could prune a family θ, which retires it for good."""
    with pytest.raises(TypeError) as over:
        type("_Over", (WeatherTournament,), {"prune_underperformers": lambda self, **k: []})
    assert str(over.value) == (
        "_Over may not override prune_underperformers: the weather challenger family is "
        "exempt from auto-prune (DESIGN D7), and a pruned θ is retired for good"
    )

    class _Skip:
        def __init_subclass__(cls, **kwargs: Any) -> None:
            pass

        def prune_underperformers(self, **kw: Any) -> list[str]:
            return []

    class _Evil(_Skip, WeatherTournament):
        pass

    with pytest.raises(TypeError, match="may not override prune_underperformers"):
        _Evil(state_path=tmp_path / "s.json")
