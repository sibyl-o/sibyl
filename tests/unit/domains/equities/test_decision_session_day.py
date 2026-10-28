"""Snapshot rows are dated by the NYSE session whose DECISION they can inform.

Ruling (ADR-028 addendum 2026-10-27): a now-anchored equities snapshot taken before
an NYSE session day's close carries that day; one taken AT or AFTER the close (13:00
ET on a half day), or on a weekend/holiday, carries the NEXT session. The training
assembly slices ``date <= as_of``, so a row dated D must be knowable before D's close.

Every instant here is a UTC instant whose ET reading is written beside it, so the
table holds on any host zone (the suite runs under TZ=UTC and TZ=America/New_York).
"""

from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from sibyl.domains.equities import ingestion as ingestion_mod
from sibyl.domains.equities.data.store import EquityDataStore
from sibyl.domains.equities.data.universe import EquityUniverse
from sibyl.domains.equities.ingestion import EquityIngestion, _decision_session_day

_ET = ZoneInfo("America/New_York")


def _z(*args: int) -> datetime:
    return datetime(*args, tzinfo=UTC)


_TABLE = [
    # (instant, expected, why)
    (_z(2026, 10, 27, 14, 0), "2026-10-27", "Tue 10:00 EDT: before the close"),
    (_z(2026, 10, 27, 19, 59, 59), "2026-10-27", "Tue 15:59:59 EDT: last second of the session"),
    (_z(2026, 10, 27, 20, 0, 0), "2026-10-28", "Tue 16:00:00 EDT exactly: >= close is next"),
    (_z(2026, 10, 27, 23, 59), "2026-10-28", "Tue 19:59 EDT: evening"),
    (_z(2026, 10, 28, 0, 30), "2026-10-28", "00:30Z = Tue 20:30 EDT: UTC day rolled, ET not"),
    (_z(2026, 10, 28, 4, 0), "2026-10-28", "Wed 00:00 EDT: pre-open belongs to Wed"),
    (_z(2026, 10, 23, 21, 0), "2026-10-26", "Fri 17:00 EDT -> Monday"),
    (_z(2026, 10, 24, 16, 0), "2026-10-26", "Sat 12:00 EDT -> Monday"),
    (_z(2026, 10, 25, 16, 0), "2026-10-26", "Sun 12:00 EDT -> Monday"),
    # Thanksgiving 2026-11-26 is a full holiday; 11-27 is a half day (close 13:00 ET).
    (_z(2026, 11, 25, 22, 0), "2026-11-27", "Wed 17:00 EST before Thanksgiving -> Fri"),
    (_z(2026, 11, 26, 15, 0), "2026-11-27", "Thanksgiving 10:00 EST (holiday) -> Fri"),
    (_z(2026, 11, 27, 17, 59), "2026-11-27", "half day 12:59 EST: before the 13:00 close"),
    (_z(2026, 11, 27, 18, 0), "2026-11-30", "half day 13:00 EST exactly -> Monday"),
    (_z(2026, 11, 27, 20, 0), "2026-11-30", "half day 15:00 EST: after the early close"),
    # Christmas Eve half day, then Christmas (holiday) and the weekend.
    (_z(2026, 12, 24, 17, 59), "2026-12-24", "Xmas Eve 12:59 EST"),
    (_z(2026, 12, 24, 18, 0), "2026-12-28", "Xmas Eve 13:00 EST -> Mon (25th closed)"),
    # 2026-07-03 is the observed Independence Day (closed); 07-02 is a FULL day.
    (_z(2026, 7, 2, 19, 59), "2026-07-02", "Thu 15:59 EDT before the Jul 3 holiday"),
    (_z(2026, 7, 2, 20, 0), "2026-07-06", "Thu 16:00 EDT -> Mon (Fri Jul 3 closed)"),
    # Fall-back 2026-11-01 (Sun): Fri 10-30 closes 20:00Z (EDT), Mon 11-02 21:00Z (EST).
    (_z(2026, 10, 30, 19, 59, 59), "2026-10-30", "Fri 15:59:59 EDT"),
    (_z(2026, 10, 30, 20, 0), "2026-11-02", "Fri 16:00 EDT -> Mon"),
    (_z(2026, 11, 2, 20, 0), "2026-11-02", "Mon 15:00 EST: 20:00Z is no longer the close"),
    (_z(2026, 11, 2, 20, 59, 59), "2026-11-02", "Mon 15:59:59 EST"),
    (_z(2026, 11, 2, 21, 0), "2026-11-03", "Mon 16:00 EST -> Tue"),
    # Spring-forward 2026-03-08 (Sun): Fri 03-06 closes 21:00Z (EST), Mon 03-09 20:00Z.
    (_z(2026, 3, 6, 20, 59, 59), "2026-03-06", "Fri 15:59:59 EST"),
    (_z(2026, 3, 6, 21, 0), "2026-03-09", "Fri 16:00 EST -> Mon"),
    (_z(2026, 3, 9, 19, 59, 59), "2026-03-09", "Mon 15:59:59 EDT"),
    (_z(2026, 3, 9, 20, 0), "2026-03-10", "Mon 16:00 EDT: 20:00Z IS the close now"),
]


@pytest.mark.parametrize(("instant", "expected", "why"), _TABLE, ids=[t[2] for t in _TABLE])
def test_decision_session_day_table(instant, expected, why):
    assert _decision_session_day(instant) == expected, why


@pytest.mark.parametrize(("instant", "expected", "why"), _TABLE[:6], ids=[t[2] for t in _TABLE[:6]])
def test_default_reads_the_now_seam(monkeypatch, instant, expected, why):
    """With no argument the helper reads ``_now_utc``, the module's clock seam."""
    monkeypatch.setattr(ingestion_mod, "_now_utc", lambda: instant)
    assert _decision_session_day() == expected, why


def test_the_instant_zone_does_not_matter():
    """The same instant expressed in ET or UTC gives the same session."""
    utc = _z(2026, 10, 27, 20, 0)
    assert _decision_session_day(utc.astimezone(_ET)) == _decision_session_day(utc) == "2026-10-28"


def test_a_naive_instant_is_refused():
    with pytest.raises(ValueError):
        _decision_session_day(datetime(2026, 10, 27, 12, 0))  # noqa: DTZ001


def test_outside_holiday_coverage_only_weekends_are_known():
    """The calendar lists holidays for 2024-2027 only. Thanksgiving 2028 (11-23) is not
    listed, so a morning that day is treated as a session day — documented, and pinned
    so an extension of the calendar shows up here as a deliberate change."""
    assert _decision_session_day(_z(2028, 11, 23, 15, 0)) == "2028-11-23"
    assert _decision_session_day(_z(2028, 11, 25, 15, 0)) == "2028-11-27"  # Sat -> Mon


# ------------------------------------------------------------------ #
#  The three lanes that stamped the UTC day before this change         #
# ------------------------------------------------------------------ #

#: (instant, expected): pre-close keeps the session day; post-close, which is the
#: UTC NEXT day at 00:30Z, still lands on Wed — the old UTC stamp agreed there only
#: by accident, and at 21:00Z (17:00 EDT) it stamped Tue, a session that row postdates.
_LANE_INSTANTS = {
    "pre-close": (_z(2026, 10, 27, 14, 0), "2026-10-27"),
    "post-close-same-utc-day": (_z(2026, 10, 27, 21, 0), "2026-10-28"),
    "post-close-after-utc-midnight": (_z(2026, 10, 28, 0, 30), "2026-10-28"),
}


@pytest.fixture(params=sorted(_LANE_INSTANTS))
def frozen(request, monkeypatch):
    instant, expected = _LANE_INSTANTS[request.param]
    monkeypatch.setattr(ingestion_mod, "_now_utc", lambda: instant)
    monkeypatch.setattr(ingestion_mod, "_ALPACA_DELAY", 0)
    monkeypatch.setattr(ingestion_mod, "_FMP_GATED_ENDPOINTS", frozenset())
    return expected


@pytest.fixture
def store(tmp_path):
    return EquityDataStore(data_dir=str(tmp_path / "equities"))


@pytest.fixture
def ingestion(store):
    return EquityIngestion(
        store=store,
        universe=EquityUniverse(tickers=["AAPL"]),
        polygon_rate_delay=0,
        edgar_rate_delay=0,
        fmp_rate_delay=0,
        alpaca_rate_delay=0,
        cache_max_age=0,
    )


class _FakeFetcher:
    async def fetch_options_flow(self, ticker):
        return {"put_call_ratio": 0.8, "iv_percentile": 55.0}

    async def fetch_price_target_summary(self, ticker):
        return {
            "lastQuarterAvgPriceTarget": 250.0,
            "lastYearHighEstimate": 300.0,
            "lastYearLowEstimate": 180.0,
            "lastQuarterCount": 12,
        }

    async def fetch_financial_score(self, ticker):
        return {"altmanZScore": 5.1, "piotroskiScore": 7, "interestCoverage": 30.0}


def _dates(df: pd.DataFrame) -> list[str]:
    return df["date"].dt.tz_convert("UTC").dt.strftime("%Y-%m-%d").tolist()


@pytest.mark.asyncio
async def test_options_flow_row_is_dated_by_decision_session(ingestion, store, frozen, monkeypatch):
    monkeypatch.setattr(ingestion, "_get_options_flow_fetcher", lambda: _FakeFetcher())
    await ingestion._ingest_options_flow(["AAPL"])
    assert _dates(store.load_options_flow("AAPL")) == [frozen]


@pytest.mark.asyncio
async def test_price_target_row_is_dated_by_decision_session(ingestion, store, frozen, monkeypatch):
    monkeypatch.setattr(ingestion, "_get_price_target_fetcher", lambda: _FakeFetcher())
    await ingestion._ingest_price_targets(["AAPL"])
    assert _dates(store.load_price_targets("AAPL")) == [frozen]


@pytest.mark.asyncio
async def test_financial_score_row_is_dated_by_decision_session(
    ingestion, store, frozen, monkeypatch
):
    monkeypatch.setattr(ingestion, "_get_fundamental_fetcher", lambda: _FakeFetcher())
    await ingestion._ingest_financial_scores(["AAPL"])
    assert _dates(store.load_financial_scores("AAPL")) == [frozen]
