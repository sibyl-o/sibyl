"""Tests for the copy-book shadow-ledger producer (ADR-013 phase 3 follow-up)."""

from __future__ import annotations

import pytest

from sibyl.cli import copy_cli


def test_copy_producer_noop_without_flag(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("SIBYL_PAPER_LEDGER_SHADOW", raising=False)
    called = []
    import sibyl.learning.paper_ledger as pl

    monkeypatch.setattr(pl, "append_event", lambda *a, **k: called.append(1))
    copy_cli._shadow_ledger_copy_realized("0xtoken", 1234)
    assert called == []


def test_copy_producer_appends_adjustment_with_flag(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("SIBYL_PAPER_LEDGER_SHADOW", "1")
    captured = {}
    import sibyl.learning.paper_ledger as pl

    def _fake_append(event, **k):
        captured["event"] = event
        return True

    monkeypatch.setattr(pl, "append_event", _fake_append)
    copy_cli._shadow_ledger_copy_realized("0xtoken", -750)
    ev = captured["event"]
    assert ev.domain == "copy"
    assert ev.event_type == "adjustment"
    assert ev.contract_id == "0xtoken"
    assert ev.realized_pnl_cents == -750


def test_copy_producer_failsoft(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("SIBYL_PAPER_LEDGER_SHADOW", "1")
    import sibyl.learning.paper_ledger as pl

    def _boom(*a, **k):
        raise RuntimeError("pg down")

    monkeypatch.setattr(pl, "append_event", _boom)
    # Must not raise — the copy loop must never break on a shadow append.
    copy_cli._shadow_ledger_copy_realized("0xtoken", 500)


# ── cumulative-realized restore (fix: per-session reset → drift) ──────


def test_restore_copy_realized_from_state(tmp_path):
    import json

    p = tmp_path / "paper_copy_trader_state.json"
    p.write_text(json.dumps({"realized_pnl_cents": 410, "unrealized_pnl_cents": 0}))
    assert copy_cli._restore_copy_realized_cents(p) == 410


def test_restore_copy_realized_missing_file_is_zero(tmp_path):
    assert copy_cli._restore_copy_realized_cents(tmp_path / "nope.json") == 0


def test_restore_copy_realized_corrupt_is_zero(tmp_path):
    p = tmp_path / "bad.json"
    p.write_text("{not json")
    assert copy_cli._restore_copy_realized_cents(p) == 0


def test_restore_copy_realized_missing_key_is_zero(tmp_path):
    import json

    p = tmp_path / "state.json"
    p.write_text(json.dumps({"unrealized_pnl_cents": 5}))
    assert copy_cli._restore_copy_realized_cents(p) == 0


# ── checkpoint durability (fix: flush realized on every exit + on shutdown,
#    not only the 60s heartbeat, or an exit landing between heartbeat and a
#    SIGTERM is lost from the checkpoint while it survives in the append-only
#    ledger — a monotonic realized-PnL drift the ADR-013 soak flags) ─────────


def test_write_copy_state_roundtrips_realized(tmp_path):
    # The load-bearing contract: what _write_copy_state persists is exactly what
    # the next boot restores. A mismatch here IS the fold-vs-checkpoint drift.
    p = tmp_path / "paper_copy_trader_state.json"
    copy_cli._write_copy_state(
        p,
        bankroll_cents=1_000_000,
        realized_cents=15820,
        unrealized_cents=-25,
        orders_placed=42,
        winning_trades=30,
        closed_trades=40,
        positions={"0xa": 5, "0xb": 0},
        kill_switch_active=False,
    )
    assert copy_cli._restore_copy_realized_cents(p) == 15820


def test_write_copy_state_persists_all_fields(tmp_path):
    import json

    p = tmp_path / "state.json"
    copy_cli._write_copy_state(
        p,
        bankroll_cents=2_500_000,
        realized_cents=350,
        unrealized_cents=17,
        orders_placed=9,
        winning_trades=4,
        closed_trades=6,
        positions={"0xa": 5, "0xb": 0, "0xc": 3},
        kill_switch_active=True,
    )
    d = json.loads(p.read_text())
    assert d["realized_pnl_cents"] == 350
    assert d["unrealized_pnl_cents"] == 17
    assert d["closed_trades"] == 6
    assert d["winning_trades"] == 4
    assert d["kill_switch_active"] is True
    assert d["initial_equity_cents"] == 2_500_000
    # zero / closed positions are dropped from the snapshot
    assert d["positions"] == {"0xa": 5, "0xc": 3}


def test_write_copy_state_failsoft(tmp_path, monkeypatch):
    # Must never raise into the copy loop, even if the disk write fails.
    import pathlib

    def _boom(self, *a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(pathlib.Path, "write_text", _boom)
    copy_cli._write_copy_state(
        tmp_path / "state.json",
        bankroll_cents=0,
        realized_cents=1,
        unrealized_cents=0,
        orders_placed=0,
        winning_trades=0,
        closed_trades=0,
        positions={},
        kill_switch_active=False,
    )  # no exception


def test_write_copy_state_replace_failure_preserves_prior(tmp_path, monkeypatch):
    # Atomicity guarantee: if the replace fails, the PRIOR good checkpoint must
    # survive intact (no torn write over it), the call stays fail-soft, and the
    # stale temp file is tidied.
    import pathlib

    p = tmp_path / "state.json"
    copy_cli._write_copy_state(
        p,
        bankroll_cents=0,
        realized_cents=15470,
        unrealized_cents=0,
        orders_placed=0,
        winning_trades=0,
        closed_trades=0,
        positions={},
        kill_switch_active=False,
    )
    assert copy_cli._restore_copy_realized_cents(p) == 15470

    def _boom(self, target):
        raise OSError("replace failed")

    monkeypatch.setattr(pathlib.Path, "replace", _boom)
    copy_cli._write_copy_state(
        p,
        bankroll_cents=0,
        realized_cents=99999,
        unrealized_cents=0,
        orders_placed=0,
        winning_trades=0,
        closed_trades=0,
        positions={},
        kill_switch_active=False,
    )  # must not raise
    # Prior value intact (the failed write did not corrupt it)...
    assert copy_cli._restore_copy_realized_cents(p) == 15470
    # ...and the stale temp file was cleaned up.
    assert not (tmp_path / "state.json.tmp").exists()


def test_persist_sequence_keeps_checkpoint_at_running_realized(tmp_path):
    # The durability contract the fix guarantees: persisting after EVERY exit
    # keeps the restored realized exactly equal to the running total. A missing
    # persist (the original bug) is the only way the checkpoint can fall behind
    # the ledger's running sum.
    p = tmp_path / "paper_copy_trader_state.json"
    running = 0
    for pnl in (500, -150, 350, 720):  # a sequence of exits
        running += pnl
        copy_cli._write_copy_state(
            p,
            bankroll_cents=0,
            realized_cents=running,
            unrealized_cents=0,
            orders_placed=0,
            winning_trades=0,
            closed_trades=0,
            positions={},
            kill_switch_active=False,
        )
        # A restart at THIS instant restores the exact running total — no drift.
        assert copy_cli._restore_copy_realized_cents(p) == running


# ───────── boot-time ledger→checkpoint reconciliation (2026-07-12) ─────────


def test_restore_copy_adopts_ledger_fold_under_canonical_gate(
    tmp_path, monkeypatch: pytest.MonkeyPatch
):
    """The +350c drift shape: an exit's adjustment reached the append-only
    ledger but the checkpoint flush was lost (SIGKILL window). Under the
    phase-5 cutover gate the ledger's fold wins at boot."""
    import json
    from datetime import UTC, datetime

    import sibyl.learning.paper_ledger as pl

    monkeypatch.setenv("SIBYL_PAPER_LEDGER_CANONICAL", "1")
    p = tmp_path / "paper_copy_trader_state.json"
    p.write_text(json.dumps({"realized_pnl_cents": 15703}))
    ts = datetime(2026, 7, 9, tzinfo=UTC)
    events = [
        pl.LedgerEvent("copy", "adjustment", "0xaaa", "", 0, 0, ts, "k1", realized_pnl_cents=15703),
        pl.LedgerEvent("copy", "adjustment", "0xbbb", "", 0, 0, ts, "k2", realized_pnl_cents=350),
    ]
    monkeypatch.setattr(pl, "load_events", lambda *a, **k: events)
    assert copy_cli._restore_copy_realized_cents(p) == 16053


def test_restore_copy_adopts_downward_under_gate_too(
    tmp_path, monkeypatch: pytest.MonkeyPatch
):
    """A LOSING exit lost in the crash window must also reconcile under the
    gate — fold wins in both directions, not a max()."""
    import json
    from datetime import UTC, datetime

    import sibyl.learning.paper_ledger as pl

    monkeypatch.setenv("SIBYL_PAPER_LEDGER_CANONICAL", "1")
    p = tmp_path / "paper_copy_trader_state.json"
    p.write_text(json.dumps({"realized_pnl_cents": 500}))
    ts = datetime(2026, 7, 9, tzinfo=UTC)
    events = [
        pl.LedgerEvent("copy", "adjustment", "0xaaa", "", 0, 0, ts, "k1", realized_pnl_cents=500),
        pl.LedgerEvent("copy", "adjustment", "0xbbb", "", 0, 0, ts, "k2", realized_pnl_cents=-120),
    ]
    monkeypatch.setattr(pl, "load_events", lambda *a, **k: events)
    assert copy_cli._restore_copy_realized_cents(p) == 380


def test_restore_copy_keeps_checkpoint_without_gate(
    tmp_path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    """ADR-013: checkpoints stay canonical until the phase-5 cutover. Un-gated,
    a mismatch is a loud WARNING, never a silent authority inversion — an
    unseeded/truncated ledger must not clobber a real baseline at boot."""
    import json
    import logging as _logging
    from datetime import UTC, datetime

    import sibyl.learning.paper_ledger as pl

    monkeypatch.delenv("SIBYL_PAPER_LEDGER_CANONICAL", raising=False)
    p = tmp_path / "paper_copy_trader_state.json"
    p.write_text(json.dumps({"realized_pnl_cents": 15703}))
    ts = datetime(2026, 7, 9, tzinfo=UTC)
    # Unseeded-ledger shape: only the post-crash exit, no baseline.
    events = [
        pl.LedgerEvent("copy", "adjustment", "0xbbb", "", 0, 0, ts, "k2", realized_pnl_cents=350),
    ]
    monkeypatch.setattr(pl, "load_events", lambda *a, **k: events)
    with caplog.at_level(_logging.WARNING, logger="copy_trader"):
        assert copy_cli._restore_copy_realized_cents(p) == 15703
    assert any("keeping the checkpoint" in r.message for r in caplog.records)


def test_restore_copy_keeps_checkpoint_when_ledger_empty(
    tmp_path, monkeypatch: pytest.MonkeyPatch
):
    """PG down / shadow never enabled → empty log → checkpoint stands (fail-soft)."""
    import json

    import sibyl.learning.paper_ledger as pl

    p = tmp_path / "paper_copy_trader_state.json"
    p.write_text(json.dumps({"realized_pnl_cents": 777}))
    monkeypatch.setattr(pl, "load_events", lambda *a, **k: [])
    assert copy_cli._restore_copy_realized_cents(p) == 777


def test_restore_copy_reconcile_failsoft_on_ledger_error(
    tmp_path, monkeypatch: pytest.MonkeyPatch
):
    import json

    import sibyl.learning.paper_ledger as pl

    p = tmp_path / "paper_copy_trader_state.json"
    p.write_text(json.dumps({"realized_pnl_cents": 42}))

    def _boom(*a, **k):
        raise RuntimeError("pg exploded")

    monkeypatch.setattr(pl, "load_events", _boom)
    assert copy_cli._restore_copy_realized_cents(p) == 42
