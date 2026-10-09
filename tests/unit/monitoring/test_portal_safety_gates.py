"""PR-S: the dashboard's three irreversible buttons are gated (critic M5, M6; 2026-10-09).

* ``POST /api/portal/clear-killswitch`` refuses every weather book (``check_r3.BOOKS``):
  their kill switch is reset only through #2501's gated path.
* ``POST /api/portal/prs/{n}/merge`` refuses inside a merge quiet window and without an
  allowlisted PANEL-VERDICT for the current head, then merges only through
  ``scripts/safe-merge.sh --match-head-commit <head>``.
* ``POST /api/portal/cicd/run/{id}/rerun-failed`` refuses inside a quiet window and while
  another CI run holds the shared runners.

Each refusal has a must-pass control. ``gh`` and ``safe-merge.sh`` are faked at
``asyncio.create_subprocess_exec``, and the clock at ``merge_windows.utcnow``.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import tomllib
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
# A Wednesday, outside both windows: the endpoint tests' default clock.
CLEAR = datetime(2026, 10, 7, 10, 0, tzinfo=UTC)
HEAD = "0123456789abcdef0123456789abcdef01234567"
OLD_HEAD = "fedcba9876543210fedcba9876543210fedcba98"
EPS = timedelta(microseconds=1)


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
    ],
    ids=["before-open", "at-open", "before-close", "at-close", "saturday"],
)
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
    ],
    ids=[
        "edt-before-open", "edt-at-open", "edt-before-close", "edt-at-close",
        "est-before-open", "est-at-open", "est-before-close", "est-at-close",
        "dst-end-sunday-19:30", "dst-end-sunday-20:00",
        "dst-start-sunday-20:00", "dst-start-before-close", "dst-start-monday-05:00",
        "sunday-afternoon", "monday-05:00-edt",
    ],
)  # fmt: skip
def test_the_weekly_window_is_sun_20_00_to_mon_04_30_new_york_wall_clock(at, expected):
    assert _window(at) == expected


def test_a_window_names_its_bounds_in_utc():
    from sibyl.monitoring.merge_windows import quiet_window_at

    w = quiet_window_at(datetime(2026, 11, 9, 3, 0, tzinfo=UTC))
    assert w is not None
    assert (w.start, w.end) == (
        datetime(2026, 11, 9, 1, 0, tzinfo=UTC),
        datetime(2026, 11, 9, 9, 30, tzinfo=UTC),
    )
    assert "2026-11-09 01:00Z to 2026-11-09 09:30Z" in w.describe()


def test_a_naive_instant_is_refused():
    from sibyl.monitoring.merge_windows import quiet_window_at

    with pytest.raises(ValueError):
        quiet_window_at(datetime(2026, 10, 7, 13, 0))


# ── the fakes ─────────────────────────────────────────────────────────────────────────


class _Proc:
    def __init__(self, rc: int, out: bytes = b"", err: bytes = b"") -> None:
        self.returncode, self._out, self._err = rc, out, err

    async def communicate(self):
        return self._out, self._err

    def kill(self):
        pass

    async def wait(self):
        return self.returncode


class FakeExec:
    """``asyncio.create_subprocess_exec``: answers by argv, records every call."""

    def __init__(self, routes: dict[str, _Proc]) -> None:
        self.routes, self.calls = routes, []

    async def __call__(self, *argv, **kwargs):
        self.calls.append((list(argv), kwargs))
        if argv[0] == "gh":
            key = " ".join(argv[1:3])  # "pr view", "run list", "run rerun"
        else:
            key = Path(argv[0]).name  # "safe-merge.sh"
        if key not in self.routes:
            raise AssertionError(f"unexpected subprocess {argv}")
        return self.routes[key]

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
def client(project_root: Path, monkeypatch: pytest.MonkeyPatch):
    try:
        from fastapi.testclient import TestClient
    except ImportError:
        pytest.skip("fastapi not installed")
    monkeypatch.setenv("SIBYL_DASHBOARD_AUTH", "off")
    monkeypatch.setenv("SIBYL_AUTH_DISABLED", "1")
    monkeypatch.setenv("SIBYL_DATA_DIR", str(project_root / "data"))
    monkeypatch.setattr("sibyl.monitoring.portal_routes._try_pg", lambda: None)
    monkeypatch.setattr("sibyl.monitoring.merge_windows.utcnow", lambda: CLEAR)
    from sibyl.monitoring.auth import reload_keys

    reload_keys()
    from sibyl.monitoring.ops_dashboard import create_app
    from sibyl.monitoring.portal_routes import _reset_halt_rate_limit, reset_event_bus

    reset_event_bus()
    _reset_halt_rate_limit()
    return TestClient(create_app(project_root))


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


@pytest.mark.parametrize("strategy", ["economics", "crypto", "put_write", "funding_harvest",
                                      "test_strat2", "nfl", "equities_252d"])  # fmt: skip
def test_control_non_weather_identifiers_name_no_weather_book(strategy):
    from sibyl.monitoring.strategy_kill_switch import weather_book_for

    assert weather_book_for(strategy) is None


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
    from sibyl.monitoring import portal_routes

    fake = FakeExec({"pr view": _pr(MERGEABLE), "safe-merge.sh": _Proc(0, b"merged")})
    monkeypatch.setattr("asyncio.create_subprocess_exec", fake)
    r = client.post("/api/portal/prs/123/merge")
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True
    ((argv, kwargs),) = [c for c in fake.calls if Path(c[0][0]).name == "safe-merge.sh"]
    assert argv == [str(portal_routes._SAFE_MERGE), "123", "--", "--match-head-commit", HEAD,
                    "--delete-branch"]  # fmt: skip
    assert kwargs["cwd"] == str(REPO_ROOT) and kwargs["env"]["GH_REPO"] == "sibyl-o/sibyl"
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


def test_a_merge_with_no_panel_author_allowlist_is_refused(client, monkeypatch):
    """SIBYL_PANEL_AUTHORS unset: no record can vouch, so nothing merges (fail closed)."""
    monkeypatch.delenv("SIBYL_PANEL_AUTHORS", raising=False)
    fake = FakeExec({"pr view": _pr(MERGEABLE), "safe-merge.sh": _Proc(0)})
    monkeypatch.setattr("asyncio.create_subprocess_exec", fake)
    r = client.post("/api/portal/prs/123/merge")
    assert r.status_code == 409 and "SIBYL_PANEL_AUTHORS is unset" in r.json()["detail"]
    assert fake.ran("safe-merge.sh") == []


def test_a_merge_whose_pr_cannot_be_read_is_refused(client, monkeypatch, panel_authors):
    fake = FakeExec({"pr view": _Proc(1, err=b"HTTP 502"), "safe-merge.sh": _Proc(0)})
    monkeypatch.setattr("asyncio.create_subprocess_exec", fake)
    r = client.post("/api/portal/prs/123/merge")
    assert r.status_code == 409 and "cannot be read (HTTP 502)" in r.json()["detail"]
    assert fake.ran("safe-merge.sh") == []


def test_a_safe_merge_refusal_is_reported_not_merged(client, monkeypatch, panel_authors):
    out = b"safe-merge: blocking checks not green:\n  test (non-domains): failure\n"
    fake = FakeExec({"pr view": _pr(MERGEABLE), "safe-merge.sh": _Proc(1, out)})
    monkeypatch.setattr("asyncio.create_subprocess_exec", fake)
    r = client.post("/api/portal/prs/123/merge")
    assert r.status_code == 200 and r.json()["ok"] is False
    assert "test (non-domains): failure" in r.json()["message"]


def test_the_verdict_is_judged_by_the_merge_predicates_own_module():
    """Loaded by path from scripts/, with sys.path restored after its import."""
    from sibyl.monitoring import portal_routes

    portal_routes._action_predicates_module = None
    before = list(sys.path)
    module = portal_routes._action_predicates()
    assert sys.path == before
    assert Path(module.__file__) == REPO_ROOT / "scripts" / "_claude_action_predicates.py"
    assert module.panel_verdict_for_head.__module__ == module.__name__


# ── rerun-failed: quiet windows, then one CI run at a time ────────────────────────────


def _runs(*statuses: str) -> _Proc:
    rows = [{"databaseId": 900 + i, "status": s, "workflowName": "ci", "headBranch": "b"}
            for i, s in enumerate(statuses)]  # fmt: skip
    return _Proc(0, json.dumps(rows).encode())


def test_control_a_rerun_with_ci_idle_is_queued(client, monkeypatch):
    fake = FakeExec({"run list": _runs("completed", "completed"), "run rerun": _Proc(0)})
    monkeypatch.setattr("asyncio.create_subprocess_exec", fake)
    r = client.post("/api/portal/cicd/run/1819/rerun-failed")
    assert r.status_code == 200 and r.json()["ok"] is True
    assert fake.ran("run rerun") == [["gh", "run", "rerun", "1819", "--repo", "sibyl-o/sibyl",
                                      "--failed"]]  # fmt: skip


@pytest.mark.parametrize(
    "when",
    [datetime(2026, 10, 7, 12, 30, tzinfo=UTC), datetime(2026, 10, 12, 0, 0, tzinfo=UTC)],
    ids=["daily-open", "weekly-open"],
)
def test_a_rerun_inside_a_quiet_window_is_refused_before_anything_runs(client, monkeypatch, when):
    fake = FakeExec({"run list": _runs(), "run rerun": _Proc(0)})
    monkeypatch.setattr("asyncio.create_subprocess_exec", fake)
    _at(monkeypatch, when)
    r = client.post("/api/portal/cicd/run/1819/rerun-failed")
    assert r.status_code == 409 and "quiet window" in r.json()["detail"]
    assert fake.calls == []


@pytest.mark.parametrize("busy", ["in_progress", "queued", "waiting", "pending", "requested"])
def test_a_rerun_while_another_run_holds_the_runners_is_refused(client, monkeypatch, busy):
    fake = FakeExec({"run list": _runs("completed", busy), "run rerun": _Proc(0)})
    monkeypatch.setattr("asyncio.create_subprocess_exec", fake)
    r = client.post("/api/portal/cicd/run/1819/rerun-failed")
    assert r.status_code == 409 and f"ci #901 ({busy}, b)" in r.json()["detail"]
    assert fake.ran("run rerun") == []


def test_a_rerun_whose_run_list_cannot_be_read_is_refused(client, monkeypatch):
    fake = FakeExec({"run list": _Proc(0, b"not json"), "run rerun": _Proc(0)})
    monkeypatch.setattr("asyncio.create_subprocess_exec", fake)
    r = client.post("/api/portal/cicd/run/1819/rerun-failed")
    assert r.status_code == 409 and "cannot be told (gh returned non-JSON)" in r.json()["detail"]
    assert fake.ran("run rerun") == []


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
