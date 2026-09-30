"""Weather refuses ticket mode: ``tournament_round.py`` runs weather only with
``--all-active``, the weekly unit's mode (the mode, not the cadence).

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

import contextlib
import importlib.util
import itertools
import os
import subprocess
import sys
from collections.abc import Iterator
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

#: Armed only inside :func:`_writes_observed`; the audit hook is process-wide and cannot
#: be removed, so it records nothing the rest of the time.
_WRITES: list[str] | None = None
_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC
_MUTATING_EVENTS = frozenset(
    {"os.rename", "os.replace", "os.remove", "os.rmdir", "os.mkdir", "os.truncate",
     "shutil.copyfile", "shutil.move", "shutil.rmtree"}
)  # fmt: skip
#: A child process writes through its own audit hooks, never this one, so a spawn is
#: recorded as a write. Each value is how many leading arguments to record: the program
#: and its argv, never the env (it can carry secrets).
_SPAWN_EVENTS = {
    "subprocess.Popen": 2,  # (executable, args, cwd, env)
    "os.system": 1,  # (command,)
    "os.posix_spawn": 2,  # (path, argv, env); also os.posix_spawnp
    "os.spawn": 3,  # (mode, path, args, env)
    "os.exec": 2,  # (path, args, env)
    "os.fork": 0,
    "os.forkpty": 0,
}


def _audit(event: str, args: tuple[Any, ...]) -> None:
    if _WRITES is None:
        return
    if event == "open":  # builtins.open and os.open both raise it: (path, mode, flags)
        path, mode, flags = args
        if (isinstance(flags, int) and flags & _WRITE_FLAGS) or (
            isinstance(mode, str) and set(mode) & set("wax+")
        ):
            _WRITES.append(f"open {path!r} mode={mode!r}")
    elif event in _MUTATING_EVENTS:
        _WRITES.append(f"{event} {args[0]!r}")
    elif event in _SPAWN_EVENTS:
        _WRITES.append(f"{event} {args[: _SPAWN_EVENTS[event]]!r}")


sys.addaudithook(_audit)


@contextlib.contextmanager
def _writes_observed() -> Iterator[list[str]]:
    """Every write the process attempts while inside, anywhere on disk, not only under
    tmp_path: a write-mode open, or a rename, replace, remove or mkdir; and every process
    it spawns, whose writes this hook cannot see."""
    global _WRITES
    seen: list[str] = []
    _WRITES = seen
    try:
        yield seen
    finally:
        _WRITES = None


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
    # The baseline refusal (tournament_round.baseline_refusal) reads the roster before any
    # step: model a state it passes, one active baseline and a bar, so the step order
    # below is the round's, unchanged.
    tournament = SimpleNamespace(
        prune_underperformers=prune,
        r2_verdict=None,
        r2_meta=None,
        BAR_IS_EXTERNAL=False,
        REQUIRES_ACTIVE_BASELINE=domain == "weather",
        baseline_names=lambda: [f"{domain}_baseline"],
        active_baseline_names=lambda: [f"{domain}_baseline"],
        baseline_reference_ic=lambda: 0.8,
        state_path=f"data/research/tournament_state_{domain}.json",
    )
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


#: Every combination of the flags a weather ticket-mode run could carry. Each one alone
#: once let a weakened guard through (`and not args.register_weather_family`,
#: `and not args.skip_promote`, a check on the literal argv).
_FLAG_SETS = [
    [flag for flag, on in zip(("--register-weather-family", "--skip-promote", "--dry-run"), bits)
     if on]
    for bits in itertools.product((False, True), repeat=3)
]  # fmt: skip


def _argv(flags: list[str], models_root: Path) -> list[str]:
    extra = ["--models-root", str(models_root)] if "--register-weather-family" in flags else []
    return [*flags, *extra]


@pytest.mark.parametrize("tickets", [["--max-tickets", "10"], []], ids=["gmk-unit", "bare"])
@pytest.mark.parametrize("flags", _FLAG_SETS, ids=lambda f: "+".join(f) or "none")
def test_weather_ticket_mode_refuses_before_touching_anything(
    tickets, flags, monkeypatch, capsys, tmp_path
):
    """rc 2 and the reason on stderr, before any collaborator is reached and before ANY
    write is attempted, anywhere (an audit hook sees every write-mode open, rename,
    replace, remove and mkdir, and every process spawn, since a child's writes are its
    own); and the v3 state file's bytes, and the directory around it, are exactly as they
    were."""
    monkeypatch.chdir(tmp_path)
    V3.parent.mkdir(parents=True)
    V3.write_bytes(b'{"rounds": {"weather_v2_baseline": []}}')
    before = sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*"))
    ran = _spies(monkeypatch, "weather", [*tickets, *_argv(flags, tmp_path / "models")])
    with _writes_observed() as writes, pytest.raises(SystemExit) as exc:
        mod.main()
    assert exc.value.code == 2
    assert mod.WEATHER_TICKET_MODE_REFUSAL in capsys.readouterr().err
    assert ran == []
    assert writes == []
    assert V3.read_bytes() == b'{"rounds": {"weather_v2_baseline": []}}'
    assert sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*")) == before


def test_control_the_write_observer_sees_a_write(tmp_path):
    """The observer is not vacuous: a write-mode open, an os.open for writing and a
    replace are each recorded; a read is not."""
    target = tmp_path / "x.txt"
    target.write_text("x")
    with _writes_observed() as writes:
        target.read_text()
        assert writes == []
        with open(target, "w"):
            pass
        os.close(os.open(target, os.O_WRONLY))
        os.replace(target, tmp_path / "y.txt")
    assert len(writes) == 3, writes


@pytest.mark.parametrize(
    ("spawn", "event"),
    [
        (lambda: subprocess.run(["/usr/bin/true"], check=True), "subprocess.Popen"),
        (lambda: os.system("/usr/bin/true"), "os.system"),
        (lambda: os.waitpid(os.posix_spawn("/usr/bin/true", ["true"], {}), 0), "os.posix_spawn"),
    ],
    ids=["subprocess", "os.system", "posix_spawn"],
)
def test_control_the_observer_sees_a_spawn(spawn, event):
    """A child's writes are invisible to this process's hook, so the spawn itself is
    recorded: through subprocess, os.system and os.posix_spawn."""
    with _writes_observed() as writes:
        spawn()
    assert any(w.startswith(f"{event} ") for w in writes), writes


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
