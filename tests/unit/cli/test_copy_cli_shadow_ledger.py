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
