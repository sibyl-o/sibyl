"""``expiration_value`` is OPAQUE VENUE TEXT, and both entry points must keep it so.

WHAT THIS PINS, AND WHY IT IS NOT A TAUTOLOGY
---------------------------------------------
Nothing in ``src/`` or ``scripts/`` converts ``expiration_value`` to a number today
(measured 2026-09-21 against the merge head: the only ``float()`` of it in the repo is
in a test that does its own arithmetic over a frozen fixture). So the hazard here is
not a live bug — it is the NEXT consumer. Scoring crypto off the venue's own scalar
means calling ``float()`` on this column, and the module docstring of
``kalshi_determination`` forbidding that is prose, which cannot fail.

These tests make it fail. They drive the two places the venue's bytes actually enter
the system — the reality decode path (``fetch_determination``) and the exchange
listing parser (``parse_market_listing``) — over a corpus of MEASURED venue values,
and assert every one arrives byte-identical. A future normalisation (``float()``,
``.replace(",", "")``, "reject anything non-numeric", "empty means 0.0") turns them
red at the point of the change rather than silently in a settlement number.

WHY THE CORPUS IS A FILE AND NOT A LIST OF LITERALS
---------------------------------------------------
Because it is an archive, not an invention. Kalshi rotates settled markets out after
~2-3 months; the four comma-bearing rows were reachable on 2026-09-21 and will not be
reachable for long. ``fixtures/expiration_value_venue_corpus.json`` carries their full
provenance, and :func:`test_the_corpus_still_models_the_source` refuses to let anyone
tidy it back into clean numerics — a fixture that models only well-formed input is
exactly what lets a bad parse land green.

THE MEASURED VALUE SPACE (2026-09-21, unauthenticated GET, HTTP 200 on every call)
----------------------------------------------------------------------------------
* crypto/weather scalars: ``'86056.89'``, ``'69.00'`` — clean, the common case
* **thousands separators**: ``'77,362.10'``, ``'79,604.96'``, ``'2,418.78'``,
  ``'2,427.94'`` — 4 of 12,846 settled KXBTC15M/KXETH15M markets (0.03%), and all
  four settled LATE (35m to 5h after close, against a normal ~8s), where the rest of
  that late tail is clean. The association is measured; "manual settlement" is the
  hypothesis for it and is NOT venue-documented. It matters because it fires on the
  anomalous settlements a reality-checking system most needs to read correctly.
* ``KXFED``: percent strings — ``'4.00%'``
* NFL props: the METRIC NAME — ``'passing_yards'``
* MLB/NFL game markets: the WINNING TEAM — ``'Milwaukee'``, ``'San Diego'``
* unsettled markets: ``''``

So this field is polymorphic free text whose meaning changes per series, not a number
that is occasionally formatted oddly. ``'Milwaukee'`` is not a malformed float, and
stripping separators unconditionally would be the wrong repair: it would manufacture a
number the venue never published. Empty and NULL mean "not settled / unknown" and must
never become ``0.0`` — a silent zero is a wrong settlement value, which is the defect
class this repo cares about most. Both halves of that sentence are exercised: the empty
string is a measured corpus row, and JSON ``null`` is one of the synthetic non-string
scalars below, where the scalar drops to ``None`` and never to a number.

ACCEPT CASES AND REJECT CASES
-----------------------------
The corpus-driven tests are all ACCEPT cases: they assert that a strange string is
kept, that it is not an anomaly, and that the verdict survives. An accept case can
only fail when behaviour moves in one direction, so seventeen of them still leave
``scalar_anomaly = None`` and ``is_usable = True`` indistinguishable from the real
implementations. The REJECT cases further down exist for the other direction, and
each one is there because a specific mutation survived without it.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from sibyl.exchanges.kalshi.schemas import parse_market_listing
from sibyl.reality.kalshi_determination import fetch_determination

#: The listing's count fields, required by the venue's spec, so parse_market_listing raises
#: without them (#2473). These tests are about the pass-through fields beside them.
_LISTING_COUNTS = {
    "volume_fp": "0.00",
    "open_interest_fp": "0.00",
    "yes_bid_size_fp": "0.00",
    "yes_ask_size_fp": "0.00",
}

CORPUS = Path(__file__).parent / "fixtures" / "expiration_value_venue_corpus.json"


def _corpus() -> list[dict]:
    return json.loads(CORPUS.read_text())["markets"]


def _ids(markets: list[dict]) -> list[str]:
    return [m["ticker"] for m in markets]


class _Response:
    def __init__(self, payload: object):
        self.status_code = 200
        self._payload = payload

    def json(self):
        return self._payload


class _Client:
    def __init__(self, payload: object):
        self._payload = payload

    def get(self, url):  # noqa: ARG002 - the URL is not under test here
        return _Response(self._payload)


def _venue_body(market: dict) -> dict:
    """The shape the venue's single-market endpoint actually returns."""
    return {
        "market": {
            "ticker": market["ticker"],
            "result": market["result"],
            "status": market["status"],
            "expiration_value": market["expiration_value"],
            "close_time": market["close_time"],
            "settlement_ts": market["settlement_ts"],
        }
    }


@pytest.mark.parametrize("market", _corpus(), ids=_ids(_corpus()))
def test_the_decode_path_stores_the_venue_string_byte_identical(market: dict) -> None:
    """Whatever the venue sent is what gets stored — no coercion, no cleanup.

    This is the test a future ``float()`` in the decode path fails.
    """
    determination = fetch_determination(
        _Client(_venue_body(market)), market["ticker"], throttle_s=0.0
    )

    assert determination.venue_expiration_value == market["expiration_value"]
    assert isinstance(determination.venue_expiration_value, str)
    # A string the venue sent is never an anomaly, however strange it looks.
    assert determination.scalar_anomaly is None


@pytest.mark.parametrize("market", _corpus(), ids=_ids(_corpus()))
def test_the_listing_parser_passes_the_venue_string_through(market: dict) -> None:
    """``parse_market_listing`` floats the strikes and does NOT float this.

    The contrast is the point: ``floor_strike``/``cap_strike`` go through
    ``_opt_float`` in the same return dict, so passthrough here is a decision, not
    an oversight, and this test is what makes it a decision that can be violated.
    """
    parsed = parse_market_listing(
        {
            **_LISTING_COUNTS,
            "ticker": market["ticker"],
            "event_ticker": market["ticker"].rsplit("-", 1)[0],
            "status": market["status"],
            "result": market["result"],
            "expiration_value": market["expiration_value"],
            "close_time": market["close_time"],
        }
    )

    assert parsed["expiration_value"] == market["expiration_value"]
    assert isinstance(parsed["expiration_value"], str)


def test_a_strange_scalar_never_destroys_the_verdict() -> None:
    """The comma rows still produce a usable capture.

    ``is_usable`` is a claim about the VERDICT. A settlement scalar the reader
    cannot parse is not a reason to throw away a ``result`` the venue populated —
    and these four rows are precisely the late settlements where the verdict is
    most worth having.
    """
    commas = [m for m in _corpus() if "," in (m["expiration_value"] or "")]
    assert commas, "the corpus lost its comma-bearing rows"

    for market in commas:
        determination = fetch_determination(
            _Client(_venue_body(market)), market["ticker"], throttle_s=0.0
        )
        assert determination.is_usable
        assert determination.venue_result == market["result"]


# ---------------------------------------------------------------------------
# REJECT CASES
#
# Everything above is an ACCEPT case, and an accept case only fails when
# behaviour moves in ONE direction. Seventeen rows assert ``scalar_anomaly is
# None`` and four assert ``is_usable``; hardcoding either side — ``scalar_anomaly
# = None``, ``is_usable = True`` — passes every one of them. That is the
# same-answer-under-both-rules shape, and it is the second time in two days it has
# reached a PR of mine.
#
# Six review legs reached for this gap and all six mis-read the mechanism: they
# took ``scalar_anomaly`` to mean "the scalar does not parse as a number", so they
# asked for the assertions above to be WEAKENED. The source says otherwise — it
# fires on a non-string TYPE (``_transcribe``), and a strange string is not one,
# so those assertions are the contract and stay. The gap they were circling is
# real even though the diagnosis was not: the FIRING direction is never exercised.
#
# These bodies are synthetic and live here rather than in the corpus deliberately.
# The corpus claims to be measured venue bytes; an invented row inside it would
# make that claim false, and that claim is the whole reason the corpus is worth
# keeping once these markets rotate out of the venue.
# ---------------------------------------------------------------------------


def _synthetic_body(**overrides: object) -> dict:
    """A well-formed venue body with named fields replaced. SYNTHETIC, not measured."""
    market: dict[str, object] = {
        "ticker": "KXBTC15M-26SEP011630-30",
        "result": "no",
        "status": "finalized",
        "expiration_value": "86056.89",
        "close_time": "2026-09-01T20:30:00Z",
        "settlement_ts": "2026-09-01T20:30:08Z",
    }
    market.update(overrides)
    return {"market": market}


@pytest.mark.parametrize(
    "scalar",
    [77583.15, 0, None, True, ["86056.89"], {"value": "86056.89"}],
    ids=["json-number", "zero", "json-null", "bool", "list", "object"],
)
def test_a_non_string_scalar_is_an_anomaly_that_still_keeps_the_verdict(
    scalar: object,
) -> None:
    """The firing direction of ``scalar_anomaly`` — and a regression tripwire.

    This is not hypothetical. Measured on this code on 2026-09-20, a body carrying
    ``result='no'``, ``status='finalized'`` and ``expiration_value=77583.15`` (a
    JSON number) transcribed the verdict perfectly and returned ``is_usable=False``,
    while the SAME field merely ABSENT returned ``is_usable=True`` — a type change
    treated as a worse signal than absence. That is fixed; nothing in this file
    would have caught it coming back.

    The scalar is an OBSERVATION key, so a type error is reported and dropped, never
    fatal: the anomaly is set, the scalar is dropped to ``None``, and the venue's
    genuine verdict survives.
    """
    determination = fetch_determination(
        _Client(_synthetic_body(expiration_value=scalar)),
        "KXBTC15M-26SEP011630-30",
        throttle_s=0.0,
    )

    assert determination.scalar_anomaly is not None, (
        "a non-string scalar must set scalar_anomaly; if this passes with it "
        "hardcoded to None, every assertion in this file is vacuous"
    )
    assert determination.venue_expiration_value is None
    assert determination.is_usable, (
        "a type error in an OBSERVATION key must not discard the verdict"
    )
    assert determination.venue_result == "no"


def test_a_non_string_status_destroys_usability() -> None:
    """The firing direction of ``is_usable``.

    An earlier revision of this docstring said a non-string ``result`` "dies via
    ``bool(venue_result)``". Measured, that is false: a non-string ``result`` sets
    ``fetch_error`` (``"`result` is int, not a string"``) and nulls the value, so it
    dies via ROUTING like every other type error. ``bool(42)`` is ``True``; truthiness
    was never the backstop. Two review legs caught the claim and they were right.

    What is actually true, and is why ``status`` is the right probe: all three
    ``USABILITY_KEYS`` route a TYPE error to ``fetch_error``, but ``ticker`` and
    ``result`` are ALSO checked by VALUE — a well-typed wrong ticker fails
    ``attachment``, a well-typed empty result fails ``bool(venue_result)``.
    ``is_usable`` never reads ``status`` at all, so routing is the only thing
    standing between a garbled status and a capture that looks clean. That makes it
    the case that distinguishes real routing from ``is_usable = True``; the two
    value-checks get their own reject cases below.
    """
    determination = fetch_determination(
        _Client(_synthetic_body(status=42)), "KXBTC15M-26SEP011630-30", throttle_s=0.0
    )

    assert not determination.is_usable
    assert determination.fetch_error is not None


def test_an_empty_result_is_not_usable() -> None:
    """The ``bool(venue_result)`` conjunct, which nothing else reaches.

    Measured: an empty ``result`` leaves ``attachment`` confirmed and ``fetch_error``
    None, so this conjunct is the ONLY thing that makes the capture unusable.
    Without this case, deleting ``and bool(self.venue_result)`` from ``is_usable``
    leaves the whole file green — a named survivor, verified by running it.
    """
    determination = fetch_determination(
        _Client(_synthetic_body(result="")), "KXBTC15M-26SEP011630-30", throttle_s=0.0
    )

    assert determination.fetch_error is None, "an empty result is not a fetch error"
    assert determination.attachment == "confirmed"
    # Pin the third operand too. The docstring calls `bool(venue_result)` "the
    # ONLY thing" that fails here, but asserting only the other two conjuncts
    # leaves that claim representation-dependent: if `_transcribe` ever stored an
    # empty result as None instead of "", then `bool(...)` -> `is not None` would
    # be an equivalent-looking mutation this test could not see. Measured, it
    # stores the empty string. One leg named exactly that survivor.
    assert determination.venue_result == "", "the venue's empty string is kept as-is"
    assert not determination.is_usable, "a verdict the venue never populated is not evidence"


def test_a_ticker_the_venue_answered_about_a_different_market_is_not_usable() -> None:
    """The ``attachment`` conjunct, which nothing else reaches.

    Measured: a well-formed ticker that simply is not the one we asked for leaves
    ``fetch_error`` None and ``venue_result`` populated, so ``attachment`` is the only
    conjunct that fails. Per ADR-031 an answer about a market we have not established
    is ours is unverifiable, not verified. Without this case, deleting the attachment
    conjunct leaves the file green.
    """
    determination = fetch_determination(
        _Client(_synthetic_body(ticker="KXETH15M-26SEP011630-30")),
        "KXBTC15M-26SEP011630-30",
        throttle_s=0.0,
    )

    assert determination.fetch_error is None
    assert determination.venue_result == "no", "the body was well-formed; only the market is wrong"
    assert determination.attachment == "unverifiable"
    assert not determination.is_usable


def test_surrounding_whitespace_survives_byte_identical() -> None:
    """``.strip()`` is the mutation the measured corpus cannot kill.

    No captured value carries padding, so "byte-identical" is asserted seventeen
    times only over values that are invariant under ``.strip()``. The venue has not
    sent a padded scalar; the claim in this module's docstring is nonetheless that
    bytes are preserved, and this is what makes that claim falsifiable rather than
    lucky.
    """
    determination = fetch_determination(
        _Client(_synthetic_body(expiration_value="  86056.89  ")),
        "KXBTC15M-26SEP011630-30",
        throttle_s=0.0,
    )

    assert determination.venue_expiration_value == "  86056.89  "


def test_the_listing_parser_floats_the_strikes_it_refuses_to_float_the_scalar() -> None:
    """The CONTRAST this module claims, asserted instead of narrated.

    ``test_the_listing_parser_passes_the_venue_string_through`` argues passthrough is
    a decision by pointing at ``floor_strike``/``cap_strike`` going through
    ``_opt_float`` in the same return dict — but no test read a strike, so dropping
    ``_opt_float`` from both strikes left the whole file green while making the
    stated contrast false. Prose cannot fail; this can.
    """
    parsed = parse_market_listing(
        {
            **_LISTING_COUNTS,
            "ticker": "KXBTC15M-26SEP011630-30",
            "event_ticker": "KXBTC15M-26SEP011630",
            "status": "finalized",
            "result": "no",
            "expiration_value": "77,362.10",
            # Both strikes are ints, deliberately. An earlier revision passed
            # ``cap_strike=113000.5``; dropping ``_opt_float`` from that strike then
            # returned the identical float and the assertion below could not tell the
            # two rules apart — the mutation survived while looking covered. Only a
            # value that is NOT already a float makes the coercion load-bearing.
            "floor_strike": 112000,
            "cap_strike": 113000,
            "close_time": "2026-09-01T20:30:00Z",
        }
    )

    assert parsed["floor_strike"] == 112000.0
    assert isinstance(parsed["floor_strike"], float)
    assert parsed["cap_strike"] == 113000.0
    assert isinstance(parsed["cap_strike"], float)
    # Same dict, same call, opposite policy.
    assert parsed["expiration_value"] == "77,362.10"
    assert isinstance(parsed["expiration_value"], str)


@pytest.mark.parametrize(
    "scalar",
    ["  86056.89  ", 77583.15, None, 0],
    ids=["padded", "json-number", "json-null", "zero"],
)
def test_the_listing_parser_has_reject_cases_too(scalar: object) -> None:
    """The half of the thesis that was prose.

    This module opens with "both entry points must keep it so", and until this test
    only ONE of them was pinned against coercion: every listing input in the file was
    an unpadded measured string, which is invariant under both `.strip()` and `str()`.
    Five review legs independently named the same survivor, and running it confirmed
    them — `"expiration_value": data.get(...).strip()` and `str(data.get(...))` each
    left all 45 tests green. The decode path had six reject cases; the listing parser
    had zero. That is the same accept-only shape this file was written to eliminate,
    surviving inside the commit that eliminated it.

    ``None`` is load-bearing here: ``str(None)`` is ``"None"``, a value the venue never
    published, manufactured out of an absent field.
    """
    parsed = parse_market_listing(
        {
            **_LISTING_COUNTS,
            "ticker": "KXBTC15M-26SEP011630-30",
            "event_ticker": "KXBTC15M-26SEP011630",
            "status": "finalized",
            "result": "no",
            "expiration_value": scalar,
            "close_time": "2026-09-01T20:30:00Z",
        }
    )

    assert parsed["expiration_value"] == scalar
    assert type(parsed["expiration_value"]) is type(scalar)


def test_an_unreadable_strike_is_none_and_never_zero() -> None:
    """The silent zero, in the very function whose coercion this module praises.

    ``_opt_float`` returns ``None`` on ``ValueError``/``TypeError``. Mutating that
    ``return None`` to ``return 0.0`` survived every other test in this file, because
    both strike tests pass clean ints — so the repo's most expensive defect class, an
    unknown silently becoming a number, was unpinned on the exact fields this module
    holds up as the contrast case. Named by one leg, verified by running it.

    A strike the venue sent that cannot be read is UNKNOWN. A strike of 0.0 is a claim
    about where the bracket sits.
    """
    parsed = parse_market_listing(
        {
            **_LISTING_COUNTS,
            "ticker": "KXBTC15M-26SEP011630-30",
            "event_ticker": "KXBTC15M-26SEP011630",
            "status": "finalized",
            "result": "no",
            "expiration_value": "86056.89",
            # Three shapes, three branches of `_opt_float`: a string that
            # `float()` refuses (ValueError), an absent value (the early
            # `if v is None`), and the EMPTY STRING — which a venue sends for an
            # unset optional field and which `float("")` also refuses. One leg
            # named the empty case as the gap: a future `if v == "": return 0.0`
            # would reintroduce the silent zero and neither of the other two
            # inputs would notice.
            "floor_strike": "not-a-number",
            "cap_strike": None,
            "close_time": "2026-09-01T20:30:00Z",
        }
    )

    assert parsed["floor_strike"] is None, "an unreadable strike is unknown, not zero"
    assert parsed["cap_strike"] is None, "an absent strike is unknown, not zero"

    empty = parse_market_listing(
        {
            **_LISTING_COUNTS,
            "ticker": "KXBTC15M-26SEP011630-30",
            "event_ticker": "KXBTC15M-26SEP011630",
            "status": "finalized",
            "result": "no",
            "expiration_value": "86056.89",
            "floor_strike": "",
            "close_time": "2026-09-01T20:30:00Z",
        }
    )
    assert empty["floor_strike"] is None, (
        'an empty strike is unknown, not zero — `float("")` raises, and a future '
        '`if v == "": return 0.0` is exactly the silent zero this asserts against'
    )


def test_the_corpus_still_models_the_source() -> None:
    """Fixture-integrity guard: the corpus must keep the shapes that hurt.

    Without this, a later "cleanup" could reduce the corpus to well-formed numerics
    and every assertion above would keep passing while defending nothing.
    """
    values = [m["expiration_value"] for m in _corpus()]

    # The guard used to pin only the UNPARSEABLE half, so deleting all six clean
    # numeric rows was silent: the suite dropped from 45 tests to 33 and stayed
    # green, while the docstring above still described a 17-row corpus. A count
    # is what makes a deletion name itself. (Named by one leg; verified by
    # deleting the rows and watching 33 pass.)
    assert len(values) == 17, f"the corpus is 17 measured rows; got {len(values)}"
    assert sorted(v for v in values if _parses_as_float(v)) == [
        "69.00",
        "72.00",
        "82.00",
        "85917.19",
        "85961.79",
        "86056.89",
    ]

    assert any("," in v for v in values), "lost: thousands separators"
    assert any(v.endswith("%") for v in values), "lost: percent strings"
    assert any(v == "" for v in values), "lost: the unsettled empty string"
    assert any(v.replace("_", "").isalpha() for v in values), "lost: word-valued rows"

    # The EXACT multiset, not a floor. An earlier revision asserted
    # ``len(unparseable) >= 8``, and three review legs independently named what that
    # buys: nothing against dilution (adding twenty clean rows keeps it green) and
    # nothing precise against deletion (any three of these could go). Pinning the
    # values themselves makes a removed shape name itself in the diff.
    assert sorted(v for v in values if not _parses_as_float(v)) == [
        "",
        "2,418.78",
        "2,427.94",
        "3.75%",
        "4.00%",
        "77,362.10",
        "79,604.96",
        "Milwaukee",
        "Minnesota",
        "San Diego",
        "passing_yards",
    ]


def _parses_as_float(value: object) -> bool:
    # ``TypeError`` as well as ``ValueError``: ``float(None)`` raises the former, and a
    # JSON ``null`` scalar is a shape the venue can send (see the non-string reject
    # cases above). Catching only ``ValueError`` would turn a corpus addition into a crash
    # inside the guard that exists to make corpus additions safe.
    try:
        float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False
    return True
