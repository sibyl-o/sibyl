"""#1886: a unit with WatchdogSec must run a program that sends WATCHDOG=1.

sibyl-paper-econ-mm sets WatchdogSec=7200, and scripts/paper_mm_kalshi.py never pinged: systemd
killed it every 2 hours (gmk journal: 64 "watchdog timeout" in 7 days, 2026-09-27T17:55Z).
Each restart built a fresh MarketMaker with empty inventory, so --max-inventory reset every 2h.
The book had 0 open positions and 2 fills in all since 2026-03-07 (its checkpoint,
17:54:33Z), so no cap was ever exceeded: the defect was latent, and the restarts were real.

WatchdogSec alone implies NotifyAccess=main, even for Type=simple: `systemctl show` reads
NotifyAccess=main on all three Type=simple watchdog units, and sibyl-paper-equities
(`sibyl run`, whose LiveTrader pings) has 0 timeouts in 7 days. So the unit needs no change;
the PROGRAM must ping. scripts/paper_weather_fx.py had the same gap (its unit is disabled on
gmk today).

The lint is structural: a Python program must CALL something with the literal "WATCHDOG=1"
(an AST check, so a comment or a docstring that names it does not count), and the OCaml
engine must call ``Sd_notify.notify "WATCHDOG=1"`` outside a comment. Units are read with
their drop-ins (``<unit>.d/*.conf``, a template's too), in both deploy scopes, and a
``WatchdogSec`` key is matched whatever its spacing or case.

Scope, stated: the lint is a STRUCTURAL call check, not reachability. A ping in dead code,
in a helper nothing calls, or the literal inside a print()/logger call still passes. (The
round-2 verify: 0 of the 15 real programs pass only through dead code; each ping sits in
its live loop.) Discovery does not model cross-directory lexicographic drop-in order,
section-blind keys, or an OCaml string literal containing a comment token; none occurs in
the repo or on gmk.
"""

from __future__ import annotations

import ast
import importlib.util
import re
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

REPO = Path(__file__).resolve().parents[3]

#: How a watchdog unit's ExecStart names its program -> the source that must ping.
PROGRAMS: tuple[tuple[str, str], ...] = (
    (r"main\.exe", "ocaml/lib/trading/trader.ml"),
    (r"/sibyl run\b", "src/sibyl/execution/live_trader.py"),
    (r"/sibyl architect start\b", "src/sibyl/architect/daemon.py"),
)

_OFF = {"", "0", "0s", "infinity"}


def _key_values(text: str, key: str) -> list[str]:
    """Every value assigned to ``key`` in a unit file or drop-in, in order, with line
    continuations joined; the key is matched whatever its spacing or case. Blanks are
    ``[ \\t]``, never ``\\s``: a ``\\s`` would cross the newline after an empty reset
    (``ExecStart=``) and read the next line as its value."""
    joined = text.replace("\\\n", " ")
    return re.findall(rf"(?im)^[ \t]*{key}[ \t]*=[ \t]*(.*?)[ \t]*$", joined)


def _dropins(unit: Path) -> list[Path]:
    """The unit's drop-ins, a template's first (``foo@.service.d`` applies to every
    ``foo@x``), each directory in name order."""
    dirs = [unit.parent / f"{unit.name}.d"]
    if "@" in unit.stem and not unit.stem.endswith("@"):
        template = unit.stem.split("@", 1)[0] + "@" + unit.suffix
        dirs.insert(0, unit.parent / f"{template}.d")
    return [conf for d in dirs if d.is_dir() for conf in sorted(d.glob("*.conf"))]


def _effective(unit: Path, key: str) -> list[str]:
    """``key``'s effective values: the unit file, then its drop-ins; an empty assignment
    resets the list, as systemd does."""
    base = unit if unit.exists() else _template_of(unit)
    values: list[str] = []
    for source in [base, *_dropins(unit)]:
        for value in _key_values(source.read_text(), key):
            values = [] if value == "" else [*values, value]
    return values


def _template_of(instance: Path) -> Path:
    return instance.parent / (instance.stem.split("@", 1)[0] + "@" + instance.suffix)


def _units(root: Path) -> list[Path]:
    """Every service under ``root`` (both scopes), plus each INSTANCE that exists only as
    a drop-in directory of a template (``foo@bar.service.d/``)."""
    units = set(root.rglob("*.service"))
    for d in root.rglob("*.service.d"):
        instance = d.with_name(d.name.removesuffix(".d"))
        if "@" in instance.stem and not instance.stem.endswith("@") and not instance.exists():
            units.add(instance)
    return sorted(units)


def _watchdog_units(root: Path = REPO / "deploy") -> list[Path]:
    units = []
    for unit in _units(root):
        values = _effective(unit, "WatchdogSec")
        if values and values[-1].strip().lower() not in _OFF:
            units.append(unit)
    return units


def _exec_start(unit: Path) -> str:
    values = _effective(unit, "ExecStart")
    assert values, f"{unit.name}: no ExecStart"
    return values[0]


def _program_source(exec_start: str) -> Path | None:
    script = re.search(r"\bscripts/([\w-]+\.py)\b", exec_start)
    if script:
        return REPO / "scripts" / script.group(1)
    for pattern, source in PROGRAMS:
        if re.search(pattern, exec_start):
            return REPO / source
    return None


def _python_calls_watchdog(source: str) -> bool:
    """A call whose arguments include the literal "WATCHDOG=1"."""
    return any(
        isinstance(node, ast.Call)
        and any(isinstance(a, ast.Constant) and a.value == "WATCHDOG=1" for a in node.args)
        for node in ast.walk(ast.parse(source))
    )


def _strip_ocaml_comments(source: str) -> str:
    out, depth, i = [], 0, 0
    while i < len(source):
        if source.startswith("(*", i):
            depth, i = depth + 1, i + 2
        elif depth and source.startswith("*)", i):
            depth, i = depth - 1, i + 2
        else:
            if not depth:
                out.append(source[i])
            i += 1
    return "".join(out)


def _ocaml_calls_watchdog(source: str) -> bool:
    return (
        re.search(r'\bSd_notify\.notify\s+"WATCHDOG=1"', _strip_ocaml_comments(source)) is not None
    )


def _pings(program: Path) -> bool:
    text = program.read_text()
    return _ocaml_calls_watchdog(text) if program.suffix == ".ml" else _python_calls_watchdog(text)


@pytest.mark.parametrize("unit", _watchdog_units(), ids=lambda u: u.name)
def test_every_watchdog_unit_runs_a_program_that_pings(unit):
    program = _program_source(_exec_start(unit))
    assert program is not None, (
        f"{unit.name}: WatchdogSec with a program this test cannot place; add it to PROGRAMS"
    )
    assert _pings(program), (
        f"{unit.name} sets WatchdogSec, but {program.relative_to(REPO)} never CALLS anything "
        'with "WATCHDOG=1": systemd kills it every period'
    )


def test_the_scan_finds_the_watchdog_units_it_must():
    names = {u.name for u in _watchdog_units()}
    assert {"sibyl-paper-econ-mm.service", "sibyl-paper-weather-fx.service"} <= names
    assert "sibyl-paper-equities.service" in names and len(names) >= 10, sorted(names)


# ── the lint's own parts, on inputs it wrote ───────────────────────────────────────────


@pytest.mark.parametrize(
    ("source", "pings"),
    [
        ('_sd_notify("WATCHDOG=1")\n', True),
        ('self._sd_notify("WATCHDOG=1")\n', True),
        ("# we should send WATCHDOG=1 here\npass\n", False),
        ('"""Pings WATCHDOG=1 every cycle."""\n', False),
        ('STATE = "WATCHDOG=1"\n', False),
        ('_sd_notify("READY=1")\n', False),
    ],
    ids=["call", "method-call", "comment", "docstring", "assigned-not-called", "other-state"],
)
def test_a_python_program_pings_only_by_a_call(source, pings):
    assert _python_calls_watchdog(source) is pings


@pytest.mark.parametrize(
    ("source", "pings"),
    [
        ('let () = Sibyl_ipc.Sd_notify.notify "WATCHDOG=1"\n', True),
        ('(* Sibyl_ipc.Sd_notify.notify "WATCHDOG=1" *)\nlet () = ()\n', False),
        # The call sits AFTER the inner comment closes, still inside the outer one: only a
        # stripper that tracks nesting depth keeps it hidden.
        ('(* outer (* inner *) Sd_notify.notify "WATCHDOG=1" *)\nlet () = ()\n', False),
        ('let () = Sd_notify.notify "READY=1"\n', False),
    ],
    ids=["call", "commented-out", "nested-comment", "other-state"],
)
def test_the_ocaml_engine_pings_only_by_a_call(source, pings):
    assert _ocaml_calls_watchdog(source) is pings


@pytest.mark.parametrize(
    ("name", "text", "pings"),
    [
        ("a.py", "# WATCHDOG=1 is sent elsewhere\npass\n", False),
        ("a.py", '_sd_notify("WATCHDOG=1")\n', True),
        ("a.ml", '(* Sd_notify.notify "WATCHDOG=1" *)\nlet () = ()\n', False),
        ("a.ml", 'let () = Sd_notify.notify "WATCHDOG=1"\n', True),
    ],
    ids=["py-comment", "py-call", "ml-comment", "ml-call"],
)
def test_a_program_file_pings_only_by_a_call(tmp_path, name, text, pings):
    """The dispatcher the parametrized unit test calls, on files: a comment-only program is
    not a pinger, in either language."""
    program = tmp_path / name
    program.write_text(text)
    assert _pings(program) is pings


def _unit(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"[Service]\nExecStart=/usr/bin/python scripts/x.py\n{body}")
    return path


def test_discovery_reads_both_scopes_drop_ins_spacing_and_case(tmp_path):
    system, user = tmp_path / "systemd", tmp_path / "systemd-user"
    _unit(system / "spaced.service", "WatchdogSec = 60\n")
    _unit(user / "lower.service", "watchdogsec=60\n")
    _unit(user / "plain.service", "")
    (user / "plain.service.d").mkdir()
    (user / "plain.service.d" / "10-wd.conf").write_text("[Service]\nWatchdogSec=120\n")
    _unit(system / "reset.service", "WatchdogSec=60\n")
    (system / "reset.service.d").mkdir()
    (system / "reset.service.d" / "10-off.conf").write_text("[Service]\nWatchdogSec=0\n")
    _unit(system / "cleared.service", "WatchdogSec=60\n")
    (system / "cleared.service.d").mkdir()
    (system / "cleared.service.d" / "10-clear.conf").write_text("[Service]\nWatchdogSec=\n")
    _unit(user / "tmpl@.service", "")
    (user / "tmpl@wx.service.d").mkdir()
    (user / "tmpl@wx.service.d" / "10-wd.conf").write_text("[Service]\nWatchdogSec=30\n")
    _unit(system / "never.service", "WatchdogSec=infinity\n")
    # The TEMPLATE's own drop-in sets it; the instance's drop-in says nothing about it.
    _unit(user / "tpl@.service", "")
    (user / "tpl@.service.d").mkdir()
    (user / "tpl@.service.d" / "10-wd.conf").write_text("[Service]\nWatchdogSec=45\n")
    (user / "tpl@nfl.service.d").mkdir()
    (user / "tpl@nfl.service.d" / "20-env.conf").write_text("[Service]\nEnvironment=X=1\n")
    assert sorted(u.name for u in _watchdog_units(tmp_path)) == [
        "lower.service",
        "plain.service",
        "spaced.service",
        "tmpl@wx.service",
        "tpl@.service",
        "tpl@nfl.service",
    ]


def test_a_drop_in_can_replace_the_program(tmp_path):
    unit = _unit(tmp_path / "a.service", "WatchdogSec=60\n")
    (tmp_path / "a.service.d").mkdir()
    (tmp_path / "a.service.d" / "10-exec.conf").write_text(
        "[Service]\nExecStart=\nExecStart=/usr/bin/python scripts/y.py --flag\n"
    )
    assert _exec_start(unit) == "/usr/bin/python scripts/y.py --flag"


# ── the loops, driven through their real run() ─────────────────────────────────────────


def _load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(f"_wd_{name}", REPO / "scripts" / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def pings(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every sd_notify state sent through the `sdnotify` package, recorded, as if under
    systemd (a NOTIFY_SOCKET is set)."""
    sent: list[str] = []
    fake = SimpleNamespace(SystemdNotifier=lambda debug=False: SimpleNamespace(notify=sent.append))
    monkeypatch.setitem(sys.modules, "sdnotify", fake)
    monkeypatch.setenv("NOTIFY_SOCKET", "/run/systemd/notify-fake")
    return sent


def _drive(trader: Any, evaluate_name: str, outcomes: list[Any], monkeypatch) -> int:
    """Run the real loop for len(outcomes) cycles; an Exception outcome makes that cycle
    fail. Returns how many cycles ran."""
    calls = iter(range(len(outcomes)))
    ran = 0

    def evaluate(*_a: Any, **_k: Any) -> Any:
        nonlocal ran
        i = next(calls)
        ran += 1
        if i == len(outcomes) - 1:
            trader._running = False
        if isinstance(outcomes[i], Exception):
            raise outcomes[i]
        return outcomes[i]

    async def evaluate_async(*a: Any, **k: Any) -> Any:
        return evaluate(*a, **k)

    is_async = evaluate_name == "async"
    monkeypatch.setattr(trader, "evaluate", evaluate_async if is_async else evaluate)
    monkeypatch.setattr(trader, "_poll_interval", 0)
    trader.run()
    return ran


@pytest.fixture
def mm(tmp_path, monkeypatch):
    module = _load("paper_mm_kalshi")
    monkeypatch.setattr(module.signal, "signal", lambda *_a, **_k: None)
    trader = module.PaperMMTrader("economics", checkpoint_path=str(tmp_path / "mm.json"))
    monkeypatch.setattr(trader, "display_status", lambda *_a, **_k: None)
    return trader


@pytest.fixture
def fx(tmp_path, monkeypatch):
    """Through the real constructor (the model and scanner are built; nothing is fetched)."""
    module = _load("paper_weather_fx")
    monkeypatch.setattr(module.signal, "signal", lambda *_a, **_k: None)
    return module.ForecastExPaperTrader(
        model_dir=str(tmp_path / "model"),
        checkpoint_path=str(tmp_path / "fx.json"),
        poll_interval=0,
    )


def test_the_mm_loop_pings_every_cycle_even_a_failed_one(mm, pings, monkeypatch):
    """A failed cycle is a live loop: it pings. Only a HUNG cycle goes quiet, which is what
    the watchdog exists to restart."""
    assert _drive(mm, "async", [{}, RuntimeError("venue down"), {}], monkeypatch) == 3
    assert pings == ["WATCHDOG=1"] * 3


def test_the_weather_fx_loop_pings_every_cycle_even_a_failed_one(fx, pings, monkeypatch):
    assert _drive(fx, "sync", [None, RuntimeError("feed down"), None], monkeypatch) == 3
    assert pings == ["WATCHDOG=1"] * 3


def _sd_errors(caplog: Any, module: ModuleType) -> list[tuple[str, str]]:  # noqa: ARG001
    """(logger name, level) of every record about a notification."""
    return [(r.name, r.levelname) for r in caplog.records if "sd_notify" in r.getMessage()]


def _ok(which: str) -> list[Any]:
    return [{}, {}, {}] if which == "mm" else [None, None, None]


@pytest.mark.parametrize("which", ["mm", "fx"])
def test_a_dead_notify_socket_is_one_error_with_the_real_sdnotify(
    which, mm, fx, monkeypatch, caplog
):
    """The REAL library, under a NOTIFY_SOCKET that is not there: sdnotify's default
    (debug=False) swallows the failure, so this was silent, and a book whose socket is
    gone starves its watchdog unannounced. Now: ONE error, at ERROR, from the script's own
    logger, and every cycle still runs."""
    trader = mm if which == "mm" else fx
    module = sys.modules[type(trader).__module__]
    monkeypatch.setattr(module, "_SD_NOTIFY_FAILED", False, raising=False)
    monkeypatch.setenv("NOTIFY_SOCKET", "/nonexistent/sibyl-1886.sock")
    with caplog.at_level("DEBUG"):
        ran = _drive(trader, "async" if which == "mm" else "sync", _ok(which), monkeypatch)
    assert ran == 3 and trader._running is False
    assert _sd_errors(caplog, module) == [(module.logger.name, "ERROR")]


@pytest.mark.parametrize("which", ["mm", "fx"])
def test_a_missing_sdnotify_is_one_error(which, mm, fx, monkeypatch, caplog):
    trader = mm if which == "mm" else fx
    module = sys.modules[type(trader).__module__]
    monkeypatch.setattr(module, "_SD_NOTIFY_FAILED", False, raising=False)
    monkeypatch.setenv("NOTIFY_SOCKET", "/run/systemd/notify-fake")
    monkeypatch.setitem(sys.modules, "sdnotify", None)  # `import sdnotify` raises
    with caplog.at_level("DEBUG"):
        ran = _drive(trader, "async" if which == "mm" else "sync", _ok(which), monkeypatch)
    assert ran == 3
    assert _sd_errors(caplog, module) == [(module.logger.name, "ERROR")]


@pytest.mark.parametrize("which", ["mm", "fx"])
def test_a_live_notify_socket_receives_every_ping_with_the_real_sdnotify(
    which, mm, fx, monkeypatch, caplog
):
    """The REAL library against a real datagram socket: one WATCHDOG=1 per cycle, and no
    error. (A short /tmp path: a unix socket path is limited to ~104 bytes on macOS.)"""
    import socket
    import tempfile

    trader = mm if which == "mm" else fx
    module = sys.modules[type(trader).__module__]
    monkeypatch.setattr(module, "_SD_NOTIFY_FAILED", False, raising=False)
    with tempfile.TemporaryDirectory(dir="/tmp") as d:
        path = f"{d}/n.sock"
        server = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        server.bind(path)
        server.settimeout(2)
        try:
            monkeypatch.setenv("NOTIFY_SOCKET", path)
            with caplog.at_level("DEBUG"):
                ran = _drive(trader, "async" if which == "mm" else "sync", _ok(which), monkeypatch)
            got = [server.recv(64) for _ in range(ran)]
        finally:
            server.close()
    assert ran == 3 and got == [b"WATCHDOG=1"] * 3
    assert _sd_errors(caplog, module) == []


@pytest.mark.parametrize("which", ["mm", "fx"])
def test_outside_systemd_nothing_is_notified(which, mm, fx, monkeypatch, caplog):
    """No NOTIFY_SOCKET: no notifier is even built, and nothing is logged."""
    trader = mm if which == "mm" else fx
    module = sys.modules[type(trader).__module__]
    monkeypatch.setattr(module, "_SD_NOTIFY_FAILED", False, raising=False)
    monkeypatch.delenv("NOTIFY_SOCKET", raising=False)
    built: list[bool] = []

    def notifier(debug: bool = False) -> Any:
        built.append(debug)
        return SimpleNamespace(notify=lambda _s: None)

    monkeypatch.setitem(sys.modules, "sdnotify", SimpleNamespace(SystemdNotifier=notifier))
    with caplog.at_level("DEBUG"):
        _drive(trader, "async" if which == "mm" else "sync", _ok(which), monkeypatch)
    assert built == [] and _sd_errors(caplog, module) == []


@pytest.mark.parametrize("which", ["mm", "fx"])
def test_a_transient_notifier_failure_does_not_silence_later_pings(
    which, mm, fx, monkeypatch, caplog
):
    """The once-only flag limits the LOG, not the pings: a notifier that fails once and
    recovers gets every later ping, with one error."""
    trader = mm if which == "mm" else fx
    module = sys.modules[type(trader).__module__]
    monkeypatch.setattr(module, "_SD_NOTIFY_FAILED", False, raising=False)
    monkeypatch.setenv("NOTIFY_SOCKET", "/run/systemd/notify-fake")
    sent: list[str] = []
    calls = {"n": 0}

    def notify(state: str) -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("socket briefly unavailable")
        sent.append(state)

    fake = SimpleNamespace(SystemdNotifier=lambda debug=False: SimpleNamespace(notify=notify))
    monkeypatch.setitem(sys.modules, "sdnotify", fake)
    with caplog.at_level("DEBUG"):
        ran = _drive(trader, "async" if which == "mm" else "sync", _ok(which), monkeypatch)
    assert ran == 3 and sent == ["WATCHDOG=1"] * 2
    assert _sd_errors(caplog, module) == [(module.logger.name, "ERROR")]


@pytest.mark.parametrize("which", ["mm", "fx"])
def test_a_loop_that_keeps_failing_stops_pinging_so_systemd_restarts_it(
    which, mm, fx, pings, monkeypatch, caplog
):
    """A ping after a failed cycle must not let a loop fail fast forever while reporting
    itself alive: after MAX_FAILED_CYCLES_BEFORE_RESTART failures in a row the pings stop
    (loudly, one ERROR), and systemd restarts the process after WatchdogSec."""
    trader = mm if which == "mm" else fx
    module = sys.modules[type(trader).__module__]
    monkeypatch.setattr(module, "MAX_FAILED_CYCLES_BEFORE_RESTART", 3)
    with caplog.at_level("ERROR"):
        ran = _drive(
            trader, "async" if which == "mm" else "sync", [RuntimeError("down")] * 5, monkeypatch
        )
    assert ran == 5
    assert pings == ["WATCHDOG=1"] * 2
    assert sum("no longer pinging the watchdog" in r.getMessage() for r in caplog.records) == 1


@pytest.mark.parametrize("which", ["mm", "fx"])
def test_one_good_cycle_resets_the_failure_count(which, mm, fx, pings, monkeypatch):
    trader = mm if which == "mm" else fx
    module = sys.modules[type(trader).__module__]
    monkeypatch.setattr(module, "MAX_FAILED_CYCLES_BEFORE_RESTART", 3)
    down = RuntimeError("down")
    ok = {} if which == "mm" else None
    outcomes = [down, down, ok, down, down]
    assert _drive(trader, "async" if which == "mm" else "sync", outcomes, monkeypatch) == 5
    assert pings == ["WATCHDOG=1"] * 5
