"""#2583: a book that must have a checkpoint and has none is a named row in every halt reader.

``DashboardDataReader.read_paper_states()`` returned NO row for a book whose state file was
absent, so a crashed writer, a deleted or moved file, a mis-set ``checkpoint_path`` or an
empty or mis-mounted ``data/`` read as silence, and every halt reader read silence as "no
halt". Measured on main fc9e0a1e8 (this file's RED arms, before the fix):

    no state files at all, a 30-day anchor, PG 0 trips:
        C4 ready=True, streak_measured=True         halts/active available=True, count 0
    the full registry with ONE required book's file deleted: the same, the book unnamed

A value ledger's own kill-switch checkpoint (``kill_switch_file``) is the same case: an
ABSENT one read latch None, "persists no latch", which is clean (#2589's documented limit).

The fix: a book REQUIRES a checkpoint when it names a ``state_file`` and is not retired
(``Book.requires_checkpoint``; ``nfl``'s config sets none). The reader writes a missing
required checkpoint as the book's unreadable row with ``state_missing`` naming the file; C4
and /api/portal/halts/active fail closed on it, by name, and on any required book with no
row at all (zero rows while required books exist is a failed read, never zero books).

Must-survive (GREEN before and after): ``nfl`` and the retired books never make C4
unmeasured; an equities horizon with only its residual snapshot reads as before; the full
registry read clean stays measured, and the gmk census shape (one book halted: NHL when
measured, futures here since NHL retired 2026-11-28) still lists 1.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from . import test_ledger_latch_read_failure as _ledger_tests
from ._book_registry import ks_block, ledger_body, seed_registry

# The route client and the topbar push over the real reader, as #2590's tests build them
# (this file's project_root below is an EMPTY data/, never theirs).
client = _ledger_tests.client
push_snapshot = _ledger_tests.push_snapshot
_c4 = _ledger_tests._c4
_halts = _ledger_tests._halts

#: The 17 books that must have a checkpoint (the registry at fc9e0a1e8 minus nfl, and minus
#: mlb and nhl, retired 2026-11-28).
REQUIRED = (
    "economics",
    "mm_economics",
    "futures",
    "futures_commodity",
    "weather_v2",
    "weather_ensemble",
    "vrp",
    "copy_trader",
    "equities",
    "equities_30d",
    "equities_60d",
    "equities_90d",
    "equities_120d",
    "equities_250d",
    "equities_252d",
    "equities_v8c",
    "dx",
)
LEDGERS_WITH_A_CHECKPOINT = ("30d", "60d", "90d", "120d", "250d")


@pytest.fixture()
def project_root(tmp_path: Path) -> Path:
    """An EMPTY ``data/``: each test seeds (or does not seed) the fleet itself."""
    (tmp_path / "data").mkdir()
    return tmp_path


def _rows(root: Path, *, missing: bool = True) -> dict[str, dict[str, Any]]:
    """The halt readers' rows (``missing=True``, #2583), by book key."""
    from sibyl.monitoring.books import BROKER_PAPER, PAPER
    from sibyl.monitoring.ops_dashboard import DashboardDataReader

    rows = DashboardDataReader(root).read_paper_states(
        venues=(PAPER, BROKER_PAPER), missing=missing
    )
    return {r["book"]: r for r in rows}


def _book(key: str) -> Any:
    from sibyl.monitoring.books import BOOKS

    return next(b for b in BOOKS if b.key == key)


def _unmeasured(c4: dict[str, Any]) -> None:
    assert (c4["any_halt_active"], c4["ready"], c4["streak_measured"]) == (None, None, False)


def _measured(c4: dict[str, Any]) -> None:
    assert (c4["any_halt_active"], c4["ready"], c4["streak_measured"]) == (False, True, True)


# ── the registry ────────────────────────────────────────────────────────────────


def test_the_required_books_are_every_running_book_with_a_state_file() -> None:
    from sibyl.monitoring.books import BOOKS, RETIRED_BOOKS, required_books

    assert tuple(b.key for b in required_books()) == REQUIRED
    assert [b.key for b in BOOKS if not b.requires_checkpoint] == ["nfl"]
    assert [b.key for b in RETIRED_BOOKS if b.requires_checkpoint] == []
    # Every retired book names a state file: retirement, not the file, makes it optional.
    assert all(b.state_file is not None for b in RETIRED_BOOKS)


def test_a_venue_filter_keeps_only_its_required_books() -> None:
    from sibyl.monitoring.books import BROKER_PAPER, PAPER, required_books

    assert [b.key for b in required_books(venues=(BROKER_PAPER,))] == ["equities", "dx"]
    assert len(required_books(venues=(PAPER,))) == len(REQUIRED) - 2


# ── RED on main: no checkpoint at all ───────────────────────────────────────────


def test_no_state_files_at_all_is_unmeasured_naming_every_required_book(
    client, project_root, monkeypatch, push_snapshot
):
    c4 = _c4(client, project_root, monkeypatch)
    _unmeasured(c4)
    assert c4["reason"].endswith("book checkpoint(s) not read: " + ", ".join(sorted(REQUIRED)))
    body = _halts(client)
    assert (body["available"], body["count"]) == (False, None)
    assert body["unread_books"] == sorted(REQUIRED)
    snap = push_snapshot(project_root)
    assert snap["halt_count"] is None
    assert snap["halt_unread_books"] == sorted(REQUIRED)


@pytest.mark.parametrize("key", REQUIRED)
def test_one_required_book_missing_is_unread_by_name(
    client, project_root, monkeypatch, push_snapshot, key: str
):
    seed_registry(project_root)
    book = _book(key)
    (project_root / book.state_file).unlink()
    if book.fallback_file is not None:
        (project_root / book.fallback_file).unlink(missing_ok=True)
    c4 = _c4(client, project_root, monkeypatch)
    _unmeasured(c4)
    assert c4["reason"].endswith(f"book checkpoint(s) not read: {key}")
    body = _halts(client)
    assert (body["available"], body["count"], body["unread_books"]) == (False, None, [key])
    assert key in body["error"]
    snap = push_snapshot(project_root)
    assert (snap["halt_count"], snap["halt_unread_books"]) == (None, [key])


@pytest.mark.parametrize("horizon", LEDGERS_WITH_A_CHECKPOINT)
def test_an_absent_ledger_checkpoint_is_unread_by_name(
    client, project_root, monkeypatch, horizon: str
):
    """#2589's documented limit, closed: a priced ledger whose LiveTrader checkpoint is
    ABSENT has no latch it could read; never latch None ("persists no latch")."""
    seed_registry(project_root)
    key = f"equities_{horizon}"
    ckpt = project_root / _book(key).kill_switch_file
    ckpt.unlink()
    row = _rows(project_root)[key]
    assert row["state_missing"] == f"checkpoint file absent (data/{ckpt.name})"
    c4 = _c4(client, project_root, monkeypatch)
    _unmeasured(c4)
    assert c4["reason"].endswith(f"book checkpoint(s) not read: {key}")
    assert _halts(client)["unread_books"] == [key]


def test_a_horizon_with_neither_ledger_nor_residual_snapshot_names_both(project_root):
    seed_registry(project_root)
    book = _book("equities_60d")
    (project_root / book.state_file).unlink()
    assert not (project_root / book.fallback_file).exists()  # seed_registry writes none
    row = _rows(project_root)["equities_60d"]
    assert row["state_missing"] == (
        "checkpoint file absent (data/equities_value_60d_ledger.json;"
        " residual data/paper_equities_60d_state.json)"
    )


def test_an_unpriced_ledger_with_no_residual_snapshot_is_no_state_never_no_row(project_root):
    """The ledger exists with no NAV yet and its residual snapshot is absent: the parser has
    no state for a REQUIRED book, which is a named row, never silence."""
    seed_registry(project_root)
    book = _book("equities_90d")
    (project_root / book.state_file).write_text(json.dumps({"nav_history": [], "holdings": {}}))
    assert not (project_root / book.fallback_file).exists()
    row = _rows(project_root)["equities_90d"]
    assert (
        row["state_missing"] == "checkpoint carries no state (data/equities_value_90d_ledger.json)"
    )


def test_the_missing_row_claims_nothing_it_could_not_read(project_root):
    seed_registry(project_root)
    (project_root / _book("economics").state_file).unlink()
    row = _rows(project_root)["economics"]
    reason = "checkpoint file absent (data/paper_economics_state.json)"
    assert (row["state_missing"], row["state_unreadable"]) == (reason, reason)
    assert (row["book"], row["label"], row["venue"]) == ("economics", "Economics", "paper")
    assert (row["kill_switch_latch"], row["kill_switch_active"]) == (None, False)
    for absent in ("equity_cents", "total_pnl_cents", "open_positions", "trade_count"):
        assert absent not in row


def test_a_halt_beside_a_missing_book_is_still_day_zero_and_listed(
    client, project_root, monkeypatch
):
    seed_registry(project_root, halted=("futures",))
    (project_root / _book("vrp").state_file).unlink()
    c4 = _c4(client, project_root, monkeypatch)
    assert (c4["any_halt_active"], c4["days"], c4["ready"], c4["n_triggered"]) == (
        True,
        0,
        False,
        1,
    )
    assert c4["reason"].endswith("book checkpoint(s) not read: vrp")
    body = _halts(client)
    assert (body["available"], body["unread_books"]) == (False, ["vrp"])
    assert [h["strategy"] for h in body["halts"]] == ["Futures"]


# ── the consumers: a required book with no row at all ──────────────────────────


def _reader_rows(monkeypatch: pytest.MonkeyPatch, rows: list[Any]) -> None:
    from sibyl.monitoring.ops_dashboard import DashboardDataReader

    monkeypatch.setattr(DashboardDataReader, "read_paper_states", lambda self, **kw: rows)


def test_zero_rows_while_required_books_exist_is_a_failed_read(client, project_root, monkeypatch):
    _reader_rows(monkeypatch, [])
    c4 = _c4(client, project_root, monkeypatch)
    _unmeasured(c4)
    assert c4["reason"].endswith("book checkpoint(s) not read: " + ", ".join(sorted(REQUIRED)))
    body = _halts(client)
    assert (body["available"], body["unread_books"]) == (False, sorted(REQUIRED))


def test_a_required_book_with_no_row_is_unread_by_name(client, project_root, monkeypatch):
    """The reader's rows for every required book but one, all clean: the one is named."""
    seed_registry(project_root)
    rows = [r for k, r in _rows(project_root).items() if k != "dx"]
    _reader_rows(monkeypatch, rows)
    c4 = _c4(client, project_root, monkeypatch)
    _unmeasured(c4)
    assert c4["reason"].endswith("book checkpoint(s) not read: dx")
    assert _halts(client)["unread_books"] == ["dx"]


# ── GREEN before and after: must survive ────────────────────────────────────────


def test_the_full_registry_read_clean_stays_measured(
    client, project_root, monkeypatch, push_snapshot
):
    seed_registry(project_root)
    rows = _rows(project_root)
    assert sorted(rows) == sorted(REQUIRED)
    assert not any(r.get("state_unreadable") or r.get("state_missing") for r in rows.values())
    _measured(_c4(client, project_root, monkeypatch))
    assert _halts(client) == {"halts": [], "count": 0, "available": True}
    snap = push_snapshot(project_root)
    assert (snap["halt_count"], snap["halt_unread_books"]) == (0, [])


def test_nfl_with_no_checkpoint_never_makes_c4_unmeasured(client, project_root, monkeypatch):
    seed_registry(project_root)
    assert "nfl" not in _rows(project_root)
    _measured(_c4(client, project_root, monkeypatch))
    assert _halts(client)["available"] is True


def test_the_retired_books_never_make_c4_unmeasured(client, project_root, monkeypatch):
    """Their files absent (crypto, harvester, weather_fx no longer run): never named."""
    from sibyl.monitoring.books import RETIRED_BOOKS

    seed_registry(project_root)
    assert not any((project_root / b.state_file).exists() for b in RETIRED_BOOKS)
    c4 = _c4(client, project_root, monkeypatch)
    _measured(c4)
    assert not any(b.key in c4["reason"] for b in RETIRED_BOOKS)


@pytest.mark.parametrize("horizon", [*LEDGERS_WITH_A_CHECKPOINT, "252d"])
def test_a_horizon_with_only_its_residual_snapshot_and_its_checkpoint_reads_as_before(
    client, project_root, monkeypatch, horizon: str
):
    """No ledger yet: the residual snapshot is the book's row, readable, as before #2583,
    with the ledger's own checkpoint PRESENT where its config sets one (252d sets none)."""
    seed_registry(project_root)
    key = f"equities_{horizon}"
    book = _book(key)
    (project_root / book.state_file).unlink()
    (project_root / book.fallback_file).write_text(
        json.dumps(
            {"initial_equity_cents": 100_000, "cash_cents": 100_000, "realized_pnl_cents": 0}
        )
    )
    row = _rows(project_root)[key]
    assert row["file"] == Path(book.fallback_file).name
    assert (row.get("state_unreadable"), row.get("state_missing")) == (None, None)
    assert row["kill_switch_latch"] is (None if horizon == "252d" else False)
    _measured(_c4(client, project_root, monkeypatch))
    assert _halts(client) == {"halts": [], "count": 0, "available": True}


@pytest.mark.parametrize("horizon", LEDGERS_WITH_A_CHECKPOINT)
def test_a_residual_only_horizon_without_its_checkpoint_is_unread_by_name(
    client, project_root, monkeypatch, horizon: str
):
    """#2607 F4: no ledger yet, the residual snapshot present, and the LiveTrader's own
    checkpoint ABSENT. The residual is a readable state; the latch is not: the row names
    the checkpoint, and both halt readers name the book (never #2589's latch None)."""
    seed_registry(project_root)
    key = f"equities_{horizon}"
    book = _book(key)
    (project_root / book.state_file).unlink()
    (project_root / book.fallback_file).write_text(
        json.dumps(
            {"initial_equity_cents": 100_000, "cash_cents": 100_000, "realized_pnl_cents": 0}
        )
    )
    (project_root / book.kill_switch_file).unlink()
    row = _rows(project_root)[key]
    assert row["state_missing"] == f"checkpoint file absent ({book.kill_switch_file})"
    c4 = _c4(client, project_root, monkeypatch)
    _unmeasured(c4)
    assert c4["reason"].endswith(f"book checkpoint(s) not read: {key}")
    body = _halts(client)
    assert (body["available"], body["count"], body["unread_books"]) == (False, None, [key])


def test_a_halted_book_whose_checkpoint_is_missing_is_listed_and_named(
    client, project_root, monkeypatch, push_snapshot
):
    """#2607 F2/F5: equities_30d's own kill-switch checkpoint reads TRIPPED while its ledger
    and residual snapshot are both absent. C4 is day 0 (its strictest verdict), and
    halts/active lists the halt AND names the book: a lost ledger is never a fully read
    halt set, even when the latch that did read is a halt."""
    seed_registry(project_root, halted=("equities_30d",))
    book = _book("equities_30d")
    (project_root / book.state_file).unlink()
    assert not (project_root / book.fallback_file).exists()
    row = _rows(project_root)["equities_30d"]
    assert row["state_missing"] == (
        "checkpoint file absent (data/equities_value_30d_ledger.json;"
        " residual data/paper_equities_30d_state.json)"
    )
    assert (row["kill_switch_latch"], row["kill_switch_active"]) == (True, True)
    c4 = _c4(client, project_root, monkeypatch)
    assert (c4["any_halt_active"], c4["days"], c4["ready"], c4["n_triggered"]) == (
        True,
        0,
        False,
        1,
    )
    body = _halts(client)
    assert (body["available"], body["count"], body["unread_books"]) == (
        False,
        None,
        ["equities_30d"],
    )
    assert [h["strategy"] for h in body["halts"]] == ["Equities 30d"]
    snap = push_snapshot(project_root)
    assert (snap["halt_count"], snap["halts_known"], snap["halt_unread_books"]) == (
        None,
        1,
        ["equities_30d"],
    )


def test_the_gmk_census_shape_still_lists_its_one_halt(client, project_root, push_snapshot):
    seed_registry(project_root, halted=("futures",))
    body = _halts(client)
    assert (body["available"], body["count"]) == (True, 1)
    assert [h["strategy"] for h in body["halts"]] == ["Futures"]
    snap = push_snapshot(project_root)
    assert (snap["halt_count"], snap["halt_unread_books"]) == (1, [])


def test_a_present_but_unreadable_ledger_checkpoint_is_still_unreadable_not_missing(project_root):
    """#2589's row is kept apart: a checkpoint that EXISTS and cannot be read is unreadable,
    never "absent" (a directory at the path included)."""
    seed_registry(project_root)
    ckpt = project_root / _book("equities_30d").kill_switch_file
    ckpt.write_text("[]")
    row = _rows(project_root)["equities_30d"]
    assert "state_missing" not in row
    assert row["state_unreadable"].startswith("kill-switch checkpoint unreadable")
    ckpt.unlink()
    ckpt.mkdir()
    row = _rows(project_root)["equities_30d"]
    assert "state_missing" not in row
    assert "IsADirectoryError" in row["state_unreadable"]


def test_ks_block_helper_matches_the_writer() -> None:
    """The fixture's latch is the writer's own field."""
    assert ks_block(triggered=True)["triggered"] is True
    assert ks_block(triggered=False)["triggered"] is False
    assert ledger_body()["nav_history"][-1]["nav"] == 100500.0


def test_the_default_reader_every_other_consumer_reads_is_unchanged(project_root):
    """#2583 is the halt readers' opt-in (``missing=True``). The default reader (NAV,
    Paper Trading, the CLI, the reconcile and clear-halts scripts) is what it was: a missing
    book has no row, an absent ledger checkpoint is latch None and readable, and nothing
    carries ``state_missing``. Every row both readers emit is the same row."""
    seed_registry(project_root)
    (project_root / _book("economics").state_file).unlink()
    (project_root / _book("equities_30d").kill_switch_file).unlink()
    (project_root / _book("equities_90d").state_file).write_text(json.dumps({"nav_history": []}))
    default = _rows(project_root, missing=False)
    halt = _rows(project_root)
    assert sorted(default) == sorted(set(REQUIRED) - {"economics", "equities_90d"})
    assert not any("state_missing" in r for r in default.values())
    row = default["equities_30d"]
    assert (row["kill_switch_latch"], row.get("state_unreadable")) == (None, None)
    assert {k for k, r in halt.items() if "state_missing" in r} == {
        "economics",
        "equities_30d",
        "equities_90d",
    }
    for key, row in default.items():
        if key == "equities_30d":
            continue
        assert {k: v for k, v in row.items() if k != "state_age_s"} == {
            k: v for k, v in halt[key].items() if k != "state_age_s"
        }, key


def test_a_book_that_requires_no_checkpoint_is_never_missing_one(project_root):
    """``missing_checkpoint`` is public: a book that requires no checkpoint (nfl, whose config
    sets none; a retired book, its file long gone) is never missing one, called directly."""
    from sibyl.monitoring.books import RETIRED_BOOKS, missing_checkpoint

    assert missing_checkpoint(_book("nfl"), project_root) is None
    for book in RETIRED_BOOKS:
        assert not (project_root / book.state_file).exists()
        assert missing_checkpoint(book, project_root) is None
    # ...while a required one in the same empty data/ is.
    assert missing_checkpoint(_book("economics"), project_root) == (
        "checkpoint file absent (data/paper_economics_state.json)"
    )
