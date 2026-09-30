"""#2165 (c): two books of one domain keep separate settlement-bus retry files and tracker
files, keyed by each book's checkpoint PATH.

``create_settlement_subscribers`` keyed the bus's retry file by the sorted DOMAIN names, so
the two weather books (two processes) both rewrote ``data/settlement_bus_retry/weather.jsonl``
from their own in-memory queues, through one fixed ``weather.jsonl.tmp``: each could clobber
the other's pending retries. The file is per BOOK now, keyed by the book's full checkpoint
filename (as #2365 keyed signal registries), and the temp name is per process.

The file is not replayed today (``replay_events`` has no caller, #2418), and gmk's retry files
are all empty (2026-09-30T01:01:28Z), so this removes the race before anyone wires replay.

The bus is captured from the REAL ``create_live_trader`` at the bus factory's return, so the
call site is what is tested, not a parameter nobody passes.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from sibyl.learning.settlement_bus import SettlementBus, SettlementEvent


class _Stop(Exception):
    """Ends create_live_trader once the bus exists: nothing after it is under test."""


def _book_bus(checkpoint: str, monkeypatch: pytest.MonkeyPatch) -> Any:
    return _book_bus_and_subs(checkpoint, monkeypatch)[0]


def _book_bus_and_subs(checkpoint: str, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, list[Any]]:
    import sibyl.cli.factory as f
    from sibyl.config.schema import RiskConfig, SibylConfig, TraderConfig

    real = f.create_settlement_subscribers  # the conftest shim closes its workers
    built: list[Any] = []

    def capture(*args: Any, **kwargs: Any) -> Any:
        # The in-process bus: the PG choice is not under test, and the retry path is
        # decided before it.
        bus, subs = real(*args, **{**kwargs, "enable_pg_bus": False})
        built.append((bus, subs))
        raise _Stop

    monkeypatch.setattr(f, "create_settlement_subscribers", capture)
    cfg = SibylConfig(
        risk=RiskConfig(bankroll_cents=50_000),
        domains={},
        trader=TraderConfig(mode="paper", contract_ids=[], checkpoint_path=checkpoint),
    )
    with pytest.raises(_Stop):
        f.create_live_trader(
            cfg, strategy="directional", domain="nfl", exchange="paper", paper=True
        )
    monkeypatch.setattr(f, "create_settlement_subscribers", real)
    ((bus, subs),) = built
    return bus, subs


def _tracker(subs: list[Any]) -> Any:
    from sibyl.learning.model_tracker import PerModelTracker

    (tracker,) = [s for s in subs if isinstance(s, PerModelTracker)]
    return tracker


def _event(contract: str) -> SettlementEvent:
    return SettlementEvent(
        contract_id=contract,
        predicted_prob=0.6,
        outcome=True,
        realized_pnl_cents=100,
        side="yes",
        domain="nfl",
        settled_at=datetime.now(UTC),
    )


class _Failing:
    def on_settlement(self, event: SettlementEvent) -> None:
        raise RuntimeError("subscriber down")


def _pending(path: Path) -> list[str]:
    if not path.exists():
        return []
    return [json.loads(line)["event"]["contract_id"] for line in path.read_text().splitlines()]


# ── RED on 666e9bd1f ─────────────────────────────────────────────────────────────────


def test_two_books_of_one_domain_keep_their_own_retry_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    a = _book_bus("data/paper_nfl_state.json", monkeypatch)
    b = _book_bus("data/paper_nfl_cohort_state.json", monkeypatch)
    assert a._persistence_path != b._persistence_path
    for bus, contract in ((a, "KXNFL-A"), (b, "KXNFL-B")):
        bus.subscribe(_Failing())
        bus.publish(_event(contract))
    assert _pending(a._persistence_path) == ["KXNFL-A"]
    assert _pending(b._persistence_path) == ["KXNFL-B"]


def test_the_retry_file_is_named_from_the_books_checkpoint_path(tmp_path, monkeypatch):
    """x.json and x.bak are two books (the #2365 rule), and the domain stays in the name."""
    monkeypatch.chdir(tmp_path)
    json_bus = _book_bus("data/x.json", monkeypatch)
    bak_bus = _book_bus("data/x.bak", monkeypatch)
    assert json_bus._persistence_path.name == "nfl@data__x.json.jsonl"
    assert bak_bus._persistence_path.name == "nfl@data__x.bak.jsonl"


def test_one_basename_in_two_directories_is_two_books(tmp_path, monkeypatch):
    """The panel's collision: data/a/x.json and data/b/x.json share a basename, not a
    file. Keyed by the PATH, they keep separate retry files."""
    monkeypatch.chdir(tmp_path)
    a = _book_bus("data/a/x.json", monkeypatch)
    b = _book_bus("data/b/x.json", monkeypatch)
    assert a._persistence_path != b._persistence_path
    assert a._persistence_path.name == "nfl@data__a__x.json.jsonl"


def test_one_path_spelled_four_ways_is_one_book(tmp_path, monkeypatch):
    """./data/x.json, data/sub/../x.json, data/x.json and its absolute form under the cwd
    name one checkpoint, so one retry file. (pathlib alone drops the "./"; only the ".."
    spelling needs the normalisation.)"""
    monkeypatch.chdir(tmp_path)
    spellings = (
        "./data/x.json",
        "data/sub/../x.json",
        "data/x.json",
        str(tmp_path / "data" / "x.json"),
    )
    names = {_book_bus(s, monkeypatch)._persistence_path.name for s in spellings}
    assert names == {"nfl@data__x.json.jsonl"}


def test_the_temp_file_is_per_process(tmp_path, monkeypatch):
    """Two writers of one path must not share a temp name either."""
    import sibyl.learning.settlement_bus as sb

    opened: list[str] = []
    real_open = open

    def recording_open(path: Any, mode: str = "r", *a: Any, **k: Any) -> Any:
        if "w" in mode:
            opened.append(str(path))
        return real_open(path, mode, *a, **k)

    monkeypatch.setattr(sb, "open", recording_open, raising=False)
    bus = SettlementBus(persistence_path=tmp_path / "nfl.jsonl")
    bus.subscribe(_Failing())
    bus.publish(_event("KXNFL-A"))
    assert opened == [str(tmp_path / f"nfl.jsonl.{os.getpid()}.tmp")], opened
    assert _pending(tmp_path / "nfl.jsonl") == ["KXNFL-A"]


def test_two_books_of_one_domain_keep_their_own_tracker_counts(tmp_path, monkeypatch):
    """The clobber the review's verify reproduced: each trader's tracker counts only its
    own settlements (the PG bus delivers other processes' events only after
    PgEventBus.start(), which no trader calls), and both rewrote one per-domain file, so
    the last writer's counts replaced the other's. Per book, each file keeps its own."""
    import json as _json

    monkeypatch.chdir(tmp_path)
    bus_a, subs_a = _book_bus_and_subs("data/paper_nfl_state.json", monkeypatch)
    bus_b, subs_b = _book_bus_and_subs("data/paper_nfl_cohort_state.json", monkeypatch)
    ta, tb = _tracker(subs_a), _tracker(subs_b)
    assert ta._persist_path != tb._persist_path
    bus_a.publish(_event("KXNFL-A"))
    bus_b.publish(_event("KXNFL-B"))
    for tracker in (ta, tb):
        data = _json.loads(Path(tracker._persist_path).read_text())
        assert data["domains"]["nfl"]["n_predictions"] == 1, tracker._persist_path


#: gmk (read-only, 2026-09-30T02:03:26Z): three equities books whose checkpoints share the
#: basename paper_state.json (the tournament template names every slot's file that).
EQUITIES_BOOKS = (
    "data/tournament/equities_baseline/paper_state.json",
    "data/tournament/equities_v8c_shadow/paper_state.json",
    "data/equities_v8c/paper_state.json",
)


def test_three_books_sharing_a_basename_keep_separate_files(tmp_path, monkeypatch):
    """The equities shape, through the real trader factory (the domain is not what
    matters: the key is the checkpoint path)."""
    monkeypatch.chdir(tmp_path)
    retry, trackers = set(), set()
    for checkpoint in EQUITIES_BOOKS:
        bus, subs = _book_bus_and_subs(checkpoint, monkeypatch)
        retry.add(bus._persistence_path)
        trackers.add(_tracker(subs)._persist_path)
    assert len(retry) == 3 and len(trackers) == 3, (retry, trackers)


# ── CONTROLS (pass on 666e9bd1f too) ───────────────────────────────────────────────────


def test_control_a_book_without_a_checkpoint_keeps_the_domain_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    bus = _book_bus("", monkeypatch)
    assert bus._persistence_path == Path("data") / "settlement_bus_retry" / "nfl.jsonl"
