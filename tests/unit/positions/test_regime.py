"""Tests for the regime tagger."""

from __future__ import annotations

from datetime import UTC, datetime

from sibyl.positions.regime import now_tag, regime_tag


def _et(year: int, month: int, day: int, hour: int, minute: int = 0) -> datetime:
    """Convenience: build a UTC datetime equivalent to (NY-local) y-m-d h:m."""
    from zoneinfo import ZoneInfo

    return datetime(year, month, day, hour, minute, tzinfo=ZoneInfo("America/New_York"))


# ── equities sessions ─────────────────────────────────────────────────


class TestEquitiesSession:
    def test_rth_in_session(self) -> None:
        assert regime_tag(_et(2026, 5, 4, 10, 30), "equities") == "rth:weekday"
        assert regime_tag(_et(2026, 5, 4, 15, 59), "equities") == "rth:weekday"

    def test_premarket(self) -> None:
        assert regime_tag(_et(2026, 5, 4, 7, 0), "equities") == "premarket:weekday"
        assert regime_tag(_et(2026, 5, 4, 9, 29), "equities") == "premarket:weekday"

    def test_afterhours(self) -> None:
        assert regime_tag(_et(2026, 5, 4, 16, 0), "equities") == "afterhours:weekday"
        assert regime_tag(_et(2026, 5, 4, 19, 59), "equities") == "afterhours:weekday"

    def test_closed_overnight(self) -> None:
        assert regime_tag(_et(2026, 5, 4, 2, 0), "equities") == "closed:weekday"
        assert regime_tag(_et(2026, 5, 4, 22, 0), "equities") == "closed:weekday"

    def test_weekend_class(self) -> None:
        # Sunday in NY → weekend
        assert regime_tag(_et(2026, 5, 3, 12, 0), "equities") == "closed:weekend"

    def test_rth_open_boundary(self) -> None:
        # 09:30:00 ET is exactly RTH open.
        assert regime_tag(_et(2026, 5, 4, 9, 30), "equities") == "rth:weekday"

    def test_rth_close_boundary(self) -> None:
        # 16:00:00 ET → afterhours starts.
        assert regime_tag(_et(2026, 5, 4, 16, 0), "equities") == "afterhours:weekday"


# ── crypto sessions ───────────────────────────────────────────────────


class TestCryptoSession:
    def test_asia_band(self) -> None:
        # 2026-05-05 03:00 UTC = 2026-05-04 23:00 ET — Monday, still weekday.
        assert regime_tag(datetime(2026, 5, 5, 3, 0, tzinfo=UTC), "crypto") == "asia:weekday"
        assert regime_tag(datetime(2026, 5, 5, 7, 59, tzinfo=UTC), "crypto") == "asia:weekday"

    def test_europe_band(self) -> None:
        assert regime_tag(datetime(2026, 5, 4, 8, 0, tzinfo=UTC), "crypto") == "europe:weekday"
        assert regime_tag(datetime(2026, 5, 4, 15, 59, tzinfo=UTC), "crypto") == "europe:weekday"

    def test_us_band(self) -> None:
        assert regime_tag(datetime(2026, 5, 4, 16, 0, tzinfo=UTC), "crypto") == "us:weekday"
        assert regime_tag(datetime(2026, 5, 4, 23, 59, tzinfo=UTC), "crypto") == "us:weekday"

    def test_weekend_in_crypto(self) -> None:
        # 2026-05-03 is a Sunday in NY.
        assert regime_tag(datetime(2026, 5, 3, 12, 0, tzinfo=UTC), "crypto") == "europe:weekend"


# ── unknown domains + edge cases ──────────────────────────────────────


class TestUnknownDomain:
    def test_unknown_domain_uses_default_session(self) -> None:
        assert regime_tag(_et(2026, 5, 4, 12, 0), "nfl") == "default:weekday"

    def test_naive_timestamp_treated_as_utc(self) -> None:
        # 12:00 UTC on a Monday = 08:00 ET → equities premarket.
        assert regime_tag(datetime(2026, 5, 4, 12, 0), "equities") == "premarket:weekday"


class TestNowTag:
    def test_returns_string_with_colon(self) -> None:
        tag = now_tag("equities")
        assert ":" in tag
        session, day_class = tag.split(":")
        assert session in {"closed", "premarket", "rth", "afterhours"}
        assert day_class in {"weekday", "weekend"}
