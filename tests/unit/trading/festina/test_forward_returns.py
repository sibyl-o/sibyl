"""Unit tests for forward_returns helper."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pandas as pd
import pytest

from sibyl.trading.festina.forward_returns import excess_forward_return

# Anchor: 2026-01-15 21:30 UTC = 16:30 ET (after market close on a Thursday).
# Post-close → `_normalize` keeps the same trading day → 2026-01-15 UTC midnight.
# Use this rather than 00:00 UTC so the forward-return windows align with
# bars dated 2026-01-15+ in the synthetic price stores.
UTC_MIDNIGHT = datetime(2026, 1, 15, 21, 30, 0, tzinfo=UTC)


class _FakeStore:
    """Minimal price store satisfying the _PriceStore protocol."""

    def __init__(self, price_frames: dict[str, pd.DataFrame]) -> None:
        self._frames = price_frames

    def load_prices(self, ticker: str):
        return self._frames.get(ticker)


def _daily_df(start: datetime, closes: list[float]) -> pd.DataFrame:
    """Consecutive daily bars starting at `start`."""
    dates = [start + timedelta(days=i) for i in range(len(closes))]
    return pd.DataFrame({"date": dates, "close": closes})


class TestHappyPath:
    def test_stock_up_benchmark_flat(self):
        # Stock +10% over 5 days, SPY flat → excess = +10%
        stock = _daily_df(UTC_MIDNIGHT, [100.0] * 5 + [110.0] * 5)
        bench = _daily_df(UTC_MIDNIGHT, [400.0] * 10)
        store = _FakeStore({"AAPL": stock, "SPY": bench})

        r = excess_forward_return(store, "AAPL", "SPY", UTC_MIDNIGHT, horizon_days=5)
        assert r == pytest.approx(0.10, abs=1e-6)

    def test_stock_down_benchmark_up(self):
        # Stock -10%, SPY +5% → excess = -15%
        stock = _daily_df(UTC_MIDNIGHT, [100.0] * 5 + [90.0] * 5)
        bench = _daily_df(UTC_MIDNIGHT, [100.0] * 5 + [105.0] * 5)
        store = _FakeStore({"AAPL": stock, "SPY": bench})
        r = excess_forward_return(store, "AAPL", "SPY", UTC_MIDNIGHT, horizon_days=5)
        assert r == pytest.approx(-0.15, abs=1e-6)


class TestTradingDaySnap:
    def test_target_date_missing_snaps_to_next_bar(self):
        # Observation on a Sunday → should snap to Monday.
        sunday = datetime(2026, 1, 11, 12, 30, 0, tzinfo=UTC)  # intraday
        # Build prices only for Mondays (simulate weekday-only data):
        dates = [datetime(2026, 1, 12, tzinfo=UTC), datetime(2026, 1, 19, tzinfo=UTC)]
        stock = pd.DataFrame({"date": dates, "close": [100.0, 110.0]})
        bench = pd.DataFrame({"date": dates, "close": [400.0, 400.0]})
        store = _FakeStore({"AAPL": stock, "SPY": bench})

        r = excess_forward_return(store, "AAPL", "SPY", sunday, horizon_days=7)
        # Sun+0→Mon 1/12, Sun+7=next Sun → Mon 1/19. Stock +10%, SPY 0% → +10%
        assert r == pytest.approx(0.10, abs=1e-6)


class TestMissingData:
    def test_t_plus_h_past_end_returns_none(self):
        # Ticker has only 3 days; horizon 90 lands past the last bar.
        stock = _daily_df(UTC_MIDNIGHT, [100.0, 101.0, 102.0])
        bench = _daily_df(UTC_MIDNIGHT, [400.0, 401.0, 402.0])
        store = _FakeStore({"AAPL": stock, "SPY": bench})
        assert excess_forward_return(store, "AAPL", "SPY", UTC_MIDNIGHT, 90) is None

    def test_ticker_delisted_mid_horizon_returns_none(self):
        # 30-day horizon but stock's last bar is day 10 → should skip.
        stock = _daily_df(UTC_MIDNIGHT, [100.0] * 10)
        bench = _daily_df(UTC_MIDNIGHT, [400.0] * 40)
        store = _FakeStore({"AAPL": stock, "SPY": bench})
        assert excess_forward_return(store, "AAPL", "SPY", UTC_MIDNIGHT, 30) is None

    def test_missing_ticker_returns_none(self):
        bench = _daily_df(UTC_MIDNIGHT, [400.0] * 10)
        store = _FakeStore({"SPY": bench})  # no AAPL
        assert excess_forward_return(store, "AAPL", "SPY", UTC_MIDNIGHT, 5) is None

    def test_missing_benchmark_returns_none(self):
        stock = _daily_df(UTC_MIDNIGHT, [100.0] * 10)
        store = _FakeStore({"AAPL": stock})  # no SPY
        assert excess_forward_return(store, "AAPL", "SPY", UTC_MIDNIGHT, 5) is None

    def test_empty_dataframe_returns_none(self):
        empty = pd.DataFrame({"date": [], "close": []})
        store = _FakeStore({"AAPL": empty, "SPY": empty})
        assert excess_forward_return(store, "AAPL", "SPY", UTC_MIDNIGHT, 5) is None


class TestSlippageCap:
    def test_slippage_over_cap_returns_none(self):
        # Stock halted for 10 days mid-window; default slippage cap is 5.
        dates = [UTC_MIDNIGHT, UTC_MIDNIGHT + timedelta(days=15)]
        stock = pd.DataFrame({"date": dates, "close": [100.0, 110.0]})
        bench = _daily_df(UTC_MIDNIGHT, [400.0] * 20)
        store = _FakeStore({"AAPL": stock, "SPY": bench})

        # Observation at T. T+0 works (stock has bar). T+5 needs a bar at
        # day 5-10 — stock has none until day 15. max_slippage=5 → None.
        r = excess_forward_return(store, "AAPL", "SPY", UTC_MIDNIGHT, 5)
        assert r is None

    def test_slippage_within_cap_succeeds(self):
        # Stock bar 3 days after target is fine at default cap 5.
        t = UTC_MIDNIGHT
        stock = pd.DataFrame({"date": [t, t + timedelta(days=8)], "close": [100.0, 110.0]})
        bench = _daily_df(t, [400.0] * 10)
        store = _FakeStore({"AAPL": stock, "SPY": bench})
        # T+5 + up-to-5-day-slippage can land on T+8. Stock +10%, bench ~flat.
        r = excess_forward_return(store, "AAPL", "SPY", t, 5)
        assert r is not None
        assert r > 0.08  # approximately +10% with some bench drift


class TestValidation:
    def test_naive_datetime_rejected(self):
        store = _FakeStore({})
        with pytest.raises(ValueError, match="timezone-aware"):
            excess_forward_return(
                store,
                "AAPL",
                "SPY",
                datetime(2026, 1, 15),  # naive
                5,
            )

    def test_nonpositive_horizon_rejected(self):
        store = _FakeStore({})
        with pytest.raises(ValueError, match="horizon_days"):
            excess_forward_return(store, "AAPL", "SPY", UTC_MIDNIGHT, 0)

    def test_negative_slippage_rejected(self):
        store = _FakeStore({})
        with pytest.raises(ValueError, match="max_slippage_days"):
            excess_forward_return(store, "AAPL", "SPY", UTC_MIDNIGHT, 5, max_slippage_days=-1)


class TestMarketCloseAnchor:
    """P5: observed_at anchors to the most recent completed market close.

    Without this, intraday observations would pick up the *future* close
    of the same calendar day as T+0 — silently inflating IC IR estimates
    in production despite green tests in dev.
    """

    def test_intraday_observation_anchors_to_prior_close(self):
        from sibyl.trading.festina.forward_returns import _normalize

        # Tue 09:25 ET = 14:25 UTC on a trading day → anchor = Mon close.
        observed = datetime(2026, 1, 13, 14, 25, 0, tzinfo=UTC)  # Tue 09:25 ET
        anchored = _normalize(observed)
        # Mon 2026-01-12 UTC midnight (the close-key for Mon's bar).
        assert anchored == datetime(2026, 1, 12, 0, 0, 0, tzinfo=UTC)

    def test_post_close_observation_keeps_same_day(self):
        from sibyl.trading.festina.forward_returns import _normalize

        # Tue 17:00 ET = 22:00 UTC → after close → anchor = Tue close.
        observed = datetime(2026, 1, 13, 22, 0, 0, tzinfo=UTC)
        anchored = _normalize(observed)
        assert anchored == datetime(2026, 1, 13, 0, 0, 0, tzinfo=UTC)

    def test_at_exactly_close_keeps_same_day(self):
        from sibyl.trading.festina.forward_returns import _normalize

        # Tue 16:00 ET = 21:00 UTC. Hour == close hour → not <16 → same day.
        observed = datetime(2026, 1, 13, 21, 0, 0, tzinfo=UTC)
        anchored = _normalize(observed)
        assert anchored == datetime(2026, 1, 13, 0, 0, 0, tzinfo=UTC)

    def test_monday_intraday_snaps_back_to_friday(self):
        from sibyl.trading.festina.forward_returns import _normalize

        # Mon 09:25 ET → anchor would naively be Sun (no bar) → snap to Fri.
        observed = datetime(2026, 1, 19, 14, 25, 0, tzinfo=UTC)  # Mon 09:25 ET
        anchored = _normalize(observed)
        # Fri 2026-01-16.
        assert anchored == datetime(2026, 1, 16, 0, 0, 0, tzinfo=UTC)

    def test_saturday_observation_snaps_to_friday(self):
        from sibyl.trading.festina.forward_returns import _normalize

        # Sat at any time → snap back to Fri.
        observed = datetime(2026, 1, 17, 18, 0, 0, tzinfo=UTC)  # Sat 13:00 ET
        anchored = _normalize(observed)
        assert anchored == datetime(2026, 1, 16, 0, 0, 0, tzinfo=UTC)

    def test_sunday_observation_snaps_to_friday(self):
        from sibyl.trading.festina.forward_returns import _normalize

        observed = datetime(2026, 1, 18, 18, 0, 0, tzinfo=UTC)  # Sun
        anchored = _normalize(observed)
        assert anchored == datetime(2026, 1, 16, 0, 0, 0, tzinfo=UTC)

    def test_utc_midnight_input_is_idempotent(self):
        from sibyl.trading.festina.forward_returns import _normalize

        # Critical: UTC-midnight inputs are treated as already-anchored
        # close-keys. Without the idempotency guard, _normalize applied
        # twice would shift the anchor by one day (the 19:00-ET reading
        # of UTC-midnight rolls back to the prior trading day).
        key = datetime(2026, 1, 15, 0, 0, 0, tzinfo=UTC)
        assert _normalize(key) == key
        assert _normalize(_normalize(key)) == key

    @pytest.mark.xfail(
        reason="TODO(holidays): pandas_market_calendars integration deferred — "
        "Mon after a Fri holiday should snap to Thu, not Fri. ~9 days/year impact."
    )
    def test_monday_after_friday_holiday_snaps_to_thursday(self):
        from sibyl.trading.festina.forward_returns import _normalize

        # 2026-01-19 (MLK Day, Mon) was a holiday. Tue 09:00 ET should
        # anchor to Fri 2026-01-16's close — but this xfails until we
        # integrate a holiday calendar.
        observed = datetime(2026, 1, 20, 14, 0, 0, tzinfo=UTC)  # Tue 09:00 ET
        anchored = _normalize(observed)
        assert anchored == datetime(2026, 1, 16, 0, 0, 0, tzinfo=UTC)
