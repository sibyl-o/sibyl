"""#2365: each book persists its signal registry to ITS OWN file, atomically.

On c3b78b81a/3414434fa every book wrote ``Path(checkpoint_path).parent /
"signal_registry.json"``. That is ONE file for all 12 books whose checkpoint is in
``data/`` (gmk, 2026-09-26):
- every restart loaded the LAST writer's registry: on 09-23 at 23:56 four books saved
  3495/3530/3517/3525 entries, and all four loaded 3525;
- the 09-24 17:24 shutdowns wrote it within 106 ms and corrupted it ("Extra data:
  line 1 column 1739902"), so all 12 books have loaded nothing since.

Driven through the REAL save (``LiveTrader.stop``) and the REAL load
(``cli.factory._restore_checkpoint``) where the property lives there. Every
collaborator is a fake and every path is under ``tmp_path``: nothing reaches gmk's
``data/`` or a database, on any tree.

The interleaving tests hook ``json.dump``: the FIRST save's ``during`` callback runs
after that writer has written its temp file and before it fsyncs and replaces it,
which is the window the 09-24 concurrent shutdowns hit.
"""

from __future__ import annotations

import json
import os
import stat
import tempfile
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from sibyl.cli.factory import _restore_checkpoint
from sibyl.execution import signal_registry_store as store
from sibyl.execution.live_trader import LiveTraderConfig

from .test_live_trader_crypto_full_ladder import _make_md_trader

A_REG = {"KXMLBGAME-26SEP271410LAAMIN-MIN": {"side": "yes", "model_prob": 0.61, "domain": "mlb"}}
B_REG = {"KXHIGHNY-26SEP27-B72.5": {"side": "no", "model_prob": 0.30, "domain": "weather"}}


async def _stop_book(checkpoint: Path | None, registry: dict[str, Any]) -> Any:
    """One book's REAL shutdown path, with this checkpoint path and registry."""
    trader, _ = _make_md_trader([], [])
    trader._config.checkpoint_path = str(checkpoint) if checkpoint is not None else ""
    trader._signal_registry = dict(registry)
    await trader.stop()
    return trader


def _restore(checkpoint: Path | None) -> dict[str, Any]:
    """One book's REAL startup load (no PnL checkpoint on disk: "starting fresh")."""
    cfg = LiveTraderConfig(mode="paper", contract_ids=[],
                           checkpoint_path=str(checkpoint) if checkpoint is not None else "")  # fmt: skip
    _tracker, registry = _restore_checkpoint(
        cfg, MagicMock(), MagicMock(), MagicMock(), MagicMock(), MagicMock(), True
    )
    return registry


def _own(checkpoint: Path) -> Path:
    """The book's registry file, through the store. Only the NAMING tests below spell
    the name out, so every other test fails for its own reason, not the naming's."""
    return store.registry_path(checkpoint)


def _interleave(monkeypatch: pytest.MonkeyPatch, during: Callable[[], None]) -> list[bool]:
    """Run ``during()`` once, inside the FIRST save's ``json.dump``: after that writer
    has written its temp file, before it fsyncs and replaces it."""
    real = json.dump
    fired: list[bool] = []

    def dump(obj: Any, fh: Any, **kw: Any) -> None:
        real(obj, fh, **kw)
        if not fired:
            fired.append(True)
            during()

    monkeypatch.setattr(store.json, "dump", dump)
    return fired


def _temps(directory: Path) -> list[Path]:
    return sorted(directory.glob(".*.tmp"))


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
    own = _own(a)
    own.write_text('{"KX": {"side": "yes"}}{"KX2": {}}')  # the 09-24 shape: two writes
    before = store.LOAD_COUNTS["corrupt"]
    with caplog.at_level("ERROR"):
        assert _restore(a) == {}, "the book still starts (an empty registry beats a book down)"
    assert not own.exists(), "renamed aside, not left to fail again"
    (aside,) = list(data.glob(own.name + ".corrupt-*"))
    assert aside.read_text() == '{"KX": {"side": "yes"}}{"KX2": {}}', "the bytes kept for forensics"
    assert "Extra data" in caplog.text, "the parse error is logged at ERROR"
    assert store.LOAD_COUNTS["corrupt"] == before + 1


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


# ── RED on 97627f7a0 (round 1): the round-1 folds K1-K7 ────────────────────────────


def test_distinct_checkpoint_filenames_get_distinct_registry_files(tmp_path):
    """K1/T9: the round-1 stem form mapped x.json, x.bak, x.JSON and x to ONE file, and
    a.b.json / a.c.json to another. Each book here saves its own marker, then each
    loads exactly its own. ``x.JSON`` is kept only where the filesystem can tell it from
    ``x.json`` (gmk's and CI's can; a default macOS volume cannot, and there the two
    CHECKPOINTS would be one file too)."""
    probe = tmp_path / "case.probe"
    probe.write_text("")
    case_sensitive = not (tmp_path / "CASE.PROBE").exists()
    probe.unlink()
    names = ["x.json", "x.bak", "x", "a.b.json", "a.c.json"] + (
        ["x.JSON"] if case_sensitive else []
    )
    for n in names:
        store.save_registry(tmp_path / n, {"owner": {"book": n}})
    assert len({store.registry_path(tmp_path / n) for n in names}) == len(names)
    for n in names:
        assert store.load_registry(tmp_path / n) == {"owner": {"book": n}}, n


def test_a_sibling_books_file_is_never_loaded_as_ones_own(tmp_path):
    """T4 + K1: no own file, a sibling's present (the #2365 class). Here the sibling is
    the same book name with another suffix, which the round-1 stem form conflated."""
    store.save_registry(tmp_path / "paper_mlb_state.bak", B_REG)
    store.save_registry(tmp_path / "paper_weather_state.json", B_REG)
    assert _restore(tmp_path / "paper_mlb_state.json") == {}


def test_a_rename_aside_never_overwrites_an_existing_aside_even_if_a_check_lies(
    tmp_path, monkeypatch
):
    """K3: a name chosen by exists()-then-rename races (another process can create it in
    between), and rename overwrites on POSIX. Here exists() is made to lie, as the race
    would; the earlier aside must survive, byte for byte."""

    class _Frozen(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            return datetime(2026, 9, 26, 12, 0, 0, tzinfo=UTC)

    monkeypatch.setattr(store, "datetime", _Frozen)
    a = tmp_path / "paper_mlb_state.json"
    first = tmp_path / (_own(a).name + ".corrupt-20260926T120000Z")
    first.write_text("FIRST")
    _own(a).write_text("{torn")
    monkeypatch.setattr(Path, "exists", lambda self: False)
    assert store.load_registry(a) == {}
    assert first.read_text() == "FIRST", "an existing aside is never overwritten"
    assert (tmp_path / (first.name + "-1")).read_text() == "{torn"


def test_a_failed_rename_aside_is_counted_and_the_book_still_starts(tmp_path, monkeypatch, caplog):
    """K4/T5: EACCES/EROFS on the rename-aside. Logged at ERROR, counted, an empty
    registry, and startup continues; no reserved placeholder is left behind."""
    a = tmp_path / "paper_mlb_state.json"
    _own(a).write_text("{torn")

    def refuse(src: Any, dst: Any) -> None:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(store.os, "replace", refuse)
    before = store.LOAD_COUNTS["aside_failed"]
    with caplog.at_level("ERROR"):
        assert _restore(a) == {}
    assert store.LOAD_COUNTS["aside_failed"] == before + 1
    assert "could not rename it aside" in caplog.text
    assert _own(a).read_text() == "{torn", "left where it was"
    assert list(tmp_path.glob("*.corrupt-*")) == [], "no stray placeholder"


def test_an_unreadable_directory_does_not_stop_the_book_from_starting(tmp_path, monkeypatch):
    """K4: is_file() re-raises EACCES on the directory (only ENOENT-like errors read as
    False). Round 1 let that propagate out of _restore_checkpoint: a crash-loop."""
    a = tmp_path / "paper_mlb_state.json"
    real = Path.is_file

    def is_file(self: Path) -> bool:
        if self.name.endswith(".signal_registry.json"):
            raise PermissionError(13, "Permission denied")
        return real(self)

    monkeypatch.setattr(Path, "is_file", is_file)
    before = store.LOAD_COUNTS["corrupt"]
    assert _restore(a) == {}
    assert store.LOAD_COUNTS["corrupt"] == before + 1


def test_a_read_error_is_renamed_aside_counted_and_the_book_starts(tmp_path, monkeypatch):
    """T5: an OSError on read (a chmod-000 file) is treated as unreadable."""
    a = tmp_path / "paper_mlb_state.json"
    store.save_registry(a, A_REG)
    real = Path.read_text

    def read_text(self: Path, *args: Any, **kw: Any) -> str:
        if self == _own(a):
            raise PermissionError(13, "Permission denied")
        return real(self, *args, **kw)

    monkeypatch.setattr(Path, "read_text", read_text)
    before = store.LOAD_COUNTS["corrupt"]
    assert _restore(a) == {}
    assert store.LOAD_COUNTS["corrupt"] == before + 1
    assert list(tmp_path.glob(_own(a).name + ".corrupt-*")), "renamed aside"


@pytest.mark.parametrize("umask", [0o022, 0o077])
def test_a_new_registry_file_is_0644_whatever_the_umask(tmp_path, umask):
    """K5: mkstemp creates 0600, which would lock a group reader (the MCP server) out."""
    old = os.umask(umask)
    try:
        path = store.save_registry(tmp_path / "paper_mlb_state.json", A_REG)
    finally:
        os.umask(old)
    assert stat.S_IMODE(path.stat().st_mode) == 0o644


def test_an_existing_registry_files_mode_is_kept(tmp_path):
    a = tmp_path / "paper_mlb_state.json"
    path = store.save_registry(a, A_REG)
    path.chmod(0o640)
    store.save_registry(a, B_REG)
    assert stat.S_IMODE(path.stat().st_mode) == 0o640


def test_the_directory_is_fsynced_after_the_replace(tmp_path, monkeypatch):
    """K2: without it a power loss can drop the rename. The fsyncs are observed by what
    they were called on: the temp file, and then its directory."""
    calls: list[str] = []
    real = os.fsync

    def fsync(fd: int) -> None:
        mode = os.fstat(fd).st_mode
        calls.append("dir" if stat.S_ISDIR(mode) else "file" if stat.S_ISREG(mode) else "?")
        real(fd)

    replaced: list[bool] = []
    real_replace = os.replace

    def replace(src: Any, dst: Any) -> None:
        real_replace(src, dst)
        replaced.append(True)
        calls.append("replace")

    monkeypatch.setattr(store.os, "fsync", fsync)
    monkeypatch.setattr(store.os, "replace", replace)
    store.save_registry(tmp_path / "paper_mlb_state.json", A_REG)
    assert calls == ["file", "replace", "dir"]


def test_the_retired_shared_name_is_refused_by_name(tmp_path):
    """K6: the legacy name is filtered explicitly, not only by the naming scheme."""
    with pytest.raises(ValueError, match="retired shared registry"):
        store._refuse_legacy(tmp_path / "signal_registry.json")
    assert store.is_book_registry(tmp_path / "signal_registry.json") is False
    assert store.is_book_registry(tmp_path / "x.json.signal_registry.json") is True


def test_the_registry_dir_resolution(tmp_path):
    """K7/T10: the env override wins; else the repo root by its marker, + data/; else
    None with a reason. A pure function, so CI tests it without the mcp extra."""
    repo = tmp_path / "repo"
    (repo / "src" / "sibyl" / "execution").mkdir(parents=True)
    (repo / "pyproject.toml").write_text("")
    mod = repo / "src" / "sibyl" / "execution" / "signal_registry_store.py"
    mod.write_text("")
    d, how = store.resolve_registry_dir({"SIBYL_SIGNAL_REGISTRY_DIR": "/elsewhere"}, mod)
    assert d == Path("/elsewhere") and "SIBYL_SIGNAL_REGISTRY_DIR" in how
    d, how = store.resolve_registry_dir({}, mod)
    assert d == repo.resolve() / "data" and "pyproject.toml" in how
    bare = tmp_path / "bare" / "x.py"
    bare.parent.mkdir()
    bare.write_text("")
    d, how = store.resolve_registry_dir({}, bare)
    assert d is None and "unset" in how


def test_the_real_module_resolves_to_this_repos_data_dir():
    d, _how = store.resolve_registry_dir({})
    assert d == Path(__file__).resolve().parents[3] / "data"


def test_the_explain_read_searches_subdirectory_books_and_skips_the_rest(tmp_path):
    """K7/T10: books live in data/equities_v8c/ and data/tournament/<name>/ too. The
    search finds them, two directories deep, and skips aside, temp and legacy files
    (gmk has a legacy signal_registry.json in each tournament dir), anything deeper,
    and hidden directories."""
    cid = "KXMLBGAME-26SEP271410LAAMIN-MIN"
    store.save_registry(tmp_path / "equities_v8c" / "paper_state.json", A_REG)
    store.save_registry(tmp_path / "tournament" / "crypto_baseline" / "state.json",
                        {cid: {"side": "no"}})  # fmt: skip
    t = tmp_path / "tournament" / "crypto_baseline"
    (t / "signal_registry.json").write_text(json.dumps({cid: {"side": "LEGACY"}}))
    (t / "state.json.signal_registry.json.corrupt-20260926T120000Z").write_text("{}")
    (t / ".state.json.signal_registry.json.abc.tmp").write_text(json.dumps({cid: {}}))
    deep = t / "one" / "two"
    deep.mkdir(parents=True)
    (deep / "z.json.signal_registry.json").write_text(json.dumps({cid: {"side": "DEEP"}}))
    hidden = tmp_path / ".cache"
    hidden.mkdir()
    (hidden / "h.json.signal_registry.json").write_text(json.dumps({cid: {"side": "HIDDEN"}}))
    assert [str(p.relative_to(tmp_path)) for p in store.book_registry_files(tmp_path)] == [
        "equities_v8c/paper_state.json.signal_registry.json",
        "tournament/crypto_baseline/state.json.signal_registry.json",
    ]
    out = store.explain_contract(tmp_path, cid)
    assert out["found"] is True
    assert out["book"] == "equities_v8c/paper_state.json.signal_registry.json"
    assert out["books"] == {
        "equities_v8c/paper_state.json.signal_registry.json": A_REG[cid],
        "tournament/crypto_baseline/state.json.signal_registry.json": {"side": "no"},
    }


def test_the_explain_read_says_why_it_found_nothing(tmp_path):
    cid = "KX"
    none = store.explain_contract(None, cid)
    assert none["found"] is False and "no signal registry directory" in none["error"]
    missing = store.explain_contract(tmp_path / "nowhere", cid)
    assert missing["found"] is False and "does not exist" in missing["error"]
    empty = store.explain_contract(tmp_path, cid)
    assert empty["found"] is False and "no book signal registry" in empty["error"]


def test_the_mcp_tool_reports_how_it_chose_the_directory(tmp_path, monkeypatch):
    pytest.importorskip("mcp")
    import asyncio

    from sibyl.mcp import server

    store.save_registry(tmp_path / "paper_mlb_state.json", A_REG)
    monkeypatch.setenv("SIBYL_SIGNAL_REGISTRY_DIR", str(tmp_path))
    tool = getattr(server.sibyl_signal_explain, "fn", server.sibyl_signal_explain)
    out = asyncio.run(tool(next(iter(A_REG))))
    assert out["found"] is True and "SIBYL_SIGNAL_REGISTRY_DIR" in out["registry_dir"]


# ── PINS: properties the round-1 verify found unpinned (pass on 97627f7a0) ──────────


def test_two_books_saving_interleaved_each_keep_their_own_file(tmp_path, monkeypatch):
    """T1, the 09-24 failure mode: book B's whole save runs inside book A's. With a temp
    name shared between writers, B's file got A's bytes ("Extra data") or A's save lost
    its temp. Each writer's own temp keeps both files whole and their own."""
    a, b = tmp_path / "paper_mlb_state.json", tmp_path / "paper_weather_state.json"
    fired = _interleave(monkeypatch, lambda: store.save_registry(b, B_REG))
    store.save_registry(a, A_REG)
    assert fired == [True]
    assert json.loads(_own(a).read_text()) == A_REG
    assert json.loads(_own(b).read_text()) == B_REG
    assert _temps(tmp_path) == []


def test_one_book_saving_twice_concurrently_never_corrupts_its_file(tmp_path, monkeypatch):
    """T2: the later replace wins, whole."""
    a = tmp_path / "paper_mlb_state.json"
    fired = _interleave(monkeypatch, lambda: store.save_registry(a, B_REG))
    store.save_registry(a, A_REG)
    assert fired == [True]
    assert json.loads(_own(a).read_text()) == A_REG
    assert _temps(tmp_path) == []


def test_the_temp_file_is_in_the_checkpoints_own_directory(tmp_path, monkeypatch):
    """T3: a temp elsewhere breaks the rename's atomicity (EXDEV across filesystems).
    The system temp dir is pointed away, and the temp is looked for mid-write."""
    book, elsewhere = tmp_path / "book", tmp_path / "elsewhere"
    book.mkdir()
    elsewhere.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(elsewhere))
    seen: list[list[Path]] = []
    _interleave(monkeypatch, lambda: seen.append(_temps(book) + sorted(elsewhere.iterdir())))
    store.save_registry(book / "paper_mlb_state.json", A_REG)
    ((temp,),) = seen
    assert temp.parent == book
    assert temp.name.startswith(f".{_own(book / 'paper_mlb_state.json').name}.")


async def test_a_save_error_in_stop_is_contained(tmp_path, monkeypatch):
    """T6: STOPPING is still notified and the PID file still removed."""

    def boom(*_a: Any, **_k: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(store, "save_registry", boom)
    trader, _ = _make_md_trader([], [])
    trader._config.checkpoint_path = str(tmp_path / "paper_mlb_state.json")
    trader._signal_registry = dict(A_REG)
    notified: list[str] = []
    removed: list[bool] = []
    trader._sd_notify = notified.append
    monkeypatch.setattr(trader, "_remove_pid_file", lambda: removed.append(True))
    await trader.stop()
    assert "STOPPING=1" in notified and removed == [True]


async def test_a_non_json_metadata_value_round_trips_as_text(tmp_path):
    """T7: a datetime in a signal's metadata. The save must not raise (else the stale
    earlier file is reloaded at the next start)."""
    a = tmp_path / "paper_mlb_state.json"
    await _stop_book(a, A_REG)
    when = datetime(2026, 9, 26, 12, 0, tzinfo=UTC)
    await _stop_book(a, {"KX": {"metadata": {"decided_at": when}}})
    assert _restore(a) == {"KX": {"metadata": {"decided_at": str(when)}}}


async def test_a_missing_checkpoint_directory_is_created_at_save(tmp_path):
    """T8."""
    a = tmp_path / "new" / "sub" / "paper_mlb_state.json"
    await _stop_book(a, A_REG)
    assert _restore(a) == A_REG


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
        ("data/paper_mlb_state.json", "data/paper_mlb_state.json.signal_registry.json"),
        (
            "data/equities_v8c/paper_state.json",
            "data/equities_v8c/paper_state.json.signal_registry.json",
        ),
        ("data/state", "data/state.signal_registry.json"),
        # The case is kept (pure path arithmetic, so this holds on a case-insensitive
        # volume too, where the file-level test above drops its x.JSON case).
        ("data/Paper_MLB.JSON", "data/Paper_MLB.JSON.signal_registry.json"),
    ],
)
def test_the_registry_is_named_from_the_books_full_checkpoint_filename(checkpoint, registry):
    assert store.registry_path(checkpoint) == Path(registry)


def test_a_failed_write_leaves_the_previous_file_intact_and_no_temp_behind(tmp_path, monkeypatch):
    a = tmp_path / "paper_mlb_state.json"
    store.save_registry(a, A_REG)

    def boom(src: str, dst: str) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError, match="disk full"):
        store.save_registry(a, B_REG)
    assert json.loads(store.registry_path(a).read_text()) == A_REG
    assert _temps(tmp_path) == []


def test_an_empty_registry_is_saved_so_a_stale_file_is_never_reloaded(tmp_path):
    a = tmp_path / "paper_mlb_state.json"
    store.save_registry(a, A_REG)
    store.save_registry(a, {})
    assert store.load_registry(a) == {}


def test_a_json_file_that_is_not_an_object_is_corrupt(tmp_path):
    a = tmp_path / "paper_mlb_state.json"
    store.registry_path(a).write_text("[1, 2]")
    before = store.LOAD_COUNTS["corrupt"]
    assert store.load_registry(a) == {}
    assert store.LOAD_COUNTS["corrupt"] == before + 1
    assert list(tmp_path.glob("*.corrupt-*")), "renamed aside"


def test_a_second_corrupt_file_never_overwrites_the_first_aside(tmp_path, monkeypatch):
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
    own = _own(a).name
    assert asides == [f"{own}.corrupt-20260926T120000Z", f"{own}.corrupt-20260926T120000Z-1"]
    texts = sorted((tmp_path / n).read_text() for n in asides)
    assert texts == ["{bad one", "{bad two"]


def test_the_counts_are_in_the_stats_and_the_cycle_summary(monkeypatch, caplog):
    monkeypatch.setitem(store.LOAD_COUNTS, "corrupt", 3)
    monkeypatch.setitem(store.LOAD_COUNTS, "aside_failed", 2)
    trader, _ = _make_md_trader([], [])
    assert trader.stats["signal_registry_corrupt_loads"] == 3
    assert trader.stats["signal_registry_aside_failures"] == 2
    import asyncio

    with caplog.at_level("INFO"):
        asyncio.run(trader._poll_cycle())
    assert "registry_corrupt=3 registry_aside_failed=2" in caplog.text


def test_the_explain_read_searches_every_book_and_never_the_shared_file(tmp_path):
    """The MCP ``sibyl_signal_explain`` read: each book's file, the retired shared
    file ignored, an unreadable book reported, aside/temp files not searched."""
    cid = "KXMLBGAME-26SEP271410LAAMIN-MIN"
    store.save_registry(tmp_path / "paper_mlb_state.json", A_REG)
    store.save_registry(tmp_path / "paper_weather_state.json", {**B_REG, cid: {"side": "no"}})
    (tmp_path / "signal_registry.json").write_text(json.dumps({cid: {"side": "SHARED"}}))
    mlb, nhl, wx = (
        _own(tmp_path / f"paper_{b}_state.json").name for b in ("mlb", "nhl", "weather")
    )
    (tmp_path / nhl).write_text("{torn")
    (tmp_path / f"{mlb}.corrupt-20260926T120000Z").write_text(json.dumps({cid: {}}))
    (tmp_path / f".{mlb}.abc.tmp").write_text(json.dumps({cid: {}}))
    out = store.explain_contract(tmp_path, cid)
    assert out["found"] is True and out["signal"] == A_REG[cid]
    assert out["books"] == {mlb: A_REG[cid], wx: {"side": "no"}}
    assert out["unreadable"] == [nhl]
    assert out["book"] == mlb
    assert [p.name for p in store.book_registry_files(tmp_path)] == [mlb, nhl, wx]


async def test_a_shutdown_with_an_empty_registry_clears_the_books_file(tmp_path):
    """Through the real stop(): a book whose positions all settled writes {}, so its next
    restart does not reload the registrations of positions that no longer exist."""
    a = tmp_path / "data" / "paper_mlb_state.json"
    a.parent.mkdir()
    await _stop_book(a, A_REG)
    await _stop_book(a, {})
    assert _restore(a) == {}
