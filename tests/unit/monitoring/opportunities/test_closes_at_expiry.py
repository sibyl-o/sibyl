"""Tests for ST4: Kalshi expiration_time wired into closes_at (nhl/mlb/nfl).

Verifies that:
- A market with a parseable ``expiration_time`` produces an opportunity whose
  ``closes_at`` is a timezone-aware datetime matching the expiry.
- A market with a missing / None / unparseable ``expiration_time`` produces
  ``closes_at=None`` without raising.
"""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest

from sibyl.domains.nhl.market_scanner import NHLScanResult
from sibyl.domains.nhl.model import NHLPredictionModel
from sibyl.monitoring.opportunities.mlb import MLBOpportunityScanner
from sibyl.monitoring.opportunities.nfl import NFLOpportunityScanner
from sibyl.monitoring.opportunities.nhl import NHLOpportunityScanner

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_EXPIRY_ISO = "2027-06-30T00:00:00Z"
_EXPIRY_DT = datetime(2027, 6, 30, 0, 0, 0, tzinfo=UTC)


def _nhl_scan_result(
    ticker: str,
    *,
    yes_ask: int = 15,
    expiry: str | None = _EXPIRY_ISO,
) -> NHLScanResult:
    from sibyl.domains.nhl.parser import NHLContractParser

    parser = NHLContractParser()
    parsed = parser.parse(ticker) if parser.can_handle(ticker) else None
    return NHLScanResult(
        ticker=ticker,
        event_ticker=ticker.rsplit("-", 1)[0],
        title=ticker,
        status="open",
        market_type="binary",
        yes_bid=max(0, yes_ask - 1),
        yes_ask=yes_ask,
        last_price=yes_ask,
        volume=100,
        open_interest=500,
        expiry=expiry,
        market_group="futures",
        parsed=parsed,
    )


def _nhl_scanner_with_predict(probability: float = 0.12) -> NHLOpportunityScanner:
    """Return a scanner that will produce a real scored row (same-season)."""
    scanner = NHLOpportunityScanner()
    model = MagicMock(spec=NHLPredictionModel)
    model._futures_standings_season = 2026
    model._futures_standings_age_days = 66
    scanner._model = model
    scanner._standings_season_cache = 2026
    return scanner


def _mlb_market(
    ticker: str,
    *,
    yes_ask: int = 15,
    expiration_time: str | None = _EXPIRY_ISO,
) -> dict:
    # The venue's shape: prices only as *_dollars, counts only as *_fp (#2473).
    m: dict = {
        "ticker": ticker,
        "yes_ask_dollars": f"{yes_ask / 100:.4f}",
        "yes_bid_dollars": f"{max(0, yes_ask - 1) / 100:.4f}",
        "last_price_dollars": f"{yes_ask / 100:.4f}",
        "volume_fp": "50.00",
        "open_interest_fp": "500.00",
    }
    if expiration_time is not None:
        m["expiration_time"] = expiration_time
    return m


def _nfl_market(
    ticker: str,
    *,
    yes_ask: int = 15,
    expiration_time: str | None = _EXPIRY_ISO,
) -> dict:
    # The venue's shape: prices only as *_dollars, counts only as *_fp (#2473).
    m: dict = {
        "ticker": ticker,
        "yes_ask_dollars": f"{yes_ask / 100:.4f}",
        "yes_bid_dollars": f"{max(0, yes_ask - 1) / 100:.4f}",
        "last_price_dollars": f"{yes_ask / 100:.4f}",
        "volume_fp": "50.00",
        "open_interest_fp": "500.00",
    }
    if expiration_time is not None:
        m["expiration_time"] = expiration_time
    return m


# ---------------------------------------------------------------------------
# NHL
# ---------------------------------------------------------------------------


class TestNHLClosesAt:
    def test_parseable_expiry_sets_closes_at(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A same-season Cup contract with a parseable expiry produces closes_at."""
        scanner = _nhl_scanner_with_predict()
        monkeypatch.setattr(
            scanner,
            "_predict_futures",
            lambda meta: {
                "probability": 0.12,
                "confidence": 0.85,
                "model_type": "futures_cup",
                "n_sims": 10_000,
                "team": "BOS",
            },
        )
        res = _nhl_scan_result("KXNHL-26-BOS", yes_ask=10, expiry=_EXPIRY_ISO)
        result = scanner._score_one(res, {}, {})
        assert result is not None
        assert result.closes_at == _EXPIRY_DT
        assert result.closes_at.tzinfo is not None

    def test_none_expiry_gives_closes_at_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        scanner = _nhl_scanner_with_predict()
        monkeypatch.setattr(
            scanner,
            "_predict_futures",
            lambda meta: {
                "probability": 0.12,
                "confidence": 0.85,
                "model_type": "futures_cup",
                "n_sims": 10_000,
                "team": "EDM",
            },
        )
        res = _nhl_scan_result("KXNHL-26-EDM", yes_ask=10, expiry=None)
        result = scanner._score_one(res, {}, {})
        assert result is not None
        assert result.closes_at is None

    def test_unparseable_expiry_gives_closes_at_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        scanner = _nhl_scanner_with_predict()
        monkeypatch.setattr(
            scanner,
            "_predict_futures",
            lambda meta: {
                "probability": 0.12,
                "confidence": 0.85,
                "model_type": "futures_cup",
                "n_sims": 10_000,
                "team": "CAR",
            },
        )
        res = _nhl_scan_result("KXNHL-26-CAR", yes_ask=10, expiry="not-a-date")
        result = scanner._score_one(res, {}, {})
        assert result is not None
        assert result.closes_at is None

    def test_parse_expiry_helper_directly(self) -> None:
        """Unit-test the helper in isolation."""
        assert NHLOpportunityScanner._parse_expiry(_EXPIRY_ISO) == _EXPIRY_DT
        assert NHLOpportunityScanner._parse_expiry(None) is None
        assert NHLOpportunityScanner._parse_expiry("garbage") is None
        assert NHLOpportunityScanner._parse_expiry("") is None
        # Naive ISO string (no Z) also accepted, coerced to UTC-aware.
        naive_iso = "2027-06-30T00:00:00"
        result = NHLOpportunityScanner._parse_expiry(naive_iso)
        assert result is not None
        assert result.tzinfo is not None


# ---------------------------------------------------------------------------
# MLB
# ---------------------------------------------------------------------------


class TestMLBClosesAt:
    def test_parseable_expiry_sets_closes_at(self) -> None:
        """A futures contract with expiration_time in the market dict → closes_at."""
        scanner = MLBOpportunityScanner()
        market = _mlb_market("KXMLB-26-TEX", yes_ask=2, expiration_time=_EXPIRY_ISO)
        result = scanner._score_one(market, {}, {})
        assert result is not None
        assert result.closes_at == _EXPIRY_DT
        assert result.closes_at.tzinfo is not None

    def test_missing_expiry_gives_closes_at_none(self) -> None:
        scanner = MLBOpportunityScanner()
        # Omit expiration_time key entirely
        market = _mlb_market("KXMLB-26-NYY", yes_ask=2, expiration_time=None)
        market.pop("expiration_time", None)
        result = scanner._score_one(market, {}, {})
        assert result is not None
        assert result.closes_at is None

    def test_unparseable_expiry_gives_closes_at_none(self) -> None:
        scanner = MLBOpportunityScanner()
        market = _mlb_market("KXMLB-26-BOS", yes_ask=2, expiration_time="bad-date")
        result = scanner._score_one(market, {}, {})
        assert result is not None
        assert result.closes_at is None

    def test_parse_expiry_helper_directly(self) -> None:
        assert MLBOpportunityScanner._parse_expiry(_EXPIRY_ISO) == _EXPIRY_DT
        assert MLBOpportunityScanner._parse_expiry(None) is None
        assert MLBOpportunityScanner._parse_expiry("not-a-date") is None


# ---------------------------------------------------------------------------
# NFL
# ---------------------------------------------------------------------------


class TestNFLClosesAt:
    """NFL uses KXSB-{YY}-{TEAM} for Super Bowl futures — a ticker the parser
    recognises and that produces a non-zero probability path through _score_one."""

    def test_parseable_expiry_sets_closes_at(self) -> None:
        """A Super Bowl futures market with expiration_time → closes_at."""
        scanner = NFLOpportunityScanner()
        mock_model = MagicMock()
        mock_model.predict_full.return_value = {
            "probability": 0.55,
            "confidence": 0.7,
            "model_type": "nfl_v4",
        }
        scanner._model = mock_model
        market = _nfl_market("KXSB-26-KC", yes_ask=40, expiration_time=_EXPIRY_ISO)
        result = scanner._score_one(market, {})
        assert result is not None
        assert result.closes_at == _EXPIRY_DT
        assert result.closes_at.tzinfo is not None

    def test_missing_expiry_gives_closes_at_none(self) -> None:
        scanner = NFLOpportunityScanner()
        mock_model = MagicMock()
        mock_model.predict_full.return_value = {
            "probability": 0.55,
            "confidence": 0.7,
            "model_type": "nfl_v4",
        }
        scanner._model = mock_model
        market = _nfl_market("KXSB-26-PHI", yes_ask=40, expiration_time=None)
        market.pop("expiration_time", None)
        result = scanner._score_one(market, {})
        assert result is not None
        assert result.closes_at is None

    def test_unparseable_expiry_gives_closes_at_none(self) -> None:
        scanner = NFLOpportunityScanner()
        mock_model = MagicMock()
        mock_model.predict_full.return_value = {
            "probability": 0.55,
            "confidence": 0.7,
            "model_type": "nfl_v4",
        }
        scanner._model = mock_model
        market = _nfl_market("KXSB-26-DAL", yes_ask=40, expiration_time="???")
        result = scanner._score_one(market, {})
        assert result is not None
        assert result.closes_at is None

    def test_parse_expiry_helper_directly(self) -> None:
        assert NFLOpportunityScanner._parse_expiry(_EXPIRY_ISO) == _EXPIRY_DT
        assert NFLOpportunityScanner._parse_expiry(None) is None
        assert NFLOpportunityScanner._parse_expiry("junk") is None
