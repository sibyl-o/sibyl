"""Tests for the copy-book shadow-ledger producer (ADR-009 phase 3 follow-up)."""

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
