"""PR-S: the dashboard's three irreversible buttons are gated (critic M5, M6; 2026-10-09).

* ``POST /api/portal/clear-killswitch`` refuses every weather book (``check_r3.BOOKS``):
  the dashboard never clears one (a daily-limit trip resets through #2501's gated path).
* ``POST /api/portal/prs/{n}/merge`` refuses inside a merge quiet window and without an
  allowlisted PANEL-VERDICT for the current head, then merges only through
  ``scripts/safe-merge.sh --match-head-commit <head> --repo sibyl-o/sibyl``.
* ``POST /api/portal/cicd/run/{id}/rerun-failed`` refuses inside a quiet window, while
  another CI run is not completed, and while a re-run it just requested settles.

Each refusal has a must-pass control. ``gh`` and ``safe-merge.sh`` are faked at
``asyncio.create_subprocess_exec``, and the clock at ``merge_windows.utcnow``.
"""

from __future__ import annotations

import asyncio
import importlib
import importlib.util
import json
import sys
import tomllib
import types
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
# A Wednesday, outside both windows: the endpoint tests' default clock.
CLEAR = datetime(2026, 10, 7, 10, 0, tzinfo=UTC)
HEAD = "0123456789abcdef0123456789abcdef01234567"
OLD_HEAD = "fedcba9876543210fedcba9876543210fedcba98"
EPS = timedelta(microseconds=1)
# Written out, not read from portal_routes: the states a run holds the runners in.
BUSY_STATES = ["in_progress", "queued", "waiting", "pending", "requested"]


# ── the quiet windows, pinned at every edge from both sides ───────────────────────────


def _window(at: datetime) -> str | None:
    from sibyl.monitoring.merge_windows import quiet_window_at

    w = quiet_window_at(at)
    return None if w is None else ("daily" if "daily" in w.name else "weekly")


@pytest.mark.parametrize(
    ("at", "expected"),
    [
        (datetime(2026, 10, 7, 12, 30, tzinfo=UTC) - EPS, None),
        (datetime(2026, 10, 7, 12, 30, tzinfo=UTC), "daily"),  # opens AT 12:30Z
        (datetime(2026, 10, 7, 17, 0, tzinfo=UTC) - EPS, "daily"),
        (datetime(2026, 10, 7, 17, 0, tzinfo=UTC), None),  # closes AT 17:00Z
        (datetime(2026, 10, 10, 14, 0, tzinfo=UTC), "daily"),  # a Saturday too
        # Sunday and Monday, the two days the weekly branch also looks at.
        (datetime(2026, 10, 11, 12, 30, tzinfo=UTC) - EPS, None),
        (datetime(2026, 10, 11, 12, 30, tzinfo=UTC), "daily"),
        (datetime(2026, 10, 12, 12, 30, tzinfo=UTC), "daily"),
        (datetime(2026, 10, 12, 17, 0, tzinfo=UTC) - EPS, "daily"),
        (datetime(2026, 10, 12, 17, 0, tzinfo=UTC), None),
        (datetime(2026, 11, 1, 14, 0, tzinfo=UTC), "daily"),  # the DST-end Sunday
    ],
    ids=["before-open", "at-open", "before-close", "at-close", "saturday",
         "sunday-before-open", "sunday-at-open", "monday-at-open", "monday-before-close",
         "monday-at-close", "dst-end-sunday"],
)  # fmt: skip
def test_the_daily_window_is_12_30_to_17_00_utc_half_open(at, expected):
    assert _window(at) == expected


@pytest.mark.parametrize(
    ("at", "expected"),
    [
        # EDT (Sun 2026-10-11 20:00 EDT = Mon 00:00Z; Mon 04:30 EDT = 08:30Z)
        (datetime(2026, 10, 12, 0, 0, tzinfo=UTC) - EPS, None),
        (datetime(2026, 10, 12, 0, 0, tzinfo=UTC), "weekly"),
        (datetime(2026, 10, 12, 8, 30, tzinfo=UTC) - EPS, "weekly"),
        (datetime(2026, 10, 12, 8, 30, tzinfo=UTC), None),
        # EST (Sun 2026-11-08 20:00 EST = Mon 01:00Z; Mon 04:30 EST = 09:30Z)
        (datetime(2026, 11, 9, 1, 0, tzinfo=UTC) - EPS, None),
        (datetime(2026, 11, 9, 1, 0, tzinfo=UTC), "weekly"),
        (datetime(2026, 11, 9, 9, 30, tzinfo=UTC) - EPS, "weekly"),
        (datetime(2026, 11, 9, 9, 30, tzinfo=UTC), None),
        # DST ends Sun 2026-11-01 02:00: that evening is EST. 00:30Z is 19:30 EST
        # (outside), though it would be 20:30 under a wrongly kept EDT offset.
        (datetime(2026, 11, 2, 0, 30, tzinfo=UTC), None),
        (datetime(2026, 11, 2, 1, 0, tzinfo=UTC), "weekly"),
        # DST starts Sun 2027-03-14 02:00: that evening is EDT. Mon 09:00Z is 05:00 EDT
        # (outside), though it would be 04:00 under a wrongly kept EST offset.
        (datetime(2027, 3, 15, 0, 0, tzinfo=UTC), "weekly"),
        (datetime(2027, 3, 15, 8, 30, tzinfo=UTC) - EPS, "weekly"),
        (datetime(2027, 3, 15, 9, 0, tzinfo=UTC), None),
        # Neither Sunday-evening nor Monday-early: Sunday afternoon, Monday 05:00.
        (datetime(2026, 10, 11, 18, 0, tzinfo=UTC), None),
        (datetime(2026, 10, 12, 9, 0, tzinfo=UTC), None),
        # The same wall-clock stretch on the other nights is NOT a window.
        (datetime(2026, 10, 13, 0, 0, tzinfo=UTC), None),  # Mon 20:00 EDT
        (datetime(2026, 10, 13, 7, 0, tzinfo=UTC), None),  # Tue 03:00 EDT
        (datetime(2026, 10, 14, 1, 0, tzinfo=UTC), None),  # Tue 21:00 EDT
        (datetime(2026, 10, 10, 1, 0, tzinfo=UTC), None),  # Fri 21:00 EDT
        (datetime(2026, 10, 11, 0, 0, tzinfo=UTC), None),  # Sat 20:00 EDT
    ],
    ids=[
        "edt-before-open", "edt-at-open", "edt-before-close", "edt-at-close",
        "est-before-open", "est-at-open", "est-before-close", "est-at-close",
        "dst-end-sunday-19:30", "dst-end-sunday-20:00",
        "dst-start-sunday-20:00", "dst-start-before-close", "dst-start-monday-05:00",
        "sunday-afternoon", "monday-05:00-edt",
        "monday-20:00", "tuesday-03:00", "tuesday-21:00", "friday-21:00", "saturday-20:00",
    ],
)  # fmt: skip
def test_the_weekly_window_is_sun_20_00_to_mon_04_30_new_york_wall_clock(at, expected):
    assert _window(at) == expected


@pytest.mark.parametrize(
    ("at", "start", "end"),
    [
        # Monday 03:17:42.123456Z (Sun 22:17 EST): the bounds hold no seconds of `at`.
        (datetime(2026, 11, 9, 3, 17, 42, 123456, tzinfo=UTC),
         datetime(2026, 11, 9, 1, 0, tzinfo=UTC), datetime(2026, 11, 9, 9, 30, tzinfo=UTC)),
        # Monday 07:59:59.5Z (Mon 02:59:59.5 EST), via the Monday branch.
        (datetime(2026, 11, 9, 7, 59, 59, 500000, tzinfo=UTC),
         datetime(2026, 11, 9, 1, 0, tzinfo=UTC), datetime(2026, 11, 9, 9, 30, tzinfo=UTC)),
        # A daily instant mid-window.
        (datetime(2026, 10, 7, 14, 5, 6, 7, tzinfo=UTC),
         datetime(2026, 10, 7, 12, 30, tzinfo=UTC), datetime(2026, 10, 7, 17, 0, tzinfo=UTC)),
    ],
    ids=["weekly-sunday-branch", "weekly-monday-branch", "daily"],
)  # fmt: skip
def test_a_window_names_its_exact_bounds_in_utc(at, start, end):
    from sibyl.monitoring.merge_windows import quiet_window_at

    w = quiet_window_at(at)
    assert w is not None
    assert (w.start, w.end) == (start, end)
    assert w.start.utcoffset() == timedelta(0) and w.end.utcoffset() == timedelta(0)
    assert f"{start:%Y-%m-%d %H:%M}Z to {end:%Y-%m-%d %H:%M}Z" in w.describe()


def test_a_naive_instant_is_refused():
    from sibyl.monitoring.merge_windows import quiet_window_at

    with pytest.raises(ValueError):
        quiet_window_at(datetime(2026, 10, 7, 13, 0))


# ── the fakes ─────────────────────────────────────────────────────────────────────────


class _Proc:
    """A started subprocess. ``ticks`` yields to the loop that many times inside
    ``communicate`` (a request in flight); ``hang`` makes it time out, and ``raises``
    makes it fail after the spawn (a transport failure)."""

    def __init__(
        self,
        rc: int,
        out: bytes = b"",
        err: bytes = b"",
        *,
        ticks: int = 0,
        hang: bool = False,
        raises: BaseException | None = None,
    ) -> None:
        self.returncode, self._out, self._err = rc, out, err
        self._ticks, self._hang, self._raises = ticks, hang, raises

    async def communicate(self):
        for _ in range(self._ticks):
            await asyncio.sleep(0)
        if self._hang:
            raise TimeoutError
        if self._raises is not None:
            raise self._raises
        return self._out, self._err

    def kill(self):
        pass

    async def wait(self):
        return self.returncode


class FakeExec:
    """``asyncio.create_subprocess_exec``: answers by argv, records every call.

    A route is a ``_Proc``, a callable ``argv -> _Proc``, or an exception to raise. Like
    the real call, ``stderr=STDOUT`` folds the process's stderr into its stdout."""

    def __init__(self, routes: dict) -> None:
        self.routes, self.calls = routes, []

    async def __call__(self, *argv, **kwargs):
        self.calls.append((list(argv), kwargs))
        if argv[0] == "gh":
            key = " ".join(argv[1:3])  # "pr view", "run list", "run rerun"
        else:
            key = Path(argv[0]).name  # "safe-merge.sh"
        if key not in self.routes:
            raise AssertionError(f"unexpected subprocess {argv}")
        route = self.routes[key]
        if isinstance(route, BaseException):
            raise route
        proc = route(list(argv)) if callable(route) else route
        if kwargs.get("stderr") is asyncio.subprocess.STDOUT:
            return _Proc(proc.returncode, proc._out + proc._err, b"", ticks=proc._ticks,
                         hang=proc._hang, raises=proc._raises)  # fmt: skip
        return proc

    def ran(self, key: str) -> list[list[str]]:
        return [a for a, _ in self.calls if " ".join(a[1:3]) == key or Path(a[0]).name == key]


@pytest.fixture()
def project_root(tmp_path: Path) -> Path:
    for d in ("audit", "kill_switches", "recommendations"):
        (tmp_path / "data" / d).mkdir(parents=True)
    (tmp_path / "models").mkdir()
    (tmp_path / "research" / "categories").mkdir(parents=True)
    return tmp_path


@pytest.fixture()
def app(project_root: Path, monkeypatch: pytest.MonkeyPatch):
    pytest.importorskip("fastapi")
    monkeypatch.setenv("SIBYL_DASHBOARD_AUTH", "off")
    monkeypatch.setenv("SIBYL_AUTH_DISABLED", "1")
    monkeypatch.setenv("SIBYL_DATA_DIR", str(project_root / "data"))
    monkeypatch.setattr("sibyl.monitoring.portal_routes._try_pg", lambda: None)
    monkeypatch.setattr("sibyl.monitoring.merge_windows.utcnow", lambda: CLEAR)
    from sibyl.monitoring import portal_routes
    from sibyl.monitoring.auth import reload_keys

    reload_keys()
    from sibyl.monitoring.ops_dashboard import create_app

    portal_routes.reset_event_bus()
    portal_routes._reset_halt_rate_limit()
    # The holds (rerun, merge) live under SIBYL_DATA_DIR, so each test starts with none.
    return create_app(project_root)


@pytest.fixture()
def client(app):
    from fastapi.testclient import TestClient

    return TestClient(app)


def _at(monkeypatch, when: datetime) -> None:
    monkeypatch.setattr("sibyl.monitoring.merge_windows.utcnow", lambda: when)


# ── clear-killswitch: the weather books are refused ───────────────────────────────────


def _seed_state(data: Path, name: str) -> Path:
    path = data / name
    path.write_text(json.dumps({"kill_switch": {"triggered": True}, "kill_switch_active": True}))
    return path


@pytest.mark.parametrize(
    "strategy",
    ["weather_ensemble", "paper_weather_ensemble", "paper-weather-ensemble", "Weather_Ensemble",
     "weather", "paper_weather", "paper-weather", "paper_state_weather_v2", "weather_v2"],
)  # fmt: skip
def test_a_weather_book_clear_is_refused_and_nothing_is_written(client, project_root, strategy):
    data = project_root / "data"
    checkpoints = [
        _seed_state(data, "paper_weather_ensemble_state.json"),
        _seed_state(data, "paper_state_weather_v2.json"),
    ]
    halt = data / "kill_switches" / f"{strategy}.halted"
    halt.write_text('{"halted_at": "2026-10-04T00:00:00Z"}')
    before = {p: p.read_bytes() for p in [*checkpoints, halt]}
    r = client.post("/api/portal/clear-killswitch", json={"strategy": strategy})
    assert r.status_code == 409, r.text
    detail = r.json()["detail"]
    assert "#2501" in detail and "scripts/paper_killswitch_daily_reset.py" in detail
    assert {p: p.read_bytes() for p in [*checkpoints, halt]} == before
    assert sorted(x.name for x in (data / "kill_switches").iterdir()) == [halt.name]


def test_the_weather_refusal_claims_only_what_the_reset_path_does():
    """#2501's path resets a daily drawdown / daily-loss trip and nothing else (it keeps
    a manual trip and never reads a halt file), so the refusal says so, not 'only'."""
    from sibyl.monitoring.strategy_kill_switch import weather_clear_refusal

    detail = weather_clear_refusal("paper-weather")
    assert detail is not None
    assert "daily drawdown / daily-loss trip resets through #2501's gated path" in detail
    assert "any other weather trip or halt file is an operator's decision" in detail
    assert "only through" not in detail


def test_control_a_non_weather_clear_behaves_as_before(client, project_root):
    path = _seed_state(project_root / "data", "paper_economics_state.json")
    r = client.post("/api/portal/clear-killswitch", json={"strategy": "economics"})
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "strategy": "economics", "cleared": True}
    assert json.loads(path.read_text())["kill_switch"]["triggered"] is False


def test_a_refused_clear_spends_no_rate_limit(client, project_root):
    """The refusal comes before the cooldown: refused twice, it stays 409, never 429."""
    _seed_state(project_root / "data", "paper_weather_ensemble_state.json")
    for _ in range(2):
        r = client.post("/api/portal/clear-killswitch", json={"strategy": "weather_ensemble"})
        assert r.status_code == 409


# ── clear-killswitch: a ruin latch is refused (only the CLI's --ruin clears one) ──────


def _seed_ruin(data: Path) -> Path:
    path = data / "paper_mlb_state.json"
    path.write_text(json.dumps({
        "kill_switch": {"triggered": True, "trigger_reason": "ruin", "current_equity_cents": 5},
        "kill_switch_active": True,
    }))  # fmt: skip
    return path


@pytest.mark.parametrize("strategy", ["mlb", "MLB", "paper_mlb", "Mlb"])
def test_a_ruin_latch_clear_is_refused_and_nothing_is_written(client, project_root, strategy):
    data = project_root / "data"
    checkpoint = _seed_ruin(data)
    halt = data / "kill_switches" / f"{strategy}.halted"
    halt.write_text('{"halted_at": "2026-11-28T00:00:00Z"}')
    before = {p: p.read_bytes() for p in (checkpoint, halt)}
    r = client.post("/api/portal/clear-killswitch", json={"strategy": strategy})
    assert r.status_code == 409, r.text
    assert "--ruin" in r.json()["detail"]
    assert {p: p.read_bytes() for p in (checkpoint, halt)} == before


def test_a_refused_ruin_clear_spends_no_rate_limit(client, project_root):
    """PR-S: a gate refusal spends none. Refused twice, it stays 409, never 429."""
    _seed_ruin(project_root / "data")
    codes = [
        client.post("/api/portal/clear-killswitch", json={"strategy": "mlb"}).status_code
        for _ in range(2)
    ]
    assert codes == [409, 409]


@pytest.mark.parametrize("strategy", ["economics", "crypto", "put_write", "funding_harvest",
                                      "test_strat2", "nfl", "equities_252d"])  # fmt: skip
def test_control_non_weather_identifiers_name_no_weather_book(strategy):
    from sibyl.monitoring.strategy_kill_switch import weather_book_for

    assert weather_book_for(strategy) is None


@pytest.mark.parametrize("page", ["strategies.html", "settings.html", "live.html"])
def test_each_clear_button_shows_a_refusal_instead_of_dropping_it(page):
    """``callApi`` turns the 409 into ``{ok: false, error}`` and only logs it; each caller
    must show that error, or a refused clear reads as a silent no-op."""
    src = (REPO_ROOT / "src/sibyl/monitoring/static/portal/pages" / page).read_text()
    (call,) = [ln for ln in src.splitlines() if '"/api/portal/clear-killswitch"' in ln]
    assert call.strip().startswith("const res = await W.ActionPanel.callApi(")
    after = src[src.index(call) + len(call) :].splitlines()[:3]
    assert any("res.ok === false" in ln and "window.alert(" in ln and "res.error" in ln
               for ln in after), after  # fmt: skip


def _import_mcp_server(monkeypatch):
    """``sibyl.mcp.server`` without the optional ``mcp`` package (a stub FastMCP) and
    without reading ``/etc/sibyl/env`` on a host that has one."""
    fastmcp = types.ModuleType("mcp.server.fastmcp")

    class _FastMCP:
        def __init__(self, *a, **k):
            pass

        def tool(self, *a, **k):
            return lambda fn: fn

    fastmcp.FastMCP = _FastMCP
    for name, mod in (("mcp", types.ModuleType("mcp")),
                      ("mcp.server", types.ModuleType("mcp.server")),
                      ("mcp.server.fastmcp", fastmcp)):  # fmt: skip
        monkeypatch.setitem(sys.modules, name, mod)
    real_is_file = Path.is_file
    monkeypatch.setattr(
        Path, "is_file", lambda p: False if str(p) == "/etc/sibyl/env" else real_is_file(p)
    )
    monkeypatch.delitem(sys.modules, "sibyl.mcp.server", raising=False)
    server = importlib.import_module("sibyl.mcp.server")
    return server


async def test_the_mcp_clear_tool_carries_the_refusals_reason(monkeypatch):
    import httpx

    server = _import_mcp_server(monkeypatch)
    try:
        detail = "refused: 'paper-weather' is the paper-weather book ... #2501 ..."

        def handler(request):
            return httpx.Response(409, json={"detail": detail})

        monkeypatch.setattr(
            server,
            "_client",
            lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://t"),
        )
        with pytest.raises(httpx.HTTPStatusError) as exc:
            await server.sibyl_clear_killswitch("paper-weather")
        assert "409" in str(exc.value) and detail in str(exc.value)

        def plain(request):  # control: no detail, httpx's own message is kept
            return httpx.Response(500, text="oops")

        monkeypatch.setattr(
            server,
            "_client",
            lambda: httpx.AsyncClient(transport=httpx.MockTransport(plain), base_url="http://t"),
        )
        with pytest.raises(httpx.HTTPStatusError) as exc:
            await server.sibyl_clear_killswitch("economics")
        assert "detail:" not in str(exc.value)
    finally:
        sys.modules.pop("sibyl.mcp.server", None)


def _load_script(name: str):
    """A script module by path, registered while it runs (its dataclasses need that)."""
    mod_name = f"_pr_s_{Path(name).stem}"
    spec = importlib.util.spec_from_file_location(mod_name, REPO_ROOT / "scripts" / name)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(mod_name, None)
    return module


def test_the_weather_books_are_check_r3s_and_their_configs_checkpoints():
    """Pinned to the source of truth: check_r3.BOOKS names the books, and each book's
    config (the repo copy of the file its unit runs) names its checkpoint."""
    from sibyl.monitoring.strategy_kill_switch import WEATHER_BOOKS

    check_r3 = _load_script("check_r3.py")
    assert [(b, d) for b, d, _ in WEATHER_BOOKS] == [
        (b.name, b.ledger_domain) for b in check_r3.BOOKS
    ]
    for (_, _, checkpoint), book in zip(WEATHER_BOOKS, check_r3.BOOKS, strict=True):
        config = tomllib.loads((REPO_ROOT / "configs" / Path(book.config).name).read_text())
        assert Path(config["trader"]["checkpoint_path"]).name == checkpoint


# ── merge: quiet windows, the panel verdict, then safe-merge pinned to the head ───────


def _pr(*records: tuple[str, str], head: str = HEAD) -> _Proc:
    comments = [
        {"author": {"login": login}, "body": body, "createdAt": f"2026-10-0{i + 1}T00:00:00Z"}
        for i, (login, body) in enumerate(records)
    ]
    return _Proc(0, json.dumps({"headRefOid": head, "number": 123, "comments": comments,
                                "reviews": []}).encode())  # fmt: skip


MERGEABLE = ("raold", f"panel adjudicated\n\nPANEL-VERDICT: MERGEABLE head={HEAD}")


@pytest.fixture()
def panel_authors(monkeypatch):
    monkeypatch.setenv("SIBYL_PANEL_AUTHORS", "raold")


def test_control_a_mergeable_verdict_merges_through_safe_merge_pinned_to_the_head(
    client, monkeypatch, panel_authors
):
    fake = FakeExec({"pr view": _pr(MERGEABLE), "safe-merge.sh": _Proc(0, b"merged")})
    monkeypatch.setattr("asyncio.create_subprocess_exec", fake)
    r = client.post("/api/portal/prs/123/merge")
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True
    ((argv, kwargs),) = [c for c in fake.calls if Path(c[0][0]).name == "safe-merge.sh"]
    safe_merge = REPO_ROOT / "scripts" / "safe-merge.sh"
    assert safe_merge.is_file()
    # --repo: an explicit flag keeps gh pr merge off the local checkout it runs in.
    assert argv == [str(safe_merge), "123", "--", "--match-head-commit", HEAD,
                    "--delete-branch", "--repo", "sibyl-o/sibyl"]  # fmt: skip
    assert kwargs["cwd"] == str(REPO_ROOT) and kwargs["env"]["GH_REPO"] == "sibyl-o/sibyl"
    assert kwargs["stderr"] is asyncio.subprocess.STDOUT  # safe-merge's reasons are stderr
    assert not [c for c in fake.calls if c[0][:3] == ["gh", "pr", "merge"]]  # never direct


@pytest.mark.parametrize(
    ("when", "window"),
    [(datetime(2026, 10, 7, 13, 0, tzinfo=UTC), "daily"),
     (datetime(2026, 10, 12, 1, 0, tzinfo=UTC), "weekly")],
    ids=["daily", "weekly"],
)  # fmt: skip
def test_a_merge_inside_a_quiet_window_is_refused_before_anything_runs(
    client, monkeypatch, panel_authors, when, window
):
    fake = FakeExec({"pr view": _pr(MERGEABLE), "safe-merge.sh": _Proc(0)})
    monkeypatch.setattr("asyncio.create_subprocess_exec", fake)
    _at(monkeypatch, when)
    r = client.post("/api/portal/prs/123/merge")
    assert r.status_code == 409 and window in r.json()["detail"]
    assert fake.calls == []


@pytest.mark.parametrize(
    ("records", "head", "why"),
    [
        ((), HEAD, "no allowlisted PANEL-VERDICT"),
        ((("raold", f"PANEL-VERDICT: MERGEABLE head={OLD_HEAD}"),), HEAD, "no allowlisted"),
        ((MERGEABLE, ("raold", f"PANEL-VERDICT: HOLD head={HEAD}")), HEAD, "is HOLD"),
        ((("someone-else", f"PANEL-VERDICT: MERGEABLE head={HEAD}"),), HEAD, "outside"),
    ],
    ids=["no-record", "older-head", "later-hold", "foreign-author"],
)
def test_a_merge_without_a_mergeable_verdict_for_the_head_is_refused(
    client, monkeypatch, panel_authors, records, head, why
):
    fake = FakeExec({"pr view": _pr(*records, head=head), "safe-merge.sh": _Proc(0)})
    monkeypatch.setattr("asyncio.create_subprocess_exec", fake)
    r = client.post("/api/portal/prs/123/merge")
    assert r.status_code == 409 and why in r.json()["detail"], r.text
    assert fake.ran("safe-merge.sh") == []


@pytest.mark.parametrize("value", [None, "", " , "], ids=["unset", "empty", "commas-only"])
def test_a_merge_with_no_panel_author_allowlist_is_refused_naming_the_dashboards_env(
    client, monkeypatch, value
):
    """No allowlisted author: no record can vouch, so nothing merges (fail closed), and
    the refusal names where the DASHBOARD reads it, not a Claude session's settings."""
    if value is None:
        monkeypatch.delenv("SIBYL_PANEL_AUTHORS", raising=False)
    else:
        monkeypatch.setenv("SIBYL_PANEL_AUTHORS", value)
    fake = FakeExec({"pr view": _pr(MERGEABLE), "safe-merge.sh": _Proc(0)})
    monkeypatch.setattr("asyncio.create_subprocess_exec", fake)
    r = client.post("/api/portal/prs/123/merge")
    detail = r.json()["detail"]
    assert r.status_code == 409 and "SIBYL_PANEL_AUTHORS is unset" in detail
    assert "/etc/sibyl/env" in detail and "restart sibyl-dashboard" in detail
    assert fake.calls == []


@pytest.mark.parametrize(
    ("route", "why"),
    [(_Proc(1, err=b"HTTP 502"), "cannot be read (HTTP 502)"),
     (FileNotFoundError("gh"), "cannot be read (gh CLI not installed)"),
     (PermissionError("gh"), "cannot be read (gh could not start"),
     (_Proc(0, hang=True), "cannot be read (gh pr view: timeout)"),
     (_Proc(0, b"[1, 2]"), "cannot be read (gh pr view returned a non-object)")],
    ids=["rc-1", "gh-missing", "gh-unstartable", "timeout", "not-an-object"],
)  # fmt: skip
def test_a_merge_whose_pr_cannot_be_read_is_refused(client, monkeypatch, panel_authors, route, why):
    fake = FakeExec({"pr view": route, "safe-merge.sh": _Proc(0)})
    monkeypatch.setattr("asyncio.create_subprocess_exec", fake)
    r = client.post("/api/portal/prs/123/merge")
    assert r.status_code == 409 and why in r.json()["detail"], r.text
    assert fake.ran("safe-merge.sh") == []


def test_a_safe_merge_refusal_is_reported_not_merged(client, monkeypatch, panel_authors):
    """The real script prints its reason to STDERR (``>&2``) and only 'inspecting' to
    stdout, so the endpoint must fold stderr in to report it."""
    out = b"safe-merge: inspecting checks for PR #123 ...\n"
    err = (
        "safe-merge: BLOCKING — these required checks are not green:\n"
        "  ✗ fail  test (non-domains)\n"
        "safe-merge: refusing to merge. Re-run with --force to override.\n"
    ).encode()
    fake = FakeExec({"pr view": _pr(MERGEABLE), "safe-merge.sh": _Proc(1, out, err)})
    monkeypatch.setattr("asyncio.create_subprocess_exec", fake)
    r = client.post("/api/portal/prs/123/merge")
    assert r.status_code == 200 and r.json()["ok"] is False
    assert "✗ fail  test (non-domains)" in r.json()["message"]


def test_a_merge_whose_panel_check_cannot_load_is_refused(client, monkeypatch, panel_authors):
    from sibyl.monitoring import merge_gate

    def broken():
        raise ImportError("no _claude_hook_common")

    monkeypatch.setattr(merge_gate, "action_predicates", broken)
    fake = FakeExec({"pr view": _pr(MERGEABLE), "safe-merge.sh": _Proc(0)})
    monkeypatch.setattr("asyncio.create_subprocess_exec", fake)
    r = client.post("/api/portal/prs/123/merge")
    assert r.status_code == 409 and "check could not run" in r.json()["detail"], r.text
    assert fake.calls == []


def _predicates(verdict):
    """A stand-in for the predicate module: its verdict decides, and it records calls."""
    seen: list = []

    def panel_verdict_for_head(data, authors=None):
        seen.append((data, authors))
        if isinstance(verdict, BaseException):
            raise verdict
        return verdict

    return types.SimpleNamespace(
        panel_authors=lambda: frozenset({"raold"}), panel_verdict_for_head=panel_verdict_for_head
    ), seen


def test_the_merge_endpoint_decides_on_the_predicate_modules_verdict(client, monkeypatch):
    """Driven through the endpoint: the 409 carries the module's own reason, the call
    hands it the PR's data and the module's allowlist, and a pass merges."""
    from sibyl.monitoring import merge_gate

    module, seen = _predicates((False, "0123456", "SENTINEL-REASON"))
    monkeypatch.setattr(merge_gate, "action_predicates", lambda: module)
    fake = FakeExec({"pr view": _pr(), "safe-merge.sh": _Proc(0)})
    monkeypatch.setattr("asyncio.create_subprocess_exec", fake)
    r = client.post("/api/portal/prs/123/merge")
    assert r.status_code == 409 and "SENTINEL-REASON" in r.json()["detail"]
    assert seen[0][0]["headRefOid"] == HEAD and seen[0][1] == frozenset({"raold"})
    assert fake.ran("safe-merge.sh") == []

    module, _ = _predicates((True, "0123456", "ok"))
    monkeypatch.setattr(merge_gate, "action_predicates", lambda: module)
    r = client.post("/api/portal/prs/123/merge")
    assert r.status_code == 200 and r.json()["ok"] is True
    assert len(fake.ran("safe-merge.sh")) == 1


def test_a_merge_whose_verdict_raises_is_refused(client, monkeypatch):
    from sibyl.monitoring import merge_gate

    module, _ = _predicates(RuntimeError("bad record"))
    monkeypatch.setattr(merge_gate, "action_predicates", lambda: module)
    fake = FakeExec({"pr view": _pr(MERGEABLE), "safe-merge.sh": _Proc(0)})
    monkeypatch.setattr("asyncio.create_subprocess_exec", fake)
    r = client.post("/api/portal/prs/123/merge")
    # The exception's text is masked behind an id; the refusal is what matters.
    assert r.status_code == 409 and "check could not run (" in r.json()["detail"]
    assert fake.ran("safe-merge.sh") == []


def test_the_predicates_load_from_scripts_and_leave_sys_path_alone(monkeypatch):
    from sibyl.monitoring import merge_gate

    monkeypatch.setattr(merge_gate, "_action_predicates_module", None)
    before = list(sys.path)
    module = merge_gate.action_predicates()
    assert sys.path == before
    assert Path(module.__file__) == REPO_ROOT / "scripts" / "_claude_action_predicates.py"
    assert merge_gate.action_predicates() is module  # loaded once


# ── rerun-failed: quiet windows, then one CI run at a time ────────────────────────────


def _row(i: int, status: str | None = "completed") -> dict:
    row = {"databaseId": 900 + i, "workflowName": "ci", "headBranch": "b"}
    if status is not None:
        row["status"] = status
    return row


def _run_list(page=(), **by_status):
    """A ``gh run list`` fake: ``--status s`` answers ``by_status[s]`` (else no rows);
    the unfiltered call answers ``page``. A value may be a ``_Proc`` itself."""

    def answer(argv):
        rows = by_status.get(argv[argv.index("--status") + 1], []) if "--status" in argv else page
        return rows if isinstance(rows, _Proc) else _Proc(0, json.dumps(list(rows)).encode())

    return answer


def _statuses_queried(fake: FakeExec) -> set[str]:
    return {a[a.index("--status") + 1] for a in fake.ran("run list") if "--status" in a}


def test_control_a_rerun_with_ci_idle_is_queued(client, monkeypatch):
    fake = FakeExec({"run list": _run_list([_row(0), _row(1)]), "run rerun": _Proc(0)})
    monkeypatch.setattr("asyncio.create_subprocess_exec", fake)
    r = client.post("/api/portal/cicd/run/1819/rerun-failed")
    assert r.status_code == 200 and r.json()["ok"] is True
    assert fake.ran("run rerun") == [["gh", "run", "rerun", "1819", "--repo", "sibyl-o/sibyl",
                                      "--failed"]]  # fmt: skip
    assert _statuses_queried(fake) == set(BUSY_STATES)
    # and the newest 50, unfiltered
    assert [a for a in fake.ran("run list") if "--status" not in a] == [
        ["gh", "run", "list", "--repo", "sibyl-o/sibyl", "--limit", "50",
         "--json", "databaseId,status,workflowName,headBranch"]
    ]  # fmt: skip


@pytest.mark.parametrize(
    "when",
    [datetime(2026, 10, 7, 12, 30, tzinfo=UTC), datetime(2026, 10, 12, 0, 0, tzinfo=UTC)],
    ids=["daily-open", "weekly-open"],
)
def test_a_rerun_inside_a_quiet_window_is_refused_before_anything_runs(client, monkeypatch, when):
    fake = FakeExec({"run list": _run_list(), "run rerun": _Proc(0)})
    monkeypatch.setattr("asyncio.create_subprocess_exec", fake)
    _at(monkeypatch, when)
    r = client.post("/api/portal/cicd/run/1819/rerun-failed")
    assert r.status_code == 409 and "quiet window" in r.json()["detail"]
    assert fake.calls == []


@pytest.mark.parametrize("busy", BUSY_STATES)
def test_a_busy_run_past_the_newest_page_is_found_by_its_status(client, monkeypatch, busy):
    """A re-run of an older run keeps its createdAt, so it can sit past the newest 50;
    the server-side ``--status`` query still finds it."""
    page = [_row(i) for i in range(50)]
    fake = FakeExec({"run list": _run_list(page, **{busy: [_row(51, busy)]}),
                     "run rerun": _Proc(0)})  # fmt: skip
    monkeypatch.setattr("asyncio.create_subprocess_exec", fake)
    r = client.post("/api/portal/cicd/run/1819/rerun-failed")
    assert r.status_code == 409 and f"ci #951 ({busy}, b)" in r.json()["detail"], r.text
    assert fake.ran("run rerun") == []


@pytest.mark.parametrize(
    "row",
    [_row(1, "in_progress"), _row(1, "mystery"), _row(1, None), _row(1, "")],
    ids=["in_progress", "unknown-status", "no-status", "empty-status"],
)
def test_any_not_completed_run_on_the_newest_page_is_busy(client, monkeypatch, row):
    """Fail closed on the status word too: anything but ``completed`` holds the runners."""
    fake = FakeExec({"run list": _run_list([_row(0), row]), "run rerun": _Proc(0)})
    monkeypatch.setattr("asyncio.create_subprocess_exec", fake)
    r = client.post("/api/portal/cicd/run/1819/rerun-failed")
    assert r.status_code == 409 and "ci #901" in r.json()["detail"], r.text
    assert fake.ran("run rerun") == []


@pytest.mark.parametrize(
    ("route", "why"),
    [(_run_list(_Proc(0, b"not json")), "cannot be told (gh returned non-JSON)"),
     (_run_list([_row(0), "a string"]), "cannot be told (a run row is not an object)"),
     (_run_list(queued=_Proc(1, err=b"HTTP 502")), "cannot be told (HTTP 502)"),
     (_run_list(waiting=_Proc(0, hang=True)), "cannot be told (gh run list: timeout)"),
     (FileNotFoundError("gh"), "cannot be told (gh CLI not installed)")],
    ids=["page-not-json", "row-not-object", "status-query-fails", "timeout", "gh-missing"],
)  # fmt: skip
def test_a_rerun_whose_run_list_cannot_be_read_is_refused(client, monkeypatch, route, why):
    fake = FakeExec({"run list": route, "run rerun": _Proc(0)})
    monkeypatch.setattr("asyncio.create_subprocess_exec", fake)
    r = client.post("/api/portal/cicd/run/1819/rerun-failed")
    assert r.status_code == 409 and why in r.json()["detail"], r.text
    assert fake.ran("run rerun") == []


def _hold_since(name: str) -> float | None:
    from sibyl.monitoring import action_hold

    return action_hold._read(action_hold.holds_dir() / f"{name}.json")


def test_a_rerun_right_after_a_rerun_is_refused_until_the_hold_ends(client, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr("sibyl.monitoring.action_hold.clock", lambda: now[0])
    fake = FakeExec({"run list": _run_list(), "run rerun": _Proc(0)})
    monkeypatch.setattr("asyncio.create_subprocess_exec", fake)
    assert client.post("/api/portal/cicd/run/1819/rerun-failed").status_code == 200
    n = len(fake.calls)
    r = client.post("/api/portal/cicd/run/1820/rerun-failed")
    assert r.status_code == 409 and "requested 0s ago" in r.json()["detail"], r.text
    assert len(fake.calls) == n  # refused before any gh call
    # The hold is [since, since + 120 s): refused just before its end, allowed AT it.
    now[0] = 1000.0 + 120.0 - 1e-6
    assert client.post("/api/portal/cicd/run/1820/rerun-failed").status_code == 409
    now[0] = 1000.0 + 120.0
    assert client.post("/api/portal/cicd/run/1820/rerun-failed").status_code == 200
    assert [a[3] for a in fake.ran("run rerun")] == ["1819", "1820"]
    assert _hold_since("rerun") == 1120.0  # the new re-run holds from now


@pytest.mark.parametrize(
    "first",
    [{"run list": _run_list([_row(0, "queued")]), "run rerun": _Proc(0)},
     {"run list": _run_list(), "run rerun": FileNotFoundError("gh")},
     {"run list": _run_list(), "run rerun": PermissionError("gh")}],
    ids=["refused-busy", "gh-missing", "gh-unstartable"],
)  # fmt: skip
def test_a_rerun_that_never_reached_gh_releases_the_hold(client, monkeypatch, first):
    """Only 'definitely never submitted' releases it: refused before the spawn, or a
    spawn that failed to start."""
    fake = FakeExec(first)
    monkeypatch.setattr("asyncio.create_subprocess_exec", fake)
    r = client.post("/api/portal/cicd/run/1819/rerun-failed")
    assert r.status_code == 409 or r.json()["ok"] is False
    assert _hold_since("rerun") is None
    fake = FakeExec({"run list": _run_list(), "run rerun": _Proc(0)})
    monkeypatch.setattr("asyncio.create_subprocess_exec", fake)
    r = client.post("/api/portal/cicd/run/1819/rerun-failed")
    assert r.status_code == 200 and r.json()["ok"] is True, r.text


@pytest.mark.parametrize(
    "rerun",
    [_Proc(0, hang=True), _Proc(1, err=b"HTTP 502"), _Proc(0, raises=ConnectionResetError("reset")),
     _Proc(1, err=b"run is not rerunnable")],
    ids=["accepted-but-response-lost", "gh-5xx", "transport-failure", "gh-refused"],
)  # fmt: skip
def test_a_spawned_rerun_with_any_outcome_keeps_the_hold_from_the_attempt(
    client, monkeypatch, rerun
):
    """Once `gh run rerun` is spawned the request may have been submitted, so every
    outcome keeps the hold, and it is measured from the spawn, not from the claim."""
    now = [1000.0]
    monkeypatch.setattr("sibyl.monitoring.action_hold.clock", lambda: now[0])

    def slow_list(argv):  # the busy check takes 10 s
        now[0] = 1010.0
        return _Proc(0, b"[]")

    fake = FakeExec({"run list": slow_list, "run rerun": rerun})
    monkeypatch.setattr("asyncio.create_subprocess_exec", fake)
    r = client.post("/api/portal/cicd/run/1819/rerun-failed")
    assert r.status_code == 200 and r.json()["ok"] is False, r.text
    assert _hold_since("rerun") == 1010.0  # measured from the attempt
    fake2 = FakeExec({"run list": _run_list(), "run rerun": _Proc(0)})
    monkeypatch.setattr("asyncio.create_subprocess_exec", fake2)
    r = client.post("/api/portal/cicd/run/1820/rerun-failed")
    assert r.status_code == 409 and "requested 0s ago" in r.json()["detail"], r.text
    assert fake2.calls == []


async def test_two_reruns_in_flight_together_queue_one(app, monkeypatch):
    """Both requests reach the busy check while neither has re-run anything: the hold is
    claimed before the first await, so the second is refused instead of both passing."""
    import httpx

    def slow_idle(argv):
        return _Proc(0, b"[]", ticks=50)

    fake = FakeExec({"run list": slow_idle, "run rerun": _Proc(0, ticks=50)})
    monkeypatch.setattr("asyncio.create_subprocess_exec", fake)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        a, b = await asyncio.gather(
            c.post("/api/portal/cicd/run/1819/rerun-failed"),
            c.post("/api/portal/cicd/run/1820/rerun-failed"),
        )
    assert sorted([a.status_code, b.status_code]) == [200, 409], (a.text, b.text)
    assert len(fake.ran("run rerun")) == 1


@pytest.mark.parametrize(
    ("strategy", "book"),
    [("weather_ensemble", "paper-weather-ensemble"), ("paper_weather_ensemble", "paper-weather-ensemble"),
     ("paper-weather-ensemble", "paper-weather-ensemble"), ("Weather_Ensemble", "paper-weather-ensemble"),
     ("paper_weather_ensemble_state", "paper-weather-ensemble"),
     ("weather", "paper-weather"), ("paper_weather", "paper-weather"), ("paper-weather", "paper-weather"),
     ("paper_state_weather_v2", "paper-weather"), ("weather_v2", "paper-weather"),
     ("weather_v1", "a weather book"), ("WeatherBot", "a weather book")],
)  # fmt: skip
def test_each_spelling_names_its_own_weather_book(strategy, book):
    """The precise match names the book; only an unknown weather name falls to the
    fail-closed catch-all."""
    from sibyl.monitoring.strategy_kill_switch import weather_book_for

    assert weather_book_for(strategy) == book


def test_an_unknown_weather_name_is_refused_by_the_catch_all(client, project_root):
    r = client.post("/api/portal/clear-killswitch", json={"strategy": "weather_v1"})
    assert r.status_code == 409 and "'weather_v1' is a weather book" in r.json()["detail"]


# ── the ChatOps-confirmed merge goes through the SAME gated merge ─────────────────────


def _confirmed_pr_action(pr: int = 123):
    from sibyl.chat_ops.actions import ChatAction

    now = datetime.now(UTC)
    return ChatAction(
        action_id=77,
        kind="PR",
        payload={"pr_url": f"https://github.com/sibyl-o/sibyl/pull/{pr}"},
        requested_by="auto-dev",
        requested_at=now,
        expires_at=now,
        status="confirmed",
        resolved_by="telegram:@dro",
    )


def _consume(monkeypatch, fake: FakeExec):
    """Run the real consumer (its default merger, the real gate) on one confirmed PR
    action, with ``gh`` faked at both seams: the consumer's own runner (state
    preflight) and ``asyncio.create_subprocess_exec`` (the gate)."""
    from unittest.mock import MagicMock

    from sibyl.dispatch import pr_merge_consumer as pmc

    runner_calls: list[list[str]] = []

    def gh(args):
        runner_calls.append(args)
        return (0, json.dumps({"state": "OPEN"}), "") if args[:2] == ["pr", "view"] else (0, "", "")

    monkeypatch.setattr("asyncio.create_subprocess_exec", fake)
    ca = MagicMock()
    ca.consumable.return_value = [_confirmed_pr_action()]
    counts = pmc.consume_pending_prs(chat_actions=ca, gh_runner=gh)
    return counts, runner_calls, ca.mark_consumed.call_args.kwargs["outcome"]


def _no_merge_spawned(fake: FakeExec, runner_calls: list[list[str]]) -> bool:
    return (
        fake.ran("safe-merge.sh") == []
        and not [a for a, _ in fake.calls if a[1:3] == ["pr", "merge"]]
        and [a[:2] for a in runner_calls] == [["pr", "view"]]  # only the state preflight
    )


@pytest.mark.parametrize(
    ("when", "window"),
    [(datetime(2026, 10, 7, 13, 0, tzinfo=UTC), "daily"),
     (datetime(2026, 10, 12, 1, 0, tzinfo=UTC), "weekly")],
    ids=["daily", "weekly"],
)  # fmt: skip
def test_a_chatops_confirmed_merge_in_a_quiet_window_is_refused_and_spawns_no_merge(
    monkeypatch, panel_authors, when, window
):
    _at(monkeypatch, when)
    fake = FakeExec({"pr view": _pr(MERGEABLE), "safe-merge.sh": _Proc(0)})
    counts, runner_calls, outcome = _consume(monkeypatch, fake)
    assert counts == {"merged": 0, "closed": 0, "errors": 1}
    assert fake.calls == [] and _no_merge_spawned(fake, runner_calls)
    assert "PR 123 merge refused" in outcome["error"] and window in outcome["error"]


@pytest.mark.parametrize(
    "records",
    [(), (("raold", f"PANEL-VERDICT: MERGEABLE head={OLD_HEAD}"),),
     (MERGEABLE, ("raold", f"PANEL-VERDICT: HOLD head={HEAD}"))],
    ids=["no-record", "older-head", "later-hold"],
)  # fmt: skip
def test_a_chatops_confirmed_merge_without_a_verdict_is_refused_and_spawns_no_merge(
    monkeypatch, panel_authors, records
):
    _at(monkeypatch, CLEAR)
    fake = FakeExec({"pr view": _pr(*records), "safe-merge.sh": _Proc(0)})
    counts, runner_calls, outcome = _consume(monkeypatch, fake)
    assert counts == {"merged": 0, "closed": 0, "errors": 1}
    assert _no_merge_spawned(fake, runner_calls)
    assert "no MERGEABLE panel verdict" in outcome["error"]


def test_a_chatops_confirmed_merge_with_no_allowlist_is_refused_naming_the_env(monkeypatch):
    _at(monkeypatch, CLEAR)
    monkeypatch.delenv("SIBYL_PANEL_AUTHORS", raising=False)
    fake = FakeExec({"pr view": _pr(MERGEABLE), "safe-merge.sh": _Proc(0)})
    counts, runner_calls, outcome = _consume(monkeypatch, fake)
    assert counts["errors"] == 1 and fake.calls == [] and _no_merge_spawned(fake, runner_calls)
    assert "SIBYL_PANEL_AUTHORS is unset" in outcome["error"]
    assert "/etc/sibyl/env" in outcome["error"]


def test_control_a_chatops_confirmed_mergeable_pr_merges_exactly_as_the_dashboard_does(
    client, monkeypatch, panel_authors
):
    """One gated merge: the consumer spawns the very safe-merge call the button does."""
    dash = FakeExec({"pr view": _pr(MERGEABLE), "safe-merge.sh": _Proc(0, b"merged")})
    monkeypatch.setattr("asyncio.create_subprocess_exec", dash)
    assert client.post("/api/portal/prs/123/merge").json()["ok"] is True

    fake = FakeExec({"pr view": _pr(MERGEABLE), "safe-merge.sh": _Proc(0, b"merged")})
    counts, runner_calls, outcome = _consume(monkeypatch, fake)
    assert counts == {"merged": 1, "closed": 0, "errors": 0}
    assert outcome["merged"] is True and outcome["head"] == HEAD
    assert [a[:2] for a in runner_calls] == [["pr", "view"]]  # no update-branch, no merge
    ((argv, kwargs),) = [c for c in fake.calls if Path(c[0][0]).name == "safe-merge.sh"]
    ((dash_argv, dash_kwargs),) = [c for c in dash.calls if Path(c[0][0]).name == "safe-merge.sh"]
    assert argv == dash_argv == [str(REPO_ROOT / "scripts" / "safe-merge.sh"), "123", "--",
                                 "--match-head-commit", HEAD, "--delete-branch",
                                 "--repo", "sibyl-o/sibyl"]  # fmt: skip
    assert kwargs["cwd"] == dash_kwargs["cwd"] == str(REPO_ROOT)
    assert kwargs["env"]["GH_REPO"] == dash_kwargs["env"]["GH_REPO"] == "sibyl-o/sibyl"


# ── clear_halt is the one choke point: every caller refuses a weather book ────────────


@pytest.fixture()
def books(project_root, monkeypatch):
    """Both weather checkpoints tripped plus a weather halt file, and an economics
    control (checkpoint tripped, halt file). Returns ``(data, weather_bytes)``, where
    ``weather_bytes()`` snapshots every weather file."""
    data = project_root / "data"
    monkeypatch.setenv("SIBYL_DATA_DIR", str(data))
    weather = [
        _seed_state(data, "paper_state_weather_v2.json"),
        _seed_state(data, "paper_weather_ensemble_state.json"),
    ]
    halt = data / "kill_switches" / "paper-weather.halted"
    halt.write_text('{"halted_at": "2026-10-04T00:00:00Z"}')
    weather.append(halt)
    _seed_state(data, "paper_economics_state.json")
    (data / "kill_switches" / "economics.halted").write_text('{"halted_at": "2026-10-04"}')
    return data, (lambda: {p: p.read_bytes() for p in weather})


def test_slack_resume_refuses_a_ruin_latch_and_audits_it(project_root, monkeypatch):
    from sibyl.monitoring import slack_app

    data = project_root / "data"
    monkeypatch.setenv("SIBYL_DATA_DIR", str(data))
    checkpoint = _seed_ruin(data)
    before = checkpoint.read_bytes()
    result = slack_app.resume_strategy("mlb", actor="U0SLACK")
    assert result["ok"] is False and "--ruin" in result["error"]
    assert checkpoint.read_bytes() == before
    rows = [json.loads(ln) for ln in (data / "audit_trail.jsonl").read_text().splitlines()]
    (row,) = [r for r in rows if r["action"] == "resume" and r["target"] == "mlb"]
    assert "--ruin" in row["refused"]


def _control_cleared(data: Path) -> bool:
    state = json.loads((data / "paper_economics_state.json").read_text())
    return (
        state["kill_switch"]["triggered"] is False
        and not (data / "kill_switches" / "economics.halted").exists()
    )


@pytest.mark.parametrize(
    "strategy", ["paper-weather", "weather", "weather_v2", "paper-weather-ensemble",
                 "Weather_Ensemble", "weather_v1"],
)  # fmt: skip
def test_clear_halt_itself_refuses_a_weather_book_and_writes_nothing(books, strategy):
    from sibyl.monitoring.strategy_kill_switch import WeatherClearRefused, clear_halt

    data, weather_bytes = books
    before = weather_bytes()
    with pytest.raises(WeatherClearRefused) as exc:
        clear_halt(strategy, reason="test")
    assert "#2501" in str(exc.value) and "scripts/paper_killswitch_daily_reset.py" in str(exc.value)
    assert weather_bytes() == before
    assert not list((data / "kill_switches").glob("*.cleared.*"))


def test_control_clear_halt_still_clears_a_non_weather_book(books):
    from sibyl.monitoring.strategy_kill_switch import clear_halt

    data, weather_bytes = books
    before = weather_bytes()
    assert clear_halt("economics", reason="test") is True
    assert _control_cleared(data) and weather_bytes() == before


def test_the_cli_clear_refuses_a_weather_book(books):
    from typer.testing import CliRunner

    from sibyl.cli.kill_switch_cli import kill_switch_app

    data, weather_bytes = books
    before = weather_bytes()
    r = CliRunner().invoke(kill_switch_app, ["clear", "paper-weather"])
    assert r.exit_code == 1, r.output
    assert "#2501" in r.output and "paper_killswitch_daily_reset.py" in r.output
    assert weather_bytes() == before
    r = CliRunner().invoke(kill_switch_app, ["clear", "economics"])  # control
    assert r.exit_code == 0 and "cleared halt for economics" in r.output, r.output
    assert _control_cleared(data) and weather_bytes() == before


class _Bolt:
    """A Slack bolt app that only records the view handlers it is given."""

    def __init__(self) -> None:
        self.views: dict = {}

    def view(self, name):
        def deco(fn):
            self.views[name] = fn
            return fn

        return deco

    def __getattr__(self, _name):
        return lambda *a, **k: lambda fn: fn


async def test_slack_resume_refuses_a_weather_book_and_says_so(books, monkeypatch):
    from unittest.mock import AsyncMock

    from sibyl.monitoring import slack_app

    data, weather_bytes = books
    before = weather_bytes()
    result = slack_app.resume_strategy("paper-weather", actor="U0SLACK")
    assert result["ok"] is False and "#2501" in result["error"]
    assert weather_bytes() == before

    # The confirm-modal handler posts the refusal, not a "resumed" check mark.
    bolt = _Bolt()
    slack_app._register_handlers(bolt)
    monkeypatch.setenv("SLACK_CHANNEL_OPS", "C0OPS")
    client = types.SimpleNamespace(chat_postMessage=AsyncMock())
    body = {"view": {"private_metadata": json.dumps({"strategy": "paper-weather"})},
            "user": {"id": "U0SLACK"}}  # fmt: skip
    await bolt.views["sibyl_confirm_resume"](AsyncMock(), body, client)
    text = client.chat_postMessage.call_args.kwargs["text"]
    assert ":no_entry:" in text and "refused" in text and "#2501" in text
    assert weather_bytes() == before

    assert slack_app.resume_strategy("economics", actor="U0SLACK")["ok"] is True  # control
    assert _control_cleared(data) and weather_bytes() == before


async def test_the_mcp_clear_tool_reaches_the_refusal_through_the_dashboard(
    app, books, monkeypatch
):
    """MCP → the real dashboard endpoint → the refusal; the weather files are unchanged."""
    import httpx

    server = _import_mcp_server(monkeypatch)
    try:
        monkeypatch.setattr(
            server,
            "_client",
            lambda: httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t"),
        )
        data, weather_bytes = books
        before = weather_bytes()
        with pytest.raises(httpx.HTTPStatusError) as exc:
            await server.sibyl_clear_killswitch("paper-weather")
        assert "409" in str(exc.value) and "#2501" in str(exc.value)
        assert weather_bytes() == before
        out = await server.sibyl_clear_killswitch("economics")  # control
        assert out == {"ok": True, "strategy": "economics", "cleared": True}
        assert _control_cleared(data) and weather_bytes() == before
    finally:
        sys.modules.pop("sibyl.mcp.server", None)


def test_the_halt_scrubber_keeps_a_weather_halt_and_clears_the_rest(books):
    from unittest.mock import patch

    from sibyl.monitoring.decision_support import HaltContext

    def halt(strategy):
        return HaltContext(strategy=strategy, halted=True, halt_type="auto", reason="daily_loss",
                           layer="KillSwitch", halted_at="2026-10-04T00:00:00+00:00",
                           age_s=30 * 3600, halted_by=None, threshold=None,
                           current_value=None, exceeded_pct=None)  # fmt: skip

    data, weather_bytes = books
    before = weather_bytes()
    scrubber = _load_script("clear_stale_halts.py")
    with (
        patch.object(scrubber, "_load_paper_states", return_value=[]),
        patch("sibyl.monitoring.decision_support.list_active_halts",
              return_value=[halt("paper-weather"), halt("economics")]),
        patch.object(scrubber, "_fetch_recent_risk_events", return_value={}),
        patch.object(scrubber, "_write_lesson"),
    ):  # fmt: skip
        n_cleared, n_skipped, decisions = scrubber.scrub()
    by_strategy = {d["strategy"]: d for d in decisions}
    assert by_strategy["paper-weather"]["skip_reason"] == "weather_book"
    assert by_strategy["economics"]["action"] == "cleared"
    assert (n_cleared, n_skipped) == (1, 1)
    assert weather_bytes() == before and _control_cleared(data)


# ── round 1 (panel): the window at the spawn, the head pin, the hold across processes ─

# The daily window opens at 12:30Z; the weekly one at Sun 20:00 America/New_York
# (2026-10-11 is an EDT Sunday, so 20:00 EDT = Mon 2026-10-12 00:00Z).
DAILY_OPEN = datetime(2026, 10, 7, 12, 30, tzinfo=UTC)
WEEKLY_OPEN = datetime(2026, 10, 12, 0, 0, tzinfo=UTC)


def _clock(monkeypatch, start: datetime) -> list[datetime]:
    now = [start]
    monkeypatch.setattr("sibyl.monitoring.merge_windows.utcnow", lambda: now[0])
    return now


def _advancing(now: list[datetime], to: datetime, proc: _Proc):
    """A route whose call moves the clock to ``to`` (the preflight takes that long)."""

    def answer(argv):
        now[0] = to
        return proc

    return answer


@pytest.mark.parametrize("opens", [DAILY_OPEN, WEEKLY_OPEN], ids=["daily", "weekly"])
def test_a_window_that_opens_during_the_verdict_read_refuses_the_merge(
    client, monkeypatch, panel_authors, opens
):
    """Clear on entry (opens - 10 min), but the `gh pr view` takes until the window
    opens: the spawn-time check refuses and safe-merge never runs."""
    now = _clock(monkeypatch, opens - timedelta(minutes=10))
    fake = FakeExec({"pr view": _advancing(now, opens, _pr(MERGEABLE)), "safe-merge.sh": _Proc(0)})
    monkeypatch.setattr("asyncio.create_subprocess_exec", fake)
    r = client.post("/api/portal/prs/123/merge")
    assert r.status_code == 409 and "quiet window" in r.json()["detail"], r.text
    assert len(fake.ran("pr view")) == 1 and fake.ran("safe-merge.sh") == []


@pytest.mark.parametrize("opens", [DAILY_OPEN, WEEKLY_OPEN], ids=["daily", "weekly"])
def test_a_merge_that_could_still_run_when_a_window_opens_is_refused(
    client, monkeypatch, panel_authors, opens
):
    """The worst case is 90 s: at opens - 90 s it would end AT the opening (refused);
    one microsecond earlier it ends before it (allowed)."""
    fake = FakeExec({"pr view": _pr(MERGEABLE), "safe-merge.sh": _Proc(0, b"merged")})
    monkeypatch.setattr("asyncio.create_subprocess_exec", fake)
    _clock(monkeypatch, opens - timedelta(seconds=90))
    r = client.post("/api/portal/prs/123/merge")
    assert r.status_code == 409 and "could still be running" in r.json()["detail"], r.text
    assert fake.calls == []
    _clock(monkeypatch, opens - timedelta(seconds=90) - EPS)
    r = client.post("/api/portal/prs/123/merge")
    assert r.status_code == 200 and r.json()["ok"] is True, r.text


@pytest.mark.parametrize("opens", [DAILY_OPEN, WEEKLY_OPEN], ids=["daily", "weekly"])
def test_a_window_that_opens_during_the_busy_check_refuses_the_rerun(client, monkeypatch, opens):
    now = _clock(monkeypatch, opens - timedelta(minutes=10))
    fake = FakeExec({"run list": _advancing(now, opens, _Proc(0, b"[]")), "run rerun": _Proc(0)})
    monkeypatch.setattr("asyncio.create_subprocess_exec", fake)
    r = client.post("/api/portal/cicd/run/1819/rerun-failed")
    assert r.status_code == 409 and "quiet window" in r.json()["detail"], r.text
    assert fake.ran("run rerun") == []
    assert _hold_since("rerun") is None  # never spawned, so the hold is released


@pytest.mark.parametrize("opens", [DAILY_OPEN, WEEKLY_OPEN], ids=["daily", "weekly"])
def test_a_rerun_that_could_still_submit_when_a_window_opens_is_refused(client, monkeypatch, opens):
    """The worst case is 30 s, pinned from both sides of the exact instant."""
    fake = FakeExec({"run list": _run_list(), "run rerun": _Proc(0)})
    monkeypatch.setattr("asyncio.create_subprocess_exec", fake)
    _clock(monkeypatch, opens - timedelta(seconds=30))
    r = client.post("/api/portal/cicd/run/1819/rerun-failed")
    assert r.status_code == 409 and "could still be running" in r.json()["detail"], r.text
    assert fake.calls == []
    _clock(monkeypatch, opens - timedelta(seconds=30) - EPS)
    r = client.post("/api/portal/cicd/run/1819/rerun-failed")
    assert r.status_code == 200 and r.json()["ok"] is True, r.text


@pytest.mark.parametrize("opens", [DAILY_OPEN, WEEKLY_OPEN], ids=["daily", "weekly"])
def test_a_chatops_merge_whose_window_opens_during_the_verdict_read_spawns_no_merge(
    monkeypatch, panel_authors, opens
):
    now = _clock(monkeypatch, opens - timedelta(minutes=10))
    fake = FakeExec({"pr view": _advancing(now, opens, _pr(MERGEABLE)), "safe-merge.sh": _Proc(0)})
    counts, runner_calls, outcome = _consume(monkeypatch, fake)
    assert counts["errors"] == 1 and _no_merge_spawned(fake, runner_calls)
    assert "quiet window" in outcome["error"]


@pytest.mark.parametrize("head", ["", "0123456", "Z" * 40, HEAD + "0"], ids=lambda h: repr(h))
def test_a_passing_verdict_without_a_full_head_sha_refuses_before_the_spawn(
    client, monkeypatch, head
):
    """The pin is the whole TOCTOU guard: never `--match-head-commit ""`."""
    from sibyl.monitoring import merge_gate

    module, _ = _predicates((True, head[:7], "ok"))
    monkeypatch.setattr(merge_gate, "action_predicates", lambda: module)
    fake = FakeExec({"pr view": _pr(MERGEABLE, head=head), "safe-merge.sh": _Proc(0)})
    monkeypatch.setattr("asyncio.create_subprocess_exec", fake)
    r = client.post("/api/portal/prs/123/merge")
    assert r.status_code == 409 and "not a full sha" in r.json()["detail"], r.text
    assert fake.ran("safe-merge.sh") == []


def test_the_rerun_hold_is_one_lock_across_processes(project_root, monkeypatch):
    """A second process blocks on the hold's fcntl lock while this one holds it, then
    sees this process's claim and is refused: the check and the claim are one step for
    every process, not only for one event loop."""
    import subprocess

    from sibyl.monitoring import action_hold

    monkeypatch.setenv("SIBYL_DATA_DIR", str(project_root / "data"))
    child = (
        "import sys; from sibyl.monitoring import action_hold; print('ready', flush=True); "
        "age, token = action_hold.claim('rerun', 120.0); print('refused' if age is not None "
        "else 'claimed', flush=True)"
    )
    env = {**__import__("os").environ, "PYTHONPATH": str(REPO_ROOT / "src")}
    with action_hold._locked() as directory:
        action_hold._write(directory / "rerun.json", action_hold.clock())
        proc = subprocess.Popen(
            [sys.executable, "-c", child], env=env, stdout=subprocess.PIPE, text=True,
            stdin=subprocess.DEVNULL,
        )  # fmt: skip
        assert proc.stdout is not None
        assert proc.stdout.readline().strip() == "ready"
        import time

        time.sleep(0.5)
        assert proc.poll() is None  # blocked on the lock this process holds
    out, _ = proc.communicate(timeout=30)
    assert out.strip() == "refused" and proc.returncode == 0


def test_control_a_second_process_claims_a_released_hold(project_root, monkeypatch):
    import subprocess

    monkeypatch.setenv("SIBYL_DATA_DIR", str(project_root / "data"))
    child = (
        "from sibyl.monitoring import action_hold; age, token = action_hold.claim('rerun', "
        "120.0); print('refused' if age is not None else 'claimed')"
    )
    env = {**__import__("os").environ, "PYTHONPATH": str(REPO_ROOT / "src")}
    out = subprocess.run(
        [sys.executable, "-c", child], env=env, capture_output=True, text=True,
        stdin=subprocess.DEVNULL, timeout=30, check=True,
    ).stdout  # fmt: skip
    assert out.strip() == "claimed"
    from sibyl.monitoring import action_hold

    age, _ = action_hold.claim("rerun", 120.0)
    assert age is not None  # and this process now sees the child's claim


def test_a_stale_or_garbled_hold_is_expired_not_eternal(project_root, monkeypatch):
    from sibyl.monitoring import action_hold

    monkeypatch.setenv("SIBYL_DATA_DIR", str(project_root / "data"))
    directory = action_hold.holds_dir()
    directory.mkdir(parents=True)
    monkeypatch.setattr(action_hold, "clock", lambda: 1000.0)
    (directory / "rerun.json").write_text('{"since": 5000.0}')  # dated in the future
    assert action_hold.claim("rerun", 120.0) == (None, 1000.0)
    (directory / "rerun.json").write_text("not json")
    assert action_hold.claim("rerun", 120.0) == (None, 1000.0)


@pytest.fixture()
def rbac_client(project_root, monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    monkeypatch.setenv("SIBYL_DASHBOARD_AUTH", "off")
    monkeypatch.setenv("SIBYL_DASHBOARD_ANALYST_KEY", "an-key")
    monkeypatch.setenv("SIBYL_DASHBOARD_ADMIN_KEY", "ad-key")
    monkeypatch.delenv("SIBYL_AUTH_DISABLED", raising=False)
    monkeypatch.setenv("SIBYL_DATA_DIR", str(project_root / "data"))
    monkeypatch.setattr("sibyl.monitoring.portal_routes._try_pg", lambda: None)
    monkeypatch.setattr("sibyl.monitoring.merge_windows.utcnow", lambda: CLEAR)
    from sibyl.monitoring import portal_routes
    from sibyl.monitoring.auth import reload_keys
    from sibyl.monitoring.ops_dashboard import create_app

    reload_keys()
    portal_routes.reset_event_bus()
    portal_routes._reset_halt_rate_limit()
    return TestClient(create_app(project_root))


@pytest.mark.parametrize(
    ("path", "body"),
    [("/api/portal/cicd/run/1819/rerun-failed", None), ("/api/portal/prs/123/merge", None),
     ("/api/portal/clear-killswitch", {"strategy": "economics"})],
    ids=["rerun", "merge", "clear"],
)  # fmt: skip
def test_the_three_buttons_are_admin_only(rbac_client, monkeypatch, panel_authors, path, body):
    """ANALYST gets 403 and reaches no subprocess; the same request as ADMIN is not 403."""
    fake = FakeExec({"run list": _run_list(), "run rerun": _Proc(0), "pr view": _pr(MERGEABLE),
                     "safe-merge.sh": _Proc(0, b"merged")})  # fmt: skip
    monkeypatch.setattr("asyncio.create_subprocess_exec", fake)
    rbac_client.headers["X-API-Key"] = "an-key"
    r = rbac_client.post(path, json=body)
    assert r.status_code == 403, r.text
    assert fake.calls == []
    rbac_client.headers["X-API-Key"] = "ad-key"
    r = rbac_client.post(path, json=body)
    assert r.status_code == 200, r.text


def test_the_merge_button_cools_down_and_a_refusal_spends_none(client, monkeypatch, panel_authors):
    now = [1000.0]
    monkeypatch.setattr("sibyl.monitoring.action_hold.clock", lambda: now[0])
    fake = FakeExec({"pr view": _pr(), "safe-merge.sh": _Proc(0, b"merged")})  # no verdict
    monkeypatch.setattr("asyncio.create_subprocess_exec", fake)
    assert client.post("/api/portal/prs/123/merge").status_code == 409  # refused: spends none
    fake = FakeExec({"pr view": _pr(MERGEABLE), "safe-merge.sh": _Proc(0, b"merged")})
    monkeypatch.setattr("asyncio.create_subprocess_exec", fake)
    assert client.post("/api/portal/prs/123/merge").status_code == 200
    now[0] = 1000.0 + 10.5  # 19.5 s left: Retry-After rounds UP, never early
    r = client.post("/api/portal/prs/124/merge")
    assert r.status_code == 429 and r.headers["Retry-After"] == "20", r.text
    now[0] = 1000.0 + 30.0 - 1e-6
    r = client.post("/api/portal/prs/124/merge")
    assert r.status_code == 429 and r.headers["Retry-After"] == "1", r.text
    assert len(fake.ran("safe-merge.sh")) == 1
    now[0] = 1000.0 + 30.0
    assert client.post("/api/portal/prs/124/merge").status_code == 200


def test_the_predicate_script_imports_its_sibling_only_at_module_top():
    """merge_gate restores sys.path after loading it, which is safe only while no import
    runs later from inside a function: pinned here."""
    import ast

    scripts = REPO_ROOT / "scripts"
    siblings = {p.stem for p in scripts.glob("*.py")}
    tree = ast.parse((scripts / "_claude_action_predicates.py").read_text())
    top = {id(node) for node in tree.body}
    late = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import | ast.ImportFrom) and id(node) not in top:
            names = (
                [a.name for a in node.names]
                if isinstance(node, ast.Import)
                else [node.module or ""]
            )
            late += [n for n in names if n.split(".")[0] in siblings]
    assert late == []
    assert "_claude_hook_common" in siblings  # the sibling it does import, at module top


class _Blocking(_Proc):
    """A started subprocess that never answers; ``started`` is set once it is waited on."""

    def __init__(self, started: asyncio.Event) -> None:
        super().__init__(0)
        self._started = started

    async def communicate(self):
        self._started.set()
        await asyncio.Event().wait()


@pytest.mark.parametrize("stage", ["after-spawn", "before-spawn"])
async def test_a_cancelled_rerun_keeps_the_hold_only_once_spawned(app, monkeypatch, stage):
    """Cancelled while `gh run rerun` runs: it may have submitted, so the hold stays.
    Cancelled during the busy check, before any spawn: nothing was submitted, so the
    hold is released (the control)."""
    import httpx

    started = asyncio.Event()
    if stage == "after-spawn":
        routes = {"run list": _run_list(), "run rerun": _Blocking(started)}
    else:
        routes = {"run list": lambda argv: _Blocking(started), "run rerun": _Proc(0)}
    fake = FakeExec(routes)
    monkeypatch.setattr("asyncio.create_subprocess_exec", fake)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        task = asyncio.create_task(c.post("/api/portal/cicd/run/1819/rerun-failed"))
        await asyncio.wait_for(started.wait(), timeout=10)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    if stage == "after-spawn":
        assert len(fake.ran("run rerun")) == 1 and _hold_since("rerun") is not None
    else:
        assert fake.ran("run rerun") == [] and _hold_since("rerun") is None


def test_a_stale_release_never_drops_a_newer_claim(project_root, monkeypatch):
    from sibyl.monitoring import action_hold

    monkeypatch.setenv("SIBYL_DATA_DIR", str(project_root / "data"))
    now = [1000.0]
    monkeypatch.setattr(action_hold, "clock", lambda: now[0])
    _, first = action_hold.claim("rerun", 120.0)
    now[0] = 1005.0
    renewed = action_hold.renew("rerun")
    action_hold.release("rerun", first)  # the claim it names is gone: a no-op
    assert _hold_since("rerun") == renewed == 1005.0
    action_hold.release("rerun", renewed)  # control: its own claim is released
    assert _hold_since("rerun") is None
