"""End-to-end tests for the UW dated-series backfill through the store.

Drives the real fetchers via a fake UW client (no network), through the
real ingestion lanes, into a real tmp_path parquet store — so these tests
pin the property that actually matters: **how many rows land on disk, on
which dates**, and that a re-ingest neither duplicates nor loses a
correction.
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime

import pandas as pd
import pytest

from sibyl.domains.equities import ingestion as ingestion_mod
from sibyl.domains.equities.data.store import EquityDataStore
from sibyl.domains.equities.data.universe import EquityUniverse
from sibyl.domains.equities.ingestion import EquityIngestion

#: Set per test by ``_frozen_session_day``: the decision session of the frozen instant
#: (ADR-028 addendum 2026-10-27; the full table is in test_decision_session_day.py).
TODAY = ""

#: Both branches of the rule through the real lanes. 14:00Z = 10:00 EDT Tue, before the
#: close: the same session. 23:59Z = 19:59 EDT Tue and 00:30Z = 20:30 EDT Tue are after
#: the close: the NEXT session, Wed — on both sides of UTC midnight, the window where a
#: host-local or UTC "today" disagreed (the tz-utc leg's failure, 2026-10-28 00:11Z).
_INSTANTS = {
    "pre-close": (datetime(2026, 10, 27, 14, 0, tzinfo=UTC), "2026-10-27"),
    "before-utc-midnight": (datetime(2026, 10, 27, 23, 59, tzinfo=UTC), "2026-10-28"),
    "after-utc-midnight": (datetime(2026, 10, 28, 0, 30, tzinfo=UTC), "2026-10-28"),
}


@pytest.fixture(autouse=True, params=sorted(_INSTANTS))
def _frozen_session_day(request, monkeypatch):
    instant, session = _INSTANTS[request.param]
    monkeypatch.setattr(ingestion_mod, "_now_utc", lambda: instant)
    monkeypatch.setattr(sys.modules[__name__], "TODAY", session)
    return session


@pytest.mark.parametrize(
    ("instant", "expected"),
    [
        (datetime(2026, 10, 27, 23, 59, tzinfo=UTC), "2026-10-28"),  # 19:59 EDT Tue
        (datetime(2026, 10, 28, 0, 30, tzinfo=UTC), "2026-10-28"),  # 20:30 EDT Tue
        (datetime(2026, 10, 28, 3, 59, tzinfo=UTC), "2026-10-28"),  # 23:59 EDT Tue
        (datetime(2026, 10, 28, 4, 0, tzinfo=UTC), "2026-10-28"),  # 00:00 EDT Wed
        (datetime(2026, 11, 2, 4, 59, tzinfo=UTC), "2026-11-02"),  # 23:59 EST Sun
        (datetime(2026, 11, 2, 5, 0, tzinfo=UTC), "2026-11-02"),  # 00:00 EST Mon
    ],
)
def test_et_midnight_is_not_a_boundary(monkeypatch, instant, expected):
    """The boundary is the session close, not the ET midnight: the evening and the
    following pre-open both inform the next session, across the EDT and EST midnights."""
    monkeypatch.setattr(ingestion_mod, "_now_utc", lambda: instant)
    assert ingestion_mod._decision_session_day() == expected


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


class _FakeUWClient:
    """Serves canned endpoint payloads; records every path hit."""

    has_key = True

    def __init__(self, routes: dict[str, object]) -> None:
        self._routes = routes
        self.calls: list[str] = []

    async def get(self, path: str, params: dict | None = None):
        self.calls.append(path)
        for suffix, payload in self._routes.items():
            if path.endswith(suffix):
                return {"data": payload}
        return None


def _greek_payload(dates: list[str], gamma_base: float = 10.0) -> list[dict]:
    """Raw UW greek-exposure rows, newest first (spec shape: string floats)."""
    return [
        {
            "date": d,
            "call_delta": str(200.0 + i),
            "put_delta": "-150.0",
            "call_gamma": str(gamma_base + i),
            "put_gamma": "-3.0",
            "call_vanna": "10.0",
            "put_vanna": "-4.0",
            "call_charm": "5.0",
            "put_charm": "-2.0",
        }
        for i, d in enumerate(dates)
    ]


def _dates(n: int) -> list[str]:
    out = pd.bdate_range(end="2026-06-30", periods=n).strftime("%Y-%m-%d").tolist()
    out.reverse()  # newest first
    return out


# ------------------------------------------------------------------ #
#  uw_greeks — the headline lane                                       #
# ------------------------------------------------------------------ #


class TestGreeksIngestPersistsSeries:
    @pytest.mark.asyncio
    async def test_persists_one_row_per_dated_record(self, ingestion, store, monkeypatch):
        """252 dated records from ONE call must persist as 252 rows.

        Before the fix this wrote exactly 1 row stamped today.
        """
        dates = _dates(252)
        client = _FakeUWClient({"/greek-exposure": _greek_payload(dates)})
        monkeypatch.setattr(ingestion, "_get_uw_client", lambda: client)

        await ingestion._ingest_uw_greeks(["AAPL"])

        df = store.load_uw_greeks("AAPL")
        assert len(df) == 252, "the full dated series must be persisted"
        assert client.calls.count("/stock/AAPL/greek-exposure") == 1, "no extra API calls"

        got = set(df["date"].dt.strftime("%Y-%m-%d"))
        assert got == set(dates)
        assert TODAY not in got or TODAY in dates, "rows must carry their own date, not today"

    @pytest.mark.asyncio
    async def test_reingest_is_idempotent(self, ingestion, store, monkeypatch):
        """Running the same cycle twice must not duplicate rows."""
        dates = _dates(30)
        client = _FakeUWClient({"/greek-exposure": _greek_payload(dates)})
        monkeypatch.setattr(ingestion, "_get_uw_client", lambda: client)

        await ingestion._ingest_uw_greeks(["AAPL"])
        first = len(store.load_uw_greeks("AAPL"))
        await ingestion._ingest_uw_greeks(["AAPL"])
        second = len(store.load_uw_greeks("AAPL"))

        assert first == 30
        assert second == 30, "re-ingest duplicated rows — merge-dedup is broken"

    @pytest.mark.asyncio
    async def test_later_fetch_corrects_an_existing_date(self, ingestion, store, monkeypatch):
        """A revised value for an existing date UPDATES that row (keep='last')."""
        dates = _dates(30)
        client = _FakeUWClient({"/greek-exposure": _greek_payload(dates, gamma_base=10.0)})
        monkeypatch.setattr(ingestion, "_get_uw_client", lambda: client)
        await ingestion._ingest_uw_greeks(["AAPL"])

        before = store.load_uw_greeks("AAPL")
        oldest_date = before["date"].min()
        original = float(before.loc[before["date"] == oldest_date, "uw_net_gex"].iloc[0])

        # UW revises the whole series upward by 1000.
        revised = _FakeUWClient({"/greek-exposure": _greek_payload(dates, gamma_base=1010.0)})
        monkeypatch.setattr(ingestion, "_get_uw_client", lambda: revised)
        await ingestion._ingest_uw_greeks(["AAPL"])

        after = store.load_uw_greeks("AAPL")
        assert len(after) == 30, "a correction must update, not append"
        corrected = float(after.loc[after["date"] == oldest_date, "uw_net_gex"].iloc[0])
        assert corrected != original
        assert corrected == pytest.approx(original + 1000.0)

    @pytest.mark.asyncio
    async def test_undated_records_do_not_land_on_today(self, ingestion, store, monkeypatch):
        """Garbage-dated records are dropped, never stamped today."""
        payload = _greek_payload(_dates(5))
        payload[0]["date"] = ""
        payload[1]["date"] = "not-a-date"
        client = _FakeUWClient({"/greek-exposure": payload})
        monkeypatch.setattr(ingestion, "_get_uw_client", lambda: client)

        await ingestion._ingest_uw_greeks(["AAPL"])

        df = store.load_uw_greeks("AAPL")
        assert len(df) == 3
        assert TODAY not in set(df["date"].dt.strftime("%Y-%m-%d"))


# ------------------------------------------------------------------ #
#  uw_insider                                                          #
# ------------------------------------------------------------------ #


class TestInsiderIngestPersistsSeries:
    @pytest.mark.asyncio
    async def test_persists_history_plus_today_anchored_row(self, ingestion, store, monkeypatch):
        """Historical rows backfill; the now-anchored row is still emitted.

        The today row is NOT redundant for this lane — it carries the
        "no insider activity in the last 90 days" reading that a stale
        historical row would otherwise mask.
        """
        txns = [
            {"transaction_date": "2026-06-30", "amount": 100, "price": 10, "is_officer": True},
            {"transaction_date": "2026-05-15", "amount": -200, "price": 12, "is_officer": False},
            {"transaction_date": "2026-04-01", "amount": 300, "price": 11, "is_officer": True},
        ]
        client = _FakeUWClient({"/insider/transactions": txns})
        monkeypatch.setattr(ingestion, "_get_uw_client", lambda: client)

        await ingestion._ingest_uw_insider(["AAPL"])

        df = store.load_uw_insider("AAPL")
        dates = set(df["date"].dt.strftime("%Y-%m-%d"))
        assert {"2026-06-30", "2026-05-15", "2026-04-01"} <= dates
        assert TODAY in dates, "the now-anchored row must survive"
        assert len(df) >= 4

    @pytest.mark.asyncio
    async def test_reingest_is_idempotent(self, ingestion, store, monkeypatch):
        txns = [
            {"transaction_date": "2026-06-30", "amount": 100, "price": 10},
            {"transaction_date": "2026-05-15", "amount": -200, "price": 12},
        ]
        client = _FakeUWClient({"/insider/transactions": txns})
        monkeypatch.setattr(ingestion, "_get_uw_client", lambda: client)

        await ingestion._ingest_uw_insider(["AAPL"])
        first = len(store.load_uw_insider("AAPL"))
        await ingestion._ingest_uw_insider(["AAPL"])
        assert len(store.load_uw_insider("AAPL")) == first


# ------------------------------------------------------------------ #
#  uw_shorts                                                           #
# ------------------------------------------------------------------ #


class TestShortsIngestPersistsSeries:
    @pytest.mark.asyncio
    async def test_backfills_dated_streams_and_keeps_snapshot_row(
        self, ingestion, store, monkeypatch
    ):
        dates = _dates(20)
        client = _FakeUWClient(
            {
                "/interest-float/v2": [{"si_float": 0.12, "days_to_cover": 3.5, "fee_rate": 2.5}],
                "/volume-and-ratio": [
                    {"market_date": d, "short_volume": 900_000 + i, "total_volume": 6_000_000}
                    for i, d in enumerate(dates)
                ],
                "/ftds": [{"date": d, "quantity": 1_000} for d in dates[:5]],
                "/shorts/AAPL/data": [],
            }
        )
        monkeypatch.setattr(ingestion, "_get_uw_client", lambda: client)

        await ingestion._ingest_uw_shorts(["AAPL"])

        df = store.load_uw_shorts("AAPL")
        got = set(df["date"].dt.strftime("%Y-%m-%d"))
        assert set(dates) <= got, "the dated short-volume series must backfill"
        assert TODAY in got, "the snapshot row must survive"

        # Snapshot-only feature exists on today's row only.
        today_row = df[df["date"].dt.strftime("%Y-%m-%d") == TODAY].iloc[-1]
        assert float(today_row["uw_si_float_pct"]) == pytest.approx(12.0)
        hist = df[df["date"].dt.strftime("%Y-%m-%d") == dates[-1]].iloc[-1]
        assert pd.isna(hist["uw_si_float_pct"]), "history must not inherit today's snapshot"

    @pytest.mark.asyncio
    async def test_reingest_is_idempotent(self, ingestion, store, monkeypatch):
        dates = _dates(10)
        routes = {
            "/interest-float/v2": [{"si_float": 0.12, "days_to_cover": 3.5, "fee_rate": 2.5}],
            "/volume-and-ratio": [
                {"market_date": d, "short_volume": 900_000, "total_volume": 6_000_000}
                for d in dates
            ],
            "/ftds": [],
            "/shorts/AAPL/data": [],
        }
        monkeypatch.setattr(ingestion, "_get_uw_client", lambda: _FakeUWClient(routes))
        await ingestion._ingest_uw_shorts(["AAPL"])
        first = len(store.load_uw_shorts("AAPL"))

        monkeypatch.setattr(ingestion, "_get_uw_client", lambda: _FakeUWClient(routes))
        await ingestion._ingest_uw_shorts(["AAPL"])
        assert len(store.load_uw_shorts("AAPL")) == first


# ------------------------------------------------------------------ #
#  uw_volatility — point-in-time lane, deliberately NOT expanded        #
# ------------------------------------------------------------------ #


class TestVolatilityStaysPointInTime:
    @pytest.mark.asyncio
    async def test_still_writes_a_single_snapshot_row(self, ingestion, store, monkeypatch):
        """`vol_stats` is a snapshot and `iv_term` is keyed by DTE, not date.

        There is no dated series to expand here, so this lane must keep
        writing exactly one row. Guard against a well-meaning "expand
        everything" refactor.
        """
        client = _FakeUWClient(
            {
                "/volatility/stats": {"iv": 0.32, "rv": 0.25, "iv_rank": 60.0},
                "/interpolated-iv": [
                    {"days": 7, "volatility": 0.30},
                    {"days": 30, "volatility": 0.32, "implied_move_perc": 0.05},
                    {"days": 90, "volatility": 0.35},
                ],
                "/iv-rank": [{"date": "2026-06-30", "iv_rank": 60.0}],
            }
        )
        monkeypatch.setattr(ingestion, "_get_uw_client", lambda: client)

        await ingestion._ingest_uw_volatility(["AAPL"])

        df = store.load_uw_volatility("AAPL")
        assert len(df) == 1
        assert df["date"].dt.strftime("%Y-%m-%d").iloc[0] == TODAY


# ------------------------------------------------------------------ #
#  dark_pool / uw_flow — already per-record, regression guard           #
# ------------------------------------------------------------------ #


class TestEventLanesAlreadyPerRecord:
    @pytest.mark.asyncio
    async def test_dark_pool_persists_every_print(self, ingestion, store, monkeypatch):
        prints = [
            {
                "tracking_timestamp": f"2026-06-{day:02d}T15:00:00Z",
                "price": 100.0 + day,
                "volume": 5_000 + day,
                "nbbo_bid": 99.0,
                "nbbo_ask": 101.0,
            }
            for day in range(1, 11)
        ]
        client = _FakeUWClient({"/darkpool/AAPL": prints})
        monkeypatch.setattr(ingestion, "_get_uw_client", lambda: client)

        await ingestion._ingest_dark_pool(["AAPL"])

        df = store.load_dark_pool("AAPL")
        assert len(df) == 10, "dark_pool already stores one row per print"
        assert len(set(df["date"].dt.strftime("%Y-%m-%d"))) == 10
