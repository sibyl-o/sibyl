"""Economics paper contract selection (ADR-021: no unsettleable fictions; ADR-031: the
venue's terms, not ours).

The fixtures are the shape of Kalshi's own listings (public trade-api/v2 ``markets``,
read 2026-11-28, through ``parse_market_listing``): every KXCPI / KXGDP / KXPAYROLLS
strike is ``greater`` with ``floor_strike`` the strike, the venue lists negative strikes
(``KXCPI-26NOV-T-0.1``), and KXFEDDECISION outcomes are ``custom`` with no strike and a
``custom_strike`` naming the outcome (``H25`` -> ``{"Hike": "25"}``).
"""

from __future__ import annotations

import pytest

from sibyl.domains.economics.contract_generator import (
    DISCOVERY_SERIES,
    FED_DECISION_TERMS,
    STRIKES_PER_EVENT,
    select_paper_contracts,
)
from sibyl.domains.economics.parser import EconomicsContractParser


def _mkt(
    ticker: str,
    *,
    floor: float | None = None,
    strike_type: str | None = "greater",
    bid: int = 40,
    ask: int = 45,
    close: str = "2026-12-10T13:29:00Z",
    status: str = "active",
    custom_strike: dict | None = None,
) -> dict:
    return {
        "custom_strike": custom_strike,
        "ticker": ticker,
        "event_ticker": ticker.rsplit("-", 1)[0],
        "status": status,
        "strike_type": strike_type,
        "floor_strike": floor,
        "cap_strike": None,
        "yes_bid": bid,
        "yes_ask": ask,
        "close_time": close,
    }


def test_a_venue_strike_that_matches_is_kept_for_each_tail_series():
    markets = [
        _mkt("KXCPI-26NOV-T0.2", floor=0.2),
        _mkt("KXGDP-27JAN28-T2.0", floor=2, close="2027-01-28T13:29:00Z"),
        # Payroll strikes are raw jobs on the venue, thousands in the parser.
        _mkt("KXPAYROLLS-26NOV-T50000", floor=50000, close="2026-12-04T13:29:00Z"),
    ]
    assert select_paper_contracts(markets) == [
        "KXCPI-26NOV-T0.2",
        "KXGDP-27JAN28-T2.0",
        "KXPAYROLLS-26NOV-T50000",
    ]


def _fed(code: str, custom_strike: dict | None, **kw) -> dict:
    return _mkt(
        f"KXFEDDECISION-26DEC-{code}",
        strike_type="custom",
        close="2026-12-09T18:59:00Z",
        custom_strike=custom_strike,
        **kw,
    )


def test_fed_decision_outcomes_are_kept_on_the_venues_custom_strike():
    markets = [_fed("H0", {"Hike": "0"}), _fed("C25", {"Cut": "25"})]
    assert select_paper_contracts(markets) == ["KXFEDDECISION-26DEC-H0", "KXFEDDECISION-26DEC-C25"]


def test_the_five_fed_codes_are_the_venues_terms_read_2026_11_28():
    assert FED_DECISION_TERMS == {
        "H0": {"Hike": "0"},
        "H25": {"Hike": "25"},
        "H26": {"Hike": ">25"},
        "C25": {"Cut": "25"},
        "C26": {"Cut": ">25"},
    }


def test_a_fed_outcome_the_venue_does_not_describe_so_is_dropped():
    # A new outcome code: it parses (any [HCI]<digits>), but nobody has read its terms.
    assert select_paper_contracts([_fed("C50", {"Cut": "50"})]) == []
    # The listing's custom_strike disagrees with the venue's terms for that code.
    assert select_paper_contracts([_fed("H25", {"Hike": ">25"})]) == []
    # The listing carries no custom_strike (a caller that did not ask for it).
    assert select_paper_contracts([_fed("H0", None)]) == []
    wrong_type = _mkt("KXFEDDECISION-26DEC-H0", strike_type="greater", custom_strike={"Hike": "0"})
    assert select_paper_contracts([wrong_type]) == []


def test_a_negative_strike_is_dropped_because_the_parser_cannot_sign_it():
    assert EconomicsContractParser().parse("KXCPI-26NOV-T-0.1").contract_type == "generic"
    assert select_paper_contracts([_mkt("KXCPI-26NOV-T-0.1", floor=-0.1)]) == []
    assert select_paper_contracts([_mkt("KXPAYROLLS-26NOV-T-25000", floor=-25000)]) == []


def test_a_strike_the_venue_does_not_describe_is_dropped():
    assert select_paper_contracts([_mkt("KXCPI-26NOV-T0.2", floor=0.3)]) == []
    assert select_paper_contracts([_mkt("KXCPI-26NOV-T0.2", floor=0.2, strike_type="less")]) == []
    assert select_paper_contracts([_mkt("KXCPI-26NOV-T0.2", floor=None)]) == []
    # Payrolls compared unscaled would be 50000 vs 50.
    assert select_paper_contracts([_mkt("KXPAYROLLS-26NOV-T50000", floor=50)]) == []


def test_series_the_book_cannot_price_or_settle_are_dropped():
    markets = [
        # The venue's -T{N} is "Exactly N"; the model prices N-or-more.
        _mkt("KXRATECUTCOUNT-26DEC31-T2", floor=2, strike_type="between"),
        _mkt("KXFEDCOMBO-26MAR-0-T0", strike_type="custom"),
        _mkt("KXLCPIMAXYOY-27-P3", strike_type="custom"),
        _mkt("KXUNEMPLOYMENT-26NOV-T4.5", floor=4.5),
    ]
    assert select_paper_contracts(markets) == []
    assert set(DISCOVERY_SERIES) == {"KXFEDDECISION", "KXCPI", "KXGDP", "KXPAYROLLS"}


def test_a_strike_with_no_two_sided_quote_is_dropped():
    markets = [
        _mkt("KXCPI-26NOV-T0.5", floor=0.5, bid=0, ask=1),  # pinned: no bid
        _mkt("KXCPI-26NOV-T0.4", floor=0.4, bid=99, ask=100),  # pinned: ask at 100
        _mkt("KXCPI-26NOV-T0.3", floor=0.3, bid=1, ask=2),
    ]
    assert select_paper_contracts(markets) == ["KXCPI-26NOV-T0.3"]


def test_only_the_nearest_open_event_of_each_series_is_held():
    markets = [
        _mkt("KXCPI-26DEC-T0.2", floor=0.2, close="2027-01-13T13:29:00Z"),
        _mkt("KXCPI-26NOV-T0.2", floor=0.2, close="2026-12-10T13:29:00Z"),
        _mkt("KXCPI-26NOV-T0.1", floor=0.1, close="2026-12-10T13:29:00Z"),
        _mkt("KXCPI-26OCT-T0.2", floor=0.2, close="2026-11-10T13:29:00Z", status="settled"),
    ]
    assert select_paper_contracts(markets) == ["KXCPI-26NOV-T0.2", "KXCPI-26NOV-T0.1"]
    assert select_paper_contracts(markets, events_per_series=2) == [
        "KXCPI-26NOV-T0.2",
        "KXCPI-26NOV-T0.1",
        "KXCPI-26DEC-T0.2",
    ]


def test_at_most_k_strikes_per_event_nearest_to_the_money():
    """The venue lists 15 payroll strikes on one report (2026-11-28); one event's nested
    strikes are one bet. Keep the k whose mid is closest to 50c, in listing order."""
    quotes = {  # strike -> (bid, ask), the shape of the 2026-11-28 KXPAYROLLS-26NOV ladder
        0: (93, 94),
        30000: (86, 87),
        60000: (74, 77),
        90000: (53, 54),
        100000: (48, 49),
        125000: (32, 33),
        150000: (22, 23),
        200000: (9, 10),
    }
    markets = [
        _mkt(f"KXPAYROLLS-26NOV-T{k}", floor=k, bid=b, ask=a, close="2026-12-04T13:29:00Z")
        for k, (b, a) in quotes.items()
    ]
    assert STRIKES_PER_EVENT == 3
    assert select_paper_contracts(markets) == [
        "KXPAYROLLS-26NOV-T90000",
        "KXPAYROLLS-26NOV-T100000",
        "KXPAYROLLS-26NOV-T125000",
    ]
    assert select_paper_contracts(markets, strikes_per_event=1) == ["KXPAYROLLS-26NOV-T100000"]
    assert len(select_paper_contracts(markets, strikes_per_event=20)) == len(quotes)


def test_the_cap_holds_on_a_ladder_of_tails():
    """CPI's informative strikes are negative and dropped, so what is left is all tails
    (1-6c on 2026-11-28): the cap still keeps only the k nearest the money."""
    markets = [
        _mkt("KXCPI-26NOV-T0.4", floor=0.4, bid=1, ask=2),
        _mkt("KXCPI-26NOV-T0.3", floor=0.3, bid=1, ask=2),
        _mkt("KXCPI-26NOV-T0.2", floor=0.2, bid=1, ask=2),
        _mkt("KXCPI-26NOV-T0.1", floor=0.1, bid=1, ask=3),
        _mkt("KXCPI-26NOV-T0.0", floor=0, bid=5, ask=6),
    ]
    # T0.0 (5/6) and T0.1 (1/3) are nearest; of the three tied at 1/2, the first listed.
    assert select_paper_contracts(markets) == [
        "KXCPI-26NOV-T0.4",
        "KXCPI-26NOV-T0.1",
        "KXCPI-26NOV-T0.0",
    ]


@pytest.mark.parametrize("bad", [0, -1, True, 2.5])
def test_a_strike_cap_that_is_not_a_positive_int_is_refused(bad):
    with pytest.raises(ValueError, match="strikes_per_event"):
        select_paper_contracts([], strikes_per_event=bad)


def test_never_emits_strike_less_indicator_ids():
    """ADR-021: an event ticker is not a market. Even if listed, it parses with no
    threshold and is dropped."""
    markets = [
        _mkt("KXCPI-26NOV", floor=None),
        _mkt("KXPAYROLLS-26NOV", floor=None),
        _mkt("KXGDP-27JAN28", floor=None),
    ]
    assert select_paper_contracts(markets) == []


def test_every_selected_ticker_has_a_settleable_threshold():
    markets = [
        _mkt("KXCPI-26NOV-T0.0", floor=0),
        _mkt("KXGDP-27JAN28-T1.5", floor=1.5, close="2027-01-28T13:29:00Z"),
        _mkt("KXPAYROLLS-26NOV-T0", floor=0, close="2026-12-04T13:29:00Z"),
    ]
    parser = EconomicsContractParser()
    selected = select_paper_contracts(markets)
    assert len(selected) == 3
    for cid in selected:
        assert parser.parse(cid).extra.get("threshold") is not None, cid


def _messages(caplog, level: str) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelname == level]


def test_an_empty_selection_is_a_warning_with_counts_per_rule(caplog):
    import logging

    caplog.set_level(logging.INFO, logger="sibyl.domains.economics.contract_generator")
    markets = [
        _mkt("KXCPI-26NOV-T-0.1", floor=-0.1),  # parse: unsigned strike
        _mkt("KXCPI-26NOV-T0.5", floor=0.5, bid=0, ask=1),  # quote: pinned
        _mkt("KXRATECUTCOUNT-26DEC31-T2", floor=2, strike_type="between"),  # series
        _fed("H25", {"Hike": 25}),  # venue_terms: the venue re-encoded "25" as 25
    ]
    assert select_paper_contracts(markets) == []
    (warning,) = _messages(caplog, "WARNING")
    assert "selected 0 of 4 listings" in warning
    assert "KXFEDDECISION=0/1" in warning and "KXCPI=0/2" in warning
    assert "parse=1" in warning and "quote=1" in warning
    assert "series=1" in warning and "venue_terms=1" in warning


def test_a_series_the_venue_listed_but_none_survived_is_a_warning(caplog):
    import logging

    caplog.set_level(logging.INFO, logger="sibyl.domains.economics.contract_generator")
    markets = [_mkt("KXCPI-26NOV-T0.2", floor=0.2), _fed("H0", {"Hike": 0})]
    assert select_paper_contracts(markets) == ["KXCPI-26NOV-T0.2"]
    (warning,) = _messages(caplog, "WARNING")
    assert "nothing from KXFEDDECISION" in warning and "venue_terms=1" in warning
    (info,) = _messages(caplog, "INFO")
    assert "selected 1 of 2 listings" in info and "KXCPI=1/1" in info


def test_a_full_selection_logs_one_info_line_and_no_warning(caplog):
    import logging

    caplog.set_level(logging.INFO, logger="sibyl.domains.economics.contract_generator")
    markets = [
        _mkt(f"KXPAYROLLS-26NOV-T{k}", floor=k, close="2026-12-04T13:29:00Z")
        for k in (10000, 20000, 30000, 40000)
    ]
    assert len(select_paper_contracts(markets)) == 3
    assert _messages(caplog, "WARNING") == []
    (info,) = _messages(caplog, "INFO")
    assert "KXPAYROLLS=3/4" in info and "strike_cap=1" in info
