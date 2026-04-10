"""Calendar anomaly composite overlay for portfolio allocation.

Aggregates 10 calendar effects into directional tilt signals:
  1. FOMC pre-drift  (equities tend to rise 24h before FOMC)
  2. Turn-of-month   (positive drift last day through +3 of new month)
  3. OpEx week        (3rd-Friday expiration week: elevated vol / mean reversion)
  4. Pre-holiday      (positive drift day before US market holidays)
  5. Nov-Apr seasonal (Sell-in-May inverse: long bias Nov through Apr)
  6. BTC Asia open    (crypto momentum during Asia session 23:00-07:00 UTC)
  7. FOMC blackout    (reduced flow 14d before FOMC: lower vol regime)
  8. Expiry cluster   (heavy settlement days cause vol spike: negative tilt)
  9. Settlement drift (contracts drift toward 0/100 in final 48h: positive tilt)
 10. Weekend liquidity (PM spreads widen Sat-Sun: negative tilt)

References: Research Digest Items 6.2, 6.6, 6.7, 6.11, 6.12;
            calendar-anomalies-in-prediction-markets (Wave 3).

Usage:
    from sibyl.trading.calendar_overlay import CalendarOverlay

    overlay = CalendarOverlay()
    tilt = overlay.composite_tilt(datetime.now(UTC))
    effects = overlay.get_effects(datetime.now(UTC), btc_at_5d_high=True)
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import UTC, datetime


@dataclass(frozen=True)
class CalendarEffect:
    """Single calendar anomaly evaluation."""

    name: str
    active: bool
    tilt: float  # [-1, +1] directional signal
    weight: float


@dataclass
class CalendarOverlayConfig:
    """Tunable parameters for calendar effect detection."""

    fomc_pre_drift_hours: float = 24.0
    tom_window_start: int = -1  # days relative to 1st (neg = last N days of prev month)
    tom_window_end: int = 3  # day-of-month upper bound (inclusive)
    seasonal_long_months: tuple[int, ...] = (11, 12, 1, 2, 3, 4)
    asia_open_start_hour_utc: int = 23
    asia_open_end_hour_utc: int = 7
    fomc_blackout_days: int = 14
    # Prediction-market-specific effects (effects 8-10)
    expiry_cluster_threshold: int = 5
    expiry_cluster_window_hours: float = 24.0
    settlement_drift_hours: float = 48.0
    weekend_liquidity_penalty: float = -0.3


class CalendarOverlay:
    """Composite calendar anomaly overlay.

    Evaluates 10 calendar effects and produces a weighted composite tilt
    in [-1, +1] for portfolio allocation adjustments.
    """

    # FOMC announcement dates — mirrored from sibyl.domains.shared.calendar.
    # Using the same dates avoids an import dependency cycle while keeping
    # this module self-contained (pure stdlib).
    FOMC_DATES: list[datetime] = [
        # 2024
        datetime(2024, 1, 31, 19, 0, tzinfo=UTC),
        datetime(2024, 3, 20, 18, 0, tzinfo=UTC),
        datetime(2024, 5, 1, 18, 0, tzinfo=UTC),
        datetime(2024, 6, 12, 18, 0, tzinfo=UTC),
        datetime(2024, 7, 31, 18, 0, tzinfo=UTC),
        datetime(2024, 9, 18, 18, 0, tzinfo=UTC),
        datetime(2024, 11, 7, 19, 0, tzinfo=UTC),
        datetime(2024, 12, 18, 19, 0, tzinfo=UTC),
        # 2025
        datetime(2025, 1, 29, 19, 0, tzinfo=UTC),
        datetime(2025, 3, 19, 18, 0, tzinfo=UTC),
        datetime(2025, 5, 7, 18, 0, tzinfo=UTC),
        datetime(2025, 6, 18, 18, 0, tzinfo=UTC),
        datetime(2025, 7, 30, 18, 0, tzinfo=UTC),
        datetime(2025, 9, 17, 18, 0, tzinfo=UTC),
        datetime(2025, 10, 29, 18, 0, tzinfo=UTC),
        datetime(2025, 12, 17, 19, 0, tzinfo=UTC),
        # 2026
        datetime(2026, 1, 28, 19, 0, tzinfo=UTC),
        datetime(2026, 3, 18, 18, 0, tzinfo=UTC),
        datetime(2026, 5, 6, 18, 0, tzinfo=UTC),
        datetime(2026, 6, 17, 18, 0, tzinfo=UTC),
        datetime(2026, 7, 29, 18, 0, tzinfo=UTC),
        datetime(2026, 9, 16, 18, 0, tzinfo=UTC),
        datetime(2026, 10, 28, 18, 0, tzinfo=UTC),
        datetime(2026, 12, 16, 19, 0, tzinfo=UTC),
        # 2027 (provisional)
        datetime(2027, 1, 27, 19, 0, tzinfo=UTC),
        datetime(2027, 3, 17, 18, 0, tzinfo=UTC),
        datetime(2027, 5, 5, 18, 0, tzinfo=UTC),
        datetime(2027, 6, 16, 18, 0, tzinfo=UTC),
        datetime(2027, 7, 28, 18, 0, tzinfo=UTC),
        datetime(2027, 9, 15, 18, 0, tzinfo=UTC),
        datetime(2027, 10, 27, 18, 0, tzinfo=UTC),
        datetime(2027, 12, 15, 19, 0, tzinfo=UTC),
    ]

    # Major US market holidays as (month, day).  Markets close; the
    # pre-holiday drift effect is measured on the preceding trading day.
    # NOTE: Several holidays are fixed-date approximations of movable
    # holidays (MLK, Presidents' Day, Memorial Day, Labor Day,
    # Thanksgiving).  Actual dates vary by year.  For precise detection,
    # use a holiday calendar library (e.g. pandas.tseries.holiday or
    # exchange_calendars).  The fixed approximation is sufficient for
    # the calendar tilt signal, which captures the general pre-holiday
    # drift effect rather than exact-day timing.
    US_HOLIDAYS: list[tuple[int, int]] = [
        (1, 1),  # New Year's Day
        (1, 15),  # MLK Day (approx — 3rd Monday)
        (2, 19),  # Presidents' Day (approx — 3rd Monday)
        (5, 27),  # Memorial Day (approx — last Monday)
        (6, 19),  # Juneteenth
        (7, 4),  # Independence Day
        (9, 1),  # Labor Day (approx — 1st Monday)
        (11, 27),  # Thanksgiving (approx — 4th Thursday)
        (12, 25),  # Christmas
    ]

    def __init__(self, config: CalendarOverlayConfig | None = None) -> None:
        self.config = config or CalendarOverlayConfig()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def get_effects(
        self,
        as_of: datetime,
        btc_at_5d_high: bool = False,
        expiring_contracts: int = 0,
        hours_to_expiry: float | None = None,
    ) -> list[CalendarEffect]:
        """Evaluate all 10 calendar effects at *as_of* timestamp.

        Parameters
        ----------
        as_of:
            Evaluation timestamp (should be timezone-aware UTC).
        btc_at_5d_high:
            Whether BTC is near its 5-day high — gates the pre-holiday
            crypto momentum effect.
        expiring_contracts:
            Number of contracts expiring within the next
            ``expiry_cluster_window_hours``.  Used for the expiry
            clustering effect.
        hours_to_expiry:
            Hours until the nearest tracked contract expires.  Used for
            the settlement drift effect.

        Returns
        -------
        List of 10 ``CalendarEffect`` instances (one per anomaly).
        """
        return [
            self._fomc_pre_drift(as_of),
            self._turn_of_month(as_of),
            self._opex_week(as_of),
            self._pre_holiday(as_of, btc_at_5d_high),
            self._seasonal(as_of),
            self._btc_asia_open(as_of),
            self._fomc_blackout(as_of),
            self._expiry_cluster(expiring_contracts),
            self._settlement_drift(hours_to_expiry),
            self._weekend_liquidity(as_of),
        ]

    def composite_tilt(
        self,
        as_of: datetime,
        btc_at_5d_high: bool = False,
        expiring_contracts: int = 0,
        hours_to_expiry: float | None = None,
    ) -> float:
        """Weighted average tilt across active effects, clamped to [-1, +1].

        Inactive effects contribute zero.  If no effects are active the
        composite is 0.0.
        """
        effects = self.get_effects(
            as_of,
            btc_at_5d_high=btc_at_5d_high,
            expiring_contracts=expiring_contracts,
            hours_to_expiry=hours_to_expiry,
        )
        numerator = 0.0
        denominator = 0.0
        for e in effects:
            if e.active:
                numerator += e.tilt * e.weight
                denominator += e.weight
        if denominator == 0.0:
            return 0.0
        raw = numerator / denominator
        return max(-1.0, min(1.0, raw))

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _hours_to_next_fomc(self, as_of: datetime) -> float | None:
        """Hours until the next FOMC announcement, or None if past all dates."""
        for fomc in self.FOMC_DATES:
            if fomc > as_of:
                return (fomc - as_of).total_seconds() / 3600.0
        return None

    def _days_since_last_fomc(self, as_of: datetime) -> float | None:
        """Days since the most recent past FOMC, or None if before all dates."""
        last = None
        for fomc in self.FOMC_DATES:
            if fomc <= as_of:
                last = fomc
            else:
                break
        if last is None:
            return None
        return (as_of - last).total_seconds() / 86400.0

    def _in_tom_window(self, as_of: datetime) -> bool:
        """True if as_of falls in the turn-of-month window.

        Window spans from ``tom_window_start`` days before the 1st of the
        month through day ``tom_window_end`` of the month (inclusive).
        """
        cfg = self.config
        day = as_of.day
        # Days in the current month
        _, days_in_month = calendar.monthrange(as_of.year, as_of.month)

        # Check if we're in the last |tom_window_start| days of the month
        if cfg.tom_window_start < 0:
            threshold = days_in_month + cfg.tom_window_start + 1  # e.g. 31 + (-1) + 1 = 31
            if day >= threshold:
                return True

        # Check if we're in the first tom_window_end days of the month
        if day <= cfg.tom_window_end:
            return True

        return False

    def _is_opex_week(self, as_of: datetime) -> bool:
        """True if as_of falls in the week of the 3rd Friday (OpEx).

        The 3rd Friday is the standard monthly equity options expiration.
        We define "OpEx week" as Mon-Fri of that ISO week.
        """
        # Find the 3rd Friday of as_of's month.
        # First day of month weekday: 0=Mon ... 6=Sun
        first_weekday, _ = calendar.monthrange(as_of.year, as_of.month)
        # Friday = 4 in Python's weekday() (Mon=0)
        # Days until first Friday from day 1
        days_to_first_fri = (4 - first_weekday) % 7
        first_friday = 1 + days_to_first_fri
        third_friday = first_friday + 14
        third_friday_date = datetime(as_of.year, as_of.month, third_friday, tzinfo=as_of.tzinfo)
        # Same ISO week?
        return as_of.isocalendar()[:2] == third_friday_date.isocalendar()[:2]

    def _days_to_next_holiday(self, as_of: datetime) -> int | None:
        """Calendar days to the next US holiday in the current year, or None.

        Comparison is date-only (ignores time-of-day) so that any time on
        July 3 yields 1 day until July 4.
        """
        as_of_date = as_of.date()
        best: int | None = None
        current_year = as_of.year
        for month, day in self.US_HOLIDAYS:
            try:
                hol_date = datetime(current_year, month, day).date()
            except ValueError:
                continue
            delta_days = (hol_date - as_of_date).days
            if delta_days >= 0:
                if best is None or delta_days < best:
                    best = delta_days
        # Also check Jan 1 of next year
        next_ny_date = datetime(current_year + 1, 1, 1).date()
        delta_ny = (next_ny_date - as_of_date).days
        if delta_ny >= 0 and (best is None or delta_ny < best):
            best = delta_ny
        return best

    def _in_asia_open(self, as_of: datetime) -> bool:
        """True if as_of is within the BTC Asia session window (UTC hours).

        The window wraps midnight: start=23 end=7 means 23:00-23:59 and
        00:00-06:59 are both inside.
        """
        hour = as_of.hour
        start = self.config.asia_open_start_hour_utc
        end = self.config.asia_open_end_hour_utc
        if start > end:
            # Wraps midnight
            return hour >= start or hour < end
        return start <= hour < end

    # ------------------------------------------------------------------
    # Effect evaluators
    # ------------------------------------------------------------------

    def _fomc_pre_drift(self, as_of: datetime) -> CalendarEffect:
        """FOMC pre-announcement drift: bullish tilt in the 24h before FOMC."""
        hours = self._hours_to_next_fomc(as_of)
        active = hours is not None and hours <= self.config.fomc_pre_drift_hours
        # Tilt scales linearly: stronger as announcement approaches
        if active and hours is not None:
            tilt = 0.5 + 0.5 * (1.0 - hours / self.config.fomc_pre_drift_hours)
        else:
            tilt = 0.0
        return CalendarEffect(name="fomc_pre_drift", active=active, tilt=tilt, weight=0.25)

    def _turn_of_month(self, as_of: datetime) -> CalendarEffect:
        """Turn-of-month effect: positive drift around month boundaries."""
        active = self._in_tom_window(as_of)
        return CalendarEffect(name="turn_of_month", active=active, tilt=0.3, weight=0.15)

    def _opex_week(self, as_of: datetime) -> CalendarEffect:
        """OpEx week: elevated vol, slight negative bias from gamma hedging."""
        active = self._is_opex_week(as_of)
        return CalendarEffect(name="opex_week", active=active, tilt=-0.2, weight=0.10)

    def _pre_holiday(self, as_of: datetime, btc_at_5d_high: bool) -> CalendarEffect:
        """Pre-holiday drift: positive tilt the day before a US market holiday.

        For crypto, only active if BTC is at or near its 5-day high
        (momentum continuation filter).
        """
        days = self._days_to_next_holiday(as_of)
        active = days is not None and days == 1 and btc_at_5d_high
        return CalendarEffect(name="pre_holiday", active=active, tilt=0.4, weight=0.10)

    def _seasonal(self, as_of: datetime) -> CalendarEffect:
        """Nov-Apr seasonal (Sell-in-May inverse): long bias in winter months."""
        active = as_of.month in self.config.seasonal_long_months
        return CalendarEffect(name="seasonal_nov_apr", active=active, tilt=0.2, weight=0.15)

    def _btc_asia_open(self, as_of: datetime) -> CalendarEffect:
        """BTC Asia open momentum: crypto tends to trend during Asia session."""
        active = self._in_asia_open(as_of)
        return CalendarEffect(name="btc_asia_open", active=active, tilt=0.3, weight=0.10)

    def _fomc_blackout(self, as_of: datetime) -> CalendarEffect:
        """FOMC blackout period: reduced flow regime in the 14 days before FOMC.

        This is distinct from the pre-drift (last 24h).  The blackout
        captures the broader low-vol regime when Fed officials stop speaking.
        Tilt is slightly negative (lower expected returns from reduced flow).
        """
        hours = self._hours_to_next_fomc(as_of)
        blackout_hours = self.config.fomc_blackout_days * 24.0
        pre_drift_hours = self.config.fomc_pre_drift_hours
        # Active if within blackout window but NOT in the pre-drift zone
        active = hours is not None and hours <= blackout_hours and hours > pre_drift_hours
        return CalendarEffect(name="fomc_blackout", active=active, tilt=-0.1, weight=0.15)

    # ------------------------------------------------------------------
    # Prediction-market-specific effects (8-10)
    # ------------------------------------------------------------------

    def _expiry_cluster(self, expiring_contracts: int) -> CalendarEffect:
        """Contract expiry clustering: heavy settlement days cause vol spike.

        Active when ``expiring_contracts`` within the configured window
        exceeds the cluster threshold.  Tilt is negative (reduce
        exposure during clustered settlement volatility).
        """
        active = expiring_contracts >= self.config.expiry_cluster_threshold
        return CalendarEffect(name="expiry_cluster", active=active, tilt=-0.3, weight=0.10)

    def _settlement_drift(self, hours_to_expiry: float | None) -> CalendarEffect:
        """Settlement day drift: contracts drift toward 0/100 in final hours.

        Active when a held contract expires within ``settlement_drift_hours``.
        The drift toward extreme values is reliable momentum — positive tilt.
        Tilt scales linearly: stronger as expiry approaches.
        """
        active = (
            hours_to_expiry is not None and hours_to_expiry <= self.config.settlement_drift_hours
        )
        if active and hours_to_expiry is not None:
            # Stronger as expiry nears: 0.2 at edge, 0.5 at expiry
            progress = 1.0 - hours_to_expiry / self.config.settlement_drift_hours
            tilt = 0.2 + 0.3 * progress
        else:
            tilt = 0.0
        return CalendarEffect(name="settlement_drift", active=active, tilt=tilt, weight=0.10)

    def _weekend_liquidity(self, as_of: datetime) -> CalendarEffect:
        """Weekend liquidity decay: PM spreads widen on Sat/Sun.

        Active on Saturday (weekday=5) and Sunday (weekday=6).  Negative
        tilt reflects wider spreads and higher execution cost.
        """
        active = as_of.weekday() >= 5  # Saturday=5, Sunday=6
        tilt = self.config.weekend_liquidity_penalty if active else 0.0
        return CalendarEffect(name="weekend_liquidity", active=active, tilt=tilt, weight=0.10)
