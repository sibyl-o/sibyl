"""The crypto expiry basis — issue #2109.

Kalshi crypto contracts settle on an EASTERN wall-clock hour. The venue object
these tests are written against (public read of
``api.elections.kalshi.com/trade-api/v2/markets?series_ticker=KXBTC``,
2026-09-16)::

    "ticker":        "KXBTC-26SEP1717-T85249.99"
    "close_time":    "2026-09-17T21:00:00Z"
    "rules_primary": "... before 5 PM EDT is above 85249.99 at 5 PM EDT on
                      Sep 17, 2026, then the market resolves to Yes."

The trained feature vector used to rebuild that expiry as 23:59:59 on the UTC
expiry day, discarding the hour the parser had already resolved. These tests
pin the instant, pin the synthetic stand-in that remains, and drive the two
real entry points that consumed it.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, tzinfo
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest

from sibyl.civil import Basis
from sibyl.domains.base import ContractMetadata
from sibyl.domains.crypto.expiry import (
    SYNTHETIC_BASIS,
    VENUE_BASIS,
    contract_expiry,
    time_to_expiry_days,
)
from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor
from sibyl.domains.crypto.parser import CryptoContractParser

_PARSER = CryptoContractParser()


def _extra(contract_id: str) -> dict:
    meta = _PARSER._parse_string(contract_id)
    assert meta is not None, contract_id
    return dict(meta.extra)


# ---------------------------------------------------------------------------
# The basis itself
# ---------------------------------------------------------------------------


def test_venue_basis_is_the_eastern_contract_day() -> None:
    """The venue states settlement in Eastern wall-clock time, so KALSHI_ET.

    Not VENUE_UTC: 17.1% of the recorded crypto ledger (319,912 of 1,875,551
    rows, gmk 2026-09-16) has an ET hour of 20-23, where the UTC day the parser
    stores is the day AFTER the venue's own.
    """
    assert VENUE_BASIS is Basis.KALSHI_ET
    assert SYNTHETIC_BASIS is Basis.INTERNAL_UTC
    assert VENUE_BASIS is not Basis.VENUE_UTC


def test_expiry_is_kalshis_close_time_exactly() -> None:
    """KXBTC-26SEP1717 -> 2026-09-17T21:00:00Z, the venue's own close_time."""
    assert contract_expiry(_extra("KXBTC-26SEP1717-T85249.99")) == datetime(
        2026, 9, 17, 21, 0, 0, tzinfo=UTC
    )


def test_dst_is_carried_not_assumed() -> None:
    """The same ET hour is a different UTC hour in EST and EDT."""
    # Feb 20 is EST (UTC-5): 17:00 ET -> 22:00 UTC.
    assert contract_expiry(_extra("KXBTC-26FEB2017-B69000")) == datetime(
        2026, 2, 20, 22, 0, 0, tzinfo=UTC
    )
    # Sep 17 is EDT (UTC-4): 17:00 ET -> 21:00 UTC.
    assert contract_expiry(_extra("KXBTC-26SEP1717-T85249.99")) == datetime(
        2026, 9, 17, 21, 0, 0, tzinfo=UTC
    )


def test_an_et_evening_contract_belongs_to_the_previous_utc_day() -> None:
    """20:00 ET Jul 14 is 00:00 UTC Jul 15 — the old stand-in was ~24h long."""
    extra = _extra("KXETH-26JUL1420-T3000")
    assert contract_expiry(extra) == datetime(2026, 7, 15, 0, 0, 0, tzinfo=UTC)
    # The instant the discarded-hour stand-in would have produced.
    stand_in = datetime(
        extra["expiry_year"], extra["expiry_month"], extra["expiry_day"], 23, 59, 59, tzinfo=UTC
    )
    assert (stand_in - contract_expiry(extra)) == timedelta(hours=23, minutes=59, seconds=59)


def test_a_23_utc_venue_hour_is_not_the_day_placeholder() -> None:
    """19:00 ET in EDT is 23:00:00Z — a real hour, not the 23:59 placeholder.

    76,574 recorded rows carry ET hour 19 (gmk 2026-09-16). The placeholder
    rule keys on BOTH 23 and 59, and nothing else in this file resolves to
    hour 23, so without this case an `and` -> `or` edit would stamp every one
    of those contracts 23:00:59 with a green suite.
    """
    extra = _extra("KXBTC-26SEP1719-T80000")
    assert (extra["expiry_hour_utc"], extra["expiry_minute_utc"]) == (23, 0)
    assert contract_expiry(extra) == datetime(2026, 9, 17, 23, 0, 0, tzinfo=UTC)
    assert contract_expiry(extra).second == 0


def test_synthetic_metadata_keeps_its_historical_instant() -> None:
    """No hour keys -> end of the INTERNAL_UTC day, byte-identical to history.

    Training and backtest metadata describes "a contract N days from as_of" and
    has no venue behind it. Moving this instant would move every feature in
    every future retrain, so it is pinned rather than improved.
    """
    assert contract_expiry({"expiry_year": 2026, "expiry_month": 6, "expiry_day": 15}) == datetime(
        2026, 6, 15, 23, 59, 59, tzinfo=UTC
    )


def test_the_numeric_ticker_form_keeps_its_day_placeholder() -> None:
    """KXBTC-YYMMDD carries no hour, so the parser stamps 23:59 UTC.

    That placeholder is itself the venue's day closed on the wrong calendar —
    a Kalshi contract day is Eastern — but zero of the 1,875,551 recorded
    crypto rows use this ticker form (gmk 2026-09-16, all alpha-format), so it
    is pinned here rather than changed under a measurement nobody has.
    """
    extra = _extra("KXBTC-260215-T95000")
    assert (extra["expiry_hour_utc"], extra["expiry_minute_utc"]) == (23, 59)
    assert contract_expiry(extra) == datetime(2026, 2, 15, 23, 59, 59, tzinfo=UTC)


@pytest.mark.parametrize(
    "contract_id",
    [
        "KXBTC-260215-T95000",  # numeric (no hour in the ticker)
        "KXBTC-26FEB2017-B69000",  # alpha (hour in the ticker)
        "KXETH-26JUL1420-T3000",
        "KXSOL-26DEC3123-T250",
        "KXBTCD-26MAR0109-T80000",
    ],
)
def test_a_venue_contract_never_reaches_the_stand_in(contract_id: str) -> None:
    """The parser sets both hour keys for every ticker form it recognises."""
    extra = _extra(contract_id)
    assert extra["expiry_hour_utc"] is not None
    assert extra["expiry_minute_utc"] is not None


def test_unknowable_expiry_is_none_not_a_substitute_date() -> None:
    assert contract_expiry({}) is None
    assert contract_expiry({"expiry_year": 2026, "expiry_month": 2, "expiry_day": 30}) is None
    assert contract_expiry({"expiry_year": 2026, "expiry_month": None, "expiry_day": 15}) is None
    assert contract_expiry({"expiry_year": "x", "expiry_month": 2, "expiry_day": 3}) is None
    assert time_to_expiry_days({}, datetime(2026, 1, 1, tzinfo=UTC)) is None


def test_a_corrupt_hour_is_refused_not_replaced_by_the_day_placeholder() -> None:
    """A venue row with a real day and an unusable hour must get None.

    Giving it the end-of-day stand-in would hand it the same instant a
    synthetic training row gets — the 28.5x error this module removes, wearing
    a different hat — and nothing downstream could tell the two apart.
    """
    day = {"expiry_year": 2026, "expiry_month": 9, "expiry_day": 17}
    assert contract_expiry({**day, "expiry_hour_utc": "21Z", "expiry_minute_utc": 0}) is None
    assert contract_expiry({**day, "expiry_hour_utc": 21}) is None  # minute missing
    assert contract_expiry({**day, "expiry_minute_utc": 0}) is None  # hour missing
    assert contract_expiry({**day, "expiry_hour_utc": 24, "expiry_minute_utc": 0}) is None
    assert contract_expiry({**day, "expiry_hour_utc": 21, "expiry_minute_utc": 60}) is None
    # int() would TRUNCATE this to a confident 21:00:00Z.
    assert contract_expiry({**day, "expiry_hour_utc": 21.9, "expiry_minute_utc": 0}) is None
    # ...but an integral float is still an integer.
    assert contract_expiry({**day, "expiry_hour_utc": 21.0, "expiry_minute_utc": 0.0}) == datetime(
        2026, 9, 17, 21, 0, 0, tzinfo=UTC
    )
    # Only BOTH-absent reaches the stand-in.
    assert contract_expiry(day) == datetime(2026, 9, 17, 23, 59, 59, tzinfo=UTC)


def test_the_three_spellings_of_a_missing_hour_agree() -> None:
    """Absent, None and NaN are one absence — a serializer must not pick a branch.

    NaN is what an absent key becomes once heterogeneous `extra` dicts pass
    through a DataFrame; None is what it becomes out of JSON or a nullable SQL
    column. A synthetic training row rehydrated either way must still receive
    23:59:59Z byte-identically, or a future retrain moves for a reason nobody
    can see.
    """
    day = {"expiry_year": 2026, "expiry_month": 9, "expiry_day": 17}
    eod = datetime(2026, 9, 17, 23, 59, 59, tzinfo=UTC)
    assert contract_expiry(day) == eod
    assert contract_expiry({**day, "expiry_hour_utc": None, "expiry_minute_utc": None}) == eod
    nan = float("nan")
    assert contract_expiry({**day, "expiry_hour_utc": nan, "expiry_minute_utc": nan}) == eod
    assert contract_expiry({**day, "expiry_hour_utc": None}) == eod
    # ...but ONE filled and one missing is a damaged venue row, not a synthetic one.
    assert contract_expiry({**day, "expiry_hour_utc": 21, "expiry_minute_utc": None}) is None
    assert contract_expiry({**day, "expiry_hour_utc": nan, "expiry_minute_utc": 0}) is None


def test_an_integral_string_is_an_integer_and_a_bool_is_not() -> None:
    """A parquet round trip must not drop a contract over its field types."""
    day = {"expiry_year": "2026", "expiry_month": "9", "expiry_day": "17"}
    assert contract_expiry({**day, "expiry_hour_utc": "21", "expiry_minute_utc": "0"}) == datetime(
        2026, 9, 17, 21, 0, 0, tzinfo=UTC
    )
    # int() on a string does not truncate, so this is still refused.
    assert contract_expiry({**day, "expiry_hour_utc": "21.9", "expiry_minute_utc": "0"}) is None
    # True is not hour 1.
    assert contract_expiry({**day, "expiry_hour_utc": True, "expiry_minute_utc": 0}) is None
    assert (
        contract_expiry({**day, "expiry_hour_utc": np.bool_(True), "expiry_minute_utc": 0}) is None
    )
    assert contract_expiry(
        {**day, "expiry_hour_utc": np.int64(21), "expiry_minute_utc": 0}
    ) == datetime(2026, 9, 17, 21, 0, 0, tzinfo=UTC)


def test_an_unusable_number_is_refused_not_raised() -> None:
    """The contract is "None, never an exception". inf and 10**40 both used to raise."""
    day = {"expiry_year": 2026, "expiry_month": 9, "expiry_day": 17}
    assert contract_expiry({**day, "expiry_hour_utc": float("inf"), "expiry_minute_utc": 0}) is None
    assert (
        contract_expiry({**day, "expiry_hour_utc": float("-inf"), "expiry_minute_utc": 0}) is None
    )
    assert contract_expiry({**day, "expiry_hour_utc": 10**40, "expiry_minute_utc": 0}) is None
    assert contract_expiry({"expiry_year": 10**40, "expiry_month": 9, "expiry_day": 17}) is None


def test_the_placeholder_needs_BOTH_23_and_59() -> None:
    """`minute == 59` alone is not the placeholder, and neither is `hour == 23`.

    Every one of the 24 ET hours the alpha ticker form can express converts to
    `expiry_minute_utc == 0`, so 23:59 can only come from the numeric form.
    Without both halves pinned the suite cannot tell `and` from either operand.
    """
    day = {"expiry_year": 2026, "expiry_month": 9, "expiry_day": 17}
    assert contract_expiry({**day, "expiry_hour_utc": 18, "expiry_minute_utc": 59}).second == 0
    assert contract_expiry({**day, "expiry_hour_utc": 23, "expiry_minute_utc": 0}).second == 0
    assert contract_expiry({**day, "expiry_hour_utc": 23, "expiry_minute_utc": 59}).second == 59


def test_every_alpha_ticker_hour_resolves_to_minute_zero() -> None:
    """The invariant the 23:59 placeholder rule rests on, stated as a test.

    If the parser ever gains minute resolution, this fails and the placeholder
    rule has to be replaced with an explicit flag rather than a magic pair.
    """
    minutes = {_extra(f"KXBTC-26SEP17{h:02d}-T80000")["expiry_minute_utc"] for h in range(24)}
    assert minutes == {0}


def test_the_calendar_edge_returns_none_rather_than_raising() -> None:
    """day_bounds steps a day past `day`, which overflows on 9999-12-31."""
    assert contract_expiry({"expiry_year": 9999, "expiry_month": 12, "expiry_day": 31}) is None


def test_a_generic_ticker_carries_no_expiry_and_gets_none() -> None:
    """The parser's third branch returns metadata with no expiry_* keys."""
    meta = _PARSER._parse_string("KXBTC-SOMETHING-ODD")
    assert meta is not None and meta.contract_type == "generic"
    assert not any(k.startswith("expiry_") for k in meta.extra)
    assert contract_expiry(meta.extra) is None


def test_a_degenerate_tzinfo_is_treated_as_naive_not_left_to_raise() -> None:
    """tzinfo present but utcoffset() None — the case civil_day also rejects."""

    class _NoOffset(tzinfo):
        def utcoffset(self, dt):  # noqa: ANN001, ANN201
            return None

        def dst(self, dt):  # noqa: ANN001, ANN201
            return None

        def tzname(self, dt):  # noqa: ANN001, ANN201
            return None

    extra = _extra("KXBTC-26FEB2017-B69000")  # settles 2026-02-20T22:00:00Z
    got = time_to_expiry_days(extra, datetime(2026, 2, 20, 21, 0, tzinfo=_NoOffset()))
    assert got == pytest.approx(1.0 / 24.0)

    # The abstract base is the other shape: its utcoffset RAISES rather than
    # returning None, so a guard that only checks the return value lets it
    # through and the subtraction two lines later dies inside extract().
    raised = time_to_expiry_days(extra, datetime(2026, 2, 20, 21, 0, tzinfo=tzinfo()))
    assert raised == pytest.approx(1.0 / 24.0)


def test_time_to_expiry_clamps_at_zero_and_reads_naive_as_utc() -> None:
    extra = _extra("KXBTC-26FEB2017-B69000")  # 2026-02-20T22:00:00Z
    after = datetime(2026, 2, 21, 0, 0, tzinfo=UTC)
    assert time_to_expiry_days(extra, after) == 0.0
    aware = time_to_expiry_days(extra, datetime(2026, 2, 20, 21, 0, tzinfo=UTC))
    naive = time_to_expiry_days(extra, datetime(2026, 2, 20, 21, 0))
    assert aware == naive == pytest.approx(1.0 / 24.0)


def test_an_aware_non_utc_as_of_keeps_its_own_zone() -> None:
    """A naive as_of is READ as UTC; an aware one is CONVERTED, never relabelled.

    16:00 America/New_York on 2026-02-20 is 21:00Z — one hour to settlement.
    Stamping UTC onto its wall clock instead would answer six hours.
    """
    extra = _extra("KXBTC-26FEB2017-B69000")  # settles 2026-02-20T22:00:00Z
    et = datetime(2026, 2, 20, 16, 0, tzinfo=ZoneInfo("America/New_York"))
    assert time_to_expiry_days(extra, et) == pytest.approx(1.0 / 24.0)
    assert time_to_expiry_days(extra, et) == time_to_expiry_days(
        extra, datetime(2026, 2, 20, 21, 0, tzinfo=UTC)
    )


# ---------------------------------------------------------------------------
# The trained feature vector — the defect #2109 names
# ---------------------------------------------------------------------------


def _prices(n: int = 200, price: float = 67000.0) -> pd.DataFrame:
    close = np.full(n, price, dtype=float)
    return pd.DataFrame(
        {
            "timestamp": pd.date_range("2026-01-01", periods=n, freq="h", tz="UTC"),
            "open": close,
            "high": close + 1.0,
            "low": close - 1.0,
            "close": close,
            "volume": np.full(n, 10.0),
        }
    )


def test_issue_2109_named_input() -> None:
    """The reproducer from the issue, with the numbers it predicts."""
    extractor = CryptoFeatureExtractor()
    meta = _PARSER._parse_string("KXBTC-26FEB2017-B69000")
    as_of = datetime(2026, 2, 20, 21, 0, 0, tzinfo=UTC)

    out = extractor._contract_features(67000.0, meta, as_of)

    assert out["tte_days"] == pytest.approx(1.0 / 24.0)  # one hour, not three
    assert out["norm_distance"] == pytest.approx(-2.7539, abs=5e-5)
    assert out["norm_distance"] != pytest.approx(-1.5901, abs=1e-3)  # the old value


def test_one_feature_vector_carries_one_horizon() -> None:
    """extract() is the real entry point; its tte must be THE tte."""
    extractor = CryptoFeatureExtractor()
    meta = _PARSER._parse_string("KXBTC-26FEB2017-B69000")
    as_of = datetime(2026, 2, 20, 21, 0, 0, tzinfo=UTC)

    features = extractor.extract(_prices(), meta, as_of)

    assert features["tte_days"] == pytest.approx(time_to_expiry_days(meta.extra, as_of))
    assert features["tte_days"] * 24.0 == pytest.approx(1.0)


def test_an_already_settled_contract_is_not_shown_live() -> None:
    """84,166 recorded rows were scored after settlement with a positive tte."""
    extractor = CryptoFeatureExtractor()
    meta = _PARSER._parse_string("KXBTC-26FEB2017-B69000")  # settles 22:00Z
    as_of = datetime(2026, 2, 20, 23, 0, 0, tzinfo=UTC)  # an hour after

    out = extractor._contract_features(67000.0, meta, as_of)

    assert out["tte_days"] == 0.0
    # And the old stand-in would still have shown 59m59s of life.
    assert (datetime(2026, 2, 20, 23, 59, 59, tzinfo=UTC) - as_of).total_seconds() > 0


def test_norm_distance_floor_engages_in_the_final_hour() -> None:
    """The 0.01 floor is meant for the last ~53 minutes and never engaged.

    Under the discarded-hour stand-in it engaged for 0 of 1,791,385 live rows;
    under the venue instant it engages for 1,598,894 of them (gmk 2026-09-16).
    """
    extractor = CryptoFeatureExtractor()
    meta = _PARSER._parse_string("KXBTC-26FEB2017-B69000")
    as_of = datetime(2026, 2, 20, 21, 40, 0, tzinfo=UTC)  # 20 minutes to go

    out = extractor._contract_features(67000.0, meta, as_of)

    import math

    assert math.sqrt(out["tte_days"] / 365.25) < 0.01
    assert out["norm_distance"] == pytest.approx(out["moneyness"] / 0.01)


def test_missing_expiry_metadata_is_nan_not_a_fabricated_june_contract() -> None:
    """The old defaults gave an expiry-less contract a 2026-06-15 horizon."""
    extractor = CryptoFeatureExtractor()
    meta = ContractMetadata(
        domain="crypto",
        contract_type="price_above",
        raw_id="KXBTC-NOT-A-DATE",
        extra={"asset": "BTC", "strike": 69000},
    )
    out = extractor._contract_features(67000.0, meta, datetime(2026, 1, 1, tzinfo=UTC))
    assert all(np.isnan(v) for v in out.values()), out


def test_synthetic_training_metadata_is_unmoved_by_the_fix() -> None:
    """Training rows carry no hour; their tte must not shift."""
    extractor = CryptoFeatureExtractor()
    as_of = datetime(2026, 3, 1, 9, 30, 0, tzinfo=UTC)
    e = as_of + timedelta(days=7)
    meta = ContractMetadata(
        domain="crypto",
        contract_type="price_above",
        raw_id="TRAIN-BTC-69000-7d",
        extra={
            "asset": "BTC",
            "strike": 69000,
            "expiry_year": e.year,
            "expiry_month": e.month,
            "expiry_day": e.day,
        },
    )
    legacy = (datetime(e.year, e.month, e.day, 23, 59, 59, tzinfo=UTC) - as_of).total_seconds()
    out = extractor._contract_features(67000.0, meta, as_of)
    assert out["tte_days"] == pytest.approx(legacy / 86400.0)


# ---------------------------------------------------------------------------
# The paper price feed — the second copy of the same stand-in
# ---------------------------------------------------------------------------


class _FakeClient:
    def __init__(self) -> None:
        self.prices: dict[str, int] = {}

    def set_price(self, contract_id: str, cents: int) -> None:
        self.prices[contract_id] = cents


class _FakePriceService:
    def __init__(self, spot: float) -> None:
        self._spot = spot

    def get_prices(self, asset: str, lookback_bars: int = 1) -> pd.DataFrame:
        return pd.DataFrame({"close": [self._spot]})


class _FakeRegistry:
    def parse_contract(self, contract_id: str) -> ContractMetadata | None:
        # The venue's geometry for KXBTC-26FEB2017-T67400: a `greater` tail
        # whose floor is the label. A string-only `_parse_string` carries
        # UNVERIFIED_GEOMETRY, which names no settlement event, and the feed
        # declines to price it since #2300 rather than posting a tail price.
        return _PARSER.parse_from_market(
            {"ticker": contract_id, "strike_type": "greater", "floor_strike": 67400}
        )


def _frozen(now: datetime):
    class _Frozen(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            return now if tz is None else now.astimezone(tz)

    return _Frozen


def test_paper_price_feed_prices_the_venue_hour(monkeypatch: pytest.MonkeyPatch) -> None:
    """Drive PaperPriceFeed._update_one, not just the helper.

    One hour from settlement an OTM strike is close to decided; priced three
    hours out instead — which is what the end of the UTC day meant for this
    contract — it drifts back toward 50c.
    """
    from sibyl.execution import price_feed as pf

    now = datetime(2026, 2, 20, 21, 0, 0, tzinfo=UTC)
    cid = "KXBTC-26FEB2017-T67400"  # above $67,400, settles 22:00Z

    client = _FakeClient()
    feed = pf.PaperPriceFeed(client, _FakePriceService(67000.0), _FakeRegistry())  # type: ignore[arg-type]

    monkeypatch.setattr(pf, "datetime", _frozen(now))
    feed._update_one(cid)
    priced_at_venue_hour = client.prices[cid]

    monkeypatch.setattr(pf, "datetime", _frozen(now))
    monkeypatch.setattr(pf, "time_to_expiry_days", lambda extra, as_of: 3.0 / 24.0)
    feed._update_one(cid)
    priced_at_end_of_utc_day = client.prices[cid]

    # Absolute, so a units slip in the horizon cannot hide behind the ordering:
    # BS digital P(S > 67400 | S=67000, 1h, sigma=0.65) = 0.19486 -> 19c.
    assert priced_at_venue_hour == 19
    assert priced_at_venue_hour < priced_at_end_of_utc_day
    assert abs(priced_at_venue_hour - 50) > abs(priced_at_end_of_utc_day - 50)


def test_model_time_to_expiry_reads_the_venue_hour(monkeypatch: pytest.MonkeyPatch) -> None:
    """Call the pricer's method, not the helper it delegates to.

    The earlier version of this test asserted on `contract_expiry` and named
    itself after `_time_to_expiry`, so `return days / 365.25` -> `/ 365.0` (the
    constant `sample_generation.py` uses two files away) survived it.
    """
    from sibyl.domains.crypto import model as crypto_model

    monkeypatch.setattr(crypto_model, "datetime", _frozen(datetime(2026, 2, 20, 21, 0, tzinfo=UTC)))
    m = crypto_model.CryptoPredictionModel()
    meta = _PARSER._parse_string("KXBTC-26FEB2017-B69000")  # settles 22:00:00Z

    assert m._time_to_expiry(meta) == pytest.approx((1.0 / 24.0) / 365.25, rel=1e-12)

    # Missing expiry metadata is treated as expired (audit C-8), not guessed.
    no_expiry = ContractMetadata(
        domain="crypto", contract_type="price_above", raw_id="x", extra={"asset": "BTC"}
    )
    assert m._time_to_expiry(no_expiry) == 0.0


def test_the_implied_prior_half_reads_the_same_instant(monkeypatch: pytest.MonkeyPatch) -> None:
    """Drive _implied_prior_features and catch the horizon it actually passes.

    Nothing in this tree drove it before, so the dual-horizon bug this change
    exists to remove could be reintroduced on THIS half of the feature vector
    with a green suite. The surface is a sentinel; only the horizon matters.
    """
    from sibyl.domains.crypto import implied_density

    seen: dict[str, float] = {}

    def _capture_single(surface, **kw):  # noqa: ANN001, ANN003, ARG001
        seen["single"] = kw["horizon_hours"]
        return 0.42

    def _capture_entropy(surface, **kw):  # noqa: ANN001, ANN003, ARG001
        seen["entropy"] = kw["horizon_hours"]
        return 0.5

    monkeypatch.setattr(implied_density, "implied_prob_single", _capture_single)
    monkeypatch.setattr(implied_density, "implied_ladder_entropy", _capture_entropy)

    extractor = CryptoFeatureExtractor()
    # This half needs BRACKET GEOMETRY, so it needs the venue's market object:
    # since #2283 the ticker string alone yields no direction (`B` is a rung
    # label, and on Kalshi it is usually a `between` band).
    meta = _PARSER.parse_from_market(
        {
            "ticker": "KXBTC-26FEB2017-B69000",  # settles 22:00:00Z
            "strike_type": "between",
            "floor_strike": 69000,
            "cap_strike": 69499.99,
        }
    )
    assert meta is not None
    as_of = datetime(2026, 2, 20, 21, 0, 0, tzinfo=UTC)

    out = extractor._implied_prior_features(object(), meta, 67000.0, as_of, None)

    assert out["implied_bracket_prob"] == 0.42
    assert seen["single"] == pytest.approx(1.0)  # one hour, not 2.9983
    assert seen["entropy"] == pytest.approx(1.0)
    # The point of the fix: both halves of one feature vector, one horizon.
    contract_half = extractor._contract_features(67000.0, meta, as_of)
    assert seen["single"] == pytest.approx(contract_half["tte_days"] * 24.0)


def test_the_implied_prior_half_refuses_a_settled_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The guard must REFUSE, not merely produce NaN some other way.

    The first version of this test raised AssertionError from the stubbed
    pricers. `_implied_prior_features` wraps them in `except Exception`, and
    AssertionError IS an Exception, so the alarm was swallowed and the same
    all-NaN dict came back: short-circuiting the guard to `if False:` left all
    29 tests green. The stubs now RECORD instead of raising, and the key set is
    asserted, because `all(...)` over an empty dict is also vacuously true.
    """
    from sibyl.domains.crypto import implied_density

    calls: list[float] = []

    def _record(surface, **kw):  # noqa: ANN001, ANN003, ANN202, ARG001
        calls.append(kw["horizon_hours"])
        return 0.42

    monkeypatch.setattr(implied_density, "implied_prob_single", _record)
    monkeypatch.setattr(implied_density, "implied_ladder_entropy", _record)

    extractor = CryptoFeatureExtractor()
    meta = _PARSER._parse_string("KXBTC-26FEB2017-B69000")  # settles 22:00:00Z
    out = extractor._implied_prior_features(
        object(), meta, 67000.0, datetime(2026, 2, 20, 23, 0, tzinfo=UTC), None
    )

    assert calls == [], f"priced a settled contract at horizon_hours={calls}"
    assert set(out) == {
        "implied_bracket_prob",
        "implied_ladder_entropy",
        "implied_vs_market_prob_gap",
    }
    assert all(np.isnan(v) for v in out.values()), out
