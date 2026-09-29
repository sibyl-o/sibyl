"""A weekly round on a state with no bar to judge against REFUSES, by name (tau, 2026-09-29).

The bar-v3 state-path bump started ``tournament_state_weather_venue_v3.json`` empty, and
nothing carried the baseline challenger over. The first v3 round (as_of
2026-09-28T06:51Z on gmk) had no ``weather_v2_baseline``, so every decision was
``NO_BASELINE_BAR``, and it exited 0. The baseline was seeded by hand at 23:00Z.

Now a round whose tournament has no static bar and no ACTIVE baseline entry refuses
before anything is registered, scored or written, with rc 1, naming the challenger to
seed. The weekly run records the refusal through the family_run writer, so the v1.1.1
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
from sibyl.research.tournament import CryptoTournament, EquityTournament, WeatherTournament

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
    monkeypatch.setattr(rq, "ResearchQueue", MagicMock())
    monkeypatch.setattr(wp, "_utcnow", lambda: REG)
    _scorer(monkeypatch, _db_of(EV_A, EV_B))
    rows: list[dict[str, Any]] = []
    monkeypatch.setattr(V, "record_verdict", lambda db, **kw: rows.append(kw) or 1)
    monkeypatch.setattr(retrain_loop, "_resolve_registry_db", lambda registry, db=None: object())
    monkeypatch.setattr(tr, "_INSTANCES", {})
    return {"rows": rows, "tr": tr}


def _main(monkeypatch: pytest.MonkeyPatch, argv: list[str]) -> int:
    from sibyl.research import tournament_registry as tr

    mod = _round_script()
    monkeypatch.setattr(sys, "argv", ["tournament_round.py", *argv])
    monkeypatch.setattr(tr, "_INSTANCES", {})
    return mod.main()


def _refusals(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [r for r in rows if r["reason_code"] == "refused:no_baseline_challenger"]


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
    this run's as_of and the pinned bar-v3 digest, and the probe's classify FAILs M1-M3
    naming the missing challenger, never last week's record."""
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
    last_week = {"as_of": "2026-09-17T00:00:00+00:00", "k": 12, "selected": None, "family": []}
    newest = max([last_week, detail], key=lambda d: d["as_of"])
    out = PROBE.classify(
        {"row": {"reason_detail": newest, "bar": tomb["bar"]}, "registry": {},
         "k_registry": 12, "newest_weekly_run": "2026-09-17T00:00:00+00:00",
         "now": "2026-09-24T01:00:00+00:00"}
    )  # fmt: skip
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
            True,
        ),
        (lambda p: WeatherTournament(state_path=p / "w.json"), True),
    ],
    ids=["crypto-static-bar", "equities-resolved-bar", "equities-unresolved-bar", "weather"],
)
def test_scope_only_a_tournament_with_no_bar_refuses(tmp_path, make, refuses):
    """Scoped to NO_BASELINE_BAR: no static bar AND no active baseline. gmk's equities
    state holds no baseline (2026-09-29) and its bar resolves from the metadata, so
    scoping by the seed table would fail its weekly round."""
    t = make(tmp_path)
    assert t.baseline_names() == []
    assert (_round_script().baseline_refusal(t, t.domain) is not None) is refuses


def test_an_inactive_baseline_refuses_as_inactive_and_writes_nothing(
    tmp_path, monkeypatch, env, capsys
):
    """An inactive baseline is never scored, so there is still no bar. The seed script
    would say already-seeded, so the refusal says INACTIVE and names it."""
    SEED.seed_domain("weather")
    t = WeatherTournament(state_path=tmp_path / V3)
    t.state.challengers[BASE]["active"] = False
    t.state.save(t.state_path)
    before = (tmp_path / V3).read_bytes()
    assert _main(monkeypatch, _gmk_argv(tmp_path)) == 1
    err = capsys.readouterr().err
    assert f"the baseline challenger {BASE} in {V3} is INACTIVE" in err
    assert (tmp_path / V3).read_bytes() == before
    (tomb,) = _refusals(env["rows"])
    assert tomb["reason_detail"]["inactive"] == [BASE]


# ── what the refusal writes, and when ───────────────────────────────────────────────


def test_dry_run_refuses_and_writes_nothing(tmp_path, monkeypatch, env, capsys):
    before = _files(tmp_path)
    assert _main(monkeypatch, _gmk_argv(tmp_path, "--dry-run")) == 1
    assert "REFUSED domain=weather" in capsys.readouterr().err
    assert env["rows"] == []
    assert _files(tmp_path) == before


def test_ticket_mode_refuses_without_a_weekly_record(tmp_path, monkeypatch, env, capsys):
    """M1's record is one per WEEKLY run (PR-A): a ticket-mode run refuses, rc 1, and
    appends no family_run row."""
    argv = ["--domain", "weather", "--max-tickets", "0", "--as-of", AS_OF]
    assert _main(monkeypatch, argv) == 1
    assert "REFUSED domain=weather" in capsys.readouterr().err
    assert env["rows"] == []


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


def test_an_equities_round_with_no_bar_refuses_and_records_nothing(
    tmp_path, monkeypatch, env, capsys
):
    """Equities is in scope only when its metadata bar does not resolve and no baseline
    is on its roster: the same no-bar state. It has no family_run record, so it refuses,
    rc 1, names its seed, and writes nothing (it never crashes for want of a writer)."""
    monkeypatch.setattr(EquityTournament, "BAR_METADATA_PATH", tmp_path / "no_metadata.json")
    assert _main(monkeypatch, ["--domain", "equities", "--all-active", "--as-of", AS_OF]) == 1
    out = capsys.readouterr()
    assert "[tour-round] REFUSED domain=equities:" in out.err
    assert "(expected equities_v7_baseline)" in out.err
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
    assert f"no baseline challenger in {V3}, so no bar exists" in err
    assert "expected" not in err
    (tomb,) = _refusals(env["rows"])
    assert tomb["reason_detail"]["challenger"] is None


# ── the seed stays idempotent on weather's path ─────────────────────────────────────


def test_the_weather_seed_is_idempotent(tmp_path, monkeypatch, env):
    assert SEED.seed_domain("weather") == f"seeded:weather={BASE}@{V3}"
    first = (tmp_path / V3).read_bytes()
    env["tr"]._INSTANCES.clear()
    assert SEED.seed_domain("weather") == f"already-seeded:weather={BASE}"
    assert (tmp_path / V3).read_bytes() == first
