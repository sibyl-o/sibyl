"""The unselected observation set — weather's missing market baseline.

Weather records a ledger row for every contract that cleared `min_edge_cents`,
which is a selection on DISAGREEMENT WITH THE MARKET. Computing the market's
calibration on that set returns the selection rule, not the market: measured
2026-08-29 on 4,575 settled rows, contracts quoted at 3c resolved YES 63.6% of
the time and contracts quoted at 96c resolved YES 0.0% — a perfectly inverted
curve, and an absurd t=15.57 "skill". Neither number described the market.

Being pre-gate (ADR-021 #52-weather) removed the RISK-APPROVAL selection layer.
It could not remove this one: `_record_alpha_prediction` takes a Signal, and the
strategies return `[]` before constructing one:

    if total_edge < self._config.min_edge_cents:
        return []          # no Signal exists, so nothing is recorded

These observations are the complement — one uniform row per SCANNED contract,
carrying the coherent ladder probability and the real two-sided quote, whether or
not any strategy had an opinion worth trading.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from sibyl.domains.weather.baseline_observations import (
    ObservedQuote,
    build_observation_signals,
)

NOW = datetime(2026, 8, 27, 12, 0, tzinfo=UTC)
SEEN = datetime(2026, 8, 27, 11, 59, 30, tzinfo=UTC)
#: The shape the trader mints: forecast identity + first-seen stamp, never the
#: ladder generation (which advances every poll).
SNAPSHOT_KEY = "t84.00s3.20-20260827T120000.000000"


def _q(bid, ask, seen=SEEN, age=3.0, source="kalshi_live", fresh=True) -> ObservedQuote:
    """The installed quote as the paper book reports it: a fresh venue touch."""
    return ObservedQuote(bid, ask, seen, age, source, fresh)


# one event, three strikes; plus a strike of a DIFFERENT event
LADDER = {
    "KXHIGHNY-26AUG27-B80.5": 0.71,
    "KXHIGHNY-26AUG27-B84.5": 0.43,
    "KXHIGHNY-26AUG27-B86.5": 0.12,
    "KXHIGHCHI-26AUG27-B70.5": 0.88,
}
QUOTES = {
    "KXHIGHNY-26AUG27-B80.5": _q(68, 72),
    "KXHIGHNY-26AUG27-B84.5": _q(40, 45),
    "KXHIGHNY-26AUG27-B86.5": _q(9, 13),
    "KXHIGHCHI-26AUG27-B70.5": _q(85, 89),
}


def _build(contract_ids=None, ladder=None, quotes=None):
    ladder = LADDER if ladder is None else ladder
    quotes = QUOTES if quotes is None else quotes
    return build_observation_signals(
        contract_ids=list(LADDER) if contract_ids is None else contract_ids,
        probability_for=lambda cid: ladder.get(cid),
        quote_for=lambda cid: quotes.get(cid),
        now=NOW,
        snapshot_key=SNAPSHOT_KEY,
    )


def test_every_scanned_contract_becomes_one_observation():
    sigs, funnel = _build()
    assert len(sigs) == 4
    assert {s.contract_id for s in sigs} == set(LADDER)
    assert funnel["scanned"] == 4 and funnel["recorded"] == 4


def test_observations_never_trade():
    """quantity=0 and record_only=True: an observation is a forecast, not a bet.
    A PnL reader that multiplies by quantity must be unable to see these."""
    sigs, _ = _build()
    assert all(s.quantity == 0 for s in sigs)
    assert all((s.metadata or {}).get("record_only") is True for s in sigs)


def test_one_events_strikes_share_a_snapshot_and_events_do_not():
    """The ladder must be ONE snapshot. Weather currently has no two strikes of
    an event sharing a predicted_at — checked against the live ledger, zero
    comparable pairs — so a CDF can never be reconstructed from it."""
    sigs, _ = _build()
    snaps = {s.contract_id: (s.metadata or {})["snapshot_id"] for s in sigs}
    ny = {snaps[c] for c in LADDER if c.startswith("KXHIGHNY")}
    chi = {snaps[c] for c in LADDER if c.startswith("KXHIGHCHI")}
    assert len(ny) == 1, "one event's strikes must share one snapshot"
    assert len(chi) == 1
    assert ny != chi, "different events must not be merged into one snapshot"


def test_the_probability_is_P_YES_uniformly():
    """Uniform orientation is the point. The traded rows carry side-relative
    confidence; mixing the two conventions is what produced Brier(p) vs
    Brier(1-p) confusion on the crypto book."""
    sigs, _ = _build()
    by_id = {s.contract_id: s for s in sigs}
    assert by_id["KXHIGHNY-26AUG27-B80.5"].model_prob == pytest.approx(0.71)
    assert by_id["KXHIGHNY-26AUG27-B86.5"].model_prob == pytest.approx(0.12)
    assert all((s.metadata or {}).get("forecast_prob") == s.model_prob for s in sigs)


def test_the_two_sided_quote_reaches_the_ledger_columns():
    """Stamp -> extract as one wire, so a key-name mismatch cannot pass."""
    from sibyl.execution import live_trader as lt

    sigs, _ = _build()
    s = next(x for x in sigs if x.contract_id == "KXHIGHNY-26AUG27-B84.5")
    assert lt._ledger_quote_fields(s) == (40, 45, SEEN)


def test_the_exact_touch_is_always_recoverable_so_the_mid_is_never_lossy():
    """`price_cents` is an int, so ANY mid rule loses information on odd spreads.
    `(bid+ask)//2` tilts every one of them down; Python's half-to-even round()
    also tilts down whenever the integer parts are even, which a fixed spread
    across a ladder makes systematic rather than incidental.

    So the mid is not the authority. The raw two-sided touch is stored in its own
    ledger columns, and the exact float mid is recoverable from it — that is what
    an analysis must use, and it is exact for every spread.
    """
    quotes = {c: _q(10 + 2 * i, 15 + 2 * i) for i, c in enumerate(LADDER)}
    sigs, _ = _build(quotes=quotes)

    for s in sigs:
        bid = s.metadata["quote_bid_cents"]
        ask = s.metadata["quote_ask_cents"]
        assert (bid, ask) == quotes[s.contract_id][:2], "the touch must be exact"
        assert abs(s.price_cents - (bid + ask) / 2) <= 0.5, "mid within one tick"


def test_the_spread_is_stored_not_inferred_from_the_mid():
    """A spread reconstructed from a rounded mid is wrong by up to a cent; the
    entry cost this whole change exists to make knowable would inherit that."""
    sigs, _ = _build()
    s = next(x for x in sigs if x.contract_id == "KXHIGHNY-26AUG27-B84.5")
    assert s.metadata["spread_cents"] == 5


def test_a_contract_the_model_could_not_score_is_not_an_observation():
    """No probability means no forecast. Recording 0.5 would inject a fake
    neutral opinion into the baseline — `_no_prediction` returns exactly that."""
    sigs, funnel = _build(ladder={"KXHIGHNY-26AUG27-B80.5": 0.71})
    assert [s.contract_id for s in sigs] == ["KXHIGHNY-26AUG27-B80.5"]
    assert funnel["no_probability"] == 3


def test_a_contract_without_a_two_sided_quote_is_not_an_observation():
    """The whole purpose is a market baseline; a row with no market is not one.
    Counted, not silently dropped."""
    sigs, funnel = _build(quotes={"KXHIGHNY-26AUG27-B80.5": _q(68, 72)})
    assert [s.contract_id for s in sigs] == ["KXHIGHNY-26AUG27-B80.5"]
    assert funnel["no_quote"] == 3


def test_a_crossed_or_inverted_quote_is_refused():
    """bid > ask is not a market. Recording it as one would put a negative
    spread into the baseline."""
    sigs, funnel = _build(
        quotes={c: _q(72, 68) for c in LADDER},
    )
    assert sigs == []
    assert funnel["crossed"] == 4, "a crossed book is its own cause, not 'no quote'"


def test_non_weather_contracts_are_ignored():
    sigs, _ = _build(contract_ids=["KXBTCD-26AUG2712-B63950", "KXHIGHNY-26AUG27-B80.5"])
    assert [s.contract_id for s in sigs] == ["KXHIGHNY-26AUG27-B80.5"]


def test_the_builder_is_deterministic():
    """Same inputs, same snapshot ids — a rerun must not fork the ladder."""
    a, _ = _build()
    b, _ = _build()
    assert [(s.contract_id, (s.metadata or {})["snapshot_id"]) for s in a] == [
        (s.contract_id, (s.metadata or {})["snapshot_id"]) for s in b
    ]


# ── the causes that were conflated, kept apart ───────────────────────────────


def test_a_one_sided_book_is_counted_apart_from_a_missing_one():
    """Kalshi quotes 1-99, so a 0 bid means NO bid. Those cluster hard on the
    extremes — a book with no bid is overwhelmingly a 1c contract — so folding
    them into a generic "no quote" would re-thin exactly the 3c/96c buckets the
    inverted calibration curve lived in. Counted separately so the under-coverage
    is visible rather than inferred."""
    sigs, funnel = _build(quotes={c: _q(0, 4) for c in LADDER})
    assert sigs == []
    assert funnel["one_sided"] == 4
    assert funnel["no_quote"] == 0


def test_a_stale_quote_is_refused():
    """Storing `quote_observed_at` is not enforcing it. A quote hours old,
    recorded at its mid against a predicted_at of now, asserts a market that was
    not there — worse than no quote for an at-price statistic."""
    sigs, funnel = _build(quotes={c: _q(40, 45, age=9_999.0) for c in LADDER})
    assert sigs == []
    assert funnel["stale_quote"] == 4


def test_a_quote_the_producer_calls_stale_is_refused_whatever_its_age():
    """The producer's `fresh` verdict is the AUTHORITY — the same flag the
    decision rows are gated on (`_stamp_quote_metadata`), so both cohorts agree
    on what a touch is. `quote_quality` keeps reporting the installed numbers
    after the book has stopped serving them; 200s is inside the age cap, and
    still not a touch if the book says so."""
    sigs, funnel = _build(quotes={c: _q(40, 45, age=200.0, fresh=False) for c in LADDER})
    assert sigs == []
    assert funnel["stale_quote"] == 4
    assert funnel["no_quote"] == 0, "stale is its own cause, not 'no quote'"


def test_an_age_that_cannot_be_bounded_is_refused():
    """The cap is a bound only if it binds: an age of None (or a non-number)
    cannot be compared with it, and waving it through would record an
    installed quote of unknown age as a live touch. `stale_quote`, counted."""
    for age in (None, "3.0", True):
        sigs, funnel = _build(quotes={c: _q(40, 45, age=age) for c in LADDER})
        assert sigs == [], age
        assert funnel["stale_quote"] == 4, age


def test_a_fresh_quote_is_recorded_with_its_provenance():
    """`quote_source` names what installed the touch (the key the decision rows
    carry too, so the cohorts stratify alike) and `quote_basis` says what THIS
    row's touch is based on — a producer-set basis is final for the central
    stamp, which early-returns on it rather than re-reading the book."""
    sigs, funnel = _build()
    assert funnel["recorded"] == 4 and funnel["stale_quote"] == 0
    for s in sigs:
        assert s.metadata["quote_source"] == "kalshi_live"
        assert s.metadata["quote_basis"] == "kalshi_live"
        assert (s.metadata["quote_bid_cents"], s.metadata["quote_ask_cents"]) == QUOTES[
            s.contract_id
        ][:2]


def test_the_source_is_the_producers_not_a_constant():
    sigs, _ = _build(quotes={c: _q(40, 45, source="model_seed") for c in LADDER})
    assert {s.metadata["quote_source"] for s in sigs} == {"model_seed"}
    assert {s.metadata["quote_basis"] for s in sigs} == {"model_seed"}


def test_a_float_quote_cannot_slip_through_by_coercion():
    """Types are validated BEFORE conversion. An int() applied first would
    truncate 3.9 to 3 and turn True into 1, defeating the guard."""
    sigs, funnel = _build(quotes={c: _q(3.9, 45.2) for c in LADDER})
    assert sigs == []
    assert funnel["no_quote"] == 4


def test_a_bool_quote_cannot_be_stored_as_one_cent():
    sigs, funnel = _build(quotes={c: _q(True, 45) for c in LADDER})
    assert sigs == []
    assert funnel["no_quote"] == 4


def test_the_snapshot_id_is_a_function_of_the_key_not_the_clock():
    """The caller owns snapshot identity (it freezes one per event + forecast,
    see `LiveTrader._weather_snapshots`); the builder must derive the id from
    the key it is handed and nothing else, so a gap-fill that passes the frozen
    key re-derives the SAME ids instead of forking the ladder."""
    a, _ = _build()
    b = build_observation_signals(
        contract_ids=list(LADDER),
        probability_for=lambda cid: LADDER.get(cid),
        quote_for=lambda cid: QUOTES.get(cid),
        now=datetime(2027, 1, 1, tzinfo=UTC),  # a DIFFERENT wall clock
        snapshot_key=SNAPSHOT_KEY,
    )[0]
    assert [x.metadata["snapshot_id"] for x in a] == [x.metadata["snapshot_id"] for x in b]


def test_a_duplicate_contract_id_yields_one_observation():
    """A repeated id would otherwise double-weight one strike in a snapshot."""
    sigs, funnel = _build(contract_ids=["KXHIGHNY-26AUG27-B80.5"] * 3)
    assert len(sigs) == 1
    assert funnel["scanned"] == 1


# --- prob_convention (PR-1): the CALLER attests, the builder only carries it ----------
#
# This builder is a pure function over injected lookups: it cannot know whether
# `probability_for` returns a placed cell's mass (P(YES) of the contract) or anything else.
# So it declares NOTHING by default. The trader, which owns the lookup (the model's
# `_cell_memo`), passes the basis.


def test_the_builder_declares_nothing_by_default():
    signals, _ = _build()
    assert signals, "vacuous: no observations were built"
    for s in signals:
        assert "prob_convention" not in s.metadata, s.metadata
        assert "prob_convention_basis" not in s.metadata, s.metadata


def test_a_caller_supplied_basis_declares_p_yes_on_every_observation():
    signals, _ = build_observation_signals(
        contract_ids=list(LADDER),
        probability_for=LADDER.get,
        quote_for=QUOTES.get,
        now=NOW,
        snapshot_key=SNAPSHOT_KEY,
        prob_convention_basis="writer:weather_baseline/cell_memo",
    )
    assert signals, "vacuous: no observations were built"
    for s in signals:
        assert s.metadata["prob_convention"] == "p_yes"
        assert s.metadata["prob_convention_basis"] == "writer:weather_baseline/cell_memo"
        assert s.metadata["forecast_prob"] == pytest.approx(LADDER[s.contract_id])
