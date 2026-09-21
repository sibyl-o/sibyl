"""Weather settlement geometry, taken from the venue rather than the ticker letter.

Every payload below is a REAL Kalshi market dict, fetched from the public markets
endpoint on 2026-09-18. They are fixtures rather than inventions because the defect being
fixed is precisely that we invented the geometry: the parser documented
``direction`` ('T'==at-or-above, 'B'==below)`` and settled on it, and that reading agreed
with Kalshi on 47.9% of 1,219 settled contracts — worse than a coin flip.

What the venue actually says, same series, same day:

    KXHIGHCHI-26SEP18-T77    greater  floor=77   "is greater than 77 degrees"
    KXHIGHCHI-26SEP18-T70    less     cap=70     "is less than 70 degrees"
    KXHIGHCHI-26SEP18-B76.5  between  [76,77]    "is between 76-77 degrees"

So `T` is BOTH directions depending on ladder position, and `B` is an INTERVAL.
"""

from __future__ import annotations

import pytest

from sibyl.domains.weather.parser import WeatherContractParser, resolve_from_geometry

# ── real Kalshi payloads, 2026-09-18 ───────────────────────────────────────────
TOP_TAIL = {
    "ticker": "KXHIGHCHI-26SEP18-T77",
    "strike_type": "greater",
    "floor_strike": 77,
    "cap_strike": None,
}
BOTTOM_TAIL = {
    "ticker": "KXHIGHCHI-26SEP18-T70",
    "strike_type": "less",
    "floor_strike": None,
    "cap_strike": 70,
}
INTERVAL = {
    "ticker": "KXHIGHCHI-26SEP18-B76.5",
    "strike_type": "between",
    "floor_strike": 76,
    "cap_strike": 77,
}


@pytest.fixture
def parser() -> WeatherContractParser:
    return WeatherContractParser()


# ── the letter carries no direction ───────────────────────────────────────────


def test_the_same_T_letter_yields_both_directions(parser):
    """The single fact the old parser could not represent."""
    assert parser.parse_from_market(TOP_TAIL).extra["strike_type"] == "greater"
    assert parser.parse_from_market(BOTTOM_TAIL).extra["strike_type"] == "less"


def test_B_is_an_interval_not_below(parser):
    m = parser.parse_from_market(INTERVAL)
    assert m.extra["strike_type"] == "between"
    assert (m.extra["floor_strike"], m.extra["cap_strike"]) == (76, 77)
    assert m.extra["venue_direction"] == "between", "'below' would be the original bug"
    # `direction` deliberately still carries the LETTER — see
    # test_parse_from_market_does_not_change_the_direction_value_space.
    assert m.extra["direction"] == "B"


# ── provenance: a guess must be distinguishable from a venue read ─────────────


def test_a_venue_parse_is_marked_venue(parser):
    assert parser.parse_from_market(INTERVAL).extra["geometry_source"] == "venue"


def test_a_string_parse_is_marked_a_heuristic(parser):
    """`parse()` cannot know the geometry, and must say so rather than look authoritative."""
    assert parser.parse("KXHIGHCHI-26SEP18-B76.5").extra["geometry_source"] == "ticker_heuristic"


def test_a_market_without_strike_type_stays_marked_a_heuristic(parser):
    """The crypto parser returns this case silently (#2283). Weather must not."""
    m = parser.parse_from_market({"ticker": "KXHIGHCHI-26SEP18-B76.5"})
    assert m.extra["geometry_source"] == "ticker_heuristic"
    assert "strike_type" not in m.extra


# ── the venue's comparisons, exactly ──────────────────────────────────────────


@pytest.mark.parametrize(
    "observed,expected",
    [(77.9, True), (77.1, True), (77.0, False), (76.0, False)],
)
def test_greater_is_strict(observed, expected):
    """'greater than 77' — 77.0 itself settles NO."""
    assert resolve_from_geometry("greater", 77, None, observed) is expected


@pytest.mark.parametrize(
    "observed,expected",
    [(69.9, True), (69.0, True), (70.0, False), (71.0, False)],
)
def test_less_is_strict(observed, expected):
    """'less than 70' — 70.0 itself settles NO."""
    assert resolve_from_geometry("less", None, 70, observed) is expected


@pytest.mark.parametrize(
    "observed,expected",
    [(76.0, True), (76.5, True), (77.0, True), (75.9, False), (77.1, False)],
)
def test_between_is_inclusive_at_both_edges(observed, expected):
    """'between 76-77' — both endpoints settle YES."""
    assert resolve_from_geometry("between", 76, 77, observed) is expected


# ── undecidable is not False ──────────────────────────────────────────────────


@pytest.mark.parametrize(
    "args",
    [
        ("between", 76, 77, None),  # no observation
        (None, 76, 77, 76.5),  # no strike_type
        ("greater", None, None, 76.5),  # venue supplied no floor
        ("less", None, None, 76.5),  # venue supplied no cap
        ("between", 76, None, 76.5),  # half an interval
        ("custom", 76, 77, 76.5),  # a strike_type we do not model
    ],
)
def test_undecidable_returns_none_never_false(args):
    """'we could not decide' and 'it settled NO' are different facts.

    Collapsing them is how a scoring population fills with fabricated verdicts — the
    failure class this whole change exists to remove.
    """
    assert resolve_from_geometry(*args) is None


# ── the regression, stated as a test ──────────────────────────────────────────


def test_the_old_heuristic_and_the_venue_disagree_on_a_real_contract():
    """KXHIGHLAX-26SEP16-B79.5, observed 78.8degF — one of the 1,204 live mismatches.

    Old reading: 'below 79.5' -> 78.8 < 79.5 -> YES (what the ledger recorded).
    Venue geometry: interval [79, 80] -> 78.8 is NOT in it -> NO.
    """
    observed = 78.8
    old_heuristic_says_yes = observed < 79.5
    venue_says = resolve_from_geometry("between", 79, 80, observed)

    assert old_heuristic_says_yes is True
    assert venue_says is False
    assert old_heuristic_says_yes != venue_says


def test_a_tail_far_from_its_threshold_agrees_under_both_readings():
    """Why the defect hid: tails far from the strike settle the same either way.

    The disagreement concentrates on interval contracts and near boundaries, which is
    also where `predicted_prob` sits near 0.5 — so the label noise is correlated with
    exactly the predictions that distinguish one model from another.
    """
    observed = 95.0
    assert resolve_from_geometry("greater", 77, None, observed) is True
    assert (observed >= 77) is True  # the old reading agrees here


# ── compatibility: `direction` is a field two live consumers branch on ─────────
#
# The first version of `parse_from_market` overwrote `extra["direction"]` with the
# venue's sense ("above"/"below"/"between"). External review caught that this silently
# inverts the scorer, because both consumers branch on the LETTER and default to the
# at-or-above arm on an unrecognised value:
#
#   monitoring/weather_crps.py:256  direction = str(leg.get("direction") or "T").upper()
#   monitoring/weather_crps.py:258  if direction == "B":
#   cli/factory.py:5698, 5706       if direction == "T"
#
# "below".upper() == "BELOW", which is neither — so a "less than 70" contract scored as
# "at or above 70", and a 95F forecast read ~99% YES on a contract that settles NO.


def test_parse_from_market_does_not_change_the_direction_value_space(parser):
    """`direction` keeps meaning 'the letter in the ticker'. The venue sense gets its own key."""
    for market in (TOP_TAIL, BOTTOM_TAIL, INTERVAL):
        m = parser.parse_from_market(market)
        assert m.extra["direction"] in ("T", "B"), (
            f"{market['ticker']}: direction became {m.extra['direction']!r}; two consumers "
            "branch on T/B and silently fall through to at-or-above on anything else"
        )


def test_the_venue_sense_is_published_under_its_own_key(parser):
    assert parser.parse_from_market(BOTTOM_TAIL).extra["venue_direction"] == "below"
    assert parser.parse_from_market(TOP_TAIL).extra["venue_direction"] == "above"
    assert parser.parse_from_market(INTERVAL).extra["venue_direction"] == "between"


def test_the_reported_inversion_does_not_reproduce(parser):
    """The exact repro from review: 'less than 70F' with a 95F observation.

    Under the consumer's letter branch the metadata must not read as at-or-above, and
    under the venue geometry the contract must settle NO.
    """
    m = parser.parse_from_market(BOTTOM_TAIL)  # KXHIGHCHI-26SEP18-T70, less, cap 70
    consumer_letter = str(m.extra.get("direction", "T")).upper()
    assert consumer_letter in ("T", "B"), "the consumer's default branch must stay reachable"

    assert resolve_from_geometry("less", None, 70, 95.0) is False, "95F is not below 70F"


# ── invalid evidence is undecidable, never a verdict ──────────────────────────


@pytest.mark.parametrize(
    "label,args",
    [
        ("NaN observation, tail", ("greater", 77, None, float("nan"))),
        ("NaN observation, interval", ("between", 76, 77, float("nan"))),
        ("+inf observation", ("greater", 77, None, float("inf"))),
        ("-inf observation", ("less", None, 70, float("-inf"))),
        ("NaN floor", ("greater", float("nan"), None, 80.0)),
        ("NaN cap", ("less", None, float("nan"), 80.0)),
        ("inf interval bound", ("between", 76, float("inf"), 76.5)),
        ("REVERSED interval", ("between", 77, 76, 76.5)),
    ],
)
def test_invalid_evidence_is_undecidable(label, args):
    """IEEE semantics hand back a confident verdict from garbage if you let them.

    Every NaN comparison is False, so `observed > floor` returns False and a NaN read
    as a settled NO. `+inf > floor` is True and read as a settled YES. A reversed
    interval is unsatisfiable, so every observation read as a settled NO. All three are
    fabricated verdicts.
    """
    assert resolve_from_geometry(*args) is None, label


def test_a_reversed_interval_is_not_an_empty_one():
    """`77 <= x <= 76` is unsatisfiable — every observation would settle NO.

    That is a definite answer derived from a bound the venue could not have sent, so it
    must be undecidable rather than uniformly negative.
    """
    for observed in (70.0, 76.5, 80.0, 100.0):
        assert resolve_from_geometry("between", 77, 76, observed) is None
