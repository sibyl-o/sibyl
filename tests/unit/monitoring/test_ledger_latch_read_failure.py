"""#2589: a value ledger whose SEPARATE kill-switch checkpoint exists but cannot be read is
the book's unreadable row, never a clean book. Adopted from sibyl-e2's red-first probe (the
#2554 OpenAI post-merge leg, 2026-10-17) and extended to /api/portal/halts/active and the
topbar push.

Measured on main b253e6700, the probe's three arms (corrupt JSON, ``[]``, an empty file):

    C4: ready=True, streak_measured=True        (FAILS OPEN; the arms below assert unmeasured)

The cause: ``books.own_latch()`` caught ``(OSError, ValueError)`` on the ledger's
``kill_switch_file`` and returned None, and ``kill_switch_triggered`` gave None for a
document with no latch. None already means "this book persists no latch" (LATCH_UNPERSISTED,
equities_252d's config with no checkpoint), and ``_read_book_state`` wrote no
``state_unreadable``, so C4's allowlist (``_c4_book_row``) and ``_collect_active_halts``
read the book as clean.

The fix keeps three outcomes apart at the producer: a latch read (True/False); None (the
book persists no latch here, the checkpoint file ABSENT included, which is #2583's case);
and ``books.LatchUnreadable`` (the file exists and cannot be read as a checkpoint), which
``_read_book_state`` turns into the book's unreadable row, naming the checkpoint.

The must-survive controls (GREEN on main, kept green): a halted ledger checkpoint is day 0
and listed; an armed one is measured; equities_252d and the Alpaca snapshot
(LATCH_UNPERSISTED) stay clean with latch None; the gmk census of 2026-10-17 (19 rows,
NHL the one halt) reads as measured, less the mlb and nhl books retired on 2026-11-28,
whose files (NHL's latched) are never read as a book or a halt.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from ._book_registry import seed_registry

HORIZONS = ("30d", "60d", "90d", "120d", "250d")


def _ledger(root: Path, horizon: str = "30d", name: str | None = None) -> None:
    """A priced equities value ledger (the book's state file)."""
    body = {
        "nav_history": [
            {
                "date": "2026-10-15",
                "ts": "2026-10-15T20:00:00Z",
                "nav": 100000.0,
                "cash": 50000.0,
                "n_holdings": 3,
            },
            {
                "date": "2026-10-16",
                "ts": "2026-10-16T20:00:00Z",
                "nav": 100500.0,
                "cash": 50000.0,
                "n_holdings": 3,
            },
        ],
        "holdings": {},
        "realized_cents": 0,
    }
    fname = name or f"equities_value_{horizon}_ledger.json"
    (root / "data" / fname).write_text(json.dumps(body))


def _ckpt_path(root: Path, horizon: str = "30d") -> Path:
    return root / "data" / f"equities_value_{horizon}_checkpoint.json"


def _checkpoint(root: Path, text: str | bytes, horizon: str = "30d") -> None:
    path = _ckpt_path(root, horizon)
    if isinstance(text, bytes):
        path.write_bytes(text)
    else:
        path.write_text(text)


def _ks(*, triggered: bool, domain: str = "equities") -> dict[str, Any]:
    """The writer's own block: ``KillSwitch.snapshot_state()`` (LiveTrader.save_checkpoint)."""
    from sibyl.risk.kill_switch import KillSwitch, KillSwitchConfig

    ks = KillSwitch(100_000, KillSwitchConfig(max_drawdown_pct=0.15), domain=domain)
    ks.update_equity(120_000 if triggered else 101_000)
    ks.update_equity(101_000 if triggered else 100_500)
    return ks.snapshot_state()


def _ks_ckpt(*, triggered: bool) -> str:
    return json.dumps({"kill_switch": _ks(triggered=triggered)})


@pytest.fixture()
def project_root(tmp_path: Path) -> Path:
    """A healthy fleet: every registered book's checkpoint, armed (#2583: the halt readers
    read a required book with no checkpoint as unread, so an empty ``data/`` is no longer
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
    monkeypatch.setenv("SIBYL_DATA_DIR", str(project_root / "data"))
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


class _Cursor:
    def __enter__(self) -> _Cursor:
        return self

    def __exit__(self, *a: Any) -> None:
        return None

    def execute(self, sql: str, params: Any = None) -> None:
        return None

    def fetchone(self) -> tuple[Any, ...]:
        return (0, None)  # PG: no kill_switch event since the anchor


class _Pg:
    autocommit = False

    def get_connection(self) -> _Pg:
        return self

    def __enter__(self) -> _Pg:
        return self

    def __exit__(self, *a: Any) -> None:
        return None

    def cursor(self) -> _Cursor:
        return _Cursor()


def _c4(client: Any, project_root: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """C4 over a clean 30-day anchor and PG answering 0 trips: only the books can stop it."""
    at = datetime.now(UTC) - timedelta(days=30)
    (project_root / "data" / "v1_release_clock.json").write_text(
        json.dumps({"c4_reset_at": at.isoformat()})
    )
    monkeypatch.setattr("sibyl.monitoring.portal_routes._try_pg", lambda: _Pg())
    res = client.get("/api/portal/v1_release_clock")
    assert res.status_code == 200, res.text
    c4: dict[str, Any] = res.json()["c4"]
    return c4


def _halts(client: Any) -> dict[str, Any]:
    res = client.get("/api/portal/halts/active")
    assert res.status_code == 200, res.text
    body: dict[str, Any] = res.json()
    return body


def _rows(root: Path) -> dict[str, dict[str, Any]]:
    from sibyl.monitoring.books import BROKER_PAPER, PAPER
    from sibyl.monitoring.ops_dashboard import DashboardDataReader

    rows = DashboardDataReader(root).read_paper_states(venues=(PAPER, BROKER_PAPER))
    return {r["book"]: r for r in rows}


@pytest.fixture()
def push_snapshot(monkeypatch: pytest.MonkeyPatch) -> Any:
    """``_compute_topbar_snapshot`` over the REAL reader at ``root`` (NAV and worklist caches
    stubbed; no portal halt files, no PG trips), as test_halts_active_fails_closed does."""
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


# ── RED on main: the ledger's own checkpoint exists and cannot be read ─────────

_UNREADABLE = [
    pytest.param("{not json", "JSONDecodeError", id="corrupt-json"),
    pytest.param("[]", "a JSON list", id="not-an-object"),
    pytest.param("", "JSONDecodeError", id="empty"),
]

# Every shape the producer must refuse, and the reason the row names (class or shape only).
_ALL_SHAPES = [
    *_UNREADABLE,
    pytest.param('"armed"', "a JSON str", id="a-json-string"),
    pytest.param("null", "a JSON NoneType", id="json-null"),
    pytest.param("{}", "no kill-switch latch", id="no-kill-switch-block"),
    pytest.param('{"kill_switch": []}', "no kill-switch latch", id="block-not-a-dict"),
    pytest.param(
        '{"kill_switch": {"peak_equity_cents": 1}}', "no kill-switch latch", id="block-no-flag"
    ),
    pytest.param(b"\xff\xfe{}", "UnicodeDecodeError", id="undecodable-bytes"),
    pytest.param("[" * 200_000, "RecursionError", id="nested-past-the-decoder"),
]


@pytest.mark.parametrize(("text", "why"), _UNREADABLE)
def test_an_unreadable_ledger_checkpoint_is_unmeasured_never_ready(
    client, project_root, monkeypatch, text, why
):
    _ledger(project_root)
    _checkpoint(project_root, text)
    c4 = _c4(client, project_root, monkeypatch)
    assert (c4["ready"], c4["streak_measured"]) == (None, False)
    assert "equities_30d" in c4["reason"]


@pytest.mark.parametrize(("text", "why"), _UNREADABLE)
def test_an_unreadable_ledger_checkpoint_makes_the_halt_set_unavailable(
    client, project_root, text, why
):
    """halts/active (#2584) judges by C4's allowlist: the book is named, count is None."""
    _ledger(project_root)
    _checkpoint(project_root, text)
    body = _halts(client)
    assert (body["available"], body["count"], body["unread_books"]) == (
        False,
        None,
        ["equities_30d"],
    )
    assert "equities_30d" in body["error"]


@pytest.mark.parametrize(("text", "why"), _UNREADABLE)
def test_an_unreadable_ledger_checkpoint_never_pushes_a_halt_count(
    project_root, push_snapshot, text, why
):
    """The topbar WS push carries halts/active's judgement: unknown, naming the book."""
    _ledger(project_root)
    _checkpoint(project_root, text)
    snap = push_snapshot(project_root)
    assert (snap["halt_count"], snap["halt_unread_books"], snap["halts_known"]) == (
        None,
        ["equities_30d"],
        0,
    )


@pytest.mark.parametrize(("text", "why"), _ALL_SHAPES)
def test_the_row_is_unreadable_and_names_the_checkpoint(project_root, text, why):
    """The producer's row: ``state_unreadable`` naming the checkpoint and the error's CLASS
    (or the document's shape), the latch unknown, never armed, never active."""
    _ledger(project_root)
    _checkpoint(project_root, text)
    row = _rows(project_root)["equities_30d"]
    assert row["state_unreadable"] == (
        f"kill-switch checkpoint unreadable (equities_value_30d_checkpoint.json: {why})"
    )
    assert (row["kill_switch_latch"], row["kill_switch_active"], row["kill_switch_status"]) == (
        None,
        False,
        "unknown",
    )
    # The unreadable row claims no number (R1 fold-3): no NAV a total would add.
    assert "equity_cents" not in row and row["pnl_history"] == []
    assert row["file"] == "equities_value_30d_ledger.json"


def test_a_checkpoint_that_is_a_directory_is_unreadable(client, project_root):
    """An OSError other than the file's absence (IsADirectoryError here) is a read failure."""
    _ledger(project_root)
    _ckpt_path(project_root).unlink()  # the fleet fixture's armed checkpoint
    _ckpt_path(project_root).mkdir()
    row = _rows(project_root)["equities_30d"]
    assert row["state_unreadable"].startswith(
        "kill-switch checkpoint unreadable (equities_value_30d_checkpoint.json: "
    )
    assert row["state_unreadable"].endswith("Error)")
    assert _halts(client)["unread_books"] == ["equities_30d"]


@pytest.mark.parametrize("horizon", HORIZONS)
def test_every_ledger_with_a_checkpoint_reads_its_own(project_root, horizon):
    """Each of the five value-ledger books keeps its own checkpoint (books.BOOKS); a corrupt
    one is that book's unreadable row and no other's."""
    for h in HORIZONS:
        _ledger(project_root, h)
        _checkpoint(project_root, _ks_ckpt(triggered=False), h)
    _checkpoint(project_root, "{not json", horizon)
    rows = _rows(project_root)
    unread = {k: r["state_unreadable"] for k, r in rows.items() if r.get("state_unreadable")}
    assert unread == {
        f"equities_{horizon}": (
            f"kill-switch checkpoint unreadable (equities_value_{horizon}_checkpoint.json:"
            " JSONDecodeError)"
        )
    }
    assert {rows[f"equities_{h}"]["kill_switch_latch"] for h in HORIZONS if h != horizon} == {False}


def test_the_reason_never_quotes_the_checkpoint(project_root, caplog):
    """The row and the log name the file and the error's class only: a decoder message can
    quote the file's data."""
    _ledger(project_root)
    _checkpoint(project_root, '{"kill_switch": {"triggered": SECRET-BYTES')
    with caplog.at_level(logging.DEBUG):
        row = _rows(project_root)["equities_30d"]
    assert "SECRET" not in row["state_unreadable"] and "SECRET" not in caplog.text
    assert "equities_30d" in caplog.text and "JSONDecodeError" in caplog.text


def test_own_latch_raises_with_the_path_and_the_cause(project_root):
    """The producer's contract, directly: a distinct failure, chained to its cause."""
    from sibyl.monitoring.books import BOOKS, LatchUnreadable, own_latch

    book = next(b for b in BOOKS if b.key == "equities_30d")
    _checkpoint(project_root, "{not json")
    with pytest.raises(LatchUnreadable) as info:
        own_latch(book, project_root / "data", None)
    assert info.value.path == _ckpt_path(project_root)
    assert info.value.why == "JSONDecodeError"
    assert isinstance(info.value.__cause__, json.JSONDecodeError)


def test_own_latch_keeps_its_three_outcomes(project_root):
    """True / False read; None persists none (no checkpoint configured, file absent, not a
    ledger: the state's own latch passes through)."""
    from sibyl.monitoring.books import BOOKS, own_latch

    by_key = {b.key: b for b in BOOKS}
    data = project_root / "data"
    _ckpt_path(project_root).unlink()  # the fleet fixture's armed checkpoint
    assert own_latch(by_key["equities_30d"], data, True) is None  # absent: #2583's case
    _checkpoint(project_root, _ks_ckpt(triggered=True))
    assert own_latch(by_key["equities_30d"], data, None) is True
    _checkpoint(project_root, _ks_ckpt(triggered=False))
    assert own_latch(by_key["equities_30d"], data, None) is False
    assert own_latch(by_key["equities_252d"], data, True) is None  # its config sets none
    for latch in (True, False, None):
        assert own_latch(by_key["futures"], data, latch) is latch


def test_the_other_own_latch_readers_survive_an_unreadable_checkpoint(client, project_root):
    """Strategies, the risk series and the LLM tool read own_latch directly: each reads the
    book's latch as unknown, and one book's checkpoint never takes its page down."""
    from sibyl.monitoring import llm_tools

    for h in HORIZONS:
        _ledger(project_root, h)
        _checkpoint(project_root, _ks_ckpt(triggered=False), h)
    _checkpoint(project_root, "{not json", "30d")
    rows = {r["strategy"]: r for r in client.get("/api/strategies").json()["strategies"]}
    assert rows["paper_equities_30d"]["kill_switch_status"] == "unknown"
    assert rows["paper_equities_30d"]["halted"] is False
    assert rows["paper_equities_60d"]["kill_switch_status"] == "ARMED"
    series = client.get("/api/portal/risk/series?days=30").json()
    judged = {e["strategy"]: e for e in series["strategies"] + series["absent"]}
    assert judged["equities_30d"]["kill_switch_triggered"] is None
    assert judged["equities_60d"]["kill_switch_triggered"] is False
    llm = {r["name"]: r for r in llm_tools.list_active_strategies()}
    assert llm["equities_30d"]["armed"] is None
    assert llm["equities_60d"]["armed"] is True


def test_strategies_reads_an_unreadable_checkpoint_of_a_book_with_no_state(client, project_root):
    """No ledger and no residual snapshot (state None): the strategies table still lists
    every book, the latch unknown (the page's whole book loop sits in one try)."""
    (project_root / "data" / "equities_value_60d_ledger.json").unlink()  # the fleet's
    _checkpoint(project_root, "{not json", "60d")
    rows = {r["strategy"]: r for r in client.get("/api/strategies").json()["strategies"]}
    assert rows["paper_equities_60d"]["state"] == "state file missing"
    assert rows["paper_equities_60d"]["kill_switch_status"] == "unknown"
    assert "paper_equities_30d" in rows and "paper_futures" in rows


# ── GREEN on main, must stay green ──────────────────────────────────────────


def test_a_halted_ledger_checkpoint_is_day_zero(client, project_root, monkeypatch):
    _ledger(project_root)
    _checkpoint(project_root, _ks_ckpt(triggered=True))
    c4 = _c4(client, project_root, monkeypatch)
    assert (c4["any_halt_active"], c4["days"], c4["ready"]) == (True, 0, False)


def test_a_halted_ledger_checkpoint_is_listed(client, project_root, push_snapshot):
    _ledger(project_root)
    _checkpoint(project_root, _ks_ckpt(triggered=True))
    body = _halts(client)
    assert (body["available"], body["count"]) == (True, 1)
    assert [h["strategy"] for h in body["halts"]] == ["Equities 30d"]
    snap = push_snapshot(project_root)
    assert (snap["halt_count"], snap["halt_unread_books"]) == (1, [])


def test_an_armed_ledger_checkpoint_stays_measured(client, project_root, monkeypatch):
    _ledger(project_root)
    _checkpoint(project_root, _ks_ckpt(triggered=False))
    c4 = _c4(client, project_root, monkeypatch)
    assert (c4["any_halt_active"], c4["ready"], c4["streak_measured"]) == (False, True, True)
    assert _halts(client) == {"halts": [], "count": 0, "available": True}


def test_the_252d_ledger_with_no_persisted_latch_stays_measured(client, project_root, monkeypatch):
    """equities_252d's config sets no checkpoint (kill_switch=None): latch None is healthy."""
    _ledger(project_root, name="equities_value_ledger.json")
    row = _rows(project_root)["equities_252d"]
    assert (row["kill_switch_latch"], row.get("state_unreadable")) == (None, None)
    c4 = _c4(client, project_root, monkeypatch)
    assert (c4["any_halt_active"], c4["ready"], c4["streak_measured"]) == (False, True, True)
    assert _halts(client) == {"halts": [], "count": 0, "available": True}


def test_the_alpaca_snapshot_with_an_unpersisted_latch_stays_clean(
    client, project_root, monkeypatch
):
    """The Alpaca paper account (LATCH_UNPERSISTED): its snapshot's constant block is never
    its latch; latch None, readable, no halt, C4 measured."""
    body = {
        "initial_equity_cents": 100_000,
        "cash_cents": 100_000,
        "kill_switch": {"triggered": False},
    }
    (project_root / "data" / "paper_equities_state.json").write_text(json.dumps(body))
    row = _rows(project_root)["equities"]
    assert (row["kill_switch_latch"], row.get("state_unreadable")) == (None, None)
    c4 = _c4(client, project_root, monkeypatch)
    assert (c4["any_halt_active"], c4["ready"], c4["streak_measured"]) == (False, True, True)
    assert _halts(client) == {"halts": [], "count": 0, "available": True}


def test_an_absent_ledger_checkpoint_is_missing_to_the_halt_readers(
    client, project_root, monkeypatch
):
    """FLIPPED by #2583 (was this file's documented limit): a priced ledger with NO
    checkpoint file is, to the halt readers, its named ``state_missing`` row, so C4 is
    unmeasured. Every other consumer's reader (the default) is unchanged: latch None,
    readable, its NAV shown (reader-wide visibility is a follow-up)."""
    _ledger(project_root)
    _ckpt_path(project_root).unlink()  # the fleet fixture's armed checkpoint
    row = _rows(project_root)["equities_30d"]
    assert (row["kill_switch_latch"], row.get("state_unreadable")) == (None, None)
    assert isinstance(row["equity_cents"], int)
    c4 = _c4(client, project_root, monkeypatch)
    assert (c4["ready"], c4["streak_measured"]) == (None, False)
    assert c4["reason"].endswith("book checkpoint(s) not read: equities_30d")


def test_a_tripped_book_beside_an_unreadable_checkpoint_is_still_listed(client, project_root):
    """A halt read is a halt even while another book is unread: both are said."""
    _ledger(project_root)
    _checkpoint(project_root, "[]")
    body: dict[str, Any] = {"initial_equity_cents": 100_000, "cash_cents": 100_000}
    body["kill_switch"] = _ks(triggered=True, domain="futures")
    (project_root / "data" / "paper_futures_state.json").write_text(json.dumps(body))
    out = _halts(client)
    assert (out["available"], out["unread_books"]) == (False, ["equities_30d"])
    assert [h["strategy"] for h in out["halts"]] == ["Futures"]


# ── gmk census 2026-10-17 (orchestrator's read): 19 rows, NHL the one halt ─────

_GMK_2026_10_17: dict[str, bool | None] = {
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


#: Retired since the census (2026-11-28). Their files stay on gmk, NHL's latched.
_RETIRED_SINCE = ("mlb", "nhl")


def _gmk_shape(root: Path) -> None:
    """Every registered book's file in its writer's shape, latched as gmk read them,
    and the files of the books retired since, as they were (NHL latched)."""
    from sibyl.monitoring.books import BOOKS, LEDGER, OCAML, RETIRED_BOOKS

    retired = [b for b in RETIRED_BOOKS if b.key in _RETIRED_SINCE]
    assert len(retired) == len(_RETIRED_SINCE)
    for book in (*BOOKS, *retired):
        if book.state_file is None:
            continue  # nfl: its config sets no checkpoint, so no row
        path = root / book.state_file
        path.parent.mkdir(parents=True, exist_ok=True)
        if book.parser == LEDGER:
            _ledger(root, name=Path(book.state_file).name)
            if book.kill_switch_file is not None:
                (root / book.kill_switch_file).write_text(_ks_ckpt(triggered=False))
        elif book.parser == OCAML:
            ks = {
                "killed": False,
                "peak_equity_cents": 9_781_474,
                "current_equity_cents": 9_781_474,
            }
            body = {
                "kill_switch_state": ks,
                "positions": [],
                "total_equity_cents": 9_781_474,
                "saved_at": "2026-10-17T20:00:00Z",
            }
            path.write_text(json.dumps(body))
        else:
            state: dict[str, Any] = {"initial_equity_cents": 100_000, "cash_cents": 100_000}
            # The block's day basis is per domain; only the latch matters here.
            state["kill_switch"] = _ks(triggered=book.key == "nhl", domain="nhl")
            path.write_text(json.dumps(state))


def test_the_gmk_2026_10_17_census_reads_as_measured(client, project_root, push_snapshot):
    """As measured, less the books retired since: NHL's latched file is still on disk,
    and a retired book is neither a row nor a halt."""
    _gmk_shape(project_root)
    rows = _rows(project_root)
    want = {k: v for k, v in _GMK_2026_10_17.items() if k not in _RETIRED_SINCE}
    assert {k: r["kill_switch_latch"] for k, r in rows.items()} == want
    assert not any(r.get("state_unreadable") for r in rows.values())
    body = _halts(client)
    assert (body["available"], body["count"]) == (True, 0)
    assert body["halts"] == []
    snap = push_snapshot(project_root)
    assert (snap["halt_count"], snap["halt_unread_books"]) == (0, [])
