"""Tests for UnusualWhalesClient."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from sibyl.domains.equities.data.uw_client import UnusualWhalesClient


def _mock_response(status_code=200, json_data=None):
    """Create a mock httpx.Response with synchronous .json()."""
    resp = MagicMock(spec=httpx.Response)
    resp.status_code = status_code
    resp.json.return_value = json_data or {}
    resp.text = ""
    resp.raise_for_status = MagicMock()
    if status_code >= 400:
        resp.raise_for_status.side_effect = httpx.HTTPStatusError(
            str(status_code),
            request=httpx.Request("GET", "https://test.api/test"),
            response=resp,
        )
    return resp


@pytest.fixture
def client():
    return UnusualWhalesClient(api_key="test-key-123", base_url="https://test.api")


@pytest.fixture
def client_no_key(monkeypatch):
    # Clear env var so the constructor's `api_key or os.environ.get(...)`
    # fallback genuinely sees no key. Without this, a developer .env with
    # UNUSUAL_WHALES_API_KEY set leaks into the test and the assertions
    # ('no key set' state) all flip false.
    monkeypatch.delenv("UNUSUAL_WHALES_API_KEY", raising=False)
    return UnusualWhalesClient(api_key="", base_url="https://test.api")


# ------------------------------------------------------------------ #
#  Construction & Auth                                                 #
# ------------------------------------------------------------------ #


class TestConstruction:
    def test_has_key_with_key(self, client):
        assert client.has_key is True

    def test_has_key_without_key(self, client_no_key):
        assert client_no_key.has_key is False

    def test_require_key_raises_without_key(self, client_no_key):
        with pytest.raises(ValueError, match="UNUSUAL_WHALES_API_KEY"):
            client_no_key.require_key()

    def test_require_key_passes_with_key(self, client):
        client.require_key()  # should not raise

    def test_auth_header_set(self, client):
        assert client._client.headers["Authorization"] == "Bearer test-key-123"

    def test_no_auth_header_without_key(self, client_no_key):
        assert "Authorization" not in client_no_key._client.headers

    def test_env_var_fallback(self):
        with patch.dict("os.environ", {"UNUSUAL_WHALES_API_KEY": "from-env"}):
            c = UnusualWhalesClient()
            assert c.has_key is True
            assert c._api_key == "from-env"

    def test_explicit_key_overrides_env(self):
        with patch.dict("os.environ", {"UNUSUAL_WHALES_API_KEY": "from-env"}):
            c = UnusualWhalesClient(api_key="explicit")
            assert c._api_key == "explicit"

    def test_custom_base_url(self):
        c = UnusualWhalesClient(api_key="k", base_url="https://custom.api/v2/")
        assert c._base_url == "https://custom.api/v2"  # trailing slash stripped


# ------------------------------------------------------------------ #
#  GET requests                                                        #
# ------------------------------------------------------------------ #


class TestGet:
    @pytest.mark.asyncio
    async def test_successful_get(self, client):
        mock_resp = _mock_response(200, {"data": [{"ticker": "AAPL"}]})

        client._client.get = AsyncMock(return_value=mock_resp)
        client._limiter.acquire = AsyncMock()
        client._limiter.handle_response = AsyncMock(return_value=False)

        result = await client.get("/darkpool/AAPL")
        assert result == {"data": [{"ticker": "AAPL"}]}

    @pytest.mark.asyncio
    async def test_get_with_params(self, client):
        mock_resp = _mock_response(200, {"ok": True})

        client._client.get = AsyncMock(return_value=mock_resp)
        client._limiter.acquire = AsyncMock()
        client._limiter.handle_response = AsyncMock(return_value=False)

        await client.get("/stock/AAPL/flow", params={"limit": "100"})
        client._client.get.assert_called_once_with("/stock/AAPL/flow", params={"limit": "100"})

    @pytest.mark.asyncio
    async def test_get_returns_empty_without_key(self, client_no_key):
        result = await client_no_key.get("/darkpool/AAPL")
        assert result == {}

    @pytest.mark.asyncio
    async def test_get_returns_empty_on_http_error(self, client):
        resp = httpx.Response(
            status_code=403,
            request=httpx.Request("GET", "https://test.api/darkpool/AAPL"),
            text="Forbidden",
        )
        client._client.get = AsyncMock(
            side_effect=httpx.HTTPStatusError("403", request=resp.request, response=resp)
        )
        client._limiter.acquire = AsyncMock()

        result = await client.get("/darkpool/AAPL")
        assert result == {}

    @pytest.mark.asyncio
    async def test_get_returns_empty_on_timeout(self, client):
        client._client.get = AsyncMock(side_effect=httpx.TimeoutException("timed out"))
        client._limiter.acquire = AsyncMock()

        result = await client.get("/darkpool/AAPL")
        assert result == {}

    @pytest.mark.asyncio
    async def test_get_returns_empty_on_connect_error(self, client):
        client._client.get = AsyncMock(side_effect=httpx.ConnectError("connection refused"))
        client._limiter.acquire = AsyncMock()

        result = await client.get("/darkpool/AAPL")
        assert result == {}

    @pytest.mark.asyncio
    async def test_get_retries_on_429(self, client):
        mock_resp_ok = _mock_response(200, {"data": []})

        call_count = 0

        async def mock_get(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            return mock_resp_ok

        client._client.get = mock_get
        client._limiter.acquire = AsyncMock()
        # First call returns True (429), second returns False (ok)
        client._limiter.handle_response = AsyncMock(side_effect=[True, False])

        result = await client.get("/darkpool/AAPL")
        assert result == {"data": []}
        assert call_count == 2  # retried once

    @pytest.mark.asyncio
    async def test_get_retries_on_network_error_then_succeeds(self, client):
        mock_resp = _mock_response(200, {"data": "ok"})

        client._client.get = AsyncMock(side_effect=[httpx.ConnectError("fail"), mock_resp])
        client._limiter.acquire = AsyncMock()
        client._limiter.handle_response = AsyncMock(return_value=False)

        result = await client.get("/test")
        assert result == {"data": "ok"}

    @pytest.mark.asyncio
    async def test_get_returns_empty_after_max_retries(self, client):
        client._client.get = AsyncMock(side_effect=httpx.ConnectError("persistent failure"))
        client._limiter.acquire = AsyncMock()

        result = await client.get("/test")
        assert result == {}
        # 1 initial + 2 retries = 3 calls
        assert client._client.get.call_count == 3

    @pytest.mark.asyncio
    async def test_path_normalization(self, client):
        mock_resp = _mock_response(200, {})

        client._client.get = AsyncMock(return_value=mock_resp)
        client._limiter.acquire = AsyncMock()
        client._limiter.handle_response = AsyncMock(return_value=False)

        # Path without leading slash
        await client.get("darkpool/AAPL")
        client._client.get.assert_called_with("/darkpool/AAPL", params=None)


# ------------------------------------------------------------------ #
#  Close                                                               #
# ------------------------------------------------------------------ #


class TestClose:
    @pytest.mark.asyncio
    async def test_close(self, client):
        client._client.aclose = AsyncMock()
        await client.close()
        client._client.aclose.assert_called_once()
