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
    assert m.extra["direction"] == "between", "'below' would be the original bug"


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
