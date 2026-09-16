"""Market priors retain event and category identity through the fetch boundary."""

import pytest

from sibyl.domains.economics.data.fedwatch_fetcher import FedWatchFetcher
from sibyl.domains.economics.targets import FED_CATEGORIES, FED_DELTA_TARGET


def _markets(event="KXFEDDECISION-26SEP"):
    return [
        {
            "event_ticker": event,
            "ticker": f"{event}-{suffix}",
            "last_price_dollars": str(prob),
            "close_time": "2026-09-16T18:05:00Z",
        }
        for suffix, prob in zip(FED_CATEGORIES, [0.4, 0.1, 0.05, 0.3, 0.15], strict=True)
    ]


def test_each_meeting_exposes_exact_and_tail_buckets_separately():
    data = FedWatchFetcher._parse_kalshi_feddecision(
        {"markets": _markets() + _markets("KXFEDDECISION-26DEC")}
    )
    quote = data.for_event("KXFEDDECISION-26SEP")
    assert quote["target_contract"] == FED_DELTA_TARGET
    assert quote["probabilities"] == dict(
        zip(FED_CATEGORIES, [0.4, 0.1, 0.05, 0.3, 0.15], strict=True)
    )
    assert data.meetings[0].hike_25_prob == 0.1
    assert data.meetings[0].hike_gt25_prob == 0.05
    assert data.for_event("KXFEDDECISION-26JUL") is None


@pytest.mark.parametrize("bad", ["missing", "nan", "crossed", "mismatch", "duplicate"])
def test_incomplete_or_invalid_quote_cannot_supply_category_distribution(bad):
    markets = _markets()
    if bad == "missing":
        markets.pop()
    elif bad == "nan":
        markets[-1]["last_price_dollars"] = "NaN"
    elif bad == "crossed":
        markets[-1].update(yes_bid_dollars="0.8", yes_ask_dollars="0.1")
    elif bad == "mismatch":
        markets[-1]["ticker"] = "KXFEDDECISION-26DEC-C26"
    else:
        markets.append(dict(markets[-1]))
    data = FedWatchFetcher._parse_kalshi_feddecision({"markets": markets})
    assert data is None or data.for_event("KXFEDDECISION-26SEP") is None


def test_manual_aggregate_cannot_invent_exact_fed_outcomes():
    data = FedWatchFetcher.from_manual(0.6, 0.4, 2)
    assert data.for_event("KXFEDDECISION-26SEP") is None
