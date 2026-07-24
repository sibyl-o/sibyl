"""Tests for incident signature normalization (pure)."""

from __future__ import annotations

import pytest

from sibyl.monitoring.incident_signature import (
    canonical_scope,
    compute_signature,
    template_reason,
)


def test_canonical_scope_folds_case_and_trims():
    assert canonical_scope("  IBKR ") == "ibkr"
    assert canonical_scope(None) == ""
    assert canonical_scope("Alpaca") == "alpaca"


def test_template_reason_strips_volatile_tokens():
    # Numbers, percentages, and ids collapse so recurrences share a signature.
    a = template_reason("drawdown -8.1% (equity: $92000)")
    b = template_reason("drawdown -8.4% (equity: $88123)")
    assert a == b
    assert "<n>" in a  # magnitudes replaced by <n> placeholder


def test_template_reason_strips_uuid_and_hex():
    a = template_reason("order 3f2a9c1e-0b7d-4a11-9c2e-aaaa failed")
    b = template_reason("order 91bc77de-1111-2222-3333-bbbb failed")
    assert a == b


def test_signature_stable_across_volatile_recurrence():
    h1, _ = compute_signature("ledger_drift", "crypto", "kraken", "drift 3.50 at 12:01:02")
    h2, _ = compute_signature("ledger_drift", "crypto", "Kraken", "drift 4.10 at 13:59:59")
    assert h1 == h2  # entity case-folded + magnitudes/time stripped


def test_signature_distinguishes_entity_and_type():
    h_kraken, _ = compute_signature("broker_connectivity", "crypto", "kraken", "down")
    h_ibkr, _ = compute_signature("broker_connectivity", "futures", "ibkr", "down")
    assert h_kraken != h_ibkr


def test_signature_debug_is_human_readable():
    _, dbg = compute_signature("ledger_drift", "crypto", "kraken", "drift 3.50")
    assert "ledger_drift" in dbg and "crypto" in dbg and "kraken" in dbg


def test_signature_distinguishes_event_type_alone():
    # Same domain/entity/reason; only event_type differs -> different hash.
    h1, _ = compute_signature("ledger_drift", "crypto", "kraken", "problem")
    h2, _ = compute_signature("broker_connectivity", "crypto", "kraken", "problem")
    assert h1 != h2


def test_signature_stable_across_large_digit_magnitudes():
    # A 7-digit and an 8-digit all-numeric magnitude must template identically
    # (cents values >= $100k are >=8 digits — they must still dedupe).
    a = template_reason("equity=9200000")  # 7 digits
    b = template_reason("equity=92000000")  # 8 digits
    assert a == b


@pytest.mark.parametrize(
    "a,b",
    [
        ("equity=9200000", "equity=99999999"),  # 7- vs 8-digit cents magnitude (>=$100k)
        ("id 3f2a9c1e-0b7d-4a11-9c2e-aaaa done", "id 91bc77de-1111-2222-3333-bbbb done"),  # UUID
        ("pid 12345 crashed", "pid 98 crashed"),  # PID
        ("at 2026-07-24 13:01:02", "at 2026-01-01 09:59:59"),  # date + time
        ("hash a1b2c3d4e5 ok", "hash ffffffffff ok"),  # pure-hex >=8 (has letters)
        ("count 42 items", "count 7 items"),  # pure-digit <8
    ],
)
def test_template_reason_collapses_volatile_token_families(a, b):
    assert template_reason(a) == template_reason(b)


@pytest.mark.parametrize(
    "a,b",
    [
        ("disk full", "network down"),
        ("broker kraken down", "broker alpaca down"),
    ],
)
def test_template_reason_keeps_structurally_distinct_messages_distinct(a, b):
    assert template_reason(a) != template_reason(b)
