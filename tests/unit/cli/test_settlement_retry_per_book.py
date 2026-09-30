"""#2165 (c): each book keeps its own settlement-bus retry file and tracker file.

``create_settlement_subscribers`` keyed both by the sorted DOMAIN names, so two books of
one domain (two processes) rewrote one ``data/settlement_bus_retry/<domain>.jsonl``
through one fixed temp name, and one ``data/per_model_tracker/<domain>.json``, where the
last writer's counts replaced the other's. The files are per BOOK now, named
``<domains>@<kind>.<basename>.<sha256(canonical path)[:12]>``:

- ``ckpt``: the book's checkpoint path, when it has one;
- ``cfg``: otherwise its ``--config`` path (two gmk equities units have no checkpoint
  and distinct configs);
- neither: nothing is persisted, with a WARNING; never the bare domain file.

The canonical path is normalised lexically and made relative to the cwd when it lies
under it, and the hash covers the whole of it, so distinct paths are distinct books.

The retry file is not replayed today (``replay_events`` has no caller, #2418), and gmk's
retry files are all empty (2026-09-30T01:01:28Z), so this removes the race before
anyone wires replay. The bus is captured from the REAL ``create_live_trader`` (or the
real ``sibyl run``) at the bus factory's return, so the call site is what is tested.
"""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from sibyl.learning.settlement_bus import SettlementBus, SettlementEvent


class _Stop(BaseException):
    """Ends the trader's construction once the bus exists: nothing after it is under
    test. A BaseException, so `sibyl run`'s `except Exception` does not turn it into an
    exit."""


def _capture(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, list[Any]]]:
    import sibyl.cli.factory as f

    real = f.create_settlement_subscribers  # the conftest shim closes its workers
    built: list[tuple[Any, list[Any]]] = []

    def capture(*args: Any, **kwargs: Any) -> Any:
        # The in-process bus: the PG choice is not under test, and the retry path is
        # decided before it.
        built.append(real(*args, **{**kwargs, "enable_pg_bus": False}))
        raise _Stop

    monkeypatch.setattr(f, "create_settlement_subscribers", capture)
    return built


def _book_bus(checkpoint: str, monkeypatch: pytest.MonkeyPatch) -> Any:
    return _book_bus_and_subs(checkpoint, monkeypatch)[0]


def _book_bus_and_subs(checkpoint: str, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, list[Any]]:
    """Through the real create_live_trader, with no config path (the soak and arb
    callers pass none)."""
    import sibyl.cli.factory as f
    from sibyl.config.schema import RiskConfig, SibylConfig, TraderConfig

    real = f.create_settlement_subscribers
    built = _capture(monkeypatch)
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


def _run_bus_and_subs(config: str, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, list[Any]]:
    """Through the real `sibyl run --config <config>`, with the config cascade isolated
    (no system, user or project file, no SIBYL_CONFIG)."""
    import sibyl.cli.factory as f
    import sibyl.config.loader as loader
    import sibyl.log_config as log_config
    from sibyl.cli.trading import run_impl

    # Each name literal: check_test_api_drift resolves a setattr target statically.
    nowhere = Path("/nonexistent/sibyl-test")
    monkeypatch.setattr(loader, "_SYSTEM_CONFIG", nowhere / "system.toml")
    monkeypatch.setattr(loader, "_USER_CONFIG", nowhere / "user.toml")
    monkeypatch.setattr(loader, "_PROJECT_CONFIG", nowhere / "sibyl.toml")
    monkeypatch.delenv("SIBYL_CONFIG", raising=False)
    monkeypatch.setattr(log_config, "configure_logging", lambda *a, **k: None)
    real = f.create_settlement_subscribers
    built = _capture(monkeypatch)
    with pytest.raises(_Stop):
        run_impl(
            strategy="directional",
            domain="nfl",
            exchange="paper",
            paper=True,
            config=config,
            log_level="INFO",
            log_format=None,
            streaming=False,
            ppo_tuner=False,
            yes=True,
        )
    monkeypatch.setattr(f, "create_settlement_subscribers", real)
    ((bus, subs),) = built
    return bus, subs


def _write_config(path: Path, checkpoint: str | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    trader = 'mode = "paper"\n' + (f'checkpoint_path = "{checkpoint}"\n' if checkpoint else "")
    path.write_text(f"[trader]\n{trader}\n[risk]\nbankroll_cents = 50000\n")


def _tracker(subs: list[Any]) -> Any:
    from sibyl.learning.model_tracker import PerModelTracker

    (tracker,) = [s for s in subs if isinstance(s, PerModelTracker)]
    return tracker


_NAME = re.compile(
    r"^(?P<domains>[a-z_]+)@(?P<kind>ckpt|cfg)\.(?P<base>.+)\.(?P<digest>[0-9a-f]{12})"
    r"\.(?P<ext>jsonl|json)$"
)


def _parts(name: str) -> dict[str, str]:
    m = _NAME.match(name)
    assert m, f"not <domains>@<kind>.<basename>.<digest12>.<ext>: {name!r}"
    return m.groupdict()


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


# ── One book per checkpoint path ──────────────────────────────────────────────────────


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


def test_the_files_are_named_from_the_books_checkpoint(tmp_path, monkeypatch):
    """Readable: the domain set, the kind and the checkpoint's own filename, so x.json
    and x.bak are two books (the #2365 rule); then the path's digest."""
    monkeypatch.chdir(tmp_path)
    for checkpoint, base in (("data/x.json", "x.json"), ("data/x.bak", "x.bak")):
        bus, subs = _book_bus_and_subs(checkpoint, monkeypatch)
        retry, tracker = (
            _parts(bus._persistence_path.name),
            _parts(_tracker(subs)._persist_path.name),
        )
        assert (retry["domains"], retry["kind"], retry["base"], retry["ext"]) == (
            "nfl", "ckpt", base, "jsonl"
        )  # fmt: skip
        assert (tracker["kind"], tracker["base"], tracker["digest"], tracker["ext"]) == (
            "ckpt", base, retry["digest"], "json"
        )  # fmt: skip


@pytest.mark.parametrize(
    "paths",
    [
        ("data/a/x.json", "data/b/x.json"),
        ("data/a__b.json", "data/a/b.json", "data__a/b.json"),
        ("/abs/x.json", "abs/x.json"),
    ],
    ids=["one basename, two directories", "the __ encoding", "a leading slash"],
)
def test_distinct_checkpoint_paths_are_distinct_books(paths, tmp_path, monkeypatch):
    """The collisions the review found: "/"→"__" joined the second group, and a stripped
    leading "/" joined the third. The digest covers the whole canonical path."""
    monkeypatch.chdir(tmp_path)
    retry, trackers = set(), set()
    for p in paths:
        bus, subs = _book_bus_and_subs(p, monkeypatch)
        retry.add(bus._persistence_path.name)
        trackers.add(_tracker(subs)._persist_path.name)
    assert len(retry) == len(paths) and len(trackers) == len(paths), (retry, trackers)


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
    assert len(names) == 1, names
    assert _parts(names.pop())["base"] == "x.json"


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
    monkeypatch.chdir(tmp_path)
    bus_a, subs_a = _book_bus_and_subs("data/paper_nfl_state.json", monkeypatch)
    bus_b, subs_b = _book_bus_and_subs("data/paper_nfl_cohort_state.json", monkeypatch)
    ta, tb = _tracker(subs_a), _tracker(subs_b)
    assert ta._persist_path != tb._persist_path
    bus_a.publish(_event("KXNFL-A"))
    bus_b.publish(_event("KXNFL-B"))
    for tracker in (ta, tb):
        data = json.loads(Path(tracker._persist_path).read_text())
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


# ── A book without a checkpoint: its config, or nothing ───────────────────────────────


def test_two_books_without_a_checkpoint_are_keyed_by_their_config(tmp_path, monkeypatch):
    """The live collision (gmk): sibyl-equities-paper (--config
    /etc/sibyl/paper-equities-alpaca.toml) and sibyl-paper-equities (--config
    configs/paper_equities.toml) have no checkpoint_path, so both keyed to one domain
    file in one cwd. Through the real `sibyl run --config`, each is its config's book."""
    monkeypatch.chdir(tmp_path)
    relative = "configs/paper_equities.toml"
    absolute = tmp_path / "etc" / "paper-equities-alpaca.toml"
    _write_config(tmp_path / relative)
    _write_config(absolute)
    books = [_run_bus_and_subs(c, monkeypatch) for c in (relative, str(absolute))]
    retry = [bus._persistence_path for bus, _ in books]
    trackers = [_tracker(subs)._persist_path for _, subs in books]
    assert retry[0] != retry[1] and trackers[0] != trackers[1], (retry, trackers)
    assert [(_parts(p.name)["kind"], _parts(p.name)["base"]) for p in retry] == [
        ("cfg", "paper_equities.toml"),
        ("cfg", "paper-equities-alpaca.toml"),
    ]


def test_a_checkpoint_keys_the_book_even_when_a_config_is_given(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _write_config(tmp_path / "configs" / "c.toml", checkpoint="data/c_state.json")
    bus, _ = _run_bus_and_subs("configs/c.toml", monkeypatch)
    assert (_parts(bus._persistence_path.name)["kind"], _parts(bus._persistence_path.name)["base"]) == (
        "ckpt", "c_state.json"
    )  # fmt: skip


def test_a_book_with_neither_is_not_persisted_and_says_so(tmp_path, monkeypatch, caplog):
    """No checkpoint and no config path: nothing is keyed by the bare domain (that file is
    shared by every such process), so nothing is persisted, and a WARNING names it."""
    monkeypatch.chdir(tmp_path)
    with caplog.at_level(logging.WARNING, logger="sibyl.cli.factory"):
        bus, subs = _book_bus_and_subs("", monkeypatch)
    assert bus._persistence_path is None and _tracker(subs)._persist_path is None
    assert any(
        "NOT persisted" in r.getMessage() and "nfl" in r.getMessage() for r in caplog.records
    ), [r.getMessage() for r in caplog.records]
