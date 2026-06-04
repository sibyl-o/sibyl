"""Tests for FundamentalFetcher (all API calls mocked)."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from sibyl.domains.equities.data.fundamental_fetcher import FundamentalFetcher


@pytest.fixture
def fetcher() -> FundamentalFetcher:
    return FundamentalFetcher(api_key="test-fmp-key")


# ------------------------------------------------------------------ #
#  Initialization                                                     #
# ------------------------------------------------------------------ #


class TestInit:
    def test_explicit_api_key(self) -> None:
        f = FundamentalFetcher(api_key="my-key")
        assert f._api_key == "my-key"

    @patch.dict("os.environ", {"FMP_API_KEY": "env-fmp-key"})
    def test_env_api_key(self) -> None:
        f = FundamentalFetcher()
        assert f._api_key == "env-fmp-key"

    @patch.dict("os.environ", {}, clear=True)
    def test_no_api_key_raises(self) -> None:
        f = FundamentalFetcher(api_key="")
        with pytest.raises(ValueError, match="FMP_API_KEY"):
            f._require_key()


# ------------------------------------------------------------------ #
#  fetch_ratios                                                       #
# ------------------------------------------------------------------ #


class TestFetchRatios:
    @pytest.mark.asyncio
    async def test_successful_ratios(self, fetcher: FundamentalFetcher) -> None:
        mock_response = MagicMock()
        mock_response.raise_for_status = MagicMock()
        mock_response.json.return_value = [
            {"date": "2025-12-31", "peRatioTTM": 28.5, "pbRatio": 4.2},
        ]
        fetcher._client.get = AsyncMock(return_value=mock_response)

        ratios = await fetcher.fetch_ratios("AAPL")
        assert len(ratios) == 1
        assert ratios[0]["peRatioTTM"] == 28.5

    @pytest.mark.asyncio
    async def test_empty_ratios(self, fetcher: FundamentalFetcher) -> None:
        mock_response = MagicMock()
        mock_response.raise_for_status = MagicMock()
        mock_response.json.return_value = []
        fetcher._client.get = AsyncMock(return_value=mock_response)

        ratios = await fetcher.fetch_ratios("AAPL")
        assert ratios == []

    @pytest.mark.asyncio
    async def test_api_error(self, fetcher: FundamentalFetcher) -> None:
        import httpx

        fetcher._client.get = AsyncMock(
            side_effect=httpx.ConnectError("refused"),
        )
        ratios = await fetcher.fetch_ratios("AAPL")
        assert ratios == []


# ------------------------------------------------------------------ #
#  fetch_income_statement                                             #
# ------------------------------------------------------------------ #


class TestFetchIncomeStatement:
    @pytest.mark.asyncio
    async def test_successful(self, fetcher: FundamentalFetcher) -> None:
        mock_response = MagicMock()
        mock_response.raise_for_status = MagicMock()
        mock_response.json.return_value = [
            {"date": "2025-12-31", "revenue": 400_000_000_000, "netIncome": 100_000_000_000},
        ]
        fetcher._client.get = AsyncMock(return_value=mock_response)

        statements = await fetcher.fetch_income_statement("AAPL")
        assert len(statements) == 1
        assert statements[0]["revenue"] == 400_000_000_000

    @pytest.mark.asyncio
    async def test_quarter_period(self, fetcher: FundamentalFetcher) -> None:
        mock_response = MagicMock()
        mock_response.raise_for_status = MagicMock()
        mock_response.json.return_value = [{"date": "2025-09-30"}]
        fetcher._client.get = AsyncMock(return_value=mock_response)

        statements = await fetcher.fetch_income_statement("AAPL", period="quarter")
        assert len(statements) == 1
        # Verify period param was passed
        call_params = fetcher._client.get.call_args[1].get("params", {})
        assert call_params.get("period") == "quarter"

    @pytest.mark.asyncio
    async def test_non_list_returns_empty(self, fetcher: FundamentalFetcher) -> None:
        mock_response = MagicMock()
        mock_response.raise_for_status = MagicMock()
        mock_response.json.return_value = {"error": "not found"}
        fetcher._client.get = AsyncMock(return_value=mock_response)

        statements = await fetcher.fetch_income_statement("FAKE")
        assert statements == []


# ------------------------------------------------------------------ #
#  fetch_profile                                                      #
# ------------------------------------------------------------------ #


class TestFetchProfile:
    @pytest.mark.asyncio
    async def test_successful_profile(self, fetcher: FundamentalFetcher) -> None:
        mock_response = MagicMock()
        mock_response.raise_for_status = MagicMock()
        mock_response.json.return_value = [
            {
                "symbol": "AAPL",
                "companyName": "Apple Inc.",
                "sector": "Technology",
                "mktCap": 3_000_000_000_000,
            },
        ]
        fetcher._client.get = AsyncMock(return_value=mock_response)

        profile = await fetcher.fetch_profile("AAPL")
        assert profile["symbol"] == "AAPL"
        assert profile["sector"] == "Technology"

    @pytest.mark.asyncio
    async def test_empty_profile(self, fetcher: FundamentalFetcher) -> None:
        mock_response = MagicMock()
        mock_response.raise_for_status = MagicMock()
        mock_response.json.return_value = []
        fetcher._client.get = AsyncMock(return_value=mock_response)

        profile = await fetcher.fetch_profile("NONEXISTENT")
        assert profile == {}

    @pytest.mark.asyncio
    async def test_api_error_returns_empty(self, fetcher: FundamentalFetcher) -> None:
        import httpx

        fetcher._client.get = AsyncMock(
            side_effect=httpx.TimeoutException("timeout"),
        )
        profile = await fetcher.fetch_profile("AAPL")
        assert profile == {}


# ------------------------------------------------------------------ #
#  fetch_earnings_estimates                                           #
# ------------------------------------------------------------------ #


class TestFetchEarningsEstimates:
    @pytest.mark.asyncio
    async def test_successful(self, fetcher: FundamentalFetcher) -> None:
        mock_response = MagicMock()
        mock_response.raise_for_status = MagicMock()
        mock_response.json.return_value = [
            {"date": "2026-03-31", "estimatedEpsAvg": 2.10, "estimatedRevenueAvg": 1.1e11},
        ]
        fetcher._client.get = AsyncMock(return_value=mock_response)

        estimates = await fetcher.fetch_earnings_estimates("AAPL")
        assert len(estimates) == 1

    @pytest.mark.asyncio
    async def test_empty_estimates(self, fetcher: FundamentalFetcher) -> None:
        mock_response = MagicMock()
        mock_response.raise_for_status = MagicMock()
        mock_response.json.return_value = []
        fetcher._client.get = AsyncMock(return_value=mock_response)

        estimates = await fetcher.fetch_earnings_estimates("AAPL")
        assert estimates == []

    @pytest.mark.asyncio
    async def test_non_list_returns_empty(self, fetcher: FundamentalFetcher) -> None:
        mock_response = MagicMock()
        mock_response.raise_for_status = MagicMock()
        mock_response.json.return_value = {"message": "Limit reached"}
        fetcher._client.get = AsyncMock(return_value=mock_response)

        estimates = await fetcher.fetch_earnings_estimates("AAPL")
        assert estimates == []


# ------------------------------------------------------------------ #
#  fetch_balance_sheet                                                #
# ------------------------------------------------------------------ #


class TestFetchBalanceSheet:
    @pytest.mark.asyncio
    async def test_successful(self, fetcher: FundamentalFetcher) -> None:
        mock_response = MagicMock()
        mock_response.raise_for_status = MagicMock()
        mock_response.json.return_value = [
            {"date": "2025-12-31", "totalAssets": 3.5e11},
        ]
        fetcher._client.get = AsyncMock(return_value=mock_response)

        sheets = await fetcher.fetch_balance_sheet("AAPL")
        assert len(sheets) == 1

    @pytest.mark.asyncio
    async def test_api_error(self, fetcher: FundamentalFetcher) -> None:
        import httpx

        fetcher._client.get = AsyncMock(
            side_effect=httpx.ConnectError("refused"),
        )
        sheets = await fetcher.fetch_balance_sheet("AAPL")
        assert sheets == []


# ------------------------------------------------------------------ #
#  fetch_financial_growth                                             #
# ------------------------------------------------------------------ #


class TestFetchFinancialGrowth:
    @pytest.mark.asyncio
    async def test_successful(self, fetcher: FundamentalFetcher) -> None:
        mock_response = MagicMock()
        mock_response.raise_for_status = MagicMock()
        mock_response.json.return_value = [
            {"date": "2025-12-31", "revenueGrowth": 0.08, "epsgrowth": 0.12},
        ]
        fetcher._client.get = AsyncMock(return_value=mock_response)

        growth = await fetcher.fetch_financial_growth("AAPL")
        assert len(growth) == 1
        assert growth[0]["revenueGrowth"] == 0.08
        assert growth[0]["epsgrowth"] == 0.12

    @pytest.mark.asyncio
    async def test_empty_response(self, fetcher: FundamentalFetcher) -> None:
        mock_response = MagicMock()
        mock_response.raise_for_status = MagicMock()
        mock_response.json.return_value = []
        fetcher._client.get = AsyncMock(return_value=mock_response)

        growth = await fetcher.fetch_financial_growth("AAPL")
        assert growth == []

    @pytest.mark.asyncio
    async def test_non_list_returns_empty(self, fetcher: FundamentalFetcher) -> None:
        mock_response = MagicMock()
        mock_response.raise_for_status = MagicMock()
        mock_response.json.return_value = {"error": "not found"}
        fetcher._client.get = AsyncMock(return_value=mock_response)

        growth = await fetcher.fetch_financial_growth("AAPL")
        assert growth == []

    @pytest.mark.asyncio
    async def test_custom_period_and_limit(self, fetcher: FundamentalFetcher) -> None:
        mock_response = MagicMock()
        mock_response.raise_for_status = MagicMock()
        mock_response.json.return_value = [{"date": "2025-12-31"}]
        fetcher._client.get = AsyncMock(return_value=mock_response)

        await fetcher.fetch_financial_growth("AAPL", period="annual", limit=3)
        call_params = fetcher._client.get.call_args[1].get("params", {})
        assert call_params.get("period") == "annual"
        assert call_params.get("limit") == "3"

    @pytest.mark.asyncio
    async def test_api_error(self, fetcher: FundamentalFetcher) -> None:
        import httpx

        fetcher._client.get = AsyncMock(
            side_effect=httpx.ConnectError("refused"),
        )
        growth = await fetcher.fetch_financial_growth("AAPL")
        assert growth == []


# ------------------------------------------------------------------ #
#  Financial Scores                                                    #
# ------------------------------------------------------------------ #


class TestFetchFinancialScore:
    @pytest.mark.asyncio
    async def test_parses_scores(self, fetcher: FundamentalFetcher) -> None:
        mock_resp = MagicMock()
        mock_resp.json.return_value = [
            {
                "altmanZScore": 3.5,
                "piotroskiScore": 7,
                "interestCoverage": 12.3,
                "otherField": "ignored",
            }
        ]
        mock_resp.raise_for_status = MagicMock()
        fetcher._client.get = AsyncMock(return_value=mock_resp)

        result = await fetcher.fetch_financial_score("AAPL")
        assert result["altmanZScore"] == 3.5
        assert result["piotroskiScore"] == 7.0
        assert result["interestCoverage"] == 12.3
        assert "otherField" not in result
        # Lock the corrected /stable endpoint — /score 404s and silently
        # zeroed the quality gate (2026-06-04 fix).
        endpoint = fetcher._client.get.call_args.args[0]
        assert endpoint == "/financial-scores"

    @pytest.mark.asyncio
    async def test_http_error_does_not_log_apikey(self, fetcher, caplog) -> None:
        # The key rides in the request URL (?apikey=...). On HTTP errors we must
        # log the status, never the raw exception (whose str() embeds the URL).
        import logging

        import httpx

        req = httpx.Request("GET", "https://fmp/financial-scores?apikey=SECRETKEY&symbol=AAPL")
        resp = httpx.Response(404, request=req)
        fetcher._client.get = AsyncMock(
            side_effect=httpx.HTTPStatusError("404", request=req, response=resp),
        )
        with caplog.at_level(logging.WARNING):
            result = await fetcher.fetch_financial_score("AAPL")
        assert result == {}
        assert "SECRETKEY" not in caplog.text

    @pytest.mark.asyncio
    async def test_empty_response(self, fetcher: FundamentalFetcher) -> None:
        mock_resp = MagicMock()
        mock_resp.json.return_value = []
        mock_resp.raise_for_status = MagicMock()
        fetcher._client.get = AsyncMock(return_value=mock_resp)

        result = await fetcher.fetch_financial_score("AAPL")
        assert result == {}

    @pytest.mark.asyncio
    async def test_api_error(self, fetcher: FundamentalFetcher) -> None:
        import httpx

        fetcher._client.get = AsyncMock(
            side_effect=httpx.ConnectError("refused"),
        )
        result = await fetcher.fetch_financial_score("AAPL")
        assert result == {}
