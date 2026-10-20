"""The observation builder must be REACHED, not merely correct.

A helper that is right but unwired is indistinguishable from no helper at all,
and the builder's own unit tests cannot tell the difference — they call it
directly. These drive the trader.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from sibyl.execution import live_trader as lt

SEEN = datetime(2026, 8, 27, 12, 0, tzinfo=UTC)
CONTRACTS = [
    "KXHIGHNY-26AUG27-B80.5",
    "KXHIGHNY-26AUG27-B84.5",
    "KXHIGHNY-26AUG27-B86.5",
]


class _Model:
    """Only the surface the recorder reads: the CELL memo.

    `_cell_memo` holds `{event+snapshot -> {contract strike: cell probability}}` — the
    number the book acted on. It is deliberately separate from `_ladder_memo`, which holds
    survival values and, since the cell rewrite, two entries per event (strikes and cuts)
    that collapse to the same (city, date, metric) the recorder indexes on.

    NOTE ON WHAT THIS FAKE CANNOT CATCH. Injecting the memo directly makes these wiring
    tests blind to a change in the memo's REPRESENTATION: they passed unchanged while the
    recorder was looking up contract strikes in a grid of half-integer cuts and getting
    None for every contract. That seam is covered by driving the real model through the
    real index in tests/unit/domains/weather/test_recorder_sees_cells.py. These tests
    cover the wiring around it — snapshots, dedup, provenance, retry.
    """

    def __init__(self, ladder):
        self._cell_memo = ladder


def _trader(monkeypatch, *, ladder, quote=(40, 45, SEEN), contract_ids=None):
    t = lt.LiveTrader.__new__(lt.LiveTrader)  # bypass heavy __init__
    t._config = SimpleNamespace(contract_ids=CONTRACTS if contract_ids is None else contract_ids)
    # `registered_domains` is what tells the recorder this is a WEATHER book —
    # `_poll_cycle` calls it on every book, and a crypto/sports one must return
    # silently rather than warn "no model" once per poll.
    t._domain_registry = SimpleNamespace(
        get_model=lambda d: _Model(ladder), registered_domains=["weather"]
    )
    # The paper book's `quote_quality()` shape (#2037/#2055): the INSTALLED
    # touch plus the book's own `fresh` verdict on it.
    t._quote_quality_info = lambda cid: (
        None
        if quote is None
        else {
            "source": "kalshi_live",
            "bid_cents": quote[0],
            "ask_cents": quote[1],
            "updated_at": quote[2],
            "age_s": 3.0,
            "fresh": True,
        }
    )
    t.recorded = []

    def _record(sig):
        # Models the REAL contract: a written row returns a prediction_id, and a
        # suppressed or failed one returns None. `list.append` returns None, so a
        # bare append would make every write look suppressed.
        t.recorded.append(sig)
        return f"pid{len(t.recorded)}"

    t._record_alpha_prediction = _record
    # `_weather_observed` is a CLASS attribute defaulting to None (deliberately —
    # it is read inside a fail-soft handler, so an instance built without
    # __init__ must not AttributeError, and None means no mutable state is ever
    # shared through the class). Reset per test so each starts un-observed.
    t._weather_observed = None
    t._weather_snapshots = None
    monkeypatch.setattr(lt._wx_generation_source(), "generation", lambda: 7, raising=False)
    return t


def _advance_cycle(monkeypatch, t, ladder, *, generation, forecast):
    """The next poll: `ladder_cache.clear()` bumps the generation and the model
    re-memoizes THIS forecast under the new one. `forecast` is (temp, sigma)."""
    ladder[("NY", "2026-08-27", "daily_high", *forecast, generation)] = {
        80.5: 0.71,
        84.5: 0.43,
        86.5: 0.12,
    }
    monkeypatch.setattr(lt._wx_generation_source(), "generation", lambda: generation, raising=False)


@pytest.fixture
def ladder():
    # memo key is (city, date, metric, corrected_temp, sigma, generation)
    return {("NY", "2026-08-27", "daily_high", 84.0, 3.2, 7): {80.5: 0.71, 84.5: 0.43, 86.5: 0.12}}


def test_the_recorder_actually_writes_observations(monkeypatch, ladder):
    t = _trader(monkeypatch, ladder=ladder)
    t._record_weather_baseline_observations()

    assert len(t.recorded) == 3, "every scanned strike must become an observation"
    assert {s.contract_id for s in t.recorded} == set(CONTRACTS)
    assert all(s.quantity == 0 for s in t.recorded)
    assert all(s.metadata["record_only"] is True for s in t.recorded)


def test_the_quote_survives_into_the_ledger_columns(monkeypatch, ladder):
    """End of the whole wire: trader -> builder -> metadata -> ledger columns."""
    t = _trader(monkeypatch, ladder=ladder)
    t._record_weather_baseline_observations()
    bid, ask, seen = lt._ledger_quote_fields(t.recorded[0])
    assert (bid, ask, seen) == (40, 45, SEEN)


def test_the_recorded_probability_is_the_coherent_ladder_value(monkeypatch, ladder):
    """Not a fresh score. The book serves a PAVA-projected ladder; recording an
    un-projected probability would measure a model that never traded."""
    t = _trader(monkeypatch, ladder=ladder)
    t._record_weather_baseline_observations()
    by_id = {s.contract_id: s.model_prob for s in t.recorded}
    assert by_id["KXHIGHNY-26AUG27-B80.5"] == pytest.approx(0.71)
    assert by_id["KXHIGHNY-26AUG27-B86.5"] == pytest.approx(0.12)


def test_an_unmoved_forecast_records_once(monkeypatch, ladder):
    """Cadence comes from the FORECAST, not the cycle counter.

    `ladder_cache.clear()` bumps the generation on every `build_from_contracts`,
    which runs unconditionally each poll — so a generation gate is the cycle
    counter under another name and dedups nothing. (corrected_temp, sigma) is
    the forecast identity; an unchanged one is the same observation.
    """
    t = _trader(monkeypatch, ladder=ladder)
    t._record_weather_baseline_observations()
    first = len(t.recorded)
    assert first == 3
    t._record_weather_baseline_observations()
    assert len(t.recorded) == first, "an unmoved forecast must not re-record"


def test_a_moved_forecast_records_again(monkeypatch, ladder):
    """A fresh forecast IS a fresh observation. The gen-8 entry carries a
    different (corrected_temp, sigma), which is what makes it a new view."""
    both = {
        **ladder,
        ("NY", "2026-08-27", "daily_high", 85.0, 3.1, 8): {80.5: 0.75, 84.5: 0.47, 86.5: 0.15},
    }
    t = _trader(monkeypatch, ladder=both)
    t._record_weather_baseline_observations()
    first = len(t.recorded)
    monkeypatch.setattr(lt._wx_generation_source(), "generation", lambda: 8, raising=False)
    t._record_weather_baseline_observations()
    assert len(t.recorded) == first * 2, "a fresh forecast is a fresh observation"
    assert t.recorded[-1].model_prob == pytest.approx(0.15), "must use the gen-8 ladder"


def test_no_quote_means_no_observation(monkeypatch, ladder):
    """A row with no market is not a market baseline."""
    t = _trader(monkeypatch, ladder=ladder, quote=None)
    t._record_weather_baseline_observations()
    assert t.recorded == []


def test_a_cold_model_records_nothing_and_does_not_raise(monkeypatch):
    t = _trader(monkeypatch, ladder={})
    t._record_weather_baseline_observations()
    assert t.recorded == []


def test_the_recorder_never_escapes_its_fail_soft_contract(monkeypatch, ladder):
    """It runs inside a try/except whose job is to never stall the cycle. A
    recorder that raises out of a broken registry would defeat that."""
    t = _trader(monkeypatch, ladder=ladder)

    def _boom(_):
        raise RuntimeError("registry down")

    t._domain_registry = SimpleNamespace(get_model=_boom)
    t._record_weather_baseline_observations()  # must not raise
    assert t.recorded == []


def test_the_poll_cycle_actually_calls_the_recorder():
    """Every test above drives the recorder DIRECTLY, so all of them stay green
    if the call site is deleted. This is the one that fails then — the same
    'correct but unwired' gap that has shipped here before.
    """
    import inspect

    src = inspect.getsource(lt.LiveTrader._poll_cycle)
    assert "_record_weather_baseline_observations()" in src, (
        "the recorder is unreachable from the cycle: observations would never be written"
    )


def test_the_recorder_is_invoked_fail_soft(monkeypatch):
    """It must be wrapped, like the crypto pass beside it — a raising recorder
    must not stall the trading loop."""
    import inspect

    src = inspect.getsource(lt.LiveTrader._poll_cycle)
    idx = src.index("_record_weather_baseline_observations()")
    window = src[max(0, idx - 400) : idx + 200]
    assert "try:" in window and "except Exception" in window


# ── the freeze and partial-write paths ───────────────────────────────────────


def test_a_generation_producing_nothing_is_not_consumed(monkeypatch, ladder):
    """Quotes not warm yet must not retire the snapshot. Consuming a generation
    that wrote zero rows means nothing retries until the next ladder rebuild —
    the baseline goes missing for a whole cycle with no failure anywhere."""
    t = _trader(monkeypatch, ladder=ladder, quote=None)
    t._record_weather_baseline_observations()
    assert t.recorded == []
    assert not t._weather_observed, "nothing was written, so nothing is observed"

    t.quoteless = False
    t._quote_quality_info = lambda cid: {
        "source": "kalshi_live",
        "bid_cents": 40,
        "ask_cents": 45,
        "updated_at": SEEN,
        "age_s": 3.0,
        "fresh": True,
    }
    t._record_weather_baseline_observations()
    assert len(t.recorded) == 3, "the retry must actually record"


def test_a_suppressed_write_is_retried_not_marked_observed(monkeypatch, ladder):
    """`_record_alpha_prediction` swallows failures and returns None — it does
    not raise. A row that did not land must not be remembered as observed, or it
    is lost until the forecast happens to move."""
    t = _trader(monkeypatch, ladder=ladder)
    calls = {"n": 0}

    def _flaky(sig):
        calls["n"] += 1
        if calls["n"] == 2:
            return None  # swallowed failure, the real contract
        t.recorded.append(sig)
        return f"pid{calls['n']}"

    t._record_alpha_prediction = _flaky
    t._record_weather_baseline_observations()
    assert len(t.recorded) == 2, "two of three landed"

    t._record_alpha_prediction = lambda sig: (t.recorded.append(sig), "pid")[1]
    t._record_weather_baseline_observations()
    assert len(t.recorded) == 3, "the unwritten strike must be retried"


def test_a_stale_generation_in_the_memo_is_not_used(monkeypatch):
    """The memo is an LRU ordered by most-recently-USED. A lookup of an old
    entry moves it to the end, so 'last wins' can select a stale ladder. The
    generation in the key is the only thing that settles it."""
    stale = {("NY", "2026-08-27", "daily_high", 70.0, 9.9, 6): {80.5: 0.01, 84.5: 0.01, 86.5: 0.01}}
    fresh = {("NY", "2026-08-27", "daily_high", 84.0, 3.2, 7): {80.5: 0.71, 84.5: 0.43, 86.5: 0.12}}
    # stale inserted LAST, so a naive last-wins collapse would take it
    t = _trader(monkeypatch, ladder={**fresh, **stale})
    t._record_weather_baseline_observations()
    probs = {s.contract_id: s.model_prob for s in t.recorded}
    assert probs["KXHIGHNY-26AUG27-B80.5"] == pytest.approx(0.71), "stale ladder was used"


def test_a_memo_with_no_entry_for_this_generation_records_nothing(monkeypatch):
    only_old = {("NY", "2026-08-27", "daily_high", 70.0, 9.9, 6): {80.5: 0.5}}
    t = _trader(monkeypatch, ladder=only_old)
    t._record_weather_baseline_observations()
    assert t.recorded == []


# ── snapshot identity is the FORECAST, not the poll counter ──────────────────
#
# `ladder_cache.clear()` bumps the generation on every poll while the recorder
# stamps `_weather_observed` per contract on each SUCCESSFUL write. Keyed on the
# generation, a 2/3 write this minute and a 1/3 gap-fill next minute were three
# legs of one event under two snapshot_ids and two predicted_ats — the exact
# CDF-reassembly failure the observation set exists to end, and one that cannot
# be backfilled. The pair is therefore frozen per (event, forecast) on the first
# landed write and reused until the forecast moves.


def _snapshot_ids(sigs):
    return {s.metadata["snapshot_id"] for s in sigs}


#: The fixture event's forecast cutoff: 10:00 America/New_York on 2026-08-27 (EDT).
NY_CUTOFF = datetime(2026, 8, 27, 14, 0, tzinfo=UTC)
#: Denver's on the same date (10:00 MDT). A second city pins that the rule reads the
#: EVENT's own cutoff: a quote at 15:00Z is after New York's and before Denver's.
DEN_CUTOFF = datetime(2026, 8, 27, 16, 0, tzinfo=UTC)
DEN = ["KXHIGHDEN-26AUG27-B80.5", "KXHIGHDEN-26AUG27-B84.5", "KXHIGHDEN-26AUG27-B86.5"]
#: The leg the partial write below swallows: the recorder's SECOND write.
SWALLOWED = CONTRACTS[1]
US = timedelta(microseconds=1)


def _at(monkeypatch, when):
    """The RECORDER's clock: a fresh pass's predicted_at."""
    monkeypatch.setattr(lt, "_wx_baseline_now", lambda: when)


def _quotes(t, at):
    """The QUOTE's clock, set independently of the recorder's. ``at`` is every leg's
    observed-at, or a {contract: observed-at} map where a missing key keeps SEEN and
    None is a book that reports no quote time."""

    def info(cid):
        seen = at.get(cid, SEEN) if isinstance(at, dict) else at
        return {
            "source": "kalshi_live",
            "bid_cents": 40,
            "ask_cents": 45,
            "updated_at": seen,
            "age_s": 3.0,
            "fresh": True,
        }

    t._quote_quality_info = info


def _memo(ladder, city, generation, forecast=(84.0, 3.2)):
    ladder[(city, "2026-08-27", "daily_high", *forecast, generation)] = {
        80.5: 0.71,
        84.5: 0.43,
        86.5: 0.12,
    }


def _written(t):
    return [s.contract_id for s in t.recorded]


def _refusals(caplog):
    return [
        r.getMessage()
        for r in caplog.records
        if "at or after the forecast cutoff" in r.getMessage()
    ]


def _no_observation_warnings(caplog):
    return [r for r in caplog.records if "produced NO observations" in r.getMessage()]


def _funnel(caplog, generation):
    return [
        r.getMessage()
        for r in caplog.records
        if f"weather baseline observations: gen={generation} " in r.getMessage()
    ]


def _partial_then_retry(
    monkeypatch, ladder, *, first, retry, quote_at, contracts=CONTRACTS, city="NY"
):
    """A 2/3 write at ``first`` (quotes a minute older), then the next poll: same
    forecast, a healthy ledger, the recorder clock at ``retry`` and the swallowed
    leg's quote observed at ``quote_at``. Returns the trader."""
    t = _trader(monkeypatch, ladder=ladder, contract_ids=contracts)
    _at(monkeypatch, first)
    _quotes(t, first - timedelta(minutes=1))
    calls = {"n": 0}

    def _flaky(sig):
        calls["n"] += 1
        if calls["n"] == 2:
            return None  # one leg's write is swallowed, the real contract
        t.recorded.append(sig)
        return f"pid{calls['n']}"

    t._record_alpha_prediction = _flaky
    t._record_weather_baseline_observations()
    assert _written(t) == [contracts[0], contracts[2]]

    _memo(ladder, city, 8)
    monkeypatch.setattr(lt._wx_generation_source(), "generation", lambda: 8, raising=False)
    _at(monkeypatch, retry)
    _quotes(t, quote_at)
    t._record_alpha_prediction = lambda sig: (t.recorded.append(sig), "pid")[1]
    t._record_weather_baseline_observations()
    return t


def test_the_cutoff_constants_are_the_scorers_own():
    from datetime import date

    from sibyl.research.weather_fitness import forecast_cutoff_utc

    assert forecast_cutoff_utc(date(2026, 8, 27), "NY") == NY_CUTOFF
    assert forecast_cutoff_utc(date(2026, 8, 27), "DEN") == DEN_CUTOFF


def test_a_gap_fill_after_a_partial_write_completes_the_same_snapshot(monkeypatch, ladder):
    # Both passes and both quotes BEFORE the event's forecast cutoff, the case the scorer
    # reads. On the real clock both passes fell a month after the fixture's cutoff (#2437).
    t = _partial_then_retry(
        monkeypatch,
        ladder,
        first=NY_CUTOFF - timedelta(hours=1),
        retry=NY_CUTOFF - timedelta(minutes=59),
        quote_at=NY_CUTOFF - timedelta(minutes=59),
    )
    first_snapshot = _snapshot_ids(t.recorded[:2])
    first_predicted_at = {s.created_at for s in t.recorded[:2]}
    assert len(first_snapshot) == 1 and len(first_predicted_at) == 1

    assert len(t.recorded) == 3, "the unwritten strike must be retried"
    assert _snapshot_ids(t.recorded) == first_snapshot, "the gap-fill forked the ladder"
    assert {s.created_at for s in t.recorded} == first_predicted_at, (
        "the gap-fill must carry the ladder's ORIGINAL predicted_at, not the retry's clock"
    )


# ── the forecast cutoff (#2437) ─────────────────────────────────────────────
#
# The weather fitness scorer drops a pass made at or after the event's forecast cutoff
# (10:00 local on the target date) by reading predicted_at alone. A pass predicted
# before the cutoff therefore takes a leg only when the leg's QUOTE was observed before
# it: on every write path (a gap-fill into an existing pass, a freshly minted pass, a
# moved forecast), whatever the recorder's own clock says. Measured on gmk before this
# rule: 5 of 1,806 pre-cutoff rows carried a post-cutoff quote, all in a scored pass,
# and the θ family blends that mid. A pass minted at or after the cutoff takes every
# quote: the scorer drops it whole. The predicate is the quarantine script's.

# -- an existing pass (gap-fill)


def test_a_gap_fill_quoted_after_the_cutoff_is_refused(monkeypatch, ladder, caplog):
    caplog.set_level(logging.INFO, logger=lt.logger.name)
    t = _partial_then_retry(
        monkeypatch,
        ladder,
        first=NY_CUTOFF - timedelta(hours=1),
        retry=NY_CUTOFF + timedelta(minutes=30),
        quote_at=NY_CUTOFF + timedelta(minutes=29),
    )
    assert _written(t) == [CONTRACTS[0], CONTRACTS[2]], (
        "a post-cutoff quote joined a pre-cutoff pass"
    )
    refusals = _refusals(caplog)
    assert len(refusals) == 1 and SWALLOWED in refusals[0]
    (funnel,) = _funnel(caplog, 8)
    assert "refused_after_cutoff=1 " in funnel


def test_a_gap_fill_quoted_at_the_cutoff_is_refused(monkeypatch, ladder):
    t = _partial_then_retry(
        monkeypatch,
        ladder,
        first=NY_CUTOFF - timedelta(hours=1),
        retry=NY_CUTOFF + timedelta(seconds=5),
        quote_at=NY_CUTOFF,
    )
    assert _written(t) == [CONTRACTS[0], CONTRACTS[2]]


def test_a_gap_fill_quoted_before_the_cutoff_is_written_even_when_processed_after_it(
    monkeypatch, ladder
):
    # The evidence is pre-cutoff; only the processing is late. Refusing it would drop a
    # leg the scorer should have.
    # The pass sits 4 minutes before the quote, inside the late-quote bound below: a
    # quote observed up to an hour after its pass was this test's input before that bound.
    t = _partial_then_retry(
        monkeypatch,
        ladder,
        first=NY_CUTOFF - timedelta(minutes=4),
        retry=NY_CUTOFF + timedelta(minutes=5),
        quote_at=NY_CUTOFF - US,
    )
    assert _written(t) == [CONTRACTS[0], CONTRACTS[2], SWALLOWED]
    assert len({s.created_at for s in t.recorded}) == 1, "the fill joins the same pass"
    assert lt._ledger_quote_fields(t.recorded[-1])[2] == NY_CUTOFF - US


def test_a_gap_fill_quoted_after_the_cutoff_is_refused_on_a_slow_recorder_clock(
    monkeypatch, ladder
):
    # Clock skew: the recorder still reads 09:59:59 while the book stamps 10:00:00.5.
    t = _partial_then_retry(
        monkeypatch,
        ladder,
        first=NY_CUTOFF - timedelta(hours=1),
        retry=NY_CUTOFF - timedelta(seconds=1),
        quote_at=NY_CUTOFF + timedelta(milliseconds=500),
    )
    assert _written(t) == [CONTRACTS[0], CONTRACTS[2]]


def test_a_pass_minted_at_the_cutoff_still_fills(monkeypatch, ladder):
    # A pass stamped AT the cutoff is one the scorer already drops whole, so a post-cutoff
    # quote may join it. (The quote is 4 min after the pass, inside the late-quote bound,
    # which holds on every pass whatever the cutoff.)
    t = _partial_then_retry(
        monkeypatch,
        ladder,
        first=NY_CUTOFF,
        retry=NY_CUTOFF + timedelta(minutes=5),
        quote_at=NY_CUTOFF + timedelta(minutes=4),
    )
    assert _written(t) == [CONTRACTS[0], CONTRACTS[2], SWALLOWED]
    assert {s.created_at for s in t.recorded} == {NY_CUTOFF}


def test_a_pass_minted_one_microsecond_before_the_cutoff_takes_no_quote_at_it(monkeypatch, ladder):
    t = _partial_then_retry(
        monkeypatch,
        ladder,
        first=NY_CUTOFF - US,
        retry=NY_CUTOFF + timedelta(minutes=10),
        quote_at=NY_CUTOFF,
    )
    assert _written(t) == [CONTRACTS[0], CONTRACTS[2]]


# -- a fresh pass


def test_a_fresh_pass_before_the_cutoff_refuses_the_legs_quoted_at_or_after_it(
    monkeypatch, ladder, caplog
):
    # The mint straddle: the poll starts at 09:59:59.9 and reads its quotes after 10:00.
    caplog.set_level(logging.INFO, logger=lt.logger.name)
    t = _trader(monkeypatch, ladder=ladder)
    _at(monkeypatch, NY_CUTOFF - timedelta(milliseconds=100))
    _quotes(
        t,
        {
            CONTRACTS[0]: NY_CUTOFF - timedelta(seconds=1),
            CONTRACTS[1]: NY_CUTOFF,
            CONTRACTS[2]: NY_CUTOFF + timedelta(milliseconds=200),
        },
    )
    t._record_weather_baseline_observations()
    assert _written(t) == [CONTRACTS[0]]
    (funnel,) = _funnel(caplog, 7)
    assert "refused_after_cutoff=2 " in funnel, "the counter counts LEGS"


def test_a_fresh_pass_minted_at_the_cutoff_takes_every_quote(monkeypatch, ladder):
    t = _trader(monkeypatch, ladder=ladder)
    _at(monkeypatch, NY_CUTOFF)
    _quotes(t, NY_CUTOFF + timedelta(seconds=1))
    t._record_weather_baseline_observations()
    assert _written(t) == CONTRACTS
    assert {s.created_at for s in t.recorded} == {NY_CUTOFF}


def test_a_fresh_pass_minted_one_microsecond_before_the_cutoff_refuses_a_quote_at_it(
    monkeypatch, ladder
):
    t = _trader(monkeypatch, ladder=ladder)
    _at(monkeypatch, NY_CUTOFF - US)
    _quotes(t, NY_CUTOFF)
    t._record_weather_baseline_observations()
    assert _written(t) == []


# -- a moved forecast


def test_a_moved_forecast_before_the_cutoff_refuses_post_cutoff_quotes(monkeypatch, ladder):
    t = _trader(monkeypatch, ladder=ladder)
    _at(monkeypatch, NY_CUTOFF - timedelta(hours=1))
    t._record_weather_baseline_observations()
    assert len(t.recorded) == 3

    _advance_cycle(monkeypatch, t, ladder, generation=8, forecast=(85.0, 3.2))
    _at(monkeypatch, NY_CUTOFF - timedelta(milliseconds=500))
    _quotes(t, NY_CUTOFF + timedelta(milliseconds=100))
    t._record_weather_baseline_observations()
    assert len(t.recorded) == 3, "a new pre-cutoff pass took post-cutoff quotes"


def test_a_moved_forecast_after_the_cutoff_still_records_a_fresh_pass(monkeypatch, ladder):
    t = _trader(monkeypatch, ladder=ladder)
    _at(monkeypatch, NY_CUTOFF - timedelta(hours=1))
    t._record_weather_baseline_observations()
    assert len(t.recorded) == 3

    after = NY_CUTOFF + timedelta(minutes=30)
    _advance_cycle(monkeypatch, t, ladder, generation=8, forecast=(85.0, 3.2))
    _at(monkeypatch, after)
    _quotes(t, after - timedelta(minutes=1))
    t._record_weather_baseline_observations()
    assert len(t.recorded) == 6, "a moved forecast is a new pass, cutoff or not"
    assert {s.created_at for s in t.recorded[3:]} == {after}, (
        "the fresh pass carries its own clock, which the scorer's cutoff drops"
    )


# -- the quote's time itself


def test_a_leg_with_no_quote_time_is_not_recorded(monkeypatch, ladder, caplog):
    t = _trader(monkeypatch, ladder=ladder)
    _at(monkeypatch, NY_CUTOFF - timedelta(hours=1))
    _quotes(t, {SWALLOWED: None})
    t._record_weather_baseline_observations()
    assert _written(t) == [CONTRACTS[0], CONTRACTS[2]]
    assert _refusals(caplog) == [], "no quote is no touch, retried next poll: not a refusal"


def test_a_naive_quote_time_is_refused_before_the_cutoff(monkeypatch, ladder, caplog):
    t = _trader(monkeypatch, ladder=ladder)
    _at(monkeypatch, NY_CUTOFF - timedelta(hours=1))
    _quotes(t, {SWALLOWED: datetime(2026, 8, 27, 12, 0)})  # naive: unplaceable
    t._record_weather_baseline_observations()
    assert _written(t) == [CONTRACTS[0], CONTRACTS[2]]
    assert len(_refusals(caplog)) == 1


def test_the_builder_records_the_quote_the_cutoff_rule_checked(monkeypatch, ladder):
    # One read per leg per pass: a quote that moves across the cutoff between the rule's
    # read and the builder's must not reach the row.
    t = _trader(monkeypatch, ladder=ladder)
    _at(monkeypatch, NY_CUTOFF - timedelta(seconds=30))
    reads: dict[str, int] = {}

    def info(cid):
        reads[cid] = reads.get(cid, 0) + 1
        seen = (
            NY_CUTOFF - timedelta(minutes=1)
            if reads[cid] == 1
            else NY_CUTOFF + timedelta(seconds=5)
        )
        return {"source": "kalshi_live", "bid_cents": 40, "ask_cents": 45, "updated_at": seen,
                "age_s": 3.0, "fresh": True}  # fmt: skip

    t._quote_quality_info = info
    t._record_weather_baseline_observations()
    assert _written(t) == CONTRACTS
    assert {lt._ledger_quote_fields(s)[2] for s in t.recorded} == {NY_CUTOFF - timedelta(minutes=1)}


# -- the event's own city


def test_a_denver_gap_fill_is_judged_on_denvers_cutoff(monkeypatch, ladder):
    _memo(ladder, "DEN", 7)
    t = _partial_then_retry(
        monkeypatch,
        ladder,
        contracts=DEN,
        city="DEN",
        # the pass 4 min before the quote (inside the late-quote bound)
        first=NY_CUTOFF + timedelta(minutes=56),
        retry=DEN_CUTOFF + timedelta(minutes=30),
        quote_at=NY_CUTOFF + timedelta(hours=1),  # after New York's cutoff, before Denver's
    )
    assert _written(t) == [DEN[0], DEN[2], DEN[1]]


def test_a_denver_gap_fill_quoted_at_denvers_cutoff_is_refused(monkeypatch, ladder):
    _memo(ladder, "DEN", 7)
    t = _partial_then_retry(
        monkeypatch,
        ladder,
        contracts=DEN,
        city="DEN",
        first=DEN_CUTOFF - timedelta(hours=3),
        retry=DEN_CUTOFF + timedelta(minutes=30),
        quote_at=DEN_CUTOFF,
    )
    assert _written(t) == [DEN[0], DEN[2]]


# -- once per forecast, and again when it moves


def test_a_refused_leg_is_not_retried_every_poll(monkeypatch, ladder, caplog):
    t = _partial_then_retry(
        monkeypatch,
        ladder,
        first=NY_CUTOFF - timedelta(hours=1),
        retry=NY_CUTOFF + timedelta(minutes=30),
        quote_at=NY_CUTOFF + timedelta(minutes=29),
    )
    _advance_cycle(monkeypatch, t, ladder, generation=9, forecast=(84.0, 3.2))
    _at(monkeypatch, NY_CUTOFF + timedelta(minutes=31))
    _quotes(t, NY_CUTOFF + timedelta(minutes=30))
    t._record_weather_baseline_observations()
    assert len(t.recorded) == 2
    assert len(_refusals(caplog)) == 1, "a refusal is logged once per forecast, not per poll"


def test_a_refused_leg_records_again_when_its_forecast_moves(monkeypatch, ladder):
    t = _partial_then_retry(
        monkeypatch,
        ladder,
        first=NY_CUTOFF - timedelta(hours=1),
        retry=NY_CUTOFF + timedelta(minutes=30),
        quote_at=NY_CUTOFF + timedelta(minutes=29),
    )
    for generation, forecast, minute in ((9, (85.0, 3.2), 40), (10, (84.0, 3.2), 50)):
        _advance_cycle(monkeypatch, t, ladder, generation=generation, forecast=forecast)
        _at(monkeypatch, NY_CUTOFF + timedelta(minutes=minute))
        _quotes(t, NY_CUTOFF + timedelta(minutes=minute - 1))
        t._record_weather_baseline_observations()
    assert _written(t)[2:] == CONTRACTS + CONTRACTS, "away and back: both fresh passes whole"


# -- fail closed, per event


def _failures(caplog):
    return [r.getMessage() for r in caplog.records if "cutoff check FAILED" in r.getMessage()]


def _refused_unknown(monkeypatch, ladder, caplog, lookup):
    """A fresh pre-cutoff pass under a patched cutoff lookup: a REFUSAL (logged once,
    cutoff "unknown", marked observed), never a failed check that retries every poll."""
    from sibyl.research import weather_fitness

    monkeypatch.setattr(weather_fitness, "forecast_cutoff_utc", lookup)
    t = _trader(monkeypatch, ladder=ladder)
    _at(monkeypatch, NY_CUTOFF - timedelta(hours=1))
    t._record_weather_baseline_observations()
    assert _written(t) == []
    (refusal,) = _refusals(caplog)
    assert "cutoff unknown" in refusal
    assert _failures(caplog) == []


def test_an_unknown_cutoff_refuses(monkeypatch, ladder, caplog):
    _refused_unknown(monkeypatch, ladder, caplog, lambda target, city: None)


def test_a_cutoff_lookup_that_raises_refuses(monkeypatch, ladder, caplog):
    def _boom(target, city):
        raise KeyError(city)

    _refused_unknown(monkeypatch, ladder, caplog, _boom)


def test_a_naive_cutoff_refuses(monkeypatch, ladder, caplog):
    _refused_unknown(monkeypatch, ladder, caplog, lambda target, city: datetime(2026, 8, 27, 14, 0))


def test_one_events_failed_cutoff_check_never_stops_another_event(monkeypatch, ladder, caplog):
    _memo(ladder, "DEN", 7)
    t = _trader(monkeypatch, ladder=ladder, contract_ids=[*CONTRACTS, *DEN])
    _at(monkeypatch, NY_CUTOFF - timedelta(hours=1))
    healthy = t._quote_quality_info

    def info(cid):
        if cid.startswith("KXHIGHNY-"):
            raise RuntimeError("book unreadable")
        return healthy(cid)

    t._quote_quality_info = info
    caplog.set_level(logging.INFO, logger=lt.logger.name)
    t._record_weather_baseline_observations()
    assert _written(t) == DEN
    (failed,) = _failures(caplog)
    assert "'NY'" in failed
    (funnel,) = _funnel(caplog, 7)
    assert funnel.endswith(
        "refused_after_cutoff=0 late_quote_substituted=0 late_quote_no_prior=0 "
        "quote_on_time=3 cutoff_check_failed=3"
    )


def test_a_failed_cutoff_check_still_reports_the_empty_pass(monkeypatch, ladder, caplog):
    t = _trader(monkeypatch, ladder=ladder)
    _at(monkeypatch, NY_CUTOFF - timedelta(hours=1))

    def info(cid):
        raise RuntimeError("book unreadable")

    t._quote_quality_info = info
    t._record_weather_baseline_observations()
    assert _written(t) == []
    assert len(_no_observation_warnings(caplog)) == 1, "a failed check is not a refusal"


# -- the empty-pass warning


def test_a_pass_of_only_refused_legs_does_not_claim_a_retry(monkeypatch, ladder, caplog):
    # The refused leg is marked observed; "next pass retries" would be false.
    _partial_then_retry(
        monkeypatch,
        ladder,
        first=NY_CUTOFF - timedelta(hours=1),
        retry=NY_CUTOFF + timedelta(minutes=30),
        quote_at=NY_CUTOFF + timedelta(minutes=29),
    )
    assert _no_observation_warnings(caplog) == []


def test_a_refusal_does_not_hide_another_events_empty_pass(monkeypatch, ladder, caplog):
    # NY's leg is refused while a CHI event, unquoted, writes nothing: that pass is
    # still the "produced NO observations" anomaly, and must still say so.
    chi = "KXHIGHCHI-26AUG27-B80.5"
    ladder[("CHI", "2026-08-27", "daily_high", 81.0, 3.0, 7)] = {80.5: 0.55}
    t = _trader(monkeypatch, ladder=ladder, contract_ids=[*CONTRACTS, chi])
    _at(monkeypatch, NY_CUTOFF - timedelta(hours=1))
    _quotes(t, {chi: None})
    calls = {"n": 0}

    def _flaky(sig):
        calls["n"] += 1
        if calls["n"] == 2:
            return None
        t.recorded.append(sig)
        return "pid"

    t._record_alpha_prediction = _flaky
    t._record_weather_baseline_observations()
    assert _written(t) == [CONTRACTS[0], CONTRACTS[2]]

    ladder[("CHI", "2026-08-27", "daily_high", 81.0, 3.0, 8)] = {80.5: 0.55}
    _advance_cycle(monkeypatch, t, ladder, generation=8, forecast=(84.0, 3.2))
    _at(monkeypatch, NY_CUTOFF + timedelta(minutes=30))  # CHI's cutoff is 15:00Z
    _quotes(t, {chi: None, SWALLOWED: NY_CUTOFF + timedelta(minutes=29)})
    caplog.clear()
    t._record_alpha_prediction = lambda sig: (t.recorded.append(sig), "pid")[1]
    t._record_weather_baseline_observations()
    assert SWALLOWED not in _written(t)
    assert len(_no_observation_warnings(caplog)) == 1


def test_a_moved_forecast_mints_a_new_snapshot_for_every_leg(monkeypatch, ladder):
    t = _trader(monkeypatch, ladder=ladder)
    t._record_weather_baseline_observations()
    old = list(t.recorded)
    assert len(old) == 3

    _advance_cycle(monkeypatch, t, ladder, generation=8, forecast=(85.0, 3.1))
    t._record_weather_baseline_observations()
    new = t.recorded[3:]
    assert len(new) == 3, "a moved forecast is a new observation of every strike"
    assert len(_snapshot_ids(new)) == 1, "the new ladder must be ONE snapshot"
    assert _snapshot_ids(new).isdisjoint(_snapshot_ids(old)), "must not join the old one"
    assert len({s.created_at for s in new}) == 1
    assert new[0].created_at > old[0].created_at, "a new view at a new time"


def test_the_snapshot_key_names_the_forecast_and_never_the_generation(monkeypatch, ladder):
    """The generation is the cycle counter; a snapshot named after it is a
    snapshot per poll, which is what forked the ladder."""
    t = _trader(monkeypatch, ladder=ladder)
    t._record_weather_baseline_observations()
    (snapshot_id,) = _snapshot_ids(t.recorded)
    assert "gen" not in snapshot_id, snapshot_id
    assert snapshot_id.startswith("WX:DAILY_HIGH:2026-08-27:NY@t84.00s3.20-"), snapshot_id


def test_a_forecast_that_moves_away_and_back_is_a_new_snapshot(monkeypatch, ladder):
    """84 -> 85 -> 84 is three views at three times, not the first one resumed;
    the first-seen stamp in the key is what keeps the third apart from the first."""
    t = _trader(monkeypatch, ladder=ladder)
    t._record_weather_baseline_observations()
    _advance_cycle(monkeypatch, t, ladder, generation=8, forecast=(85.0, 3.1))
    t._record_weather_baseline_observations()
    _advance_cycle(monkeypatch, t, ladder, generation=9, forecast=(84.0, 3.2))
    t._record_weather_baseline_observations()
    assert len(t.recorded) == 9
    assert len(_snapshot_ids(t.recorded)) == 3, "three views must be three snapshots"


def test_a_pass_that_lands_nothing_freezes_no_snapshot(monkeypatch, ladder):
    """0/3 written means there is no ladder to complete: the next pass mints a
    fresh pair whose predicted_at is when the rows were actually recorded, not
    the earlier clock of a pass that recorded nothing."""
    t = _trader(monkeypatch, ladder=ladder)
    t._record_alpha_prediction = lambda sig: None
    t._record_weather_baseline_observations()
    assert not t._weather_snapshots, "nothing landed, so nothing is frozen"

    _advance_cycle(monkeypatch, t, ladder, generation=8, forecast=(84.0, 3.2))
    t._record_alpha_prediction = lambda sig: (t.recorded.append(sig), "pid")[1]
    t._record_weather_baseline_observations()
    assert len(t.recorded) == 3
    assert len(_snapshot_ids(t.recorded)) == 1


def test_sub_quantum_forecast_noise_is_the_same_forecast(monkeypatch, ladder):
    """A re-derived sigma that wobbles below the identity quantum (2 dp) must
    not re-record the universe every poll — the exact flood the dedup exists
    to stop. The memo key itself rounds sigma to 3 dp, so the wobble is real."""
    t = _trader(monkeypatch, ladder=ladder)
    t._record_weather_baseline_observations()
    assert len(t.recorded) == 3
    _advance_cycle(monkeypatch, t, ladder, generation=8, forecast=(84.0, 3.204))
    t._record_weather_baseline_observations()
    assert len(t.recorded) == 3, "float noise re-recorded the ladder"
    _advance_cycle(monkeypatch, t, ladder, generation=9, forecast=(84.0, 3.21))
    t._record_weather_baseline_observations()
    assert len(t.recorded) == 6, "a move at the quantum IS a moved forecast"


def test_a_malformed_memo_entry_costs_only_itself(monkeypatch, ladder):
    """One bad memo key used to raise out of `_weather_ladder_index` and, via
    the fail-soft handler, zero the whole pass — every other event's ladder was
    valid. Per-entry guard: the bad entry is skipped, the good one records."""
    bad = {("CHI", "2026-08-27", "daily_high", None, "not-a-sigma", 7): {70.5: 0.5}}
    t = _trader(monkeypatch, ladder={**ladder, **bad})
    t._record_weather_baseline_observations()
    assert len(t.recorded) == 3, "the well-formed event must still record"


# ── freshness: the observation path uses the SAME authority as the decision rows
#
# `quote_quality()` reports whatever quote is INSTALLED plus `fresh` (#2055),
# while `best_bid/ask` — what the strategy prices against — fall back to a
# synthetic touch once the quote ages out. `_stamp_quote_metadata` gates the
# decision rows on `fresh`; the observation path read only `age_s` against its
# own 300s cap and skipped even that when the age was None, so it could record
# a touch the book had stopped serving — "a market that was not there", the
# failure the baseline exists to prevent — and never stamped `quote_source`.


def _quote_info(**over):
    base = {
        "source": "kalshi_live",
        "bid_cents": 40,
        "ask_cents": 45,
        "updated_at": SEEN,
        "age_s": 3.0,
        "fresh": True,
    }
    base.update(over)
    return base


def test_a_fresh_two_sided_quote_is_recorded_with_its_provenance(monkeypatch, ladder):
    t = _trader(monkeypatch, ladder=ladder)
    t._record_weather_baseline_observations()
    assert len(t.recorded) == 3
    for s in t.recorded:
        assert s.metadata["quote_source"] == "kalshi_live"
        assert s.metadata["quote_basis"] == "kalshi_live"
        assert lt._ledger_quote_fields(s)[:2] == (40, 45)


def test_a_quote_the_book_calls_stale_is_not_a_touch_even_inside_the_age_cap(
    monkeypatch, ladder, caplog
):
    import logging

    t = _trader(monkeypatch, ladder=ladder)
    t._quote_quality_info = lambda cid: _quote_info(age_s=200.0, fresh=False)
    with caplog.at_level(logging.INFO, logger="sibyl.execution.live_trader"):
        t._record_weather_baseline_observations()
    assert t.recorded == [], "the book stopped serving this touch; it is not a market"
    assert any("stale=3" in r.getMessage() for r in caplog.records), "funnelled as stale_quote"


def test_a_quote_with_no_age_is_not_a_touch(monkeypatch, ladder, caplog):
    """`age_s` is None when the installed quote was never a real one; the cap
    cannot bound it and the old path skipped the check entirely."""
    import logging

    t = _trader(monkeypatch, ladder=ladder)
    t._quote_quality_info = lambda cid: _quote_info(age_s=None)
    with caplog.at_level(logging.INFO, logger="sibyl.execution.live_trader"):
        t._record_weather_baseline_observations()
    assert t.recorded == []
    assert any("stale=3" in r.getMessage() for r in caplog.records)


def test_the_central_stamp_honours_the_observations_own_basis(monkeypatch, ladder):
    """The builder pre-writes the touch, so `_stamp_quote_metadata`'s
    `setdefault`s could never refuse it — the gate's contract was only honest
    if the observation declared a basis. It now does: run one through the
    central stamp against a book that has since gone STALE, and the observed
    touch must survive un-relabelled (the early return on `quote_basis`)."""
    t = _trader(monkeypatch, ladder=ladder)
    t._record_weather_baseline_observations()
    sig = t.recorded[0]
    t._cycle_max_quote_age_s = None
    t._quote_quality_info = lambda cid: _quote_info(age_s=1200.0, fresh=False)
    t._stamp_quote_metadata(sig)
    assert lt._ledger_quote_fields(sig)[:2] == (40, 45), "the observed touch was relabelled"
    assert sig.metadata["quote_source"] == "kalshi_live"
    assert sig.metadata["quote_basis"] == "kalshi_live"


# ── book scoping ─────────────────────────────────────────────────────────────


def test_a_non_weather_book_records_nothing_and_stays_silent(monkeypatch, ladder, caplog):
    """`_poll_cycle` calls the recorder on EVERY book. A crypto/sports book has
    no weather plugin and must return without a warning — otherwise every
    non-weather daemon logs "no model" once per poll for life."""
    import logging

    t = _trader(monkeypatch, ladder=ladder)
    t._domain_registry = SimpleNamespace(get_model=lambda d: None, registered_domains=["crypto"])
    with caplog.at_level(logging.WARNING, logger="sibyl.execution.live_trader"):
        t._record_weather_baseline_observations()
    assert t.recorded == []
    assert not [r for r in caplog.records if r.getMessage().startswith("weather baseline:")]


def test_an_empty_universe_on_a_weather_book_warns(monkeypatch, ladder, caplog):
    """The recorder's universe is the strategy's (`_config.contract_ids`). Empty
    on a weather book is a baseline with no rows and no failure anywhere — the
    silent shape this whole feature exists to refuse. It used to `return`."""
    import logging

    t = _trader(monkeypatch, ladder=ladder, contract_ids=[])
    with caplog.at_level(logging.WARNING, logger="sibyl.execution.live_trader"):
        t._record_weather_baseline_observations()
    assert t.recorded == []
    assert any(
        "no contract_ids" in r.getMessage()
        for r in caplog.records
        if r.levelno >= logging.WARNING and r.getMessage().startswith("weather baseline:")
    ), [r.getMessage() for r in caplog.records]


# ── the guard collision, driven through the REAL record path ─────────────────
#
# Every test above replaces `_record_alpha_prediction` with a list append, which
# is why they all stayed green while production dropped every traded strike.
# Weather is in `_RECORD_ONCE_DOMAINS`, its decision row is written earlier in
# the same `_poll_cycle`, and that row adds the contract to `_forecast_seen` — a
# set keyed on contract_id alone and NEVER cleared. So the end-of-cycle baseline
# pass found every contract the model had TRADED already seen and returned early,
# leaving an "unselected" baseline made of exactly the contracts we did not
# trade: the reverse selection this whole feature exists to avoid, arriving
# through the dedup guard instead of the edge filter.
#
# These fake only the LEDGER, so the guard itself runs.


class TestRecordOnceCollision:
    def _trader(self):
        from types import SimpleNamespace

        t = lt.LiveTrader.__new__(lt.LiveTrader)
        self.calls = []

        def _rec(*a, **k):
            self.calls.append(a[0] if a else None)
            return f"pid{len(self.calls)}"

        t._alpha_ledger = SimpleNamespace(record_prediction=_rec)
        t._forecast_seen = set()
        t._signal_registry = {}
        t._alpha_model_cache = {}
        t._config = SimpleNamespace(
            contract_ids=[],
            tournament_variant=None,
            tournament_model_id=None,
            model_dir="",
            domains={},
            production_model_id="wx_v2",
            mode="paper",
        )
        t._get_regime_state = lambda: 0
        return t

    def _sig(self, **meta):
        from sibyl.markets.base import Side
        from sibyl.trading.signal import Signal

        return Signal(
            contract_id="KXHIGHNY-26AUG27-B84.5",
            side=Side.YES,
            quantity=0,
            price_cents=42,
            edge_cents=0,
            model_prob=0.43,
            confidence=0.0,
            strategy="weather_baseline",
            domain="weather",
            created_at=datetime.now(UTC),
            metadata=dict(meta),
        )

    def test_an_observation_survives_a_prior_decision_row(self):
        """THE regression. Before the fix this returned None and the traded
        strike vanished from the baseline."""
        t = self._trader()
        assert t._record_alpha_prediction(self._sig()) is not None
        assert "KXHIGHNY-26AUG27-B84.5" in t._forecast_seen
        got = t._record_alpha_prediction(self._sig(record_only=True, observation=True))
        assert got is not None, "the traded strike was dropped from the baseline"

    def test_an_observation_does_not_suppress_the_next_decision_row(self):
        """The same collision in the other direction: an observation must not
        mark the contract seen, or the real decision row would be lost."""
        t = self._trader()
        assert t._record_alpha_prediction(self._sig(record_only=True, observation=True))
        assert t._forecast_seen == set(), "an observation must not mark the contract seen"
        assert t._record_alpha_prediction(self._sig()) is not None

    def test_record_once_still_holds_for_decision_rows(self):
        """The guard must keep doing its job — it exists because the book
        re-scores the same contract every poll and would flood the ledger."""
        t = self._trader()
        assert t._record_alpha_prediction(self._sig()) is not None
        assert t._record_alpha_prediction(self._sig()) is None

    def test_a_suppressed_write_reports_None_not_success(self):
        """The recorder counts prediction_ids, not calls. `_record_alpha_prediction`
        swallows every failure and returns None on each early return, so counting
        calls would report a healthy pass that wrote nothing."""
        t = self._trader()
        t._record_alpha_prediction(self._sig())
        assert t._record_alpha_prediction(self._sig()) is None

    # ── the registry mirror: the DECISION signal's provenance must survive ────
    #
    # `_record_alpha_prediction` mirrors `metadata` / `created_at` into
    # `_signal_registry[contract_id]` so the settlement publish site can enrich
    # the SettlementEvent. The `_forecast_seen` bypass above was given the
    # observation discriminator; the mirror was not, so for every contract the
    # strategy TRADED this cycle the end-of-cycle observation overwrote the
    # decision's provenance with `record_only` / `observation` / `snapshot_id`
    # and its own created_at — a silent provenance swap on exactly the contracts
    # a decision was made about.

    def _registered(self, t, sig):
        """The entry `_process_cycle_signals` creates for an approved signal."""
        t._signal_registry[sig.contract_id] = {
            "model_prob": sig.model_prob,
            "side": sig.side.value,
            "strategy": "directional",
            "metadata": sig.metadata,
            "created_at": sig.created_at.isoformat(),
        }
        return t._signal_registry[sig.contract_id]

    def test_an_observation_does_not_clobber_the_decision_signals_registry_entry(self):
        t = self._trader()
        decision = self._sig(source="cycle_signal")
        assert t._record_alpha_prediction(decision) is not None
        reg = self._registered(t, decision)
        decision_created_at = reg["created_at"]

        observation = self._sig(record_only=True, observation=True, snapshot_id="x")
        assert t._record_alpha_prediction(observation) is not None

        assert reg["metadata"] is decision.metadata, "the decision's provenance was replaced"
        assert "observation" not in reg["metadata"]
        assert "snapshot_id" not in reg["metadata"]
        assert reg["created_at"] == decision_created_at

    def test_a_decision_row_still_mirrors_its_minted_provenance(self):
        """The mirror must keep doing its job for the rows it exists for: the
        registry entry is created BEFORE the ledger write and must pick up the
        prediction_id the write minted."""
        t = self._trader()
        decision = self._sig(source="cycle_signal")
        reg = self._registered(t, decision)
        reg["metadata"] = {}  # the pre-write entry, no provenance yet
        assert t._record_alpha_prediction(decision) is not None
        assert reg["metadata"] is decision.metadata
        assert reg["metadata"].get("prediction_id"), "the minted provenance must reach the join"


# ── a late gap-fill quote (#2437 follow-up) ───────────────────────────────────
#
# A gap-filled leg keeps its pass's frozen predicted_at, but its quote is read on the
# poll that fills it: measured on gmk (2026-10-19, read-only), 295 of 7,778 TRAIN rows
# carry a quote observed after their predicted_at, p50 1,601 s and up to 21,964 s,
# while on-time rows' quote age peaks at 212 s. A quote observed more than 300 s after
# its pass is not written, so a written quote is at most 300 s after predicted_at: the
# late leg takes its latest touch observed AT OR BEFORE the pass's predicted_at (stale,
# not later than the pass; variant B3 of the impact study moved every v3 θ bound by at
# most 0.00022). With no such touch the leg is skipped and counted.

FIRST = NY_CUTOFF - timedelta(hours=2)
#: _partial_then_retry's first pass reads every leg's quote a minute before the pass.
EARLIER = FIRST - timedelta(minutes=1)


def _late_skips(caplog):
    return [r.getMessage() for r in caplog.records if "with no earlier touch" in r.getMessage()]


def _swallowed_row(t):
    (sig,) = [s for s in t.recorded if s.contract_id == SWALLOWED]
    return sig


def test_a_late_gap_fill_quote_is_never_written(monkeypatch, ladder, caplog):
    """The issue's red case: pass 1 at t0 writes A and C and loses B; pass 2 at t0 + 10 min
    sees B's quote observed at t0 + 9 min under the same forecast. B is written with its
    pass-1 touch, observed before t0, never the late one."""
    caplog.set_level(logging.INFO, logger=lt.logger.name)
    t = _partial_then_retry(
        monkeypatch,
        ladder,
        first=FIRST,
        retry=FIRST + timedelta(minutes=10),
        quote_at=FIRST + timedelta(minutes=9),
    )
    assert _written(t) == [CONTRACTS[0], CONTRACTS[2], SWALLOWED]
    for sig in t.recorded:
        assert lt._ledger_quote_fields(sig)[2] <= sig.created_at, "a late quote was written"
    b = _swallowed_row(t)
    assert b.created_at == FIRST, "the fill joins its pass"
    assert lt._ledger_quote_fields(b)[2] == EARLIER
    assert b.metadata["quote_substituted"] is True
    assert all("quote_substituted" not in s.metadata for s in t.recorded if s is not b)
    (funnel,) = _funnel(caplog, 8)
    assert "late_quote_substituted=1 late_quote_no_prior=0 quote_on_time=0 " in funnel


def test_a_gap_fill_quoted_within_the_bound_keeps_its_own_quote(monkeypatch, ladder, caplog):
    """The must-survive control: a quote 4 min after the pass is the same market."""
    caplog.set_level(logging.INFO, logger=lt.logger.name)
    t = _partial_then_retry(
        monkeypatch,
        ladder,
        first=FIRST,
        retry=FIRST + timedelta(minutes=5),
        quote_at=FIRST + timedelta(minutes=4),
    )
    b = _swallowed_row(t)
    assert lt._ledger_quote_fields(b)[2] == FIRST + timedelta(minutes=4)
    assert "quote_substituted" not in b.metadata
    (funnel,) = _funnel(caplog, 8)
    assert "late_quote_substituted=0 late_quote_no_prior=0 quote_on_time=1 " in funnel


@pytest.mark.parametrize(
    ("after", "own"),
    [
        (timedelta(seconds=300), True),  # exactly the bound: its own quote
        (timedelta(seconds=300, microseconds=1), False),
        (timedelta(seconds=301), False),
    ],
    ids=["300s", "300s+1us", "301s"],
)
def test_the_late_quote_bound_is_pinned_from_both_sides(monkeypatch, ladder, after, own):
    t = _partial_then_retry(
        monkeypatch,
        ladder,
        first=FIRST,
        retry=FIRST + timedelta(minutes=6),
        quote_at=FIRST + after,
    )
    observed = lt._ledger_quote_fields(_swallowed_row(t))[2]
    assert observed == (FIRST + after if own else EARLIER)


def _no_quote_then(t, monkeypatch, ladder, *, quote_b, fresh_b=True, then):
    """Pass 1 at FIRST: B (SWALLOWED) has ``quote_b`` (None: no quote) while A and C are
    quoted and written. Then pass 2 at ``then``, same forecast, B quoted 1 min earlier."""
    _at(monkeypatch, FIRST)

    def info(cid):
        if cid == SWALLOWED and quote_b is None:
            return None
        seen = quote_b if cid == SWALLOWED else EARLIER
        return {
            "source": "kalshi_live",
            "bid_cents": 40,
            "ask_cents": 45,
            "updated_at": seen,
            "age_s": 3.0,
            "fresh": fresh_b if cid == SWALLOWED else True,
        }

    t._quote_quality_info = info
    t._record_weather_baseline_observations()
    assert _written(t) == [CONTRACTS[0], CONTRACTS[2]]
    _memo(ladder, "NY", 8)
    monkeypatch.setattr(lt._wx_generation_source(), "generation", lambda: 8, raising=False)
    _at(monkeypatch, then)
    _quotes(t, then - timedelta(minutes=1))
    t._record_weather_baseline_observations()


def test_a_late_gap_fill_with_no_earlier_touch_is_skipped_and_counted(monkeypatch, ladder, caplog):
    caplog.set_level(logging.INFO, logger=lt.logger.name)
    t = _trader(monkeypatch, ladder=ladder)
    _no_quote_then(t, monkeypatch, ladder, quote_b=None, then=FIRST + timedelta(minutes=10))
    assert SWALLOWED not in _written(t)
    (skip,) = _late_skips(caplog)
    assert SWALLOWED in skip
    (funnel,) = _funnel(caplog, 8)
    assert "late_quote_substituted=0 late_quote_no_prior=1 quote_on_time=0 " in funnel
    assert _no_observation_warnings(caplog) == [], "an all-skipped pass promised a retry"


def test_a_skip_is_final_for_its_forecast(monkeypatch, ladder, caplog):
    caplog.set_level(logging.INFO, logger=lt.logger.name)
    t = _trader(monkeypatch, ladder=ladder)
    _no_quote_then(t, monkeypatch, ladder, quote_b=None, then=FIRST + timedelta(minutes=10))
    _memo(ladder, "NY", 9)
    monkeypatch.setattr(lt._wx_generation_source(), "generation", lambda: 9, raising=False)
    _at(monkeypatch, FIRST + timedelta(minutes=15))
    _quotes(t, FIRST + timedelta(minutes=14))
    t._record_weather_baseline_observations()
    assert SWALLOWED not in _written(t)
    assert len(_late_skips(caplog)) == 1


def test_a_touch_that_was_not_recordable_is_never_substituted(monkeypatch, ladder, caplog):
    """B's pass-1 quote was NOT fresh, so the builder refused it (stale) and the writer did
    not remember it: the late fill has no earlier touch and is skipped."""
    caplog.set_level(logging.INFO, logger=lt.logger.name)
    t = _trader(monkeypatch, ladder=ladder)
    _no_quote_then(
        t, monkeypatch, ladder, quote_b=EARLIER, fresh_b=False, then=FIRST + timedelta(minutes=10)
    )
    assert SWALLOWED not in _written(t)
    assert len(_late_skips(caplog)) == 1


def test_the_late_quote_bound_is_the_builders_own():
    from sibyl.domains.weather.baseline_observations import _MAX_QUOTE_AGE_S

    assert lt._WX_MAX_QUOTE_AFTER_S == _MAX_QUOTE_AGE_S == 300.0
    assert lt._WX_TOUCH_MEMORY == 128


@pytest.mark.parametrize(
    ("bid", "ask", "age_s", "fresh"),
    [
        (40, 45, 3.0, True),
        (40, 45, 300.0, True),
        (40, 45, 300.5, True),
        (40, 45, 3.0, False),
        (40, 45, None, True),
        (0, 45, 3.0, True),
        (40, 100, 3.0, True),
        (46, 45, 3.0, True),
    ],
)
def test_a_remembered_touch_is_exactly_what_the_builder_records(bid, ask, age_s, fresh):
    """``is_recordable_touch`` and the builder agree on every quote, so the writer only
    remembers what it would have written, and the builder's own freshness guard stays the
    one rule for every caller (a stale non-substitute quote is still refused)."""
    from sibyl.domains.weather.baseline_observations import (
        ObservedQuote,
        build_observation_signals,
        is_recordable_touch,
    )

    q = ObservedQuote(bid=bid, ask=ask, observed_at=SEEN, age_s=age_s, source="t", fresh=fresh)
    built, funnel = build_observation_signals(
        contract_ids=[CONTRACTS[0]],
        probability_for=lambda cid: 0.5,
        quote_for=lambda cid: q,
        now=SEEN,
        snapshot_key="k",
    )
    assert bool(built) is is_recordable_touch(q)


def test_the_substitute_is_the_newest_touch_at_or_before_the_pass():
    from types import SimpleNamespace as Q

    seen = [Q(observed_at=FIRST - timedelta(minutes=m)) for m in (30, 10, 0)]
    seen.append(Q(observed_at=FIRST + timedelta(seconds=1)))  # after the pass: never
    assert lt._wx_latest_touch(seen, FIRST).observed_at == FIRST  # at predicted_at counts
    assert lt._wx_latest_touch(seen[:2], FIRST).observed_at == FIRST - timedelta(minutes=10)
    assert lt._wx_latest_touch(seen[3:], FIRST) is None


# ── the production substitution path, its restart residual, a naive quote time ──
#
# The swallowed-write tests above substitute inside one forecast. In production the
# usual path is a MOVED forecast: every leg is pending again, the new pass has no quote
# for one leg, and that leg's quote arrives late. Its substitute is the touch the writer
# remembered on the SUPERSEDED pass (variant B3's own definition: the ticker's latest
# two-sided quote at or before the pass, from an earlier pass), so it can be hours old.

P1 = NY_CUTOFF - timedelta(hours=4)
P2 = NY_CUTOFF - timedelta(hours=2)
MOVED = (85.0, 3.2)


def _info_for(observed_at_for):
    """A quote-quality reader: ``observed_at_for(cid)`` is the leg's quote time, or None
    for a book that has no quote for it."""

    def info(cid):
        seen = observed_at_for(cid)
        if seen is None:
            return None
        return {
            "source": "kalshi_live",
            "bid_cents": 40,
            "ask_cents": 45,
            "updated_at": seen,
            "age_s": 3.0,
            "fresh": True,
        }

    return info


def _pass(monkeypatch, ladder, t, *, generation, at, observed_at_for, forecast=MOVED):
    _memo(ladder, "NY", generation, forecast=forecast)
    monkeypatch.setattr(lt._wx_generation_source(), "generation", lambda: generation, raising=False)
    _at(monkeypatch, at)
    t._quote_quality_info = _info_for(observed_at_for)
    t._record_weather_baseline_observations()


def _first_pass_at_p1(monkeypatch, ladder, t):
    """Pass 1 (generation 7, the fixture forecast) at P1 writes every leg, quoted at P1 - 1m."""
    _at(monkeypatch, P1)
    t._quote_quality_info = _info_for(lambda cid: P1 - timedelta(minutes=1))
    t._record_weather_baseline_observations()
    assert len(t.recorded) == 3


def _moved_then_late(monkeypatch, ladder, t):
    """The forecast moves: pass 2 at P2 has no quote for B and writes A and C. The next
    poll (same moved forecast) brings B's quote at P2 + 9 min, past the 300 s bound."""
    _pass(
        monkeypatch,
        ladder,
        t,
        generation=8,
        at=P2,
        observed_at_for=lambda cid: None if cid == SWALLOWED else P2 - timedelta(minutes=1),
    )
    assert [s.created_at for s in t.recorded if s.contract_id != SWALLOWED][-2:] == [P2, P2]
    _pass(
        monkeypatch,
        ladder,
        t,
        generation=9,
        at=P2 + timedelta(minutes=10),
        observed_at_for=lambda cid: P2 + timedelta(minutes=9),
    )


def test_a_moved_forecasts_late_leg_takes_the_superseded_passs_touch(monkeypatch, ladder, caplog):
    caplog.set_level(logging.INFO, logger=lt.logger.name)
    t = _trader(monkeypatch, ladder=ladder)
    _first_pass_at_p1(monkeypatch, ladder, t)
    _moved_then_late(monkeypatch, ladder, t)
    (b,) = [s for s in t.recorded if s.contract_id == SWALLOWED and s.created_at == P2]
    observed = lt._ledger_quote_fields(b)[2]
    assert observed == P1 - timedelta(minutes=1), "the superseded pass's touch"
    assert P2 - observed == timedelta(hours=2, minutes=1)
    assert b.metadata["quote_substituted"] is True
    (funnel,) = _funnel(caplog, 9)
    assert "late_quote_substituted=1 late_quote_no_prior=0 quote_on_time=0 " in funnel
    assert _late_skips(caplog) == []


def test_after_a_restart_a_late_leg_has_no_touch_and_is_skipped(monkeypatch, ladder, caplog):
    """The touch memory is process-local: a fresh trader (a restart) after pass 1 has no
    touch for B, so the same late leg is skipped and counted, not written late."""
    caplog.set_level(logging.INFO, logger=lt.logger.name)
    before = _trader(monkeypatch, ladder=ladder)
    _first_pass_at_p1(monkeypatch, ladder, before)
    t = _trader(monkeypatch, ladder=ladder)  # the restart
    _moved_then_late(monkeypatch, ladder, t)
    assert [s for s in t.recorded if s.contract_id == SWALLOWED] == []
    (skip,) = _late_skips(caplog)
    assert SWALLOWED in skip
    (funnel,) = _funnel(caplog, 9)
    assert "late_quote_substituted=0 late_quote_no_prior=1 quote_on_time=0 " in funnel


def test_a_naive_quote_time_on_a_post_cutoff_pass_costs_no_other_event(monkeypatch, ladder, caplog):
    """A pass at or after New York's cutoff takes every leg through the split, so a naive
    quote time reaches the late-quote check. It cannot be placed against predicted_at:
    the leg is kept as before the check (the scorer drops that pass whole) and is not
    counted on time, and Denver's healthy event is recorded normally."""
    caplog.set_level(logging.INFO, logger=lt.logger.name)
    _memo(ladder, "DEN", 7)
    t = _trader(monkeypatch, ladder=ladder, contract_ids=[*CONTRACTS, *DEN])
    _at(monkeypatch, NY_CUTOFF + timedelta(minutes=1))
    naive = datetime(2026, 8, 27, 14, 30)  # naive, and past the cutoff and the bound
    t._quote_quality_info = _info_for(
        lambda cid: naive if cid.startswith("KXHIGHNY-") else NY_CUTOFF
    )
    t._record_weather_baseline_observations()
    assert set(DEN) <= set(_written(t))
    assert _written(t) == [*CONTRACTS, *DEN]
    (funnel,) = _funnel(caplog, 7)
    assert "late_quote_substituted=0 late_quote_no_prior=0 quote_on_time=3 " in funnel
