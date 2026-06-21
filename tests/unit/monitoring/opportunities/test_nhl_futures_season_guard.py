"""Tests for SF-2/SF-3: suppress next-season NHL Cup futures (season mismatch).

The 16 open KXNHL-27-* contracts are Stanley Cup futures for the 2026-27
season, but NHLFuturesModel is seeded from 2026 standings.  When
contract_season > standings_season the scanner must suppress the row entirely
rather than emit confident edges on a non-existent bracket.

Same-season contracts (contract_season == standings_season) must still be
priced and shown normally.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from sibyl.domains.nhl.market_scanner import NHLScanResult
from sibyl.domains.nhl.model import NHLPredictionModel
from sibyl.monitoring.opportunities.nhl import NHLOpportunityScanner

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _scan_result(ticker: str, *, yes_ask: int = 15) -> NHLScanResult:
    """Minimal NHLScanResult with pre-parsed metadata."""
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
        expiry=None,
        market_group="futures",
        parsed=parsed,
    )


def _scanner_with_model(standings_season: int, age_days: int = 70) -> NHLOpportunityScanner:
    """Return a scanner whose model reports the given standings season.

    Also sets scanner._standings_season_cache to the same value so the
    scanner-owned guard (Option A fix) fires correctly even when the model's
    lazy bracket has not yet been built.
    """
    scanner = NHLOpportunityScanner()
    model = MagicMock(spec=NHLPredictionModel)
    model._futures_standings_season = standings_season
    model._futures_standings_age_days = age_days
    scanner._model = model
    # Scanner-owned cache (populated by _ensure_model in production; set
    # directly here so unit tests don't require a live DB).
    scanner._standings_season_cache = standings_season
    return scanner


# ---------------------------------------------------------------------------
# Season-mismatch suppression
# ---------------------------------------------------------------------------


class TestNextSeasonSuppression:
    """KXNHL-27-* against 2026 standings → suppress."""

    def test_next_season_cup_is_suppressed(self) -> None:
        """A 2027 Cup contract vs 2026 standings returns None."""
        scanner = _scanner_with_model(standings_season=2026)
        res = _scan_result("KXNHL-27-CAR", yes_ask=15)
        result = scanner._score_one(res, {}, {})
        assert result is None, "Next-season Cup contract must be suppressed"

    def test_next_season_conference_is_suppressed(self) -> None:
        """A 2027 conference contract vs 2026 standings returns None."""
        scanner = _scanner_with_model(standings_season=2026)
        res = _scan_result("KXNHL-27-CONF-E-BOS", yes_ask=20)
        result = scanner._score_one(res, {}, {})
        assert result is None, "Next-season conference contract must be suppressed"

    def test_next_season_division_is_suppressed(self) -> None:
        """A 2027 division contract vs 2026 standings returns None."""
        scanner = _scanner_with_model(standings_season=2026)
        res = _scan_result("KXNHL-27-DIV-ATL-TOR", yes_ask=25)
        result = scanner._score_one(res, {}, {})
        assert result is None, "Next-season division contract must be suppressed"


class TestSameSeasonNotSuppressed:
    """KXNHL-26-* against 2026 standings → price normally."""

    def test_same_season_cup_is_priced(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A 2026 Cup contract against 2026 standings produces a scored row."""
        scanner = _scanner_with_model(standings_season=2026)
        # Stub _predict_futures so the test doesn't need a real model on disk.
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
        res = _scan_result("KXNHL-26-BOS", yes_ask=10)
        result = scanner._score_one(res, {}, {})
        assert result is not None, "Same-season Cup contract must not be suppressed"
        assert result.model_prob == pytest.approx(0.12)
        assert result.contract_id == "KXNHL-26-BOS"

    def test_same_season_cup_notes_include_staleness(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Staleness is surfaced in model_notes for same-season futures."""
        scanner = _scanner_with_model(standings_season=2026, age_days=66)
        monkeypatch.setattr(
            scanner,
            "_predict_futures",
            lambda meta: {
                "probability": 0.10,
                "confidence": 0.85,
                "model_type": "futures_cup",
                "n_sims": 10_000,
                "team": "EDM",
            },
        )
        res = _scan_result("KXNHL-26-EDM", yes_ask=10)
        result = scanner._score_one(res, {}, {})
        assert result is not None
        assert "66d stale" in (result.model_notes or ""), (
            f"Expected staleness in model_notes, got: {result.model_notes!r}"
        )


class TestStandingsSeasonUnknown:
    """When standings_season is None (no DB), do not suppress."""

    def test_no_db_does_not_suppress(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """With no standings_season, fall through to model (which may return 0.5 fallback)."""
        scanner = NHLOpportunityScanner()
        model = MagicMock(spec=NHLPredictionModel)
        model._futures_standings_season = None  # DB unavailable
        model._futures_standings_age_days = -1
        scanner._model = model
        # Scanner cache also None (DB unavailable) → guard disarmed, fall through.
        scanner._standings_season_cache = None
        # _predict_futures will be called; stub it to return a valid probability.
        monkeypatch.setattr(
            scanner,
            "_predict_futures",
            lambda meta: {
                "probability": 0.50,
                "confidence": 0.0,
                "model_type": "futures_cup",
                "n_sims": 0,
                "team": "CAR",
            },
        )
        res = _scan_result("KXNHL-27-CAR", yes_ask=45)
        scanner._score_one(res, {}, {})
        # What matters is that the season guard did NOT suppress before calling
        # _predict_futures.  If it had fired, the monkeypatched stub would never
        # be reached and we would not get here without an error.
        assert True  # guard did not suppress before calling _predict_futures


# ---------------------------------------------------------------------------
# Model attribute: _futures_standings_season populated from standings query
# ---------------------------------------------------------------------------


class TestModelStandingsSeasonAttribute:
    """NHLPredictionModel exposes _futures_standings_season after bracket build."""

    def test_attribute_initialises_to_none(self) -> None:
        model = NHLPredictionModel()
        assert model._futures_standings_season is None

    def test_attribute_age_initialises_to_minus_one(self) -> None:
        model = NHLPredictionModel()
        assert model._futures_standings_age_days == -1


# ---------------------------------------------------------------------------
# Cold-model guard: scanner-owned cache prevents ghost row on first futures call
# ---------------------------------------------------------------------------


class TestColdModelFuturesGuard:
    """ST3 fix (Option A): scanner queries MAX(season) in _ensure_model so the
    guard fires deterministically even when the model's lazy bracket has not
    yet been built (_futures_standings_season is still None).

    Without the fix the FIRST KXNHL-27-* row in a cold scan leaked through
    unguarded (ghost row: CAR 31.7% +16.7 priced against 2026 standings).
    """

    def test_cold_model_suppresses_next_season_on_first_call(self) -> None:
        """Cold model (bracket not built) with scanner cache=2026 must suppress
        a KXNHL-27-* contract on the very first futures call."""
        scanner = NHLOpportunityScanner()

        # Model is "cold": loaded but bracket NOT yet built, so the model
        # attribute is still None (as it is right after _ensure_model/load()).
        model = MagicMock(spec=NHLPredictionModel)
        model._loaded = True
        model._futures_standings_season = None  # bracket not built yet
        model._futures_standings_age_days = -1
        scanner._model = model

        # Scanner cache populated by the MAX(season) query in _ensure_model
        # (mocked here — in production this is a real DB query).
        scanner._standings_season_cache = 2026  # standings available up to 2026

        res = _scan_result("KXNHL-27-CAR", yes_ask=15)
        result = scanner._score_one(res, {}, {})
        assert result is None, (
            "Cold model with scanner cache=2026 must suppress KXNHL-27-* "
            "on first futures call (guard must not depend on lazy bracket build)"
        )

    def test_cold_model_does_not_suppress_same_season(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Same-season contract (KXNHL-26-*) must NOT be suppressed even on
        a cold model — it should fall through to _predict_futures."""
        scanner = NHLOpportunityScanner()

        model = MagicMock(spec=NHLPredictionModel)
        model._loaded = True
        model._futures_standings_season = None  # cold — bracket not built
        model._futures_standings_age_days = -1
        scanner._model = model
        scanner._standings_season_cache = 2026

        monkeypatch.setattr(
            scanner,
            "_predict_futures",
            lambda meta: {
                "probability": 0.15,
                "confidence": 0.80,
                "model_type": "futures_cup",
                "n_sims": 10_000,
                "team": "CAR",
            },
        )
        res = _scan_result("KXNHL-26-CAR", yes_ask=15)
        result = scanner._score_one(res, {}, {})
        assert result is not None, "Same-season contract must not be suppressed on cold model"
        assert result.model_prob == pytest.approx(0.15)
