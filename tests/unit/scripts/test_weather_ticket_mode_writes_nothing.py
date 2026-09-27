"""Weather refuses ticket mode: the weekly ``--all-active`` round is the ONLY weather run
that reads or writes its v3 state, or promotes.

gmk's system-scope ``sibyl-tournament-weather.timer`` (a legacy ticket-mode unit #667
dropped from the repo on 2026-06-03, still installed on gmk) ran
``tournament_round.py --domain weather --max-tickets 10`` every morning. Weather has
never had a TOURNAMENT_RUN ticket (gmk research_queue, 2026-09-27T14:27Z), so it scored
nothing, yet its 2026-09-27 01:21 EDT run recorded the family matrix, ran the prune,
measured R2 and ran the promote step. The operator disabled the timer that day; the
refusal makes it a mechanism, and a re-enabled unit fails visibly.

``main()`` is driven for real. Every collaborator it would reach is a spy that records
that it was reached, so "refused before anything is touched" is observed, not assumed.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
_spec = importlib.util.spec_from_file_location(
    "_tournament_round_weekly_guard", REPO_ROOT / "scripts" / "tournament_round.py"
)
assert _spec is not None and _spec.loader is not None
mod = importlib.util.module_from_spec(_spec)
sys.modules["_tournament_round_weekly_guard"] = mod
_spec.loader.exec_module(mod)

V3 = Path("data/research/tournament_state_weather_venue_v3.json")


def _spies(monkeypatch: pytest.MonkeyPatch, domain: str, argv: list[str]) -> list[str]:
    """Install a spy on everything ``main()`` reaches; return the log of what it reached."""
    from sibyl.research.tournament_registry import reset_registry, set_scorer, set_tournament

    ran: list[str] = []

    def record(name: str, value: Any = None) -> Any:
        def spy(*_a: Any, **_k: Any) -> Any:
            ran.append(name)
            return value() if callable(value) else value

        return spy

    def prune(**_kw: Any) -> list[str]:
        ran.append("prune")
        return []

    r2 = SimpleNamespace(status=None, detail="spy", meta=lambda: {"status": None})
    tournament = SimpleNamespace(prune_underperformers=prune, r2_verdict=None, r2_meta=None)
    monkeypatch.setattr(mod, "run", record("run", list))
    monkeypatch.setattr(mod, "score_active_challengers", record("score", list))
    monkeypatch.setattr(mod, "complete_pending_tickets", record("drain", dict))
    monkeypatch.setattr(mod, "record_family_matrix", record("matrix", "recorded"))
    monkeypatch.setattr(
        mod, "maybe_auto_promote", record("promote", lambda: {"n_entries": 0, "n_promoted": 0})
    )
    monkeypatch.setattr("sibyl.research.weather_r2.measure_r2", record("r2", r2))
    monkeypatch.setattr("sibyl.research.queue.ResearchQueue", record("queue", SimpleNamespace))
    monkeypatch.setattr("sibyl.models.registry.ModelRegistry", record("registry"))
    monkeypatch.setattr(sys, "argv", ["tournament_round.py", "--domain", domain, *argv])
    reset_registry()
    set_tournament(domain, tournament)
    set_scorer(domain, lambda payload, as_of: None)
    return ran


@pytest.fixture(autouse=True)
def _clean_registry():
    from sibyl.research.tournament_registry import reset_registry

    yield
    reset_registry()


# ── RED on 7ae3149cd ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "argv",
    [["--max-tickets", "10"], ["--dry-run"], []],
    ids=["the-gmk-unit's-command", "dry-run", "bare"],
)
def test_weather_ticket_mode_refuses_before_touching_anything(argv, monkeypatch, capsys, tmp_path):
    """rc != 0 and the reason on stderr, before any collaborator is reached; the v3 state
    file's bytes, and the directory around it, are exactly as they were."""
    monkeypatch.chdir(tmp_path)
    V3.parent.mkdir(parents=True)
    V3.write_bytes(b'{"rounds": {"weather_v2_baseline": []}}')
    before = sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*"))
    ran = _spies(monkeypatch, "weather", argv)
    with pytest.raises(SystemExit) as exc:
        mod.main()
    assert exc.value.code == 2
    assert mod.WEATHER_TICKET_MODE_REFUSAL in capsys.readouterr().err
    assert ran == []
    assert V3.read_bytes() == b'{"rounds": {"weather_v2_baseline": []}}'
    assert sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*")) == before


# ── CONTROLS (pass on 7ae3149cd too) ───────────────────────────────────────────────────


def test_control_the_weekly_weather_round_is_unchanged(monkeypatch):
    """The weekly unit's scoring command (less the family registration): every step, in
    order."""
    ran = _spies(monkeypatch, "weather", ["--all-active", "--window-days", "7"])
    assert mod.main() == 0
    assert ran == ["score", "queue", "drain", "matrix", "registry", "prune", "r2", "promote"]


def test_control_the_weekly_weather_round_with_skip_promote_is_unchanged(monkeypatch):
    ran = _spies(monkeypatch, "weather", ["--all-active", "--skip-promote"])
    assert mod.main() == 0
    assert ran == ["score", "queue", "drain", "matrix", "registry", "prune"]


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        ([], ["queue", "run", "registry", "prune", "promote"]),
        (["--all-active"], ["score", "queue", "drain", "registry", "prune", "promote"]),
    ],
    ids=["tickets", "all-active"],
)
def test_control_another_domains_modes_are_unchanged(argv, expected, monkeypatch):
    """The refusal is weather's: crypto's ticket mode still drains, prunes and promotes."""
    ran = _spies(monkeypatch, "crypto", argv)
    assert mod.main() == 0
    assert ran == expected
