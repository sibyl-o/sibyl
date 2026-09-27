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
"""

from __future__ import annotations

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


def _watchdog_units() -> list[Path]:
    units = sorted((REPO / "deploy").rglob("*.service"))
    return [u for u in units if re.search(r"(?m)^WatchdogSec=(?!0\b|infinity\b)", u.read_text())]


def _exec_start(unit: Path) -> str:
    text = unit.read_text().replace("\\\n", " ")
    return next(line for line in text.splitlines() if line.startswith("ExecStart="))


def _program_source(exec_start: str) -> Path | None:
    script = re.search(r"\bscripts/([\w-]+\.py)\b", exec_start)
    if script:
        return REPO / "scripts" / script.group(1)
    for pattern, source in PROGRAMS:
        if re.search(pattern, exec_start):
            return REPO / source
    return None


@pytest.mark.parametrize("unit", _watchdog_units(), ids=lambda u: u.name)
def test_every_watchdog_unit_runs_a_program_that_pings(unit):
    program = _program_source(_exec_start(unit))
    assert program is not None, (
        f"{unit.name}: WatchdogSec with a program this test cannot place; add it to PROGRAMS"
    )
    assert "WATCHDOG=1" in program.read_text(), (
        f"{unit.name} sets WatchdogSec, but {program.relative_to(REPO)} never sends WATCHDOG=1: "
        "systemd kills it every period"
    )


def test_the_scan_finds_the_watchdog_units_it_must():
    names = {u.name for u in _watchdog_units()}
    assert {"sibyl-paper-econ-mm.service", "sibyl-paper-weather-fx.service"} <= names
    assert "sibyl-paper-equities.service" in names and len(names) >= 10, sorted(names)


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
    """Every sd_notify state sent through the `sdnotify` package, recorded."""
    sent: list[str] = []
    fake = SimpleNamespace(SystemdNotifier=lambda: SimpleNamespace(notify=sent.append))
    monkeypatch.setitem(sys.modules, "sdnotify", fake)
    return sent


def _drive(trader: Any, evaluate_name: str, outcomes: list[Any], monkeypatch) -> None:
    """Run the real loop for len(outcomes) cycles; an Exception outcome makes that cycle fail."""
    calls = iter(range(len(outcomes)))

    def evaluate(*_a: Any, **_k: Any) -> Any:
        i = next(calls)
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


@pytest.fixture
def mm(tmp_path, monkeypatch):
    module = _load("paper_mm_kalshi")
    monkeypatch.setattr(module.signal, "signal", lambda *_a, **_k: None)
    trader = module.PaperMMTrader("economics", checkpoint_path=str(tmp_path / "mm.json"))
    monkeypatch.setattr(trader, "display_status", lambda *_a, **_k: None)
    return trader


@pytest.fixture
def fx(tmp_path, monkeypatch):
    module = _load("paper_weather_fx")
    monkeypatch.setattr(module.signal, "signal", lambda *_a, **_k: None)
    trader = module.ForecastExPaperTrader.__new__(module.ForecastExPaperTrader)
    trader._running = True
    trader._poll_interval = 0
    trader._model_dir = "m"
    trader._horizon_days = 7
    monkeypatch.setattr(trader, "_save_state", lambda: None)
    return trader


def test_the_mm_loop_pings_every_cycle_even_a_failed_one(mm, pings, monkeypatch):
    """A failed cycle is a live loop: it pings. Only a HUNG cycle goes quiet, which is what
    the watchdog exists to restart."""
    _drive(mm, "async", [{}, RuntimeError("venue down"), {}], monkeypatch)
    assert pings == ["WATCHDOG=1"] * 3


def test_the_weather_fx_loop_pings_every_cycle_even_a_failed_one(fx, pings, monkeypatch):
    _drive(fx, "sync", [None, RuntimeError("feed down"), None], monkeypatch)
    assert pings == ["WATCHDOG=1"] * 3


def test_a_ping_that_fails_never_stops_the_loop(mm, monkeypatch):
    """Outside systemd, or with sdnotify broken, the notification is a no-op."""

    def broken() -> Any:
        raise OSError("no NOTIFY_SOCKET")

    monkeypatch.setitem(sys.modules, "sdnotify", SimpleNamespace(SystemdNotifier=broken))
    _drive(mm, "async", [{}, {}], monkeypatch)
    assert mm._running is False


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
        _drive(
            trader, "async" if which == "mm" else "sync", [RuntimeError("down")] * 5, monkeypatch
        )
    assert pings == ["WATCHDOG=1"] * 2
    assert sum("no longer pinging the watchdog" in r.getMessage() for r in caplog.records) == 1


@pytest.mark.parametrize("which", ["mm", "fx"])
def test_one_good_cycle_resets_the_failure_count(which, mm, fx, pings, monkeypatch):
    trader = mm if which == "mm" else fx
    module = sys.modules[type(trader).__module__]
    monkeypatch.setattr(module, "MAX_FAILED_CYCLES_BEFORE_RESTART", 3)
    down = RuntimeError("down")
    ok = {} if which == "mm" else None
    _drive(trader, "async" if which == "mm" else "sync", [down, down, ok, down, down], monkeypatch)
    assert pings == ["WATCHDOG=1"] * 5
