"""The observation builder must be REACHED, not merely correct.

A helper that is right but unwired is indistinguishable from no helper at all,
and the builder's own unit tests cannot tell the difference — they call it
directly. These drive the trader.
"""

from __future__ import annotations

from datetime import UTC, datetime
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
    """Only the surface the recorder reads: the coherent ladder memo."""

    def __init__(self, ladder):
        self._ladder_memo = ladder


def _trader(monkeypatch, *, ladder, quote=(40, 45, SEEN), contract_ids=None):
    t = lt.LiveTrader.__new__(lt.LiveTrader)  # bypass heavy __init__
    t._config = SimpleNamespace(contract_ids=CONTRACTS if contract_ids is None else contract_ids)
    t._domain_registry = SimpleNamespace(get_model=lambda d: _Model(ladder))
    t._quote_quality_info = lambda cid: (
        None
        if quote is None
        else {
            "bid_cents": quote[0],
            "ask_cents": quote[1],
            "updated_at": quote[2],
            "age_s": 3.0,
        }
    )
    t.recorded = []
    t._record_alpha_prediction = t.recorded.append
    # `_weather_baseline_generation` is a CLASS attribute (deliberately — it is
    # read inside a fail-soft handler, so an instance built without __init__ must
    # not AttributeError). That means it PERSISTS across tests in a worker: set an
    # instance attribute so each test starts un-recorded, which is also what a
    # real trader does on its first write.
    t._weather_baseline_generation = -1
    monkeypatch.setattr(lt._wx_generation_source(), "generation", lambda: 7, raising=False)
    return t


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


def test_one_ladder_generation_records_once(monkeypatch, ladder):
    """Per generation, not per poll. A 60s cycle would multiply autocorrelated
    duplicates that inflate n without adding one independent observation."""
    t = _trader(monkeypatch, ladder=ladder)
    t._record_weather_baseline_observations()
    first = len(t.recorded)
    t._record_weather_baseline_observations()
    assert len(t.recorded) == first, "same generation must not re-record"


def test_a_new_generation_records_again(monkeypatch, ladder):
    """A fresh forecast is a fresh observation — but only when the memo actually
    HAS a ladder for the new generation. The gen-8 entry below is what makes this
    a test of re-recording rather than of the generation filter."""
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
    assert t._weather_baseline_generation != 7, "an empty pass must be retried"

    t2 = _trader(monkeypatch, ladder=ladder)
    t2._weather_baseline_generation = t._weather_baseline_generation
    t2._record_weather_baseline_observations()
    assert len(t2.recorded) == 3, "the retry must actually record"


def test_a_partial_write_does_not_consume_the_generation(monkeypatch, ladder):
    """Same argument one step in: some rows landed, so the snapshot is
    incomplete. The deterministic snapshot_id makes the retry idempotent."""
    t = _trader(monkeypatch, ladder=ladder)
    calls = {"n": 0}

    def _flaky(sig):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("ledger blip")
        t.recorded.append(sig)

    t._record_alpha_prediction = _flaky
    t._record_weather_baseline_observations()
    assert len(t.recorded) == 2
    assert t._weather_baseline_generation != 7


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
