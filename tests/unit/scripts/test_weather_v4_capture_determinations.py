"""The v4 venue-determination capture's command line and units (0c wx20, ruling B): dry run,
the cap refusal, exit codes, the import allowlist, and the NOT-enabled user units. Fakes only:
no Kalshi, no DB, no gmk."""

from __future__ import annotations

import ast
import configparser
import importlib.util
import re
import sys
from datetime import UTC, datetime
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

_REPO = Path(__file__).resolve().parents[3]
_PATH = _REPO / "scripts" / "weather_v4_capture_determinations.py"
_MODULE = _REPO / "src" / "sibyl" / "research" / "weather_v4" / "determinations.py"
_UNITS = _REPO / "deploy" / "systemd-user"
_SERVICE = _UNITS / "sibyl-v4-weather-determinations.service"
_TIMER = _UNITS / "sibyl-v4-weather-determinations.timer"


class _LazyScript:
    """The script, loaded on first use, so a missing script FAILS each test (rc 1)."""

    _mod: object = None

    def __getattr__(self, name: str) -> object:
        if _LazyScript._mod is None:
            spec = importlib.util.spec_from_file_location(
                "weather_v4_capture_determinations", _PATH
            )
            assert spec is not None and spec.loader is not None
            mod = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = mod
            spec.loader.exec_module(mod)
            _LazyScript._mod = mod
        return getattr(_LazyScript._mod, name)


cap_mod = _LazyScript()

NOW = datetime(2026, 10, 23, 12, 0, tzinfo=UTC)


class _NoVenue:
    """A client factory that fails the test on any construction or GET."""

    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, timeout_s: float) -> _NoVenue:
        self.calls += 1
        raise AssertionError("no venue client may be built")


class _EmptyDb:
    def __init__(self) -> None:
        self.inserts = 0

    def execute(self, query, params=None):
        self.inserts += 1

    def fetch_all_dicts(self, query, params=None):
        return []


def _root(tmp_path: Path, n: int) -> Path:
    tickers = [f"KXHIGHNY-26OCT{d:02d}-T{t}" for d in range(7, 23) for t in range(70, 76)][:n]
    d = tmp_path / "2026-10-20"
    d.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.table({"ticker": pa.array(tickers, pa.string())}), d / "a.parquet")
    return tmp_path


def _lock(tmp_path: Path) -> Path:
    return tmp_path / "v4_weather_determinations.lock"  # a file: read_tickers skips it


def _main(tmp_path, n, *args, venue=None, db=None):
    return cap_mod.main(
        [
            "--root",
            str(_root(tmp_path, n)),
            "--since",
            "2026-10-07",
            "--lock-path",
            str(_lock(tmp_path)),
            *args,
        ],  # fmt: skip
        now=NOW,
        db=db or _EmptyDb(),
        client_factory=venue or _NoVenue(),
    )


def test_default_root_is_the_recorders_own_constant():
    spec = importlib.util.spec_from_file_location(
        "weather_v4_book_recorder_for_root", _REPO / "scripts" / "weather_v4_book_recorder.py"
    )
    assert spec is not None and spec.loader is not None
    rec = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rec)
    assert cap_mod.DEFAULT_ROOT == rec.DEFAULT_ROOT


def test_dry_run_makes_zero_requests_and_prints_the_count(tmp_path, capsys):
    venue, db = _NoVenue(), _EmptyDb()
    rc = _main(tmp_path, 12, "--dry-run", venue=venue, db=db)
    out = capsys.readouterr().out
    assert rc == 0
    assert venue.calls == 0 and db.inserts == 0
    assert "planned_requests=12" in out


def test_over_the_cap_refuses_before_any_request(tmp_path, capsys):
    venue, db = _NoVenue(), _EmptyDb()
    rc = _main(tmp_path, 12, "--cap", "11", venue=venue, db=db)
    out = capsys.readouterr().out
    assert rc == cap_mod.EXIT_REFUSED != 0
    assert venue.calls == 0 and db.inserts == 0
    assert "planned_requests=12" in out and "cap=11" in out


def test_an_unreadable_final_lookup_is_broken_not_ask_everything(tmp_path):
    class Broken(_EmptyDb):
        def fetch_all_dicts(self, query, params=None):
            raise RuntimeError("db down")

    venue = _NoVenue()
    assert _main(tmp_path, 3, venue=venue, db=Broken()) == cap_mod.EXIT_BROKEN
    assert venue.calls == 0


# ------------------------------------------- (r) ruling B: the research table, only (#2676)


class _Resp:
    status_code = 200

    def __init__(self, ticker: str) -> None:
        self._t = ticker

    def json(self) -> object:
        return {"market": {"ticker": self._t, "result": "no", "status": "finalized"}}


class _OkVenue:
    def __init__(self) -> None:
        self.gets: list[str] = []

    def __call__(self, timeout_s: float) -> _OkVenue:
        return self

    def __enter__(self) -> _OkVenue:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def get(self, url: str) -> _Resp:
        self.gets.append(url)
        return _Resp(url.rsplit("/", 1)[1])


class _SqlDb:
    def __init__(self) -> None:
        self.sql: list[str] = []

    def execute(self, query, params=None):
        self.sql.append(query)

    def fetch_all_dicts(self, query, params=None):
        self.sql.append(query)
        return []


def test_a_run_reads_and_writes_only_the_research_table(tmp_path, monkeypatch):
    monkeypatch.setattr("sibyl.reality.kalshi_determination.time.sleep", lambda s: None)
    venue, db = _OkVenue(), _SqlDb()
    assert _main(tmp_path, 3, venue=venue, db=db) == cap_mod.EXIT_OK
    assert len(venue.gets) == 3
    assert len(db.sql) == 1 + 3  # the final lookup, then one INSERT per answer
    assert not [q for q in db.sql if "venue_determination" in q]
    assert sum("INSERT INTO weather_research_determination (" in q for q in db.sql) == 3
    assert "FROM weather_research_determination d" in db.sql[0]


# ------------------------------------------------------------------- (f) single flight


def test_the_default_lock_path_is_under_v4_forward():
    assert cap_mod.DEFAULT_LOCK_PATH == Path(
        "/home/sibyl/sibyl/data/v4_forward/v4_weather_determinations.lock"
    )
    assert cap_mod.EXIT_LOCKED == 5
    assert len({cap_mod.EXIT_OK, cap_mod.EXIT_BROKEN, cap_mod.EXIT_REFUSED,
                cap_mod.EXIT_BREAKER, cap_mod.EXIT_CAP, cap_mod.EXIT_LOCKED}) == 6  # fmt: skip


def test_a_second_concurrent_acquire_refuses():
    import tempfile

    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "x.lock"
        with cap_mod.single_flight(path):
            with pytest.raises(cap_mod.LockHeld):
                with cap_mod.single_flight(path):
                    pass
        with cap_mod.single_flight(path):  # released: the next run takes it
            pass


def test_a_run_while_another_holds_the_lock_exits_locked_and_asks_nothing(tmp_path, capsys):
    import fcntl

    venue, db = _NoVenue(), _EmptyDb()
    with open(_lock(tmp_path), "w") as holder:
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)  # the timer's run, say
        rc = _main(tmp_path, 3, venue=venue, db=db)
    out = capsys.readouterr().out
    assert rc == cap_mod.EXIT_LOCKED == 5
    assert venue.calls == 0 and db.inserts == 0
    assert "LOCKED" in out and str(_lock(tmp_path)) in out
    # and once it is released, the hand run proceeds
    assert _main(tmp_path, 3, "--dry-run", venue=venue, db=db) == cap_mod.EXIT_OK


def test_since_and_lookback_are_exclusive_and_one_is_required(tmp_path):
    root = str(_root(tmp_path, 1))
    with pytest.raises(SystemExit):
        cap_mod.main(["--root", root], now=NOW, db=_EmptyDb(), client_factory=_NoVenue())
    with pytest.raises(SystemExit):
        cap_mod.main(["--root", root, "--since", "2026-10-07", "--lookback-days", "3"],
                     now=NOW, db=_EmptyDb(), client_factory=_NoVenue())  # fmt: skip


# ------------------------------------------------------------- (e) import allowlist

_ALLOWED_SIBYL = {
    "sibyl.civil",
    "sibyl.reality.determination_store",
    "sibyl.reality.kalshi_determination",
    "sibyl.research.weather_v4",
    "sibyl.research.weather_v4.determinations",
    "sibyl.research.weather_v4.stations",
}


def _sibyl_imports(path: Path) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            found |= {a.name for a in node.names if a.name.split(".")[0] == "sibyl"}
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            if node.module.split(".")[0] == "sibyl":
                found.add(node.module)
                found |= {
                    f"{node.module}.{a.name}"
                    for a in node.names
                    if f"{node.module}.{a.name}" in _ALLOWED_SIBYL
                }
    return found


@pytest.mark.parametrize("path", [_PATH, _MODULE], ids=["script", "module"])
def test_imports_only_the_allowlisted_sibyl_modules(path):
    imported = _sibyl_imports(path)
    assert imported, "the walk found nothing: it is not looking at the file"
    assert imported <= _ALLOWED_SIBYL, sorted(imported - _ALLOWED_SIBYL)
    for banned in ("sibyl.domains", "sibyl.execution", "sibyl.cli", "sibyl.trading"):
        assert not any(m == banned or m.startswith(banned + ".") for m in imported)


# ----------------------------------------------------------------------- the units


def _ini(path: Path) -> configparser.ConfigParser:
    cp = configparser.ConfigParser(strict=False, interpolation=None)
    cp.optionxform = str  # type: ignore[assignment,method-assign]
    cp.read_string(path.read_text())
    return cp


def test_service_is_a_guarded_oneshot_with_no_install_section():
    text = _SERVICE.read_text()
    svc = _ini(_SERVICE)
    assert svc["Service"]["Type"] == "oneshot"
    assert "ZOMBIE GUARD" in svc["Service"]["ExecStartPre"]
    assert svc["Service"]["WorkingDirectory"] == "/home/sibyl/sibyl"
    assert "EnvironmentFile" in svc["Service"]
    exec_start = svc["Service"]["ExecStart"]
    assert "scripts/weather_v4_capture_determinations.py" in exec_start
    assert "--lookback-days" in exec_start
    assert "--dry-run" not in exec_start and "--recheck-final" not in exec_start
    assert "Restart" not in svc["Service"]
    # NOT enabled: no [Install], so sync_user_units.sh's default.target auto-enable skips it.
    assert not re.search(r"^\[Install\]", text, re.MULTILINE)


def test_timer_fires_daily_at_1830_eastern_and_is_persistent():
    timer = _ini(_TIMER)
    assert timer["Timer"]["OnCalendar"] == "*-*-* 18:30:00 America/New_York"
    assert timer["Timer"]["Persistent"] == "true"
    assert timer["Timer"]["Unit"] == _SERVICE.name
