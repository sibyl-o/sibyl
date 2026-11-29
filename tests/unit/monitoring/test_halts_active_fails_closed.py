"""/api/portal/halts/active fails closed (#2582). Adopted from sibyl-e2's red-first probe
(the #2555 INC rebase semantic check, 2026-10-17) and extended.

Measured at the INC head feb574e39 (main ff61cb280 underneath, the same _collect_active_halts):

    every book unreadable (R1 rows, latch unknown) -> 200, count 0, no error   (FAILS OPEN)
    a killed dx checkpoint (BROKER_PAPER)          -> 200, count 0              (FAILS OPEN)
    an unreadable book whose own latch is tripped  -> count 1, the halt listed  (control)
    a readable tripped weather_v2                  -> count 1, the halt listed  (control)

The two FAIL-OPEN arms below assert the fixed behaviour, so they are RED at main today. The
controls are GREEN today and must stay green (must-survive). The helpers mirror
tests/unit/monitoring/test_v1_release_clock.py (TM1, #2554): the reader's real per-book
path, with `_read_book_state` patched to raise, never a hand-made row.

The extension (#2582): the allowlist arms (a non-list result, a non-dict row, an unnamed row,
a non-bool flag), the gmk 2026-10-17 shape as a must-survive (five READABLE books with latch
None are no halt and keep the set available), the three exception fallbacks, and every page
that renders the response, driven through its own JS (node; skips without it).
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from ._book_registry import required_rows, seed_registry

REPO = Path(__file__).resolve().parents[3]
STATIC = REPO / "src/sibyl/monitoring/static/portal"


def _ks_block(*, peak: int, current: int) -> dict[str, Any]:
    from sibyl.risk.kill_switch import KillSwitch, KillSwitchConfig

    ks = KillSwitch(100_000, KillSwitchConfig(max_drawdown_pct=0.15), domain="weather")
    ks.update_equity(peak)
    ks.update_equity(current)
    return ks.snapshot_state()


def _book(root: Path, rel: str, block: dict[str, Any] | None) -> None:
    body: dict[str, Any] = {"initial_equity_cents": 100_000, "cash_cents": 100_000}
    if block is not None:
        body["kill_switch"] = block
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(body))


def _dx_checkpoint(root: Path, *, killed: bool) -> None:
    """The OCaml writer's checkpoint keys as gmk's data/dx_paper_alpaca_checkpoint.json
    carried them (read-only, 2026-10-09T22:26Z), at B1's path."""
    ks: dict[str, Any] = {
        "killed": killed,
        "reason": "max_drawdown" if killed else None,
        "peak_equity_cents": 9_781_474,
        "current_equity_cents": 9_100_000 if killed else 9_781_474,
        "day_start_equity_cents": 9_781_474,
        "current_day": "2026-10-09@NYSE_SESSION",
        "consecutive_errors": 0,
        "events": [],
    }
    body = {
        "available_cents": 9_000_000,
        "cycle_count": 120,
        "kill_switch_state": ks,
        "positions": [],
        "saved_at": "2026-10-09T22:26:03Z",
        "total_equity_cents": 9_781_474,
        "total_orders": 3,
    }
    path = root / "data" / "dx_paper_alpaca_checkpoint.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(body))


def _unreadable(monkeypatch: pytest.MonkeyPatch, *keys: str) -> None:
    """The reader's own per-book read raises for ``keys`` (every book when empty)."""
    from sibyl.monitoring.ops_dashboard import DashboardDataReader

    real = DashboardDataReader._read_book_state

    def read(self: Any, book: Any, **kw: Any) -> Any:
        if not keys or book.key in keys:
            raise OSError("checkpoint unreadable")
        return real(self, book, **kw)

    monkeypatch.setattr(DashboardDataReader, "_read_book_state", read)


@pytest.fixture()
def project_root(tmp_path: Path) -> Path:
    """A healthy fleet: every registered book's checkpoint, armed (#2583: halts/active
    reads a required book with no checkpoint as unread, so an empty ``data/`` is no longer
    one). Each test then writes, breaks or patches the books it is about."""
    (tmp_path / "data").mkdir()
    seed_registry(tmp_path)
    return tmp_path


@pytest.fixture()
def client(project_root: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    try:
        from fastapi.testclient import TestClient
    except ImportError:
        pytest.skip("fastapi not installed")
    monkeypatch.setenv("SIBYL_DASHBOARD_AUTH", "off")
    monkeypatch.setenv("SIBYL_AUTH_DISABLED", "1")
    monkeypatch.setattr("sibyl.monitoring.portal_routes._try_pg", lambda: None)
    from sibyl.monitoring import decision_support as ds
    from sibyl.monitoring.auth import reload_keys
    from sibyl.monitoring.ops_dashboard import create_app
    from sibyl.monitoring.portal_routes import reset_event_bus

    # No PG trips and no portal halt files: the book checkpoints are the only halt source.
    monkeypatch.setattr(ds, "_fetch_latest_trips_from_pg", lambda d: {})
    monkeypatch.setattr(ds, "_halt_dir", lambda: Path("/nonexistent-halts"))
    reload_keys()
    reset_event_bus()
    return TestClient(create_app(project_root))


def _halts(client: Any) -> dict[str, Any]:
    res = client.get("/api/portal/halts/active")
    assert res.status_code == 200, res.text
    body: dict[str, Any] = res.json()
    return body


# ── the two fail-open arms: RED at main ff61cb280 ───────────────────────────


def test_every_book_unreadable_is_unavailable_never_no_halts(client, project_root, monkeypatch):
    """R1: a book whose read raises is its own state_unreadable row (latch unknown). Today
    the halt set answers count 0 with no error, so the Live hero can say TRADING CLEAN."""
    _unreadable(monkeypatch)
    body = _halts(client)
    assert body.get("available") is False and body.get("count") is None
    assert body.get("error")  # names the unread books


def test_one_unreadable_book_beside_readable_ones_is_unavailable(client, project_root, monkeypatch):
    """The mixed case: weather_v2 reads (armed); the ensemble's read raises with an armed
    file on disk, so its own latch reads False. Still not a read of every book."""
    _book(
        project_root, "data/paper_state_weather_v2.json", _ks_block(peak=101_000, current=100_500)
    )
    _book(
        project_root,
        "data/paper_weather_ensemble_state.json",
        _ks_block(peak=101_000, current=100_500),
    )
    _unreadable(monkeypatch, "weather_ensemble")
    body = _halts(client)
    assert body.get("available") is False and "weather_ensemble" in str(body.get("error"))


def test_a_killed_dx_checkpoint_is_a_halt(client, project_root):
    """B1: dx is a BROKER_PAPER book and read_paper_states() defaults to PAPER only, so
    today its killed checkpoint is invisible (count 0)."""
    _dx_checkpoint(project_root, killed=True)
    body = _halts(client)
    assert body["count"] == 1 and len(body["halts"]) == 1


# ── must-survive controls: GREEN today, must stay green ─────────────────────


def test_an_unreadable_book_whose_own_latch_is_tripped_is_still_listed(
    client, project_root, monkeypatch
):
    _book(
        project_root, "data/paper_state_weather_v2.json", _ks_block(peak=120_000, current=101_000)
    )
    _unreadable(monkeypatch, "weather_v2")
    body = _halts(client)
    assert body["count"] == 1
    assert [(h["strategy"], h["halt_type"]) for h in body["halts"]] == [("Weather v2", "auto")]


def test_a_readable_tripped_book_is_listed(client, project_root):
    _book(
        project_root, "data/paper_state_weather_v2.json", _ks_block(peak=120_000, current=101_000)
    )
    body = _halts(client)
    assert body["count"] == 1
    assert [(h["strategy"], h["halt_type"]) for h in body["halts"]] == [("Weather v2", "auto")]


def test_an_armed_dx_checkpoint_is_no_halt(client, project_root):
    _dx_checkpoint(project_root, killed=False)
    body = _halts(client)
    assert body["count"] == 0 and body.get("available") is not False


def test_readable_armed_books_are_no_halts_and_available(client, project_root):
    _book(
        project_root, "data/paper_state_weather_v2.json", _ks_block(peak=101_000, current=100_500)
    )
    body = _halts(client)
    assert body["count"] == 0 and body.get("available") is not False


# ── #2582 extension: the measured shape, both directions ───────────────────


def test_a_fully_measured_state_keeps_its_shape(client, project_root):
    """The fully read payload is exactly {halts, count, available: True}."""
    _book(
        project_root, "data/paper_state_weather_v2.json", _ks_block(peak=101_000, current=100_500)
    )
    assert _halts(client) == {"halts": [], "count": 0, "available": True}


def test_readable_books_with_no_persisted_latch_are_no_halt_through_the_reader(
    client, project_root
):
    """Real reader path: VRP and Econ MM (latch ``none``) and the copy trader (latch
    ``unpersisted``) read with ``kill_switch_latch`` None. That is their normal state on
    gmk; it is no halt and never makes the halt set unread (must-survive)."""
    for rel in (
        "data/paper_vrp_state.json",
        "data/paper_mm_economics_state.json",
        "data/paper_copy_trader_state.json",
    ):
        _book(project_root, rel, None)
    _book(project_root, "data/paper_futures_state.json", _ks_block(peak=120_000, current=101_000))
    from sibyl.monitoring.books import BROKER_PAPER, PAPER
    from sibyl.monitoring.ops_dashboard import DashboardDataReader

    rows = DashboardDataReader(project_root).read_paper_states(venues=(PAPER, BROKER_PAPER))
    latches = {r["book"]: r["kill_switch_latch"] for r in rows}
    assert {k: latches[k] for k in ("vrp", "mm_economics", "copy_trader")} == dict.fromkeys(
        ("vrp", "mm_economics", "copy_trader")
    )
    assert not any(r.get("state_unreadable") for r in rows)
    body = _halts(client)
    assert body["available"] is True and body["count"] == 1
    assert [h["strategy"] for h in body["halts"]] == ["Futures"]


# ── the helper over hand-built rows: the reader's own field shapes ──────────

# gmk, read_paper_states(venues=(paper, broker_paper)), measured 2026-10-17 ~16:08Z
# (orchestrator's read): 19 rows, none unreadable.
_GMK_2026_10_17 = {
    "nhl": True,
    **dict.fromkeys(
        (
            "economics",
            "futures",
            "futures_commodity",
            "mlb",
            "weather_v2",
            "weather_ensemble",
            "equities_30d",
            "equities_60d",
            "equities_90d",
            "equities_120d",
            "equities_250d",
            "equities_v8c",
            "dx",
        ),
        False,
    ),
    **dict.fromkeys(("mm_economics", "vrp", "copy_trader", "equities", "equities_252d"), None),
}
#: The census's shape on today's registry: mlb and nhl retired on 2026-11-28, so the
#: reader no longer emits them, and NHL's one halt is carried by futures (a tracker book).
_RETIRED_SINCE = ("mlb", "nhl")
_GMK_SHAPE = {
    **{k: v for k, v in _GMK_2026_10_17.items() if k not in _RETIRED_SINCE},
    "futures": True,
}


def _row(key: str, latch: bool | None, **over: Any) -> dict[str, Any]:
    from sibyl.monitoring.books import BOOKS

    book = next(b for b in BOOKS if b.key == key)
    row: dict[str, Any] = {
        "version": book.key,
        "book": book.key,
        "domain": book.domain,
        "label": book.label,
        "venue": book.venue,
        "state_age_s": 12.0,
        "kill_switch_latch": latch,
        "kill_switch_active": latch is True,
        "daily_loss_cutout": False,
    }
    row.update(over)
    return row


class _Reader:
    """Returns ``rows``; a list gets a clean row first for every book that requires a
    checkpoint and has none in it (#2583: a required book with no row is unread), so only
    the rows a test sets are judged."""

    def __init__(self, rows: Any) -> None:
        if type(rows) is list:
            have = {r.get("book") for r in rows if type(r) is dict}
            rows = [*required_rows(but=tuple(k for k in have if isinstance(k, str))), *rows]
        self.rows = rows
        self.venues: tuple[str, ...] | None = None
        self.missing: bool | None = None

    def read_paper_states(
        self, *, venues: tuple[str, ...] = ("paper",), missing: bool = False
    ) -> Any:
        self.venues, self.missing = venues, missing
        return self.rows


@pytest.fixture()
def collect(monkeypatch: pytest.MonkeyPatch) -> Any:
    from sibyl.monitoring import decision_support as ds
    from sibyl.monitoring.portal_routes import _collect_active_halts

    monkeypatch.setattr(ds, "_fetch_latest_trips_from_pg", lambda d: {})
    monkeypatch.setattr(ds, "_halt_dir", lambda: Path("/nonexistent-halts"))

    def run(rows: Any) -> tuple[dict[str, Any], _Reader]:
        reader = _Reader(rows)
        return _collect_active_halts(reader), reader  # type: ignore[arg-type]

    return run


def test_gmk_2026_10_17_shape_is_available_with_exactly_one_halt(collect):
    """Must-survive: the gmk state of 2026-10-17 (19 rows, NHL the one halt), on today's
    registry (17 rows, futures the one halt). Five READABLE books carry latch None;
    treating that as unread would blank the halts surface on gmk permanently."""
    rows = [_row(k, v) for k, v in _GMK_SHAPE.items()]
    assert len(_GMK_2026_10_17) == 19 and len(rows) == 17
    body, reader = collect(rows)
    assert body["available"] is True and body["count"] == 1
    assert [h["strategy"] for h in body["halts"]] == ["Futures"]


def test_both_venues_are_read(collect):
    from sibyl.monitoring.books import BROKER_PAPER, PAPER

    _, reader = collect([])
    assert reader.venues == (PAPER, BROKER_PAPER)
    assert reader.missing is True  # #2583: a missing required checkpoint is a row


def test_an_unreadable_book_is_named_and_count_is_none(collect):
    rows = [_row(k, v) for k, v in _GMK_SHAPE.items() if k != "vrp"]
    rows.append(_row("vrp", None, state_unreadable="state unreadable (OSError)"))
    body, _ = collect(rows)
    assert body["available"] is False and body["count"] is None
    assert body["unread_books"] == ["vrp"] and "vrp" in body["error"]
    # the known halt is still listed
    assert [h["strategy"] for h in body["halts"]] == ["Futures"]


def test_an_unreadable_book_with_an_armed_latch_is_still_unread(collect):
    body, _ = collect([_row("weather_v2", False, state_unreadable="state unreadable (OSError)")])
    assert body["available"] is False and body["unread_books"] == ["weather_v2"]


def test_an_unreadable_tripped_book_is_a_halt_and_available(collect):
    body, _ = collect([_row("weather_v2", True, state_unreadable="state unreadable (OSError)")])
    assert body == {
        "halts": body["halts"],
        "count": 1,
        "available": True,
    }
    assert [h["strategy"] for h in body["halts"]] == ["Weather v2"]


@pytest.mark.parametrize(
    "rows",
    [
        None,
        {"futures": _row("futures", False)},
        (_row("futures", False),),
        "rows",
    ],
    ids=["None", "dict", "tuple", "str"],
)
def test_a_result_that_is_not_a_list_is_unread(collect, rows):
    body, _ = collect(rows)
    assert body["available"] is False and body["count"] is None and body["error"]


@pytest.mark.parametrize(
    ("bad", "name"),
    [
        ("a row", "<str row>"),
        (None, "<NoneType row>"),
        (["nhl"], "<list row>"),
    ],
    ids=["str", "None", "list"],
)
def test_a_row_that_is_not_a_dict_is_unread(collect, bad, name):
    body, _ = collect([_row("economics", False), bad])
    assert body["available"] is False and body["unread_books"] == [name]


def test_a_dict_subclass_row_is_unread(collect):
    class _D(dict):  # type: ignore[type-arg]
        pass

    body, _ = collect([_D(_row("economics", False))])
    assert body["available"] is False and body["unread_books"] == ["<_D row>"]


@pytest.mark.parametrize(
    "over",
    [
        {"book": ""},
        {"book": None},
        {"kill_switch_active": "false"},
        {"kill_switch_active": 0},
        {"kill_switch_active": None},
        {"kill_switch_latch": "false"},
        {"kill_switch_latch": 0},
        {"state_missing": "checkpoint file absent (data/paper_economics_state.json)"},
        {"state_missing": ""},
        {"state_missing": None},
        {"state_unreadable": ""},
        {"state_unreadable": None},
    ],
    ids=[
        "book-empty",
        "book-None",
        "active-str",
        "active-0",
        "active-None",
        "latch-str",
        "latch-0",
        "state-missing",  # #2583
        # #2607 F3: the clean side is key absence; a present falsy value is not clean.
        "state-missing-empty",
        "state-missing-none",
        "state-unreadable-empty",
        "state-unreadable-none",
    ],
)
def test_a_malformed_row_is_unread(collect, over):
    body, _ = collect([_row("economics", False, **over)])
    assert body["available"] is False and body["count"] is None


@pytest.mark.parametrize("missing", ["kill_switch_active", "kill_switch_latch", "book"])
def test_a_row_missing_a_field_is_unread(collect, missing):
    row = _row("economics", False)
    del row[missing]
    body, _ = collect([row])
    assert body["available"] is False


def test_a_readable_latch_none_row_is_no_halt(collect):
    """One readable latch-None row alone: available, count 0 (must-survive)."""
    assert collect([_row("vrp", None)])[0] == {"halts": [], "count": 0, "available": True}


# ── the exception fallbacks: unread, never count 0 ──────────────────────────


def _boom(_reader: Any) -> Any:
    raise RuntimeError("halts exploded")


def test_the_route_fallback_is_unread(client, monkeypatch):
    monkeypatch.setattr("sibyl.monitoring.portal_routes._collect_active_halts", _boom)
    body = _halts(client)
    assert body["available"] is False and body["count"] is None and body["error"]


def test_the_live_composite_fallback_is_unread(client, monkeypatch):
    monkeypatch.setattr("sibyl.monitoring.portal_routes._collect_active_halts", _boom)
    res = client.get("/api/portal/live")
    assert res.status_code == 200, res.text
    sec = res.json()["halts_active"]
    assert sec["available"] is False and sec["count"] is None and sec["error"]


def test_the_tomorrow_composite_fallback_is_unread(client, monkeypatch):
    monkeypatch.setattr("sibyl.monitoring.portal_routes._collect_active_halts", _boom)
    res = client.get("/api/portal/tomorrow")
    assert res.status_code == 200, res.text
    sec = res.json()["halts"]
    assert sec["available"] is False and sec["count"] is None and sec["error"]


# ── consumers, driven through their own JS (node) ───────────────────────────

_UNREAD = {
    "halts": [],
    "count": None,
    "available": False,
    "unread_books": ["vrp"],
    "error": "halt state not read for book(s): vrp",
}
_UNREAD_WITH_HALT = {**_UNREAD, "halts": [{"strategy": "NHL", "halt_type": "auto"}]}
_CLEAN = {"halts": [], "count": 0, "available": True}
_ONE = {"halts": [{"strategy": "NHL", "halt_type": "auto"}], "count": 1, "available": True}
# The pre-#2582 composite fallback shape (a stale server): an error beside count 0.
_LEGACY_ERR = {"halts": [], "count": 0, "error": "internal error (id=1)"}
# ``available`` false is authoritative on its own, whatever else the payload carries.
_FLAG_ONLY = {"halts": [], "count": 0, "available": False}


def _node() -> str:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    return node


def _block(src: str, head: str) -> str:
    """The brace-balanced block that starts at ``head`` (a function or method header)."""
    assert src.count(head) == 1, head
    start = src.index(head)
    i = src.index(") {", start) + 2  # the body, past any destructured parameter
    depth = 0
    for j in range(i, len(src)):
        if src[j] == "{":
            depth += 1
        elif src[j] == "}":
            depth -= 1
            if depth == 0:
                return src[start : j + 1]
    raise AssertionError(f"unbalanced block at {head}")


_DOM = """
const mk = (id) => ({ id, kids: [], firstChild: null, title: "", textContent: "", style: {},
  classList: { s: new Set(), add(c) { this.s.add(c); }, remove(c) { this.s.delete(c); },
    toggle(c, on) { on ? this.s.add(c) : this.s.delete(c); } },
  replaceChildren(...c) { this.kids = c; this.firstChild = c[0] || null; },
  appendChild(c) { this.kids.push(c); this.firstChild = this.kids[0]; return c; },
  querySelectorAll() { return []; } });
const mounts = {};
const document = { getElementById: (id) => (mounts[id] = mounts[id] || mk(id)),
  createTextNode: (t) => ({ text: String(t), kids: [] }) };
const el = (tag, o, kids) => { const n = mk(tag); n.text = o && o.text != null ? String(o.text) : "";
  n.style = (o && o.style) || ""; n.dataset = {}; n.kids = kids || []; return n; };
const textOf = (n) => !n ? "" : [n.text || "", n.textContent || "", ...(n.kids || []).map(textOf)].join(" ");
"""


def _run(node: str, script: str, cases: list[Any]) -> list[Any]:
    done = subprocess.run(
        [node, "-e", script, json.dumps(cases)], capture_output=True, text=True, check=False
    )
    assert done.returncode == 0, done.stderr[-2000:]
    return list(json.loads(done.stdout))


# The incidents table read clean (no open incidents), so only the halt set decides.
_INC_CLEAN = {"incidents": [], "n_open": 0, "by_severity": {"critical": 0}}


def _live(cases: list[Any]) -> list[dict[str, str]]:
    """The Live page's own renderSystemHealth + renderHero + heroVerdict (#2555's fail-closed
    shape), with gates clean, no failed units and a clean incidents read: the hero verdict
    and the health mount's text per payload."""
    node = _node()
    page = (STATIC / "pages/live.html").read_text()
    src = "\n".join(
        _block(page, h)
        for h in (
            "function heroVerdict(",
            "function renderHero(",
            "function renderSystemHealth(",
        )
    )
    script = (
        _DOM + "const App = { renderLoading(){}, renderEmpty(m, t) { m.kids = [{ text: t }]; },"
        " renderError(m, t) { m.kids = [{ text: 'ERR ' + t }]; }, fmtUSDDelta: String, fmtUSD: String };"
        "const fmtUSDc = String, fmtAge = String, sparkline = () => ({ kids: [] }), W = {};"
        f"\n{src}\n"
        "const inc = " + json.dumps(_INC_CLEAN) + ";"
        "const out = JSON.parse(process.argv[1]).map((resp) => {"
        " for (const k of Object.keys(mounts)) delete mounts[k];"
        " _verdict = { halts: null, haltsError: null, tripped: 0, filtering: 0, services: null,"
        " incidents: null };"
        " renderSystemHealth({ haltsResp: resp, unitsResp: { units: [] }, incResp: inc });"
        " return { hero: textOf(mounts['live-hero']), health: textOf(mounts['live-health-mount']) }; });"
        "console.log(JSON.stringify(out));"
    )
    return _run(node, "let _verdict;" + script, cases)


def test_live_hero_never_says_clean_for_an_unread_halt_set():
    cutout = {"halts": [{"strategy": "Copy trader", "halt_type": "cutout"}], "count": 1}
    unread, unread_halt, clean, one, failed, legacy, flag, unread_cutout, cutout_only = _live(
        [
            _UNREAD,
            _UNREAD_WITH_HALT,
            _CLEAN,
            _ONE,
            {"halts": [], "available": False, "error": "x"},
            _LEGACY_ERR,
            _FLAG_ONLY,
            {**_UNREAD, "halts": cutout["halts"]},
            {**cutout, "available": True},
        ]
    )
    # a cutout beside an unread rest still says the rest was not read
    assert "HALTED (CUTOUT)" in unread_cutout["hero"]
    assert "halts unreadable" in unread_cutout["hero"]
    assert "HALTED (CUTOUT)" in cutout_only["hero"]  # must-survive
    assert "unreadable" not in cutout_only["hero"]
    for got in (unread, failed, legacy, flag):
        assert "halts unreadable" in got["hero"] and "TRADING CLEAN" not in got["hero"], got
        assert "all clear" not in got["health"], got
    # the unread books are named (the route's error carries them)
    assert "vrp" in unread["health"]
    # a known halt beside an unread rest: a breach that still says the rest was not read
    assert "BREACH" in unread_halt["hero"] and "halts unreadable" in unread_halt["hero"]
    # must-survive: a measured clean set is still clean; a measured halt is still a breach
    assert "TRADING CLEAN" in clean["hero"] and "all clear" in clean["health"]
    assert "BREACH" in one["hero"] and "unreadable" not in one["hero"]


def test_live_fetch_failure_is_unread_never_no_halts():
    page = (STATIC / "pages/live.html").read_text()
    load = _block(page, "async function loadSystemHealth(")
    assert ".catch(() => ({ halts: [] }))" not in load
    # the halts read's own onError carries the error (an unread set, never a bare [])
    (line,) = [ln for ln in load.splitlines() if '"/api/portal/halts/active"' in ln]
    assert line.rstrip().endswith("(e) => ({ halts: [], error: why(e) })),"), line


def test_tomorrow_hero_never_says_unblocked_for_an_unread_halt_set():
    node = _node()
    page = (STATIC / "pages/tomorrow.html").read_text()
    src = _block(page, "function renderHero(")
    script = (
        _DOM + "const fmtDur = String;"
        f"\n{src}\n"
        "const out = JSON.parse(process.argv[1]).map((h) => {"
        " for (const k of Object.keys(mounts)) delete mounts[k];"
        " renderHero({ halts: h }, " + json.dumps(_INC_CLEAN) + ");"
        " return textOf(mounts['tmw-hero-verdict']) + ' | ' + mounts['tmw-hero-sub'].textContent; });"
        "console.log(JSON.stringify(out));"
    )
    unread, unread_halt, composite_err, clean, one, missing, legacy, no_count, flag = _run(
        node,
        script,
        [
            _UNREAD,
            _UNREAD_WITH_HALT,
            {"halts": [], "count": None, "available": False, "error": "internal error (id=1)"},
            _CLEAN,
            _ONE,
            None,
            _LEGACY_ERR,
            {"halts": []},
            _FLAG_ONLY,
        ],
    )
    for got in (unread, composite_err, missing, legacy, no_count, flag):
        assert "halts unreadable" in got and "unblocked" not in got, got
    # an unread set's known halt still counts (blocked), and says the rest was not read
    assert "1 halt active" in unread_halt and "could not be read" in unread_halt
    assert "unblocked" in clean  # must-survive
    assert "1 halt active" in one and "could not be read" not in one


def test_pulse_ops_never_shows_a_cyan_zero_for_an_unread_halt_set():
    node = _node()
    page = (STATIC / "pages/pulse.html").read_text()
    src = _block(page, "function renderOps(")
    script = (
        _DOM + f"\n{src}\n"
        "const out = JSON.parse(process.argv[1]).map((h) => {"
        " for (const k of Object.keys(mounts)) delete mounts[k];"
        " renderOps(h, { units: [] }, { sources: [] }, null);"
        " const cell = mounts['pu-ops'].kids[0];"
        " return [cell.kids[0].text, cell.kids[0].style, cell.kids[1].text]; });"
        "console.log(JSON.stringify(out));"
    )
    unread, unread_halt, clean, fetch_failed, legacy, flag = _run(
        node, script, [_UNREAD, _UNREAD_WITH_HALT, _CLEAN, None, _LEGACY_ERR, _FLAG_ONLY]
    )
    assert legacy[0] == "?" and flag[0] == "?"
    assert unread[0] == "?" and "#E8A33D" in unread[1] and "unread" in unread[2]
    assert unread_halt[0] == "1+?" and "#E5534B" in unread_halt[1]
    assert fetch_failed[0] == "?" and "#3DD9C6" not in fetch_failed[1]
    assert clean == ["0", "color:#3DD9C6", "halts"]  # must-survive


def test_topbar_halt_cell_never_says_no_halts_for_an_unread_halt_set():
    node = _node()
    js = (STATIC / "js/portal.js").read_text()
    src = (
        _block(js, "    topbarHaltArgs(haltsData) {")
        + ",\n"
        + _block(js, "    renderTopbarHalt(halts, unread = null) {")
    )
    script = (
        _DOM + "const obj = {\n" + src + "\n};"
        "const out = JSON.parse(process.argv[1]).map((h) => {"
        " for (const k of Object.keys(mounts)) delete mounts[k];"
        " obj.renderTopbarHalt(...obj.topbarHaltArgs(h));"
        " return [mounts['topbar-halt'].textContent, mounts['topbar-halt-cell'].title]; });"
        "console.log(JSON.stringify(out));"
    )
    unread, unread_halt, clean, one, failed, legacy, flag = _run(
        node, script, [_UNREAD, _UNREAD_WITH_HALT, _CLEAN, _ONE, None, _LEGACY_ERR, _FLAG_ONLY]
    )
    assert legacy[0] == "⚠ ?" and flag[0] == "⚠ ?"
    assert unread[0] == "⚠ ?" and "vrp" in unread[1]
    assert unread_halt[0] == "⏹ 1" and "vrp" in unread_halt[1]
    assert failed[0] == "⚠ ?"
    assert clean == ["—", "No active halts"]  # must-survive
    assert one[0] == "⏹ 1" and "not read" not in one[1]


# ── fold-1 S5: the poll's own call site, executed (refreshTopbar) ───────────


def test_the_topbar_poll_runs_the_body_through_topbar_halt_args():
    """The real refreshTopbar, its fetches stubbed per URL: the halts/active body reaches
    the cell through topbarHaltArgs. Reverting the call site to the pre-#2582
    ``renderTopbarHalt(haltsData.halts)`` paints an unread set "—"."""
    node = _node()
    js = (STATIC / "js/portal.js").read_text()
    src = ",\n".join(
        _block(js, h)
        for h in (
            "    async refreshTopbar() {",
            "    topbarHaltArgs(haltsData) {",
            "    renderTopbarHalt(halts, unread = null) {",
        )
    )
    script = (
        _DOM + "document.visibilityState = 'visible';"
        "const obj = {\n" + src + ",\n"
        " renderTopbarMoney() {}, renderTopbarItem() {}, computeDayPnlCents() { return 0; },"
        " markLatency() {},"
        " fetchJSON(url) { return url === '/api/portal/halts/active'"
        "   ? (this.halts === undefined ? Promise.reject(new Error('down')) : Promise.resolve(this.halts))"
        "   : Promise.resolve(url.startsWith('/api/portal/portfolio/nav')"
        "     ? { total_nav_cents: 1, day_pnl_cents: 0 } : { items: [] }); } };"
        "(async () => { const out = []; for (const h of JSON.parse(process.argv[1])) {"
        " for (const k of Object.keys(mounts)) delete mounts[k];"
        " obj.halts = h === 'REJECT' ? undefined : h; await obj.refreshTopbar();"
        " out.push([mounts['topbar-halt'].textContent, mounts['topbar-halt-cell'].title]); }"
        " console.log(JSON.stringify(out)); })();"
    )
    unread, unread_halt, legacy, rejected, clean, one = _run(
        node, script, [_UNREAD, _UNREAD_WITH_HALT, _LEGACY_ERR, "REJECT", _CLEAN, _ONE]
    )
    assert unread[0] == "⚠ ?" and "vrp" in unread[1]
    assert unread_halt[0] == "⏹ 1" and "vrp" in unread_halt[1]
    assert legacy[0] == "⚠ ?" and rejected[0] == "⚠ ?"
    assert clean == ["—", "No active halts"]  # must-survive
    assert one[0] == "⏹ 1"


# ── fold-1 F1: the topbar WS push carries halts/active's judgement ──────────


@pytest.fixture()
def push_snapshot(monkeypatch: pytest.MonkeyPatch) -> Any:
    """``_compute_topbar_snapshot`` over the REAL reader at ``root`` (NAV and worklist
    caches stubbed; no portal halt files, no PG trips)."""
    from unittest.mock import MagicMock

    import sibyl.monitoring.portal_routes as pr
    from sibyl.monitoring import decision_support as ds
    from sibyl.monitoring.ops_dashboard import DashboardDataReader, _compute_topbar_snapshot

    monkeypatch.setattr(ds, "_fetch_latest_trips_from_pg", lambda d: {})
    monkeypatch.setattr(ds, "_halt_dir", lambda: Path("/nonexistent-halts"))
    nav = MagicMock()
    nav.get.return_value = {"total_nav_cents": 0, "day_pnl_cents": 0}
    wl = MagicMock()
    wl.get.return_value = {"n_items": 0, "items": []}
    monkeypatch.setattr(pr, "_NAV_CACHE", nav)
    monkeypatch.setattr(pr, "_WORKLIST_CACHE", wl)

    def run(root: Path) -> dict[str, Any]:
        snap = _compute_topbar_snapshot(DashboardDataReader(root))
        assert snap is not None
        return dict(snap)

    return run


def test_the_topbar_push_never_counts_an_unread_halt_set_as_zero(
    project_root, monkeypatch, push_snapshot
):
    """Every book's read raises: /halts/active says unavailable, and so must the push. The
    pre-fold push (read_risk_state's PAPER rows, unjudged) counted it 0."""
    _book(project_root, "data/paper_vrp_state.json", None)
    _unreadable(monkeypatch)
    snap = push_snapshot(project_root)
    assert snap["halt_count"] is None
    assert "vrp" in snap["halt_unread_books"] and snap["halts_known"] == 0


def test_the_topbar_push_counts_a_killed_dx_checkpoint(project_root, push_snapshot):
    """B1's dx book is broker-paper: invisible to read_risk_state's PAPER-only read."""
    _dx_checkpoint(project_root, killed=True)
    snap = push_snapshot(project_root)
    assert (snap["halt_count"], snap["halts_known"], snap["halt_unread_books"]) == (1, 1, [])


def test_the_topbar_push_counts_the_copy_trader_cutout(project_root, push_snapshot):
    _copy_trader(project_root, cutout=True)
    snap = push_snapshot(project_root)
    assert (snap["halt_count"], snap["halts_known"]) == (1, 1)


def test_the_topbar_push_keeps_a_measured_state(project_root, push_snapshot):
    """Must-survive: NHL tripped beside readable latch-None books (the gmk shape) is 1, and
    armed books are a measured 0 (the poll may paint that; the push never does)."""
    _book(project_root, "data/paper_vrp_state.json", None)
    _book(project_root, "data/paper_copy_trader_state.json", None)
    _book(
        project_root, "data/paper_state_weather_v2.json", _ks_block(peak=101_000, current=100_500)
    )
    assert push_snapshot(project_root)["halt_count"] == 0
    _book(project_root, "data/paper_futures_state.json", _ks_block(peak=120_000, current=101_000))
    snap = push_snapshot(project_root)
    assert (snap["halt_count"], snap["halts_known"], snap["halt_unread_books"]) == (1, 1, [])


def _poll_then_push(polls_and_pushes: list[list[Any]]) -> list[list[str]]:
    """Node: the poll's own topbarHaltArgs + renderTopbarHalt, then the real WS push halt
    block (portal.js, from its "// Halt cell" comment to "// Worklist"), on one cell.
    Returns [label, title] after the poll and after the push, per pair."""
    node = _node()
    js = (STATIC / "js/portal.js").read_text()
    head, tail = "          // Halt cell", "\n          // Worklist"
    assert js.count(head) == 1, head
    a = js.index(head)
    push = js[a : js.index(tail, a)].replace("this.", "obj.")
    src = (
        _block(js, "    topbarHaltArgs(haltsData) {")
        + ",\n"
        + _block(js, "    renderTopbarHalt(halts, unread = null) {")
    )
    script = (
        _DOM + "const obj = {\n" + src + "\n};"
        "const push = (evt) => {\n" + push + "\n};"
        "const cell = () => [mounts['topbar-halt'].textContent, mounts['topbar-halt-cell'].title];"
        "const out = JSON.parse(process.argv[1]).map(([poll, evt]) => {"
        " for (const k of Object.keys(mounts)) delete mounts[k];"
        " obj.renderTopbarHalt(...obj.topbarHaltArgs(poll)); const p = cell();"
        " push(evt); return [p, cell()]; });"
        "console.log(JSON.stringify(out));"
    )
    return _run(node, script, polls_and_pushes)


def test_the_topbar_push_after_the_poll_never_paints_no_halts(
    project_root, monkeypatch, push_snapshot
):
    """F1 (the panel's ws_replay.js, adopted): the poll paints "⚠ ?" for an unread set and
    "⏹ 1" for a dx halt; the ~7 s push that follows painted "—" / "No active halts" over
    both. Replayed with an older server's push (halt_count 0) and with the push this
    server now computes from the same books."""
    _dx_checkpoint(project_root, killed=True)
    dx_push = push_snapshot(project_root)
    other = project_root / "other_root"  # no dx file: every book unread, none known
    _book(other, "data/paper_vrp_state.json", None)
    _unreadable(monkeypatch)
    unread_push = push_snapshot(other)
    assert (unread_push["halt_count"], unread_push["halts_known"]) == (None, 0)
    dx_poll = {"halts": [{"strategy": "DX", "halt_type": "auto"}], "count": 1, "available": True}
    old_push = {"halt_count": 0, "worklist_sig": "h0"}
    got = _poll_then_push(
        [
            [_UNREAD, old_push],
            [_UNREAD, unread_push],
            [dx_poll, old_push],
            [dx_poll, dx_push],
            [
                _UNREAD_WITH_HALT,
                {"halt_count": None, "halts_known": 1, "halt_unread_books": ["vrp"]},
            ],
            [_CLEAN, {"halt_count": 2}],
            [_CLEAN, old_push],
            # a malformed count is unknown, never a crash or a count
            [_CLEAN, {"halt_count": 1.5}],
            [_CLEAN, {"halt_count": -1}],
        ]
    )
    assert got[7][1][0] == "⚠ ?" and got[8][1][0] == "⚠ ?"
    for poll, after in got[:4]:
        assert after[0] == poll[0], (poll, after)  # "⚠ ?" stays "⚠ ?", "⏹ 1" stays "⏹ 1"
        assert after[0] != "—" and "No active halts" not in after[1], after
    assert got[0][1][0] == "⚠ ?" and got[2][1][0] == "⏹ 1"
    assert "vrp" in got[1][1][1]  # the server's push names the unread books
    assert got[4][1][0] == "⏹ 1" and "vrp" in got[4][1][1]  # a known halt beside unread
    # must-survive: a push still paints a halt at once; a measured "—" stays "—"
    assert got[5][1][0] == "⏹ 2"
    assert got[6][1] == ["—", "No active halts"]


# ── fold-1 S4: every halt the pre-#2582 rule listed is still listed ─────────


def _copy_trader(root: Path, *, cutout: bool) -> None:
    """copy_cli's state shape: its top-level ``kill_switch_active`` is the executor's
    daily-loss cutout (books.daily_loss_cutout), never a RiskManager latch."""
    body = {"initial_equity_cents": 100_000, "cash_cents": 100_000, "kill_switch_active": cutout}
    path = root / "data" / "paper_copy_trader_state.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(body))


def test_the_copy_trader_cutout_is_a_halt_through_the_reader(client, project_root):
    """The reader writes the cutout as daily_loss_cutout True beside kill_switch_active
    False (latch None): C4 calls the row clean, and list_active_halts still lists it. A
    rule that forwarded only latched rows would drop it and say {count 0, available}."""
    _copy_trader(project_root, cutout=True)
    from sibyl.monitoring.books import BROKER_PAPER, PAPER
    from sibyl.monitoring.ops_dashboard import DashboardDataReader

    rows = DashboardDataReader(project_root).read_paper_states(venues=(PAPER, BROKER_PAPER))
    ct = next(r for r in rows if r["book"] == "copy_trader")
    assert (ct["daily_loss_cutout"], ct["kill_switch_active"], ct["kill_switch_latch"]) == (
        True,
        False,
        None,
    )
    body = _halts(client)
    assert body["available"] is True and body["count"] == 1
    assert [(h["strategy"], h["halt_type"]) for h in body["halts"]] == [("Copy trader", "cutout")]


def test_an_armed_copy_trader_is_no_halt(client, project_root):
    _copy_trader(project_root, cutout=False)
    assert _halts(client) == {"halts": [], "count": 0, "available": True}


def test_every_halt_the_pre_2582_rule_listed_is_still_listed(client, project_root):
    """The old rule, verbatim: list_active_halts over read_paper_states() (PAPER default),
    every row forwarded. On the reader's real row shapes (a latched book, the copy-trader
    cutout, an armed book, a latch-None book, a killed dx checkpoint), the new listing is
    the old one plus the broker-paper dx halt, and nothing else."""
    from sibyl.monitoring.decision_support import list_active_halts
    from sibyl.monitoring.ops_dashboard import DashboardDataReader

    _book(project_root, "data/paper_futures_state.json", _ks_block(peak=120_000, current=101_000))
    _book(
        project_root, "data/paper_state_weather_v2.json", _ks_block(peak=101_000, current=100_500)
    )
    _book(project_root, "data/paper_vrp_state.json", None)
    _copy_trader(project_root, cutout=True)
    _dx_checkpoint(project_root, killed=True)
    old_rows = DashboardDataReader(project_root).read_paper_states()
    old = {(h.strategy, h.halt_type) for h in list_active_halts(paper_states=old_rows)}
    body = _halts(client)
    new = {(h["strategy"], h["halt_type"]) for h in body["halts"]}
    assert old == {("Futures", "auto"), ("Copy trader", "cutout")}
    assert old <= new and len(new - old) == 1 and body["available"] is True
    (extra,) = new - old
    assert extra[1] == "auto"  # the dx checkpoint, the only broker-paper book here
