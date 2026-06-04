"""Tests for the residual-book shadow-ledger producers wired in ADR-013 PR-C.

The VRP and Kalshi-MM paper books bypass LiveTrader, so each got its own
``_shadow_ledger_realized`` that appends an ``adjustment`` event on every close.
These pin the two things a producer bug would get wrong: the ledger DOMAIN (the
MM book must be ``mm_<domain>`` to match the soak's filename-derived domain) and
the field mapping. The producer methods are exercised in isolation (no heavy
trader __init__) with ``append_event`` captured.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest


def _load_script(name: str):
    path = Path(__file__).resolve().parents[3] / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_vrp_producer_appends_vrp_adjustment(monkeypatch: pytest.MonkeyPatch):
    vrp = _load_script("paper_vrp")
    captured = []
    monkeypatch.setattr(
        "sibyl.learning.paper_ledger.append_event",
        lambda ev, **k: (captured.append(ev), True)[1],
    )
    monkeypatch.setenv("SIBYL_PAPER_LEDGER_SHADOW", "1")

    trader = object.__new__(vrp.VRPPaperTrader)  # skip __init__ (needs clients)
    trader._shadow_ledger_realized("VRP-yes-20260602", "yes", 10, 55, 120)

    assert len(captured) == 1
    ev = captured[0]
    assert ev.domain == "vrp"
    assert ev.event_type == "adjustment"
    assert ev.contract_id == "VRP-yes-20260602"
    assert ev.realized_pnl_cents == 120
    assert ev.quantity == 10
    assert ev.price_cents == 55


def test_mm_producer_domain_is_mm_prefixed(monkeypatch: pytest.MonkeyPatch):
    """The MM book writes paper_mm_<domain>_state.json, so the soak derives
    domain ``mm_<domain>`` — the producer MUST match or the fold never finds it."""
    mm = _load_script("paper_mm_kalshi")
    captured = []
    monkeypatch.setattr(
        "sibyl.learning.paper_ledger.append_event",
        lambda ev, **k: (captured.append(ev), True)[1],
    )
    monkeypatch.setenv("SIBYL_PAPER_LEDGER_SHADOW", "1")

    trader = object.__new__(mm.PaperMMTrader)
    trader._domain = "economics"
    trader._shadow_ledger_realized("KXFED-26JUN", "no", 5, 48, -200)

    assert len(captured) == 1
    ev = captured[0]
    assert ev.domain == "mm_economics"
    assert ev.event_type == "adjustment"
    assert ev.realized_pnl_cents == -200
    assert ev.quantity == 5


def test_producers_noop_when_shadow_off(monkeypatch: pytest.MonkeyPatch):
    vrp = _load_script("paper_vrp")
    captured = []
    monkeypatch.setattr(
        "sibyl.learning.paper_ledger.append_event",
        lambda ev, **k: (captured.append(ev), True)[1],
    )
    monkeypatch.delenv("SIBYL_PAPER_LEDGER_SHADOW", raising=False)
    trader = object.__new__(vrp.VRPPaperTrader)
    trader._shadow_ledger_realized("X", "yes", 1, 50, 10)
    assert captured == []
