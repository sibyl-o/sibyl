"""#2365: each book persists its signal registry to ITS OWN file, atomically.

On c3b78b81a/3414434fa every book wrote ``Path(checkpoint_path).parent /
"signal_registry.json"``. That is ONE file for all 12 books whose checkpoint is in
``data/`` (gmk, 2026-09-26):
- every restart loaded the LAST writer's registry: on 09-23 at 23:56 four books saved
  3495/3530/3517/3525 entries, and all four loaded 3525;
- the 09-24 17:24 shutdowns wrote it within 106 ms and corrupted it ("Extra data:
  line 1 column 1739902"), so all 12 books have loaded nothing since.

Driven through the REAL save (``LiveTrader.stop``) and the REAL load
(``cli.factory._restore_checkpoint``). Every collaborator is a fake and every path is
under ``tmp_path``: nothing reaches gmk's ``data/`` or a database, on any tree.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from sibyl.cli.factory import _restore_checkpoint
from sibyl.execution.live_trader import LiveTraderConfig

from .test_live_trader_crypto_full_ladder import _make_md_trader

A_REG = {"KXMLBGAME-26SEP271410LAAMIN-MIN": {"side": "yes", "model_prob": 0.61, "domain": "mlb"}}
B_REG = {"KXHIGHNY-26SEP27-B72.5": {"side": "no", "model_prob": 0.30, "domain": "weather"}}


async def _stop_book(checkpoint: Path | None, registry: dict[str, Any]) -> None:
    """One book's REAL shutdown path, with this checkpoint path and registry."""
    trader, _ = _make_md_trader([], [])
    trader._config.checkpoint_path = str(checkpoint) if checkpoint is not None else ""
    trader._signal_registry = dict(registry)
    await trader.stop()


def _restore(checkpoint: Path | None) -> dict[str, Any]:
    """One book's REAL startup load (no PnL checkpoint on disk: "starting fresh")."""
    cfg = LiveTraderConfig(mode="paper", contract_ids=[],
                           checkpoint_path=str(checkpoint) if checkpoint is not None else "")  # fmt: skip
    _tracker, registry = _restore_checkpoint(
        cfg, MagicMock(), MagicMock(), MagicMock(), MagicMock(), MagicMock(), True
    )
    return registry


# ── RED on 3414434fa ────────────────────────────────────────────────────────────────


async def test_two_books_in_one_directory_each_restore_only_their_own(tmp_path):
    """Last writer wins on main: book A restarted with book B's registry."""
    data = tmp_path / "data"
    data.mkdir()
    a, b = data / "paper_mlb_state.json", data / "paper_weather_state.json"
    await _stop_book(a, A_REG)
    await _stop_book(b, B_REG)
    assert _restore(a) == A_REG
    assert _restore(b) == B_REG


def test_a_corrupt_own_file_is_renamed_aside_and_counted_never_silently_emptied(tmp_path, caplog):
    data = tmp_path / "data"
    data.mkdir()
    a = data / "paper_mlb_state.json"
    own = data / "paper_mlb_state.signal_registry.json"
    own.write_text(
        '{"KX": {"side": "yes"}}{"KX2": {}}'
    )  # the 09-24 shape: two writes, concatenated
    with caplog.at_level("ERROR"):
        assert _restore(a) == {}, "the book still starts (an empty registry beats a book down)"
    assert not own.exists(), "renamed aside, not left to fail again"
    (aside,) = list(data.glob("paper_mlb_state.signal_registry.json.corrupt-*"))
    assert aside.read_text() == '{"KX": {"side": "yes"}}{"KX2": {}}', "the bytes kept for forensics"
    assert "Extra data" in caplog.text, "the parse error is logged at ERROR"
    from sibyl.execution import signal_registry_store as store  # (after: new API)

    assert store.LOAD_COUNTS["corrupt"] >= 1


async def test_the_shared_file_is_never_loaded_again(tmp_path):
    """A VALID legacy ``data/signal_registry.json`` (another book's entries) is ignored,
    and left in place."""
    data = tmp_path / "data"
    data.mkdir()
    shared = data / "signal_registry.json"
    shared.write_text(json.dumps(B_REG))
    assert _restore(data / "paper_mlb_state.json") == {}
    await _stop_book(data / "paper_mlb_state.json", A_REG)
    assert json.loads(shared.read_text()) == B_REG, "left in place, never rewritten"


# ── CONTROLS (MUST SURVIVE; pass on 3414434fa) ──────────────────────────────────────


async def test_control_a_single_book_round_trips_its_registry(tmp_path):
    a = tmp_path / "data" / "paper_mlb_state.json"
    a.parent.mkdir()
    await _stop_book(a, A_REG)
    assert _restore(a) == A_REG


async def test_control_a_book_without_a_checkpoint_neither_saves_nor_loads(tmp_path, monkeypatch):
    """paper-nfl, paper-equities and equities-paper (Alpaca) set no checkpoint_path."""
    monkeypatch.chdir(tmp_path)
    await _stop_book(None, A_REG)
    assert list(tmp_path.rglob("*signal_registry*")) == []
    assert _restore(None) == {}


# ── the store's contract (new API) ───────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("checkpoint", "registry"),
    [
        ("data/paper_mlb_state.json", "data/paper_mlb_state.signal_registry.json"),
        (
            "data/equities_v8c/paper_state.json",
            "data/equities_v8c/paper_state.signal_registry.json",
        ),
        ("data/state", "data/state.signal_registry.json"),
    ],
)
def test_the_registry_is_named_from_the_books_own_checkpoint(checkpoint, registry):
    from sibyl.execution.signal_registry_store import registry_path

    assert registry_path(checkpoint) == Path(registry)


def test_a_failed_write_leaves_the_previous_file_intact_and_no_temp_behind(tmp_path, monkeypatch):
    import os

    from sibyl.execution import signal_registry_store as store

    a = tmp_path / "paper_mlb_state.json"
    store.save_registry(a, A_REG)

    def boom(src: str, dst: str) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError, match="disk full"):
        store.save_registry(a, B_REG)
    assert json.loads(store.registry_path(a).read_text()) == A_REG
    assert list(tmp_path.glob(".*.tmp")) == []


def test_an_empty_registry_is_saved_so_a_stale_file_is_never_reloaded(tmp_path):
    from sibyl.execution import signal_registry_store as store

    a = tmp_path / "paper_mlb_state.json"
    store.save_registry(a, A_REG)
    store.save_registry(a, {})
    assert store.load_registry(a) == {}


def test_a_json_file_that_is_not_an_object_is_corrupt(tmp_path):
    from sibyl.execution import signal_registry_store as store

    a = tmp_path / "paper_mlb_state.json"
    store.registry_path(a).write_text("[1, 2]")
    before = store.LOAD_COUNTS["corrupt"]
    assert store.load_registry(a) == {}
    assert store.LOAD_COUNTS["corrupt"] == before + 1
    assert list(tmp_path.glob("*.corrupt-*")), "renamed aside"


def test_a_second_corrupt_file_never_overwrites_the_first_aside(tmp_path, monkeypatch):
    from datetime import UTC, datetime

    from sibyl.execution import signal_registry_store as store

    class _Frozen(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            return datetime(2026, 9, 26, 12, 0, 0, tzinfo=UTC)

    monkeypatch.setattr(store, "datetime", _Frozen)
    a = tmp_path / "paper_mlb_state.json"
    for text in ("{bad one", "{bad two"):
        store.registry_path(a).write_text(text)
        store.load_registry(a)
    asides = sorted(p.name for p in tmp_path.glob("*.corrupt-*"))
    assert asides == [
        "paper_mlb_state.signal_registry.json.corrupt-20260926T120000Z",
        "paper_mlb_state.signal_registry.json.corrupt-20260926T120000Z-1",
    ]
    texts = sorted((tmp_path / n).read_text() for n in asides)
    assert texts == ["{bad one", "{bad two"]


def test_the_corrupt_count_is_in_the_stats_and_the_cycle_summary(monkeypatch, caplog):
    from sibyl.execution import signal_registry_store as store

    monkeypatch.setitem(store.LOAD_COUNTS, "corrupt", 3)
    trader, _ = _make_md_trader([], [])
    assert trader.stats["signal_registry_corrupt_loads"] == 3
    import asyncio

    with caplog.at_level("INFO"):
        asyncio.run(trader._poll_cycle())
    assert "registry_corrupt=3" in caplog.text


def test_the_explain_read_searches_every_book_and_never_the_shared_file(tmp_path):
    """The MCP ``sibyl_signal_explain`` read: each book's file, the retired shared
    file ignored, an unreadable book reported, aside/temp files not searched."""
    from sibyl.execution import signal_registry_store as store

    cid = "KXMLBGAME-26SEP271410LAAMIN-MIN"
    store.save_registry(tmp_path / "paper_mlb_state.json", A_REG)
    store.save_registry(tmp_path / "paper_weather_state.json", {**B_REG, cid: {"side": "no"}})
    (tmp_path / "signal_registry.json").write_text(json.dumps({cid: {"side": "SHARED"}}))
    (tmp_path / "paper_nhl_state.signal_registry.json").write_text("{torn")
    (tmp_path / "x.signal_registry.json.corrupt-20260926T120000Z").write_text(json.dumps({cid: {}}))
    (tmp_path / ".paper_mlb_state.signal_registry.json.abc.tmp").write_text(json.dumps({cid: {}}))
    out = store.explain_contract(tmp_path, cid)
    assert out["found"] is True and out["signal"] == A_REG[cid]
    assert out["books"] == {
        "paper_mlb_state.signal_registry.json": A_REG[cid],
        "paper_weather_state.signal_registry.json": {"side": "no"},
    }
    assert out["unreadable"] == ["paper_nhl_state.signal_registry.json"]
    assert out["book"] == "paper_mlb_state.signal_registry.json"
    assert [p.name for p in store.book_registry_files(tmp_path)] == [
        "paper_mlb_state.signal_registry.json",
        "paper_nhl_state.signal_registry.json",
        "paper_weather_state.signal_registry.json",
    ]
    missing = store.explain_contract(tmp_path / "nowhere", cid)
    assert missing["found"] is False and "no book signal registry" in missing["error"]


async def test_a_shutdown_with_an_empty_registry_clears_the_books_file(tmp_path):
    """Through the real stop(): a book whose positions all settled writes {}, so its next
    restart does not reload the registrations of positions that no longer exist."""
    a = tmp_path / "data" / "paper_mlb_state.json"
    a.parent.mkdir()
    await _stop_book(a, A_REG)
    await _stop_book(a, {})
    assert _restore(a) == {}
