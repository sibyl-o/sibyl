"""Unit tests for BLSEmploymentFetcher (Pillar 4 Wedge 4A)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from sibyl.domains.equities.data.bls_employment_fetcher import (
    _DEFAULT_SERIES,
    BLS_API_BASE,
    BLSEmploymentFetcher,
    _as_float,
    _parse_bls_date,
)

# ---------------------------------------------------------------------------
# _parse_bls_date
# ---------------------------------------------------------------------------


class TestParseBLSDate:
    def test_valid_monthly(self) -> None:
        assert _parse_bls_date("2026", "M03") == datetime(2026, 3, 1, tzinfo=UTC)

    def test_january(self) -> None:
        assert _parse_bls_date(2026, "M01") == datetime(2026, 1, 1, tzinfo=UTC)

    def test_december(self) -> None:
        assert _parse_bls_date(2025, "M12") == datetime(2025, 12, 1, tzinfo=UTC)

    def test_quarterly_period_rejected(self) -> None:
        # Catalog is monthly-only — Q-prefixed periods skip parsing.
        assert _parse_bls_date("2026", "Q01") is None

    def test_annual_period_rejected(self) -> None:
        assert _parse_bls_date("2026", "A01") is None

    def test_invalid_month_returns_none(self) -> None:
        assert _parse_bls_date("2026", "M13") is None
        assert _parse_bls_date("2026", "M00") is None

    def test_malformed_period_returns_none(self) -> None:
        assert _parse_bls_date("2026", "March") is None
        assert _parse_bls_date("2026", "") is None
        assert _parse_bls_date("2026", "M0") is None

    def test_missing_inputs(self) -> None:
        assert _parse_bls_date(None, "M01") is None
        assert _parse_bls_date("2026", None) is None
        assert _parse_bls_date(None, None) is None


# ---------------------------------------------------------------------------
# _as_float
# ---------------------------------------------------------------------------


class TestAsFloat:
    def test_string_number(self) -> None:
        assert _as_float("123.45") == pytest.approx(123.45)

    def test_int_number(self) -> None:
        assert _as_float(7) == 7.0

    def test_none_returns_none(self) -> None:
        assert _as_float(None) is None

    def test_garbage_returns_none(self) -> None:
        assert _as_float("not-a-number") is None
        assert _as_float([1, 2]) is None


# ---------------------------------------------------------------------------
# Series catalog
# ---------------------------------------------------------------------------


class TestDefaultSeries:
    def test_at_least_twelve_series(self) -> None:
        assert len(_DEFAULT_SERIES) >= 12

    def test_includes_jolts_quits(self) -> None:
        # JOLTS quit rate is the headline labor-tightness indicator.
        # We must include at least the total-quits series.
        names = set(_DEFAULT_SERIES.values())
        assert "jolts_quits_total" in names

    def test_includes_manufacturing_employment(self) -> None:
        names = set(_DEFAULT_SERIES.values())
        assert "ces_manufacturing" in names

    def test_includes_demographic_unemployment(self) -> None:
        # Prime-age unemployment is the canonical demographic split.
        names = set(_DEFAULT_SERIES.values())
        assert "unrate_prime_age" in names

    def test_no_duplicate_friendly_names(self) -> None:
        names = list(_DEFAULT_SERIES.values())
        assert len(names) == len(set(names))


# ---------------------------------------------------------------------------
# Fetcher construction
# ---------------------------------------------------------------------------


@pytest.fixture
def fetcher() -> BLSEmploymentFetcher:
    return BLSEmploymentFetcher()


class TestConstruction:
    def test_no_api_key_uses_env_or_blank(
        self, fetcher: BLSEmploymentFetcher, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("BLS_API_KEY", raising=False)
        f = BLSEmploymentFetcher()
        assert f._api_key == ""

    def test_explicit_api_key_overrides_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("BLS_API_KEY", "from-env")
        f = BLSEmploymentFetcher(api_key="explicit-key")
        assert f._api_key == "explicit-key"

    def test_env_key_used_when_no_explicit(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("BLS_API_KEY", "env-key")
        f = BLSEmploymentFetcher()
        assert f._api_key == "env-key"


# ---------------------------------------------------------------------------
# fetch() — happy path + error paths via mock HTTP
# ---------------------------------------------------------------------------


def _bls_response(series_data: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    """Build a mock BLS API response."""
    return {
        "status": "REQUEST_SUCCEEDED",
        "responseTime": 100,
        "message": [],
        "Results": {
            "series": [{"seriesID": sid, "data": entries} for sid, entries in series_data.items()]
        },
    }


class TestFetchHappyPath:
    @pytest.mark.asyncio
    async def test_returns_long_format_dataframe(
        self,
        fetcher: BLSEmploymentFetcher,
    ) -> None:
        mock_response = _bls_response(
            {
                "JTU0000000000000000QUL": [
                    {"year": "2026", "period": "M03", "value": "3.4"},
                    {"year": "2026", "period": "M02", "value": "3.3"},
                ],
                "CES3000000001": [
                    {"year": "2026", "period": "M03", "value": "12950.5"},
                ],
            }
        )

        async def _post(*args: Any, **kwargs: Any) -> httpx.Response:
            request = httpx.Request("POST", f"{BLS_API_BASE}/timeseries/data/")
            return httpx.Response(200, request=request, json=mock_response)

        with patch.object(fetcher._client, "post", side_effect=_post):
            df = await fetcher.fetch(
                series={
                    "JTU0000000000000000QUL": "jolts_quits_total",
                    "CES3000000001": "ces_manufacturing",
                }
            )

        assert len(df) == 3
        assert set(df.columns) == {
            "date",
            "series_id",
            "series_name",
            "value",
            "period",
        }
        # Sort order: by series_id then date asc
        assert list(df["series_name"].unique()) == [
            "ces_manufacturing",
            "jolts_quits_total",
        ]

    @pytest.mark.asyncio
    async def test_skips_missing_value_rows(
        self,
        fetcher: BLSEmploymentFetcher,
    ) -> None:
        mock_response = _bls_response(
            {
                "JTU0000000000000000QUL": [
                    {"year": "2026", "period": "M03", "value": "3.4"},
                    {"year": "2026", "period": "M02", "value": None},
                    {"year": "2026", "period": "M01", "value": ""},
                ],
            }
        )

        async def _post(*args: Any, **kwargs: Any) -> httpx.Response:
            request = httpx.Request("POST", f"{BLS_API_BASE}/timeseries/data/")
            return httpx.Response(200, request=request, json=mock_response)

        with patch.object(fetcher._client, "post", side_effect=_post):
            df = await fetcher.fetch(series={"JTU0000000000000000QUL": "jolts_quits_total"})

        # Empty + None values dropped → only one row.
        assert len(df) == 1
        assert df.iloc[0]["value"] == pytest.approx(3.4)


class TestFetchErrorPaths:
    @pytest.mark.asyncio
    async def test_http_error_returns_empty_df(
        self,
        fetcher: BLSEmploymentFetcher,
    ) -> None:
        async def _post(*args: Any, **kwargs: Any) -> httpx.Response:
            request = httpx.Request("POST", f"{BLS_API_BASE}/timeseries/data/")
            return httpx.Response(503, request=request, text="Service Unavailable")

        with patch.object(fetcher._client, "post", side_effect=_post):
            df = await fetcher.fetch(series={"X": "x"})

        assert df.empty
        # Empty contract preserved — same columns
        assert list(df.columns) == [
            "date",
            "series_id",
            "series_name",
            "value",
            "period",
        ]

    @pytest.mark.asyncio
    async def test_quota_exceeded_returns_empty_df(
        self,
        fetcher: BLSEmploymentFetcher,
    ) -> None:
        # BLS returns 200 OK with status=REQUEST_NOT_PROCESSED on quota miss.
        mock_response = {
            "status": "REQUEST_NOT_PROCESSED",
            "message": ["Daily threshold reached for unregistered users"],
            "Results": {},
        }

        async def _post(*args: Any, **kwargs: Any) -> httpx.Response:
            request = httpx.Request("POST", f"{BLS_API_BASE}/timeseries/data/")
            return httpx.Response(200, request=request, json=mock_response)

        with patch.object(fetcher._client, "post", side_effect=_post):
            df = await fetcher.fetch(series={"X": "x"})

        assert df.empty

    @pytest.mark.asyncio
    async def test_network_error_returns_empty_df(
        self,
        fetcher: BLSEmploymentFetcher,
    ) -> None:
        async def _raise(*args: Any, **kwargs: Any) -> None:
            raise httpx.ConnectError("network down")

        with patch.object(fetcher._client, "post", side_effect=_raise):
            df = await fetcher.fetch(series={"X": "x"})

        assert df.empty


class TestRegistrationKeyPassed:
    @pytest.mark.asyncio
    async def test_api_key_added_to_payload_when_set(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("BLS_API_KEY", "test-key-1234")
        fetcher = BLSEmploymentFetcher()

        captured: dict[str, Any] = {}

        async def _post(url: str, *args: Any, **kwargs: Any) -> httpx.Response:
            captured["payload"] = kwargs.get("json", {})
            request = httpx.Request("POST", url)
            return httpx.Response(200, request=request, json=_bls_response({}))

        with patch.object(fetcher._client, "post", side_effect=_post):
            await fetcher.fetch(series={"X": "x"})

        assert captured["payload"].get("registrationkey") == "test-key-1234"

    @pytest.mark.asyncio
    async def test_no_registration_key_when_unset(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("BLS_API_KEY", raising=False)
        fetcher = BLSEmploymentFetcher()

        captured: dict[str, Any] = {}

        async def _post(url: str, *args: Any, **kwargs: Any) -> httpx.Response:
            captured["payload"] = kwargs.get("json", {})
            request = httpx.Request("POST", url)
            return httpx.Response(200, request=request, json=_bls_response({}))

        with patch.object(fetcher._client, "post", side_effect=_post):
            await fetcher.fetch(series={"X": "x"})

        assert "registrationkey" not in captured["payload"]
