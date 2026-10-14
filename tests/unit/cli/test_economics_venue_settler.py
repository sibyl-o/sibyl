"""The economics settler settles on the VENUE's verdict; FRED is only the realized value
and the agreement check (2026-10-14).

The motivating case is real: KXGDP-26JUL30-T1.5 finalized ``no`` at the venue
(expiration_value 1.5, captured into venue_determination 2026-10-14 11:39Z) and this repo
settled it YES from GDPC1 (#2533).
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

import pytest

from sibyl.cli import factory as factory_mod
from sibyl.execution.live_trader import SettlementBatch
from sibyl.reality.determination_store import (
    SETTLE_REASON_FINAL,
    SETTLE_REASON_UNFINALIZED,
    UNFINALIZED_MAX_WAIT,
    VENUE_SETTLEMENT_BOUND,
    VenueVerdicts,
)

GDP = "KXGDP-26JUL30-T1.5"
CPI = "KXCPI-26SEP-T0.2"  # resolution_date: 2026-10-31 (end of the following month)
NOW = datetime(2026, 10, 14, 12, 0, tzinfo=UTC)


def _verdicts(**kw) -> VenueVerdicts:
    kw.setdefault("decided", {})
    kw.setdefault("contradictory", frozenset())
    return VenueVerdicts(**kw)


def _settler(monkeypatch, verdicts: VenueVerdicts, ours=(), *, now=NOW, fred_raises=False):
    seen: list[list[str]] = []

    def _fred_reader():
        def _read(ids):
            if fred_raises:
                raise OSError("parquet is being replaced")
            return SettlementBatch([item for item in ours if item[0] in ids])

        return _read

    monkeypatch.setattr(factory_mod, "_make_economics_fred_reader", _fred_reader)

    def _verdicts_fn(tickers):
        seen.append(list(tickers))
        return verdicts

    settle = factory_mod._make_economics_settler(now_fn=lambda: now, verdicts_fn=_verdicts_fn)
    return settle, seen


def test_the_venue_verdict_decides_where_our_reading_disagrees(monkeypatch, caplog):
    settle, seen = _settler(monkeypatch, _verdicts(decided={GDP: False}), ours=[(GDP, True, 1.5)])
    with caplog.at_level(logging.WARNING, logger="sibyl.cli.factory"):
        out = settle({GDP})
        settle({GDP})  # the disagreement is logged once per contract
    assert list(out) == [(GDP, False, 1.5, SETTLE_REASON_FINAL)]
    assert out.pending == frozenset()
    assert seen == [[GDP], [GDP]]
    lines = [r.getMessage() for r in caplog.records if "verdict stands" in r.getMessage()]
    assert len(lines) == 1 and GDP in lines[0]


def test_a_verdict_settles_even_while_fred_has_not_caught_up(monkeypatch):
    settle, _ = _settler(monkeypatch, _verdicts(decided={CPI: True}), ours=())
    assert list(settle({CPI})) == [(CPI, True, None, SETTLE_REASON_FINAL)]


def test_a_raising_fred_reader_never_blocks_a_verdict(monkeypatch):
    settle, _ = _settler(monkeypatch, _verdicts(decided={CPI: False}), fred_raises=True)
    assert list(settle({CPI})) == [(CPI, False, None, SETTLE_REASON_FINAL)]


def test_our_reading_alone_never_settles(monkeypatch):
    # FRED says YES, the venue has not ruled: PENDING, not a settle.
    settle, _ = _settler(monkeypatch, _verdicts(), ours=[(CPI, True, 0.3)])
    out = settle({CPI})
    assert list(out) == []
    assert out.pending == frozenset({CPI})


def test_no_verdict_waits_until_the_bound_past_the_resolution_day(monkeypatch):
    # KXCPI-26SEP resolves by 2026-10-31; the day ends 11-01 00:00Z.
    day_end = datetime(2026, 11, 1, tzinfo=UTC)
    inside, _ = _settler(monkeypatch, _verdicts(), now=day_end + VENUE_SETTLEMENT_BOUND)
    assert inside({CPI}).pending == frozenset({CPI})
    past, _ = _settler(
        monkeypatch, _verdicts(), now=day_end + VENUE_SETTLEMENT_BOUND + timedelta(seconds=1)
    )
    out = past({CPI})
    assert list(out) == [] and out.pending == frozenset()  # unresolvable: dead-letter sees it


def test_an_id_with_no_resolution_day_is_unresolvable_at_once(monkeypatch):
    settle, _ = _settler(monkeypatch, _verdicts())
    out = settle({"KXNOTREAL-26SEP"})
    assert list(out) == [] and out.pending == frozenset()


def test_a_failed_lookup_holds_every_id_pending(monkeypatch):
    settle, _ = _settler(
        monkeypatch, _verdicts(decided={GDP: False}, lookup_failed=True), ours=[(GDP, True, 1.5)]
    )
    out = settle({GDP, CPI})
    assert list(out) == []
    assert out.pending == frozenset({GDP, CPI})


def test_a_determined_only_verdict_waits_the_unfinalized_cap(monkeypatch):
    first = NOW - UNFINALIZED_MAX_WAIT + timedelta(minutes=1)
    early, _ = _settler(monkeypatch, _verdicts(decided={CPI: True}, unfinalized={CPI: first}))
    assert early({CPI}).pending == frozenset({CPI})
    late, _ = _settler(
        monkeypatch,
        _verdicts(decided={CPI: True}, unfinalized={CPI: NOW - UNFINALIZED_MAX_WAIT}),
    )
    assert list(late({CPI})) == [(CPI, True, None, SETTLE_REASON_UNFINALIZED)]


def test_a_contract_under_outcome_review_is_never_settled(monkeypatch):
    settle, _ = _settler(monkeypatch, _verdicts(decided={CPI: True}, under_review=frozenset({CPI})))
    out = settle({CPI})
    assert list(out) == [] and out.pending == frozenset({CPI})


def test_a_last_fair_price_settle_goes_to_fractional(monkeypatch):
    settle, _ = _settler(monkeypatch, _verdicts(fractional={CPI: 37}))
    out = settle({CPI})
    assert list(out) == [] and out.fractional == {CPI: 37} and out.pending == frozenset()


def test_the_paper_trader_is_wired_to_the_venue_settler(monkeypatch):
    # The production path: the economics book's settler reads the venue (domain
    # "economics"), not FRED alone.
    import sibyl.reality.determination_store as store_mod

    calls: list[tuple[list[str], str]] = []

    def _venue_verdicts(tickers, *, domain, db=None):
        calls.append((list(tickers), domain))
        return _verdicts(decided={GDP: False})

    monkeypatch.setattr(store_mod, "venue_verdicts", _venue_verdicts)
    monkeypatch.setattr(
        factory_mod,
        "_make_economics_fred_reader",
        lambda: lambda ids: SettlementBatch([(GDP, True, 1.5)]),
    )
    settle = factory_mod._make_economics_settler()
    assert list(settle({GDP})) == [(GDP, False, 1.5, SETTLE_REASON_FINAL)]
    assert calls == [([GDP], "economics")]


@pytest.mark.parametrize("empty", [set(), frozenset()])
def test_nothing_to_settle_reads_nothing(monkeypatch, empty):
    settle, seen = _settler(monkeypatch, _verdicts())
    out = settle(empty)
    assert list(out) == [] and seen == []


def test_a_failed_lookup_never_reads_fred(monkeypatch):
    calls: list = []

    def _fred_reader():
        def _read(ids):
            calls.append(ids)
            return SettlementBatch()

        return _read

    monkeypatch.setattr(factory_mod, "_make_economics_fred_reader", _fred_reader)
    settle = factory_mod._make_economics_settler(
        now_fn=lambda: NOW, verdicts_fn=lambda t: _verdicts(lookup_failed=True)
    )
    assert settle({CPI}).pending == frozenset({CPI})
    assert calls == []


@pytest.mark.parametrize("kind", ["contradictory", "unreadable"])
def test_an_unusable_venue_answer_is_named_once_and_held(monkeypatch, caplog, kind):
    settle, _ = _settler(monkeypatch, _verdicts(**{kind: frozenset({CPI})}))
    with caplog.at_level(logging.WARNING, logger="sibyl.cli.factory"):
        first = settle({CPI})
        settle({CPI})
    assert first.pending == frozenset({CPI}) and list(first) == []
    said = [r.getMessage() for r in caplog.records if kind in r.getMessage()]
    assert len(said) == 1 and CPI in said[0]


def test_the_economics_book_is_wired_to_the_venue_settler_not_the_reader(monkeypatch):
    # The ONE line that keeps economics off FRED: the paper wiring must build the venue
    # settler (#2540 panel). Driven through the production wiring function.
    from unittest.mock import MagicMock

    from sibyl.config.schema import SibylConfig

    venue = object()
    monkeypatch.setattr(factory_mod, "_make_economics_settler", lambda *a, **k: venue)

    def _reader_must_not_be_wired(*a, **k):
        raise AssertionError("the FRED reader was wired as the settler")

    monkeypatch.setattr(factory_mod, "_make_economics_fred_reader", _reader_must_not_be_wired)
    trader = MagicMock()
    trader._contract_settler = None
    trader._config.contract_refresh_interval_seconds = 0.0
    factory_mod._wire_optional_modules(
        trader,
        SibylConfig(),
        MagicMock(),
        "directional",
        ["economics"],
        MagicMock(),
        *[None] * 4,
        True,
    )
    assert trader._contract_settler is venue
