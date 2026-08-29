"""#2012 — absence of an integrity control is not permission to skip it.

The old test was `os.environ.get("SIBYL_PAPER_LEDGER_SHADOW") != "1"`, which
collapsed two very different states into one branch:

    the operator turned mirroring OFF        -> an assertion
    nobody said anything                     -> unknown intent

A production daemon that never had the variable, or lost it across a restart,
therefore mirrored NOTHING while advancing its checkpoint — the LARGEST possible
divergence, given the WEAKEST response. That is the leading hypothesis for the
original −5906c gap (#2007), which is unrepairable because the checkpoint keeps
no per-realization detail.

Six of seven reviewers rated it HIGH. The consulted panel's shape is used here:
option 1's evidence trigger at option 3's placement. Three refinements came from
that consult and each has a test below —

  * THREE-VALUED read. An earlier draft counted rows and would have fail-softed
    a PG error to "no rows", inverting the guard on the exact path it exists
    for. Unknown is not empty.
  * CHECKPOINT as a second signal. Rows can be truncated; the checkpoint
    survives, so a reseed-to-empty cannot silently disarm the guard.
  * TRI-STATE the variable rather than inventing a production profile. Explicit
    `off` stays a legal, honoured escape hatch — that is what keeps a dev box
    restored from a production dump workable.

Placement is STARTUP, not per-cycle, and the reason is structural: the
environment is fixed at exec, so the condition is a process-lifetime constant. A
boot check is complete, not a sample — and a per-cycle refusal would leave
systemd showing a healthy unit while the book silently declined to save.
"""

from __future__ import annotations

import logging

import pytest

from sibyl.trading.equities_value import (
    EquitiesValueConfig,
    EquitiesValueRebalanceStrategy,
    ShadowLedgerGateUnset,
)

_S = EquitiesValueRebalanceStrategy


def _cfg(tmp_path):
    return EquitiesValueConfig(state_path=str(tmp_path / "led.json"), max_holding_days=252)


# ── the resolver ──────────────────────────────────────────────────


@pytest.mark.parametrize("raw", ["1", "on", "true", "yes", "  1  ", "ON"])
def test_affirmative_values_mean_on(monkeypatch, raw):
    monkeypatch.setenv("SIBYL_PAPER_LEDGER_SHADOW", raw)
    assert _S._shadow_setting() == "on"


@pytest.mark.parametrize("raw", ["0", "off", "false", "no", "disabled", "OFF"])
def test_explicit_negatives_mean_off_not_unset(monkeypatch, raw):
    """An explicit value is an ASSERTION and is honoured without argument."""
    monkeypatch.setenv("SIBYL_PAPER_LEDGER_SHADOW", raw)
    assert _S._shadow_setting() == "off"


@pytest.mark.parametrize("raw", ["", "   "])
def test_absent_or_blank_is_unset_not_off(monkeypatch, raw):
    """THE DISTINCTION THE OLD CODE COLLAPSED."""
    monkeypatch.setenv("SIBYL_PAPER_LEDGER_SHADOW", raw)
    assert _S._shadow_setting() == "unset"


def test_a_missing_variable_is_unset(monkeypatch):
    monkeypatch.delenv("SIBYL_PAPER_LEDGER_SHADOW", raising=False)
    assert _S._shadow_setting() == "unset"


# ── startup refusal on evidence ───────────────────────────────────


def test_unset_with_existing_rows_refuses_to_start(tmp_path, monkeypatch):
    """The incident case: a book that HAS been mirroring, started without the
    variable. It must not trade."""
    monkeypatch.delenv("SIBYL_PAPER_LEDGER_SHADOW", raising=False)
    import sibyl.learning.paper_ledger as pl

    monkeypatch.setattr(pl, "load_events", lambda *a, **k: [object()] * 194)
    with pytest.raises(ShadowLedgerGateUnset, match="194 rows"):
        EquitiesValueRebalanceStrategy(_cfg(tmp_path))


def test_unset_with_an_unreadable_log_refuses_to_start(tmp_path, monkeypatch):
    """PANEL, 7/7: an unreadable log is NOT evidence of an empty one. Fail-softing
    a PG error to 'no rows' would invert the guard on the only path that
    matters."""
    monkeypatch.delenv("SIBYL_PAPER_LEDGER_SHADOW", raising=False)
    import sibyl.learning.paper_ledger as pl

    def _boom(*a, **k):
        raise RuntimeError("PG down")

    monkeypatch.setattr(pl, "load_events", _boom)
    with pytest.raises(ShadowLedgerGateUnset, match="UNKNOWN whether this book has been"):
        EquitiesValueRebalanceStrategy(_cfg(tmp_path))


def test_unset_with_empty_log_but_realized_checkpoint_refuses(tmp_path, monkeypatch):
    """Reseed-to-empty must not disarm the guard: rows can be truncated, the
    checkpoint survives. The evidence IS the protected asset."""
    monkeypatch.setenv("SIBYL_PAPER_LEDGER_SHADOW", "1")
    s = EquitiesValueRebalanceStrategy(_cfg(tmp_path))
    s._ledger.realized_cents = 192_348
    s._save_ledger()

    monkeypatch.delenv("SIBYL_PAPER_LEDGER_SHADOW", raising=False)
    import sibyl.learning.paper_ledger as pl

    monkeypatch.setattr(pl, "load_events", lambda *a, **k: [])
    with pytest.raises(ShadowLedgerGateUnset, match="empty log cannot explain"):
        EquitiesValueRebalanceStrategy(_cfg(tmp_path))


def test_a_genuinely_fresh_book_starts_with_a_dormant_guard(tmp_path, monkeypatch, caplog):
    """A laptop is not production. Zero rows, zero realized -> allowed, but say
    out loud that the guard is dormant."""
    monkeypatch.delenv("SIBYL_PAPER_LEDGER_SHADOW", raising=False)
    import sibyl.learning.paper_ledger as pl

    monkeypatch.setattr(pl, "load_events", lambda *a, **k: [])
    with caplog.at_level(logging.WARNING, logger="sibyl.trading.equities_value"):
        EquitiesValueRebalanceStrategy(_cfg(tmp_path))
    assert any("DORMANT" in r.getMessage() for r in caplog.records)


# ── the escape hatch has to keep working ──────────────────────────


def test_explicit_off_starts_even_with_rows(tmp_path, monkeypatch, caplog):
    """THE DEV-BOX CASE. A laptop restored from a production dump has rows and
    no intent to mirror. Blocking it would make forensics impossible at exactly
    the moment you need them — so explicit `off` must remain legal, and must not
    require a second variable or a production-profile concept."""
    monkeypatch.setenv("SIBYL_PAPER_LEDGER_SHADOW", "off")
    import sibyl.learning.paper_ledger as pl

    monkeypatch.setattr(pl, "load_events", lambda *a, **k: [object()] * 194)
    with caplog.at_level(logging.WARNING, logger="sibyl.trading.equities_value"):
        EquitiesValueRebalanceStrategy(_cfg(tmp_path))
    assert any("explicitly DISABLED" in r.getMessage() for r in caplog.records)


def test_the_refusal_names_its_own_escape_hatch(tmp_path, monkeypatch):
    """2am-you should not have to go read the source to get unstuck."""
    monkeypatch.delenv("SIBYL_PAPER_LEDGER_SHADOW", raising=False)
    import sibyl.learning.paper_ledger as pl

    monkeypatch.setattr(pl, "load_events", lambda *a, **k: [object()])
    with pytest.raises(ShadowLedgerGateUnset) as exc:
        EquitiesValueRebalanceStrategy(_cfg(tmp_path))
    assert "=off" in str(exc.value) and "SIBYL_PAPER_LEDGER_SHADOW=1" in str(exc.value)


# ── the emit path must agree with the resolver ────────────────────


def test_the_emit_gate_uses_the_same_resolver(tmp_path, monkeypatch):
    """Two independent readings of one variable is how they drift apart."""
    monkeypatch.setenv("SIBYL_PAPER_LEDGER_SHADOW", "on")
    s = EquitiesValueRebalanceStrategy(_cfg(tmp_path))
    s._ledger.holdings["AAPL"] = {
        "shares": 10.0,
        "entry_price": 100.0,
        "entry_date": "2026-01-01",
    }
    s._realized_at_cycle_start = s._ledger.realized_cents
    s._emitted_this_cycle = 0
    s._unemitted_this_cycle = []
    s._keys_attempted_this_cycle = set()
    s._pending_emissions = []
    from datetime import UTC, datetime

    s._emit_realized("AAPL", 500, datetime(2026, 8, 29, tzinfo=UTC))
    assert s._pending_emissions, "'on' must buffer, not skip"


def test_the_refusal_survives_a_bare_except_Exception(tmp_path, monkeypatch):
    """THE REASON IT IS A BaseException.

    The shadow path is lined with fail-soft `except Exception` handlers. A
    refusal any of them can swallow is a silently inert guard — precisely the
    failure being fixed. This codebase already documents that reasoning on
    `paper_ledger.AmbientDbWriteUnderTest`; this follows it.
    """
    monkeypatch.delenv("SIBYL_PAPER_LEDGER_SHADOW", raising=False)
    import sibyl.learning.paper_ledger as pl

    monkeypatch.setattr(pl, "load_events", lambda *a, **k: [object()] * 194)

    swallowed = False
    try:
        try:
            EquitiesValueRebalanceStrategy(_cfg(tmp_path))
        except Exception:  # the handler shape that is everywhere on this path
            swallowed = True
    except ShadowLedgerGateUnset:
        pass
    assert not swallowed, "a bare `except Exception` must NOT be able to eat the refusal"


def test_it_is_not_an_Exception_subclass():
    assert not issubclass(ShadowLedgerGateUnset, Exception)
    assert issubclass(ShadowLedgerGateUnset, BaseException)


# ── PANEL (6/7, CRITICAL): a typo is not an assertion ─────────────


@pytest.mark.parametrize("raw", ["tru", "2", "maybe", "ONN", "y"])
def test_an_unrecognised_value_is_invalid_not_off(monkeypatch, raw):
    """THE DEFECT THIS COMMIT INTRODUCED, caught on review.

    An earlier revision returned "off" for anything unrecognised, so a typo took
    the branch that DISABLES the guard — and logged "off by operator assertion,
    not by accident", a claim the code cannot support. Same
    ambiguity-means-permitted class the commit exists to close, one layer in.
    """
    monkeypatch.setenv("SIBYL_PAPER_LEDGER_SHADOW", raw)
    assert _S._shadow_setting() == "invalid"


def test_enabled_is_an_affirmative_not_a_disable(monkeypatch):
    """The clincher: `disabled` was a recognised OFF while `enabled` was NOT a
    recognised ON, so the most natural affirmative anyone would type turned the
    guard off."""
    monkeypatch.setenv("SIBYL_PAPER_LEDGER_SHADOW", "enabled")
    assert _S._shadow_setting() == "on"


def test_an_invalid_value_refuses_to_start(tmp_path, monkeypatch):
    monkeypatch.setenv("SIBYL_PAPER_LEDGER_SHADOW", "tru")
    with pytest.raises(ShadowLedgerGateUnset, match="not a value this understands"):
        EquitiesValueRebalanceStrategy(_cfg(tmp_path))


def test_the_invalid_refusal_names_the_accepted_values(tmp_path, monkeypatch):
    monkeypatch.setenv("SIBYL_PAPER_LEDGER_SHADOW", "2")
    with pytest.raises(ShadowLedgerGateUnset) as exc:
        EquitiesValueRebalanceStrategy(_cfg(tmp_path))
    assert "1/on/true/yes/enabled" in str(exc.value)
