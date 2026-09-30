"""A weekly round on a state with no bar to judge against REFUSES, by name (tau, 2026-09-29).

The bar-v3 state-path bump started ``tournament_state_weather_venue_v3.json`` empty, and
nothing carried the baseline challenger over. The first v3 round (as_of
2026-09-28T06:51Z on gmk) had no ``weather_v2_baseline``, so every decision was
``NO_BASELINE_BAR``, and it exited 0. The baseline was seeded by hand at 23:00Z.

Now a round refuses before anything is registered, scored or written, rc 1, naming the
fix (``baseline_refusal``, round 2): (a) any domain whose bar is not external, when there
is no bar and this run cannot make one; (b) weather, also when its baseline is inactive.
Equities' external bar keeps its old behaviour. The weekly run records the refusal through the family_run writer, so the v1.1.1
probe (``scripts/check_v111_weather.py``) FAILs M1-M3 on this run instead of reading the
previous week's record as current. The refusal never depends on that write.
"""

from __future__ import annotations

import importlib.util
import json
import logging
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

import sibyl.research.verdicts as V
from sibyl.research.tournament import (
    ChallengerSpec,
    CryptoTournament,
    EquityTournament,
    RoundResult,
    WeatherTournament,
)

from ..research.test_weather_challenger import BASE, EV_A, EV_B, REG, _round_script, _scorer
from ..research.test_weather_venue_fitness import AS_OF, _db_of

REPO_ROOT = Path(__file__).resolve().parents[3]
V3 = "data/research/tournament_state_weather_venue_v3.json"


def _load(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


PROBE = _load("_refusal_check_v111_weather", REPO_ROOT / "scripts" / "check_v111_weather.py")
SEED = _load("_refusal_seed_challengers", REPO_ROOT / "scripts" / "seed_tournament_challengers.py")


def _gmk_argv(tmp_path: Path, *extra: str) -> list[str]:
    """gmk's weekly weather command (the unit's drop-in), with a test models root."""
    return [
        "--domain", "weather", "--all-active", "--window-days", "7",
        "--register-weather-family", "--models-root", str(tmp_path / "models"),
        "--as-of", AS_OF, *extra,
    ]  # fmt: skip


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A fresh working directory: the weather state does not exist yet (the v3 bump).
    The archive is captured, and a DB resolves from the registry, so a tombstone the
    code writes is SEEN rather than suppressed."""
    from sibyl.autopilot import retrain_loop
    from sibyl.research import queue as rq
    from sibyl.research import tournament_registry as tr
    from sibyl.research import weather_predictor as wp

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SIBYL_REGISTRY_BACKEND", "json")
    queue = MagicMock()
    monkeypatch.setattr(rq, "ResearchQueue", queue)
    monkeypatch.setattr(wp, "_utcnow", lambda: REG)
    _scorer(monkeypatch, _db_of(EV_A, EV_B))
    rows: list[dict[str, Any]] = []
    monkeypatch.setattr(V, "record_verdict", lambda db, **kw: rows.append(kw) or 1)
    monkeypatch.setattr(retrain_loop, "_resolve_registry_db", lambda registry, db=None: object())
    monkeypatch.setattr(tr, "_INSTANCES", {})
    return {"rows": rows, "tr": tr, "queue": queue}


def _main(monkeypatch: pytest.MonkeyPatch, argv: list[str]) -> int:
    from sibyl.research import tournament_registry as tr

    mod = _round_script()
    monkeypatch.setattr(sys, "argv", ["tournament_round.py", *argv])
    monkeypatch.setattr(tr, "_INSTANCES", {})
    return mod.main()


def _refusals(
    rows: list[dict[str, Any]], code: str = "refused:no_baseline_challenger"
) -> list[dict[str, Any]]:
    return [r for r in rows if r["reason_code"] == code]


def _baseline(t: Any, name: str, *, rounds: int = 0, active: bool = True) -> None:
    """Put a baseline entry on ``t``'s roster with ``rounds`` scored weekly rounds."""
    t.register_challenger(ChallengerSpec(name=name, parent_model_id="incumbent"))
    for i in range(rounds):
        at = f"2026-09-{7 + 7 * i:02d}T06:42:00+00:00"
        t.record_round(RoundResult(name, at, 0.80, 25, 125, pred_std=0.2))
    t.state.challengers[name]["active"] = active
    t.state.save(t.state_path)


def _probe_reads(*written: tuple[str, dict[str, Any], dict[str, Any]]) -> dict[str, Any]:
    """Rows as the probe's SQL (PR-A r6, ``_ROWS_SQL``) returns them through psycopg2, one
    per (reason_code, detail, bar), in write order: ``jsonb_typeof(reason_detail)`` is
    ``object`` and the jsonb arrives decoded, round-tripped through JSON as the database
    stores it. Then the REAL pick_run and classify."""
    rows = [
        (i, code, "object", json.loads(json.dumps(d)), json.loads(json.dumps(bar)),
         "2026-09-24", f"k{i}")
        for i, (code, d, bar) in enumerate(written, start=1)
    ]  # fmt: skip
    picked = PROBE.pick_run(rows)
    assert picked["corrupt_row"] is None, picked
    return PROBE.classify(
        {**picked, "registry": {}, "k_registry": 12,
         "newest_weekly_run": "2026-09-17T00:00:00+00:00", "now": "2026-09-24T01:00:00+00:00"}
    )  # fmt: skip


LAST_WEEK = {"as_of": "2026-09-17T00:00:00+00:00", "k": 12, "selected": None, "family": []}


def _files(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


# ── the red: gmk's command on a state with no baseline ───────────────────────────────


def test_a_weekly_round_with_no_baseline_refuses_naming_it(tmp_path, monkeypatch, env, capsys):
    """RED on PR-A's head fe8b12290: the round ran and returned 0. Now: rc 1, the
    refusal names weather_v2_baseline and the state file, and nothing is registered,
    scored or written (the family's params.json, the state file)."""
    before = _files(tmp_path)
    assert _main(monkeypatch, _gmk_argv(tmp_path)) == 1
    err = capsys.readouterr().err
    assert "[tour-round] REFUSED domain=weather:" in err
    assert f"no baseline challenger in {V3} (expected {BASE})" in err
    assert "scripts/seed_tournament_challengers.py --domain weather" in err
    assert not (tmp_path / V3).exists()
    assert not (tmp_path / "models").exists()
    assert _files(tmp_path) == before
    assert [r["reason_code"] for r in env["rows"]] == ["refused:no_baseline_challenger"]


def test_the_refusal_tombstone_fails_the_probe_naming_the_challenger(tmp_path, monkeypatch, env):
    """Through the real probe: the tombstone is the family_run writer's own row, under
    this run's as_of and the pinned bar-v3 digest. The probe's pick_run takes it as a
    VALID row (a canonical as_of, so not a malformed-row FAIL) over last week's record,
    and classify FAILs M1-M3 naming the refusal and the missing challenger."""
    assert _main(monkeypatch, _gmk_argv(tmp_path)) == 1
    (tomb,) = _refusals(env["rows"])
    # the probe's WHERE clause, row for row
    assert (tomb["domain"], tomb["subject_kind"], tomb["stage"], tomb["written_by"]) == (
        "weather",
        "family_run",
        "weekly_run",
        "auto:tournament",
    )
    assert tomb["bar"]["bar_digest"] == PROBE.PINNED_BAR_DIGEST
    assert tomb["outcome"] == "INSUFFICIENT"  # never FAIL: recent_failures reads FAIL rows
    detail = tomb["reason_detail"]
    assert detail["as_of"] == AS_OF == "2026-09-24T00:00:00+00:00"
    assert (detail["refused"], detail["challenger"], detail["state_path"]) == (
        "no_baseline_challenger",
        BASE,
        V3,
    )
    out = _probe_reads(
        ("no_promotion", LAST_WEEK, tomb["bar"]), (tomb["reason_code"], detail, tomb["bar"])
    )
    for m in ("m1", "m2", "m3"):
        assert out[m]["status"] == "FAIL", out[m]
        assert "refused: no baseline challenger" in out[m]["detail"]
        assert BASE in out[m]["detail"]


# ── controls ────────────────────────────────────────────────────────────────────────


def test_control_the_same_state_seeded_runs(tmp_path, monkeypatch, env, capsys):
    """With the baseline the seed script registers, the same command proceeds."""
    assert SEED.seed_domain("weather") == f"seeded:weather={BASE}@{V3}"
    assert _main(monkeypatch, _gmk_argv(tmp_path)) == 0
    captured = capsys.readouterr()
    assert "REFUSED" not in captured.err
    assert "[tour-round] OK challenger=weather_v2_baseline" in captured.out
    assert _refusals(env["rows"]) == []


def test_control_a_role_baseline_counts_and_a_role_candidate_does_not(tmp_path):
    """The rule is the tournament's own (Tournament._is_baseline), not a suffix copy: an
    explicit role wins over the name, in both directions."""
    mod = _round_script()
    t = WeatherTournament(state_path=tmp_path / "s.json")
    t.state.challengers["wx_incumbent"] = {"name": "wx_incumbent", "role": "baseline"}
    assert mod.baseline_refusal(t, "weather") is None
    t.state.challengers = {BASE: {"name": BASE, "role": "candidate"}}
    assert mod.baseline_refusal(t, "weather") is not None


@pytest.mark.parametrize(
    ("make", "refuses"),
    [
        (lambda p: CryptoTournament(state_path=p / "c.json"), False),
        (lambda p: EquityTournament(state_path=p / "e.json"), False),
        (
            lambda p: EquityTournament(
                state_path=p / "e.json", bar_metadata_path=p / "no_metadata.json"
            ),
            False,
        ),
        (lambda p: CryptoTournament(state_path=p / "c.json", baseline_ic=None), True),
        (lambda p: WeatherTournament(state_path=p / "w.json"), True),
    ],
    ids=[
        "crypto-static-bar",
        "equities-resolved-bar",
        "equities-unresolved-external-bar",
        "crypto-built-with-no-bar",
        "weather",
    ],
)
def test_scope_only_a_tournament_with_no_bar_refuses(tmp_path, make, refuses):
    """With no baseline on the roster, (a) refuses exactly when there is no bar: a static
    bar is one, and an EXTERNAL bar never refuses, resolved or not (equities keeps its old
    behaviour). gmk's equities state holds no baseline (2026-09-29), so scoping by the
    seed table would have failed its weekly round."""
    t = make(tmp_path)
    assert t.baseline_names() == []
    assert (_round_script().baseline_refusal(t, t.domain) is not None) is refuses


def test_an_inactive_baseline_that_never_scored_refuses_as_no_bar(
    tmp_path, monkeypatch, env, capsys
):
    """(a): an inactive baseline with no scored round gives no bar, and no run scores it.
    The seed script would say already-seeded, so the refusal says INACTIVE and names it."""
    SEED.seed_domain("weather")
    t = WeatherTournament(state_path=tmp_path / V3)
    t.state.challengers[BASE]["active"] = False
    t.state.save(t.state_path)
    before = (tmp_path / V3).read_bytes()
    assert _main(monkeypatch, _gmk_argv(tmp_path)) == 1
    err = capsys.readouterr().err
    assert f"the baseline challenger {BASE} in {V3} is INACTIVE and has no scored round" in err
    assert (tmp_path / V3).read_bytes() == before
    (tomb,) = _refusals(env["rows"])
    assert tomb["reason_detail"]["inactive"] == [BASE]
    assert tomb["reason_detail"]["challenger"] == BASE


def test_weather_refuses_an_inactive_baseline_even_when_its_rounds_set_a_bar(
    tmp_path, monkeypatch, env, capsys
):
    """(b), weather only: the inactive baseline's past rounds still set a bar (0.80), so
    (a) does not fire, but this run would score no baseline round and its weekly record
    could not count it. Refused as inactive_baseline_challenger, recorded, and the probe
    FAILs on it."""
    t = WeatherTournament(state_path=tmp_path / V3)
    _baseline(t, BASE, rounds=2, active=False)
    before = (tmp_path / V3).read_bytes()
    assert _main(monkeypatch, _gmk_argv(tmp_path)) == 1
    err = capsys.readouterr().err
    assert f"the baseline challenger {BASE} in {V3} is INACTIVE: its past rounds" in err
    assert t.baseline_reference_ic() == pytest.approx(0.80)
    assert (tmp_path / V3).read_bytes() == before
    assert _refusals(env["rows"]) == []
    (tomb,) = _refusals(env["rows"], "refused:inactive_baseline_challenger")
    detail = tomb["reason_detail"]
    assert (detail["refused"], detail["challenger"], detail["inactive"]) == (
        "inactive_baseline_challenger",
        BASE,
        [BASE],
    )
    out = _probe_reads(
        ("no_promotion", LAST_WEEK, tomb["bar"]), (tomb["reason_code"], detail, tomb["bar"])
    )
    for m in ("m1", "m2", "m3"):
        assert out[m]["status"] == "FAIL"
        assert "refused: inactive baseline challenger" in out[m]["detail"]


def test_an_inactive_scored_baseline_is_a_bar_where_no_active_one_is_required(tmp_path):
    """The round-1 flaw (OpenAI leg, tau's verify): an inactive baseline's rounds DO set a
    bar (_measured_baseline_ic reads every baseline entry), so (a) must not say "no bar".
    Crypto built with no static bar, and equities with an unreadable metadata bar, each
    with only an inactive scored baseline, proceed."""
    mod = _round_script()
    crypto = CryptoTournament(state_path=tmp_path / "c.json", baseline_ic=None)
    _baseline(crypto, "crypto_v16b_baseline", rounds=2, active=False)
    assert mod.baseline_refusal(crypto, "crypto") is None
    assert crypto.baseline_reference_ic() == pytest.approx(0.80)
    equities = EquityTournament(
        state_path=tmp_path / "e.json", bar_metadata_path=tmp_path / "no_metadata.json"
    )
    _baseline(equities, "equities_v7_baseline", rounds=2, active=False)
    assert mod.baseline_refusal(equities, "equities") is None


def test_two_baselines_are_an_ambiguous_bar(tmp_path):
    """Two baseline entries: _measured_baseline_ic refuses to pick one, so a tournament
    with no static bar has none even though one is active, and no run changes that. It
    refuses, naming both. A static-bar domain falls back to its bar and proceeds."""
    mod = _round_script()
    t = WeatherTournament(state_path=tmp_path / "w.json")
    _baseline(t, BASE)
    _baseline(t, "weather_v3_baseline", rounds=1, active=False)
    refusal = mod.baseline_refusal(t, "weather")
    assert refusal is not None and refusal["refused"] == "no_baseline_challenger"
    assert (
        f"2 baseline challengers in {t.state_path} ({BASE}, weather_v3_baseline)"
        in (refusal["detail"])
    )
    assert refusal["inactive"] == ["weather_v3_baseline"]
    crypto = CryptoTournament(state_path=tmp_path / "c.json")
    _baseline(crypto, "crypto_v16b_baseline")
    _baseline(crypto, "crypto_v17_baseline", rounds=1)
    assert mod.baseline_refusal(crypto, "crypto") is None


def test_one_active_baseline_with_no_round_yet_proceeds(tmp_path):
    """A freshly seeded baseline has no round, so no bar YET, but this run scores it
    before the promote step: (a) does not fire."""
    t = WeatherTournament(state_path=tmp_path / "w.json")
    _baseline(t, BASE)
    assert _round_script().baseline_refusal(t, "weather") is None
    assert t.baseline_reference_ic() is None


# ── what the refusal writes, and when ───────────────────────────────────────────────


def test_dry_run_refuses_and_writes_nothing(tmp_path, monkeypatch, env, capsys):
    before = _files(tmp_path)
    assert _main(monkeypatch, _gmk_argv(tmp_path, "--dry-run")) == 1
    assert "REFUSED domain=weather" in capsys.readouterr().err
    assert env["rows"] == []
    assert _files(tmp_path) == before


_TICKET_LIMITS = pytest.mark.parametrize(
    "limit", [[], ["--max-tickets", "3"], ["--max-tickets", "0"]], ids=["default", "3", "0"]
)
_TICKET_FLAGS = pytest.mark.parametrize(
    "flag", [[], ["--skip-promote"], ["--dry-run"]], ids=["plain", "skip", "dry"]
)


def _stub_the_round(monkeypatch: pytest.MonkeyPatch, mod: Any, tournament_cls: Any) -> list[str]:
    """Record every step past the refusal, each stub returning what the real step returns
    (tau: a None stub made the TK mutant die on a TypeError, not on the rc it asserts)."""
    calls: list[str] = []
    returns = {
        "run": [],
        "score_active_challengers": [],
        "record_family_matrix": "",
        "maybe_auto_promote": {"n_entries": 0, "n_promoted": 0},
        "complete_pending_tickets": {},
    }
    for fn, value in returns.items():
        monkeypatch.setattr(mod, fn, lambda *a, _fn=fn, _v=value, **k: calls.append(_fn) or _v)
    monkeypatch.setattr(
        tournament_cls, "prune_underperformers", lambda self, **k: calls.append("prune") or []
    )
    return calls


@_TICKET_LIMITS
@_TICKET_FLAGS
def test_weather_ticket_mode_is_refused_at_parse_time_before_the_bar_is_asked(
    tmp_path, monkeypatch, env, capsys, limit, flag
):
    """#2423: weather runs only with --all-active. Ticket mode is refused by parser.error,
    rc 2, before this refusal is reached: nothing is opened, scored, pruned or promoted,
    and no family_run row is appended."""
    mod = _round_script()
    env["queue"].return_value.claim_next.return_value = MagicMock(challenger_name="wx_pending")
    calls = _stub_the_round(monkeypatch, mod, WeatherTournament)
    with pytest.raises(SystemExit) as raised:
        _main(monkeypatch, ["--domain", "weather", *limit, *flag, "--as-of", AS_OF])
    assert raised.value.code == 2
    err = capsys.readouterr().err
    assert mod.WEATHER_TICKET_MODE_REFUSAL in err and "REFUSED domain=" not in err
    env["queue"].assert_not_called()
    assert calls == [] and env["rows"] == []


@_TICKET_LIMITS
@_TICKET_FLAGS
def test_ticket_mode_on_a_domain_with_no_bar_refuses_before_a_pending_ticket_is_claimed(
    tmp_path, monkeypatch, env, capsys, limit, flag
):
    """(a) is not weather-only: a ticket-mode run of a domain with no bar (crypto built
    without its static bar) refuses, rc 1, with a ticket PENDING, whatever its limit and
    flags: no queue is opened, nothing is scored, pruned or promoted, and no row is
    appended. With type-correct stubs, the TK mutant (a positive limit escapes the
    refusal) dies on the rc."""
    mod = _round_script()
    monkeypatch.setitem(
        env["tr"]._FACTORIES,
        "crypto",
        lambda: CryptoTournament(state_path=tmp_path / "c.json", baseline_ic=None),
    )
    env["queue"].return_value.claim_next.return_value = MagicMock(challenger_name="cr_pending")
    calls = _stub_the_round(monkeypatch, mod, CryptoTournament)
    assert _main(monkeypatch, ["--domain", "crypto", *limit, *flag, "--as-of", AS_OF]) == 1
    assert "REFUSED domain=crypto" in capsys.readouterr().err
    env["queue"].assert_not_called()
    assert calls == [] and env["rows"] == []


@pytest.mark.parametrize("outage", ["registry", "write-raises", "write-returns-nothing", "no-db"])
def test_a_failed_tombstone_is_an_error_and_the_run_still_refuses(
    tmp_path, monkeypatch, env, capsys, caplog, outage
):
    """The refusal never depends on its record (tau): every way the write can fail logs
    an ERROR, reports recorded=false, and the run still returns 1."""
    from sibyl.autopilot import retrain_loop
    from sibyl.models import registry as registry_mod

    if outage == "registry":

        def boom(*a: Any, **k: Any) -> Any:
            raise RuntimeError("registry outage")

        monkeypatch.setattr(registry_mod, "ModelRegistry", boom)
    elif outage == "write-raises":

        def raises(db: Any, **kw: Any) -> Any:
            raise RuntimeError("archive outage")

        monkeypatch.setattr(V, "record_verdict", raises)
    elif outage == "write-returns-nothing":
        monkeypatch.setattr(V, "record_verdict", lambda db, **kw: None)
    else:
        monkeypatch.setattr(retrain_loop, "_resolve_registry_db", lambda registry, db=None: None)
    with caplog.at_level(logging.ERROR):
        assert _main(monkeypatch, _gmk_argv(tmp_path)) == 1
    out = capsys.readouterr()
    assert "REFUSED domain=weather" in out.err
    summary = json.loads(out.out.strip().splitlines()[-1])
    assert summary["recorded"] is False and summary["refused"] == "no_baseline_challenger"
    assert any(
        "NOT recorded" in r.getMessage() for r in caplog.records if r.levelno == logging.ERROR
    ), [r.getMessage() for r in caplog.records]


def test_a_recorded_refusal_reports_recorded(tmp_path, monkeypatch, env, capsys):
    assert _main(monkeypatch, _gmk_argv(tmp_path)) == 1
    summary = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert summary == {
        "domain": "weather",
        "mode": "all-active",
        "as_of": "2026-09-24T00:00:00+00:00",
        "refused": "no_baseline_challenger",
        "challenger": BASE,
        "recorded": True,
        "dry_run": False,
    }


@pytest.mark.parametrize(
    "as_of", ["2026-09-23T20:00:00-04:00", None], ids=["offset-as-of", "timer-clock"]
)
def test_the_tombstone_as_of_is_the_weekly_writers_own_string(tmp_path, monkeypatch, env, as_of):
    """PR-A round 5: the probe accepts a family_run as_of only as the writer's canonical
    output (parsed, UTC, ``.isoformat()`` equal to the string), else a malformed-row FAIL.
    The refusal writes the round's own as_of: canonical from the clock (the timer, no
    --as-of) and from an offset --as-of, and the SAME string a seeded run's weekly writer
    receives as ``run_as_of``."""
    mod = _round_script()
    argv = ["--domain", "weather", "--all-active", "--window-days", "7"]
    argv += ["--as-of", as_of] if as_of else []
    assert _main(monkeypatch, argv) == 1
    (tomb,) = _refusals(env["rows"])
    written = tomb["reason_detail"]["as_of"]
    assert isinstance(written, str)
    assert datetime.fromisoformat(written).astimezone(UTC).isoformat() == written
    if as_of is None:
        return
    assert written == "2026-09-24T00:00:00+00:00"
    seen: list[Any] = []
    monkeypatch.setattr(
        mod,
        "maybe_auto_promote",
        lambda tournament, dry_run: (
            seen.append(tournament.run_as_of) or {"n_entries": 0, "n_promoted": 0}
        ),
    )
    SEED.seed_domain("weather")
    assert _main(monkeypatch, argv) == 0
    assert seen == [written]


def test_an_unreadable_external_bar_keeps_its_old_behaviour(
    tmp_path, monkeypatch, env, capsys, caplog
):
    """tau, round 2: equities' bar is external (models/equities_v7/metadata.json). With
    the file unreadable and no baseline, the round still runs, rc 0 (prune and promotion
    stay off), its ERROR names the file, and nothing advises seeding a baseline: a
    measured baseline would replace the 0.0563 gate bar with v7's own score."""
    missing = tmp_path / "no_metadata.json"
    monkeypatch.setattr(EquityTournament, "BAR_METADATA_PATH", missing)
    with caplog.at_level(logging.ERROR):
        assert _main(monkeypatch, ["--domain", "equities", "--all-active", "--as-of", AS_OF]) == 0
    out = capsys.readouterr()
    logged = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert any("equities bar unresolved" in m and str(missing) in m for m in logged), logged
    said = "\n".join([out.out, out.err, *logged])
    assert "REFUSED" not in said
    assert "seed_tournament_challengers" not in said and "equities_v7_baseline" not in said
    assert [r for r in env["rows"] if r["reason_code"].startswith("refused:")] == []


def test_a_domain_built_with_no_bar_refuses_generically(tmp_path, monkeypatch, env, capsys):
    """(a) is generic: any domain whose bar is not external. Crypto has a static bar in
    production; built without one and with no baseline, it refuses rc 1 naming
    crypto_v16b_baseline, and records nothing (it keeps no family_run record) without
    crashing for want of a writer."""
    monkeypatch.setitem(
        env["tr"]._FACTORIES,
        "crypto",
        lambda: CryptoTournament(state_path=tmp_path / "c.json", baseline_ic=None),
    )
    assert _main(monkeypatch, ["--domain", "crypto", "--all-active", "--as-of", AS_OF]) == 1
    out = capsys.readouterr()
    assert "[tour-round] REFUSED domain=crypto: no baseline challenger in" in out.err
    assert "(expected crypto_v16b_baseline)" in out.err
    assert json.loads(out.out.strip().splitlines()[-1])["recorded"] is False
    assert env["rows"] == []


def test_a_bar_with_no_paired_gate_records_no_tombstone(tmp_path, monkeypatch, env, caplog):
    """A v1/v2 bar keeps no family_run record, so its refusal writes none (the probe reads
    bar-v3 rows only)."""
    from sibyl.research.tournament import WEATHER_PROMOTION_BAR_V2

    t = WeatherTournament(state_path=tmp_path / "w.json")
    monkeypatch.setattr(t, "PROMOTION_BAR", WEATHER_PROMOTION_BAR_V2)
    with caplog.at_level(logging.ERROR):
        recorded = t.record_refused_run(
            as_of=AS_OF, refused="no_baseline_challenger", detail="d", registry=object()
        )
    assert recorded is False and env["rows"] == []
    assert any("keeps no family_run record" in r.getMessage() for r in caplog.records)


# ── the name is best-effort ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("broken", ["missing", "raises-on-import"])
def test_an_unreadable_seed_script_omits_the_name_and_still_refuses(
    tmp_path, monkeypatch, env, capsys, broken
):
    """The expected name only decorates a refusal already decided (tau): a seed script
    that cannot be loaded leaves the name out, and never turns the refusal into a crash
    or a pass."""
    mod = _round_script()
    bad = tmp_path / "elsewhere" / "seed.py"
    if broken == "raises-on-import":
        bad.parent.mkdir()
        bad.write_text("raise RuntimeError('broken seed script')\n")
    monkeypatch.setattr(mod, "SEED_SCRIPT", str(bad))
    assert _main(monkeypatch, _gmk_argv(tmp_path)) == 1
    err = capsys.readouterr().err
    assert "[tour-round] REFUSED domain=weather:" in err
    assert f"no baseline challenger in {V3}, so no bar exists" in err
    # The NAME's value, not the word "expected": a logging handler leaked by an earlier
    # test on the same xdist worker can print "--- Logging error ---" with a traceback
    # naming `_expected_baseline_name` into this stderr (#2446).
    assert BASE not in err
    (tomb,) = _refusals(env["rows"])
    assert tomb["reason_detail"]["challenger"] is None


def test_control_a_readable_seed_script_names_the_expected_baseline(
    tmp_path, monkeypatch, env, capsys
):
    """The assertion above can fail: with the seed script readable, the refusal carries
    the name's value."""
    assert _main(monkeypatch, _gmk_argv(tmp_path)) == 1
    err = capsys.readouterr().err
    assert "[tour-round] REFUSED domain=weather:" in err
    assert BASE in err
    (tomb,) = _refusals(env["rows"])
    assert tomb["reason_detail"]["challenger"] == BASE


# ── the seed stays idempotent on weather's path ─────────────────────────────────────


def test_the_weather_seed_is_idempotent(tmp_path, monkeypatch, env):
    assert SEED.seed_domain("weather") == f"seeded:weather={BASE}@{V3}"
    first = (tmp_path / V3).read_bytes()
    env["tr"]._INSTANCES.clear()
    assert SEED.seed_domain("weather") == f"already-seeded:weather={BASE}"
    assert (tmp_path / V3).read_bytes() == first
