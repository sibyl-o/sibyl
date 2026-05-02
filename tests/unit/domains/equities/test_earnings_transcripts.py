"""Tests for ``sibyl.domains.equities.earnings_transcripts``."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx
import pytest

from sibyl.domains.equities.earnings_transcripts import (
    EarningsTranscriptFetcher,
    Transcript,
    _parse_iso_date,
    _quarter_for_date,
)

# ----------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------


def _yesterday() -> str:
    return (datetime.now(UTC) - timedelta(days=1)).strftime("%Y-%m-%d")


def _too_old() -> str:
    return (datetime.now(UTC) - timedelta(days=120)).strftime("%Y-%m-%d")


def _make_fetcher(
    *,
    finnhub_key: str = "",
    fmp_key: str = "",
    handler: httpx.MockTransport | None = None,
) -> EarningsTranscriptFetcher:
    fetcher = EarningsTranscriptFetcher(
        finnhub_api_key=finnhub_key,
        fmp_api_key=fmp_key,
    )
    if handler is not None:
        fetcher._client = httpx.AsyncClient(transport=handler, timeout=5.0)
    return fetcher


# ----------------------------------------------------------------------
# helpers under test
# ----------------------------------------------------------------------


class TestParseIsoDate:
    def test_iso_str(self) -> None:
        assert _parse_iso_date("2026-04-22") == "2026-04-22"

    def test_with_time(self) -> None:
        assert _parse_iso_date("2026-04-22 13:30:00") == "2026-04-22"

    def test_with_tz(self) -> None:
        assert _parse_iso_date("2026-04-22T13:30:00Z") == "2026-04-22"

    def test_int_epoch(self) -> None:
        # 2024-01-01 00:00:00 UTC
        assert _parse_iso_date(1704067200) == "2024-01-01"

    def test_empty(self) -> None:
        assert _parse_iso_date("") == ""
        assert _parse_iso_date(None) == ""


class TestQuarterForDate:
    def test_q1(self) -> None:
        assert _quarter_for_date("2026-02-15") == (2026, 1)

    def test_q4(self) -> None:
        assert _quarter_for_date("2026-11-30") == (2026, 4)

    def test_garbage_falls_back_to_today(self) -> None:
        y, q = _quarter_for_date("nope")
        assert 1 <= q <= 4
        assert 2020 < y < 2100


# ----------------------------------------------------------------------
# init / credentials
# ----------------------------------------------------------------------


class TestInit:
    def test_explicit_finnhub_key(self) -> None:
        f = EarningsTranscriptFetcher(finnhub_api_key="abc")
        assert f.finnhub_api_key == "abc"
        assert f.has_credentials

    def test_env_finnhub_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("FINNHUB_API_KEY", "env-finn")
        monkeypatch.delenv("FMP_API_KEY", raising=False)
        f = EarningsTranscriptFetcher()
        assert f.finnhub_api_key == "env-finn"
        assert f.fmp_api_key == ""

    def test_env_fmp_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("FINNHUB_API_KEY", raising=False)
        monkeypatch.setenv("FMP_API_KEY", "env-fmp")
        f = EarningsTranscriptFetcher()
        assert f.fmp_api_key == "env-fmp"
        assert f.has_credentials

    def test_no_keys(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("FINNHUB_API_KEY", raising=False)
        monkeypatch.delenv("FMP_API_KEY", raising=False)
        f = EarningsTranscriptFetcher()
        assert not f.has_credentials


# ----------------------------------------------------------------------
# fetch_recent — Finnhub path
# ----------------------------------------------------------------------


class TestFetchRecentFinnhub:
    @pytest.mark.asyncio
    async def test_no_credentials_returns_empty(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("FINNHUB_API_KEY", raising=False)
        monkeypatch.delenv("FMP_API_KEY", raising=False)
        f = EarningsTranscriptFetcher()
        result = await f.fetch_recent("AAPL")
        assert result == []
        await f.close()

    @pytest.mark.asyncio
    async def test_finnhub_within_window(self, monkeypatch: pytest.MonkeyPatch) -> None:
        date = _yesterday()

        def handler(req: httpx.Request) -> httpx.Response:
            assert "finnhub.io" in str(req.url)
            params = dict(req.url.params)
            if "id" in params:
                # Body request
                assert params["id"] == "tx1"
                return httpx.Response(
                    200,
                    json={
                        "transcript": [
                            {"name": "CEO", "speech": ["Hello.", "Q1 was strong."]},
                            {"name": "CFO", "speech": ["Outlook raised."]},
                        ]
                    },
                )
            # List request
            return httpx.Response(
                200,
                json=[
                    {
                        "id": "tx1",
                        "symbol": "AAPL",
                        "year": 2026,
                        "quarter": 1,
                        "time": date,
                        "title": "AAPL Q1 2026 Earnings Call",
                    },
                    {
                        "id": "old",
                        "year": 2024,
                        "quarter": 1,
                        "time": _too_old(),
                    },
                ],
            )

        f = _make_fetcher(
            finnhub_key="finn-key",
            handler=httpx.MockTransport(handler),
        )
        result = await f.fetch_recent("AAPL", since_days=14)
        await f.close()

        assert len(result) == 1
        tr = result[0]
        assert isinstance(tr, Transcript)
        assert tr.ticker == "AAPL"
        assert tr.date == date
        assert tr.year == 2026
        assert tr.quarter == 1
        assert tr.source == "finnhub"
        assert "Q1 was strong" in tr.text
        assert "Outlook raised" in tr.text

    @pytest.mark.asyncio
    async def test_finnhub_dict_envelope(self) -> None:
        date = _yesterday()

        def handler(req: httpx.Request) -> httpx.Response:
            params = dict(req.url.params)
            if "id" in params:
                return httpx.Response(200, json={"transcript": []})
            return httpx.Response(
                200,
                json={
                    "symbol": "MSFT",
                    "transcripts": [{"id": "z", "year": 2026, "quarter": 2, "time": date}],
                },
            )

        f = _make_fetcher(finnhub_key="k", handler=httpx.MockTransport(handler))
        out = await f.fetch_recent("MSFT", since_days=30)
        await f.close()
        assert len(out) == 1
        assert out[0].source == "finnhub"

    @pytest.mark.asyncio
    async def test_finnhub_http_error_falls_through(self) -> None:
        def handler(req: httpx.Request) -> httpx.Response:
            return httpx.Response(403, text="forbidden")

        f = _make_fetcher(finnhub_key="k", handler=httpx.MockTransport(handler))
        out = await f.fetch_recent("AAPL")
        await f.close()
        assert out == []

    @pytest.mark.asyncio
    async def test_finnhub_metadata_only_no_id(self) -> None:
        """Records without an id should still come back with empty text."""
        date = _yesterday()

        def handler(req: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json=[{"year": 2026, "quarter": 1, "time": date, "title": "X"}],
            )

        f = _make_fetcher(finnhub_key="k", handler=httpx.MockTransport(handler))
        out = await f.fetch_recent("AAPL", since_days=10)
        await f.close()
        assert len(out) == 1
        assert out[0].text == ""
        assert out[0].title == "X"

    @pytest.mark.asyncio
    async def test_results_sorted_newest_first(self) -> None:
        d1 = (datetime.now(UTC) - timedelta(days=1)).strftime("%Y-%m-%d")
        d2 = (datetime.now(UTC) - timedelta(days=5)).strftime("%Y-%m-%d")
        d3 = (datetime.now(UTC) - timedelta(days=10)).strftime("%Y-%m-%d")

        def handler(req: httpx.Request) -> httpx.Response:
            params = dict(req.url.params)
            if "id" in params:
                return httpx.Response(200, json={"transcript": []})
            return httpx.Response(
                200,
                json=[
                    {"id": "a", "year": 2026, "quarter": 1, "time": d3},
                    {"id": "b", "year": 2026, "quarter": 1, "time": d1},
                    {"id": "c", "year": 2026, "quarter": 1, "time": d2},
                ],
            )

        f = _make_fetcher(finnhub_key="k", handler=httpx.MockTransport(handler))
        out = await f.fetch_recent("AAPL", since_days=20)
        await f.close()
        assert [t.date for t in out] == [d1, d2, d3]


# ----------------------------------------------------------------------
# fetch_recent — FMP fallback path
# ----------------------------------------------------------------------


class TestFetchRecentFMP:
    @pytest.mark.asyncio
    async def test_fmp_used_when_finnhub_empty(self) -> None:
        """If Finnhub returns empty, the fetcher should fall back to FMP."""
        date = _yesterday()
        fmp_called = {"n": 0}

        def handler(req: httpx.Request) -> httpx.Response:
            url = str(req.url)
            if "finnhub.io" in url:
                # Empty list = nothing on Finnhub.
                return httpx.Response(200, json=[])
            assert "financialmodelingprep" in url
            fmp_called["n"] += 1
            return httpx.Response(
                200,
                json=[
                    {
                        "date": date,
                        "content": "On the call we raised our outlook.",
                    }
                ],
            )

        f = _make_fetcher(
            finnhub_key="finn",
            fmp_key="fmp",
            handler=httpx.MockTransport(handler),
        )
        out = await f.fetch_recent("AAPL", since_days=14)
        await f.close()

        assert fmp_called["n"] >= 1
        assert len(out) >= 1
        assert out[0].source == "fmp"
        assert "raised our outlook" in out[0].text

    @pytest.mark.asyncio
    async def test_fmp_only_when_no_finnhub_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # The fetcher falls back to FINNHUB_API_KEY env if no override is
        # passed. Ensure the var is unset for this test — otherwise a dev
        # box with FINNHUB_API_KEY in the shell env causes finnhub.io to
        # be hit, breaking the assertion. Same hardening pattern as the
        # other tests in this file.
        monkeypatch.delenv("FINNHUB_API_KEY", raising=False)

        date = _yesterday()
        seen_hosts: set[str] = set()

        def handler(req: httpx.Request) -> httpx.Response:
            seen_hosts.add(req.url.host)
            return httpx.Response(
                200,
                json=[{"date": date, "content": "Body."}],
            )

        f = _make_fetcher(fmp_key="fmp-only", handler=httpx.MockTransport(handler))
        out = await f.fetch_recent("MSFT", since_days=30)
        await f.close()
        # Finnhub should not have been hit.
        assert "finnhub.io" not in seen_hosts
        assert len(out) >= 1
        assert out[0].source == "fmp"

    @pytest.mark.asyncio
    async def test_fmp_filters_old_dates(self) -> None:
        old = _too_old()

        def handler(req: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=[{"date": old, "content": "stale"}])

        f = _make_fetcher(fmp_key="fmp", handler=httpx.MockTransport(handler))
        out = await f.fetch_recent("AAPL", since_days=14)
        await f.close()
        assert out == []

    @pytest.mark.asyncio
    async def test_fmp_handles_empty_response(self) -> None:
        def handler(req: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=[])

        f = _make_fetcher(fmp_key="fmp", handler=httpx.MockTransport(handler))
        out = await f.fetch_recent("AAPL", since_days=14)
        await f.close()
        assert out == []


class TestTranscriptDataclass:
    def test_to_dict(self) -> None:
        tr = Transcript(
            ticker="AAPL",
            date="2026-04-22",
            quarter=1,
            year=2026,
            title="Q1 Call",
            text="hello",
            source="finnhub",
        )
        d = tr.to_dict()
        assert d["ticker"] == "AAPL"
        assert d["quarter"] == 1
        assert d["source"] == "finnhub"
        assert d["text"] == "hello"
