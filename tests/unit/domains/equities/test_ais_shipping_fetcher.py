"""Unit tests for AISShippingFetcher (Pillar 4 Wedge 4B)."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import httpx
import pytest

from sibyl.domains.equities.data.ais_shipping_fetcher import (
    DEFAULT_METRICS,
    DEFAULT_PORTS,
    AISShippingFetcher,
    _as_float,
    _parse_port_response,
    _retry_after_seconds,
)


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------


class TestDefaults:
    def test_six_default_ports(self) -> None:
        assert len(DEFAULT_PORTS) == 6

    def test_includes_lax_and_savannah(self) -> None:
        # LAX is the largest US container port; Savannah is the
        # canonical proxy for east-coast retail.
        assert "USLAX" in DEFAULT_PORTS
        assert "USSAV" in DEFAULT_PORTS

    def test_three_default_metrics(self) -> None:
        assert set(DEFAULT_METRICS) == {
            "vessel_count",
            "median_dwell_hours",
            "container_backlog_pct",
        }


# ---------------------------------------------------------------------------
# _retry_after_seconds
# ---------------------------------------------------------------------------


class TestRetryAfter:
    def test_none_header_returns_default(self) -> None:
        assert _retry_after_seconds(None) == 5

    def test_blank_header_returns_default(self) -> None:
        assert _retry_after_seconds("") == 5

    def test_numeric_header(self) -> None:
        assert _retry_after_seconds("12") == 12

    def test_caps_at_60(self) -> None:
        assert _retry_after_seconds("3600") == 60

    def test_garbage_returns_default(self) -> None:
        assert _retry_after_seconds("not a number") == 5


# ---------------------------------------------------------------------------
# _parse_port_response
# ---------------------------------------------------------------------------


class TestParsePortResponse:
    def test_full_payload(self) -> None:
        data = {
            "data": {
                "vessels_in_port": 87,
                "median_dwell_hours": 36.5,
                "backlog_pct_vs_30d": 0.18,
            }
        }
        out = _parse_port_response(data)
        assert out == {
            "vessel_count": 87.0,
            "median_dwell_hours": 36.5,
            "container_backlog_pct": 0.18,
        }

    def test_unwrapped_payload(self) -> None:
        # Some endpoints don't wrap in "data"
        data = {
            "vessels_in_port": 50,
            "median_dwell_hours": 24.0,
            "backlog_pct_vs_30d": -0.05,
        }
        out = _parse_port_response(data)
        assert out is not None
        assert out["vessel_count"] == 50.0

    def test_missing_fields_become_none(self) -> None:
        out = _parse_port_response({"data": {"vessels_in_port": 100}})
        assert out is not None
        assert out["vessel_count"] == 100.0
        assert out["median_dwell_hours"] is None
        assert out["container_backlog_pct"] is None

    def test_non_dict_returns_none(self) -> None:
        assert _parse_port_response({"data": "garbage"}) is None
        assert _parse_port_response({"data": [1, 2]}) is None


# ---------------------------------------------------------------------------
# _as_float
# ---------------------------------------------------------------------------


class TestAsFloat:
    def test_none(self) -> None:
        assert _as_float(None) is None

    def test_int(self) -> None:
        assert _as_float(42) == 42.0

    def test_str(self) -> None:
        assert _as_float("3.14") == pytest.approx(3.14)

    def test_garbage(self) -> None:
        assert _as_float("not a number") is None
        assert _as_float([1, 2]) is None


# ---------------------------------------------------------------------------
# fetch() — happy path + error paths
# ---------------------------------------------------------------------------


@pytest.fixture
def fetcher() -> AISShippingFetcher:
    return AISShippingFetcher(max_retries=1)


def _ok_response(payload: dict[str, Any]) -> httpx.Response:
    request = httpx.Request("GET", "https://api.datalastic.com/api/v0/port_info")
    return httpx.Response(200, request=request, json=payload)


class TestFetchHappyPath:
    @pytest.mark.asyncio
    async def test_returns_long_format_df(self, fetcher: AISShippingFetcher) -> None:
        async def _get(*args: Any, **kwargs: Any) -> httpx.Response:
            params = kwargs.get("params") or {}
            port = params.get("port", "?")
            return _ok_response(
                {
                    "data": {
                        "vessels_in_port": 80 if port == "USLAX" else 50,
                        "median_dwell_hours": 24.0,
                        "backlog_pct_vs_30d": 0.10,
                    }
                }
            )

        with patch.object(fetcher._client, "get", side_effect=_get):
            df = await fetcher.fetch(ports=("USLAX", "USNYC"))

        # 2 ports × 3 metrics = 6 rows
        assert len(df) == 6
        assert set(df["port"].unique()) == {"USLAX", "USNYC"}
        assert set(df["metric"].unique()) == {
            "vessel_count",
            "median_dwell_hours",
            "container_backlog_pct",
        }

    @pytest.mark.asyncio
    async def test_skips_ports_with_only_nones(self, fetcher: AISShippingFetcher) -> None:
        async def _get(*args: Any, **kwargs: Any) -> httpx.Response:
            return _ok_response({"data": {}})

        with patch.object(fetcher._client, "get", side_effect=_get):
            df = await fetcher.fetch(ports=("USLAX",))

        # All values None → no rows emitted
        assert df.empty


class TestFetchErrorPaths:
    @pytest.mark.asyncio
    async def test_5xx_returns_empty(self, fetcher: AISShippingFetcher) -> None:
        async def _get(*args: Any, **kwargs: Any) -> httpx.Response:
            request = httpx.Request("GET", "https://api.datalastic.com/api/v0/port_info")
            return httpx.Response(500, request=request, text="boom")

        with patch.object(fetcher._client, "get", side_effect=_get):
            df = await fetcher.fetch(ports=("USLAX",))

        assert df.empty

    @pytest.mark.asyncio
    async def test_network_error_returns_empty(self, fetcher: AISShippingFetcher) -> None:
        async def _raise(*args: Any, **kwargs: Any) -> None:
            raise httpx.ConnectError("boom")

        with patch.object(fetcher._client, "get", side_effect=_raise):
            df = await fetcher.fetch(ports=("USLAX",))

        assert df.empty

    @pytest.mark.asyncio
    async def test_non_json_response_returns_empty(self, fetcher: AISShippingFetcher) -> None:
        async def _get(*args: Any, **kwargs: Any) -> httpx.Response:
            request = httpx.Request("GET", "https://api.datalastic.com/api/v0/port_info")
            return httpx.Response(200, request=request, text="<html>not json</html>")

        with patch.object(fetcher._client, "get", side_effect=_get):
            df = await fetcher.fetch(ports=("USLAX",))

        assert df.empty


class TestRateLimitRetry:
    @pytest.mark.asyncio
    async def test_429_retries_then_succeeds(self, fetcher: AISShippingFetcher) -> None:
        call_count = {"n": 0}

        async def _get(*args: Any, **kwargs: Any) -> httpx.Response:
            call_count["n"] += 1
            request = httpx.Request("GET", "https://api.datalastic.com/api/v0/port_info")
            if call_count["n"] == 1:
                return httpx.Response(429, request=request, headers={"Retry-After": "1"})
            return _ok_response({"data": {"vessels_in_port": 50, "median_dwell_hours": 20.0}})

        async def _no_sleep(_: int) -> None:
            return None

        with (
            patch.object(fetcher._client, "get", side_effect=_get),
            patch(
                "sibyl.domains.equities.data.ais_shipping_fetcher._sleep_for",
                side_effect=_no_sleep,
            ),
        ):
            df = await fetcher.fetch(ports=("USLAX",))

        # First call 429, retry succeeds → 2 metrics emitted
        assert call_count["n"] == 2
        assert len(df) == 2

    @pytest.mark.asyncio
    async def test_429_exceeds_retries_returns_empty(
        self,
        fetcher: AISShippingFetcher,
    ) -> None:
        async def _get(*args: Any, **kwargs: Any) -> httpx.Response:
            request = httpx.Request("GET", "https://api.datalastic.com/api/v0/port_info")
            return httpx.Response(429, request=request, headers={"Retry-After": "1"})

        async def _no_sleep(_: int) -> None:
            return None

        with (
            patch.object(fetcher._client, "get", side_effect=_get),
            patch(
                "sibyl.domains.equities.data.ais_shipping_fetcher._sleep_for",
                side_effect=_no_sleep,
            ),
        ):
            df = await fetcher.fetch(ports=("USLAX",))

        assert df.empty
