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

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest

from sibyl.civil import Basis
from sibyl.domains.base import ContractMetadata
from sibyl.domains.crypto import expiry as crypto_expiry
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
        return _PARSER._parse_string(contract_id)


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


def test_model_time_to_expiry_still_reads_the_hour(monkeypatch: pytest.MonkeyPatch) -> None:
    """The pricer's convention is unchanged — it is now the shared one."""
    extra = _extra("KXBTC-26FEB2017-B69000")
    assert crypto_expiry.contract_expiry(extra) == datetime(2026, 2, 20, 22, 0, tzinfo=UTC)
    assert time_to_expiry_days(extra, datetime(2026, 2, 20, 22, 0, tzinfo=UTC)) == 0.0
