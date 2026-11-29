"""
Emergency kill switch for the prediction market trading system.

Layer 1 in the risk hierarchy — the nuclear option. When triggered:
1. Cancel ALL open orders
2. Alert via configured channels
3. Halt all new order submission
4. Log the event with full context

Trigger conditions:
- Ruin: equity at or below (1 - ``max_ruin_loss_pct``) x the bankroll (half, by default)
- Daily loss exceeds threshold (default 10% of bankroll)
- Peak-to-trough drawdown exceeds threshold (default 20%)
- Too many consecutive API errors (default 10)
- Manual kill via CLI

The kill switch tracks state across sessions. Once triggered, trading
stays halted until manually re-armed.

Usage:
    from sibyl.risk.kill_switch import KillSwitch, KillSwitchConfig

    ks = KillSwitch(initial_equity_cents=100_000)
    ks.update_equity(current_equity_cents=92_000)

    if ks.is_triggered:
        # Cancel everything, stop trading
        ...
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from datetime import UTC, datetime
from datetime import date as _date
from typing import Any

from sibyl.civil import Basis, civil_day

logger = logging.getLogger(__name__)


# Which civil day a book's daily-loss budget runs on.
#
# The budget is a percentage of a DAY-START equity anchor, so it needs a discrete
# day — and that day has to be the one the book actually takes risk on. It used to
# be `datetime.now(UTC)`, which rolls at 20:00 America/New_York in EDT and 19:00 in
# EST: the middle of every US evening slate these books trade. An Eastern day
# therefore carried TWO budgets. Measured: lose 4.9% by 19:59 ET, get re-anchored
# to the reduced equity, lose 4.9% again, and finish ~9.56% down (1 - 0.951^2)
# inside one Eastern day with no trip, no error and no log line.
#
# A single global Eastern rule was rejected on review: it just moves the straddle
# to 00:00 ET for the futures book, whose session runs overnight and whose day
# rolls at 17:00 CT. Same defect, different clock, in a book that is running.
_DOMAIN_BASIS: dict[str, Basis] = {
    # Kalshi settles on the US Eastern civil day, and so do the leagues.
    "nfl": Basis.KALSHI_ET,
    "mlb": Basis.KALSHI_ET,
    "nhl": Basis.KALSHI_ET,
    "economics": Basis.KALSHI_ET,
    "weather": Basis.KALSHI_ET,
    "equities": Basis.NYSE_SESSION,
    # CME's trade date opens 17:00 CT the PREVIOUS calendar day.
    "futures": Basis.CME_TRADE_DATE,
    # Genuinely 24/7 on the venue's own clock. Inactive today; declared anyway, so
    # reactivating it cannot silently inherit somebody else's day.
    "crypto": Basis.VENUE_UTC,
}


@dataclass
class KillSwitchConfig:
    """Kill switch trigger thresholds."""

    max_daily_loss_pct: float = 0.10  # 10% daily loss → kill
    max_drawdown_pct: float = 0.20  # 20% peak-to-trough → kill
    max_consecutive_errors: int = 10  # 10 API errors in a row → kill
    auto_resume_after_hours: float | None = None  # None = manual resume only

    # Volatility scaling (expert panel recommendation 2026-04-05):
    # Crypto daily vol is 2-4%, so static 10% kill trips on normal moves.
    # Scale thresholds by sqrt(realized_vol / vol_reference), capped at 2x.
    vol_scaling_enabled: bool = False
    vol_reference: float = 0.01  # 1% daily vol baseline

    # Velocity-based kill switch: detect slow bleed that evades daily check
    velocity_enabled: bool = False
    max_consecutive_losing_days: int = 5
    min_rolling_7d_sharpe: float = -1.0

    # Rolling-realized-loss kill switch: sum of last N days' daily PnL%.
    # Distinct from velocity (which is streak-based): catches alternating
    # patterns that net to a heavy loss without ever forming a streak.
    rolling_realized_loss_enabled: bool = False
    rolling_realized_loss_window_days: int = 5
    max_rolling_realized_loss_pct: float = 0.07  # 7% cumulative loss over window → halt

    # Ruin, a FRACTION of the bankroll the switch was built with: equity at or
    # below (1 - this) x bankroll trips "ruin". Every other equity trigger is
    # measured from an anchor that a rebase moves (peak, day start), and every
    # rebase path sets that anchor to the current equity, so a book can bleed to
    # nothing one fresh budget at a time and never read more than 0% drawdown.
    # The MLB paper book did exactly that: 5c of equity against a 100,000c
    # bankroll, kill switch not triggered (gmk checkpoint, 2026-11-28). The
    # bankroll does not move, so this one cannot be laundered.
    max_ruin_loss_pct: float = 0.50

    def __post_init__(self) -> None:
        """Validate safety-critical thresholds.

        A typo like max_daily_loss_pct=10 (1000%) silently disables the
        kill switch. These checks prevent misconfiguration from turning
        the system into a runaway train.
        """
        if not 0 < self.max_daily_loss_pct <= 1.0:
            raise ValueError(
                f"max_daily_loss_pct must be in (0, 1.0], got {self.max_daily_loss_pct}"
            )
        if not 0 < self.max_drawdown_pct <= 1.0:
            raise ValueError(f"max_drawdown_pct must be in (0, 1.0], got {self.max_drawdown_pct}")
        if self.max_consecutive_errors < 1:
            raise ValueError(
                f"max_consecutive_errors must be >= 1, got {self.max_consecutive_errors}"
            )
        if not 0 < self.max_rolling_realized_loss_pct <= 1.0:
            raise ValueError(
                "max_rolling_realized_loss_pct must be in (0, 1.0], "
                f"got {self.max_rolling_realized_loss_pct}"
            )
        if self.rolling_realized_loss_window_days < 2:
            raise ValueError(
                "rolling_realized_loss_window_days must be >= 2, "
                f"got {self.rolling_realized_loss_window_days}"
            )
        if not 0 < self.max_ruin_loss_pct <= 1.0:
            raise ValueError(f"max_ruin_loss_pct must be in (0, 1.0], got {self.max_ruin_loss_pct}")


#: The ruin trip's reason. Not cleared by any rebase or by the daily paper reset
#: (``scripts/paper_killswitch_daily_reset.ELIGIBLE_REASONS`` does not list it), nor by
#: the dashboard, Slack or the stale-halt scrubber (``clear_halt`` refuses it). The
#: operator's path for a paper book is stop the unit, ``sibyl kill-switches clear <book>
#: --ruin``, start it: the boot's :meth:`KillSwitch.check_ruin` re-checks the equity
#: against the bankroll and trips again unless it is back above the floor. A weather
#: book is never cleared that way (``WeatherClearRefused``): its operator re-seeds it
#: through ``scripts/restate_paper_books_from_venue.py``. In memory,
#: :meth:`KillSwitch.reset` re-arms it, and the next update re-checks it.
RUIN_REASON = "ruin"


class RuinLatchedError(RuntimeError):
    """A rebase was asked to clear a ruin trip. Only an operator may (see RUIN_REASON)."""


# ── trigger-metric rendering ──────────────────────────────────────────────
# ``KillSwitchEvent.trigger_value`` / ``threshold`` are a semantic UNION (see
# the field comment): a FRACTION for loss/drawdown reasons (0.05 == 5%), a raw
# COUNT for the escalation / streak / error reasons (3 consecutive rounds), and
# a RATIO (Sharpe) for the velocity-sharpe reason. Formatting every reason with
# ``:.2%`` mislabels the count reasons — a ``reconciliation_escalation`` trip
# fires the first time ``consecutive >= threshold`` so value == threshold, and
# ``:.2%`` renders that structural identity as a bogus "300%/300%" breach. That
# misread has confounded operator/LLM triage of this benign cluster repeatedly
# since 2026-05-14. Render per-semantic so logs and the gmk anomaly-triage
# lessons read the trip correctly. Presentation ONLY — this changes no trigger
# condition, threshold, or gate.

#: Reasons whose value/threshold are raw counts (consecutive rounds/days/errors).
_COUNT_METRIC_REASONS: frozenset[str] = frozenset(
    {
        "reconciliation_escalation",
        "consecutive_errors",
        "velocity_losing_streak",
    }
)
#: Reasons whose value is a ratio (e.g. rolling Sharpe) — decimals, no percent.
_RATIO_METRIC_REASONS: frozenset[str] = frozenset({"velocity_low_sharpe"})


def format_trigger_metric(reason: str, value: float) -> str:
    """Render a :class:`KillSwitchEvent` ``trigger_value``/``threshold`` for
    humans, honoring the reason's metric semantics.

    Count reasons → plain integer (``"3"``); ratio reasons → 2 decimals
    (``"0.42"``); everything else (loss/drawdown fractions, manual halts) keeps
    the percent form (``"5.00%"``). See the module note above for why a blanket
    ``:.2%`` is wrong for the count reasons.
    """
    if reason in _COUNT_METRIC_REASONS:
        return f"{value:.0f}"
    if reason in _RATIO_METRIC_REASONS:
        return f"{value:.2f}"
    return f"{value:.2%}"


@dataclass
class KillSwitchEvent:
    """Record of a kill switch activation."""

    reason: str
    trigger_value: float  # The value that triggered (loss %, DD %, error count)
    threshold: float  # The threshold that was exceeded
    equity_at_trigger_cents: int
    peak_equity_cents: int
    positions_open: int
    orders_open: int
    triggered_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    def __repr__(self) -> str:
        return (
            f"KillSwitchEvent(reason={self.reason}, "
            f"value={format_trigger_metric(self.reason, self.trigger_value)}, "
            f"threshold={format_trigger_metric(self.reason, self.threshold)}, "
            f"equity=${self.equity_at_trigger_cents / 100:.2f})"
        )


class KillSwitch:
    """Emergency shutdown system for trading operations.

    Monitors, among others (velocity and rolling-realized loss are opt-in):
    1. Ruin: equity at or below the ruin floor of the bankroll it was built with
    2. Daily P&L exceeds loss threshold
    3. Drawdown from peak equity exceeds threshold
    4. Consecutive API/exchange errors exceed threshold

    Thread-safe: can be checked from multiple coroutines.
    """

    def __init__(
        self,
        initial_equity_cents: int,
        config: KillSwitchConfig | None = None,
        on_trigger: Any | None = None,
        *,
        event_bus: Any | None = None,
        audit_trail: Any | None = None,
        domain: str | None = None,
        basis: Basis | None = None,
    ):
        self.config = config or KillSwitchConfig()
        # An explicit basis wins; otherwise derive it from the domain. A domain we
        # do not have a rule for is a hard error rather than a quiet UTC default —
        # a default is exactly how this defect survived.
        #
        # The full construction inventory (re-grepped 2026-09-10; the earlier
        # "the two production constructions" was wrong, panel round 3 — Kimi):
        #   * `cli/factory.py:1577` -> `RiskManager` -> here, passing the domain
        #     and any declared `[risk] day_basis`. This is the paper/live path.
        #   * `scripts/paper_killswitch_daily_reset.py` (`decide`) passes the basis
        #     its book's own config and domain resolve to.
        #   * `backtesting/walk_forward_live.py:852` builds a `RiskManager` with
        #     neither and lands in the `domain is None` branch below. Backtest.
        #   * `cli/copy_cli.py` builds a `RiskManager` for the Polymarket copy
        #     book with `domain="copy"` and an explicitly DECLARED
        #     `day_basis="VENUE_UTC"`, so it takes the `basis is not None` branch
        #     and never consults `_DOMAIN_BASIS`. `"copy"` is deliberately absent
        #     from the table: it is pinned to an exact literal, and every key must
        #     be run by one of `paper_killswitch_daily_reset.BOOK_UNITS`
        #     (#2374), so adding a key would also demand a paper unit, and a
        #     checkpoint, that this book does not have. Until
        #     #2167 that call passed `config=` and no `bankroll_cents`, died of
        #     `TypeError` before reaching this constructor, and a surrounding
        #     `except Exception` downgraded it to a yellow warning — so the copy
        #     trader ran with no ladder at all. The `except` is gone.
        #
        # A KillSwitch with neither is an ad-hoc, backtest or test instance and
        # keeps the historical UTC behaviour — loudly, because UTC is the
        # calendar this defect lived on.
        if basis is not None:
            self._basis = basis
        elif domain is None:
            self._basis = Basis.INTERNAL_UTC
            logger.warning(
                "KillSwitch built with neither domain nor basis: daily-loss budget runs "
                "on INTERNAL_UTC, which rolls at 20:00 America/New_York (19:00 in EST), "
                "mid-session for any US venue. Pass domain= or basis= for a real book."
            )
        elif domain in _DOMAIN_BASIS:
            self._basis = _DOMAIN_BASIS[domain]
        else:
            raise ValueError(
                f"KillSwitch: no daily-loss day basis for domain {domain!r}. Add it to "
                "_DOMAIN_BASIS with the civil day that book actually takes risk on. "
                "Refusing to default to UTC, which rolls the budget at 20:00 ET, "
                "mid-slate."
            )
        self._on_trigger = on_trigger  # Optional callback(event: KillSwitchEvent)

        # Persistence hooks (audit R-P0-1 / postmortem P1 §7). Both are
        # optional and Any-typed to avoid pulling PgEventBus / AuditTrail
        # imports into the risk hot path. ``_trigger`` calls them
        # defensively — a persistence failure must never block the trip.
        # ``domain`` is included in the persisted payload so per-domain
        # dashboards can attribute trips correctly.
        self._event_bus = event_bus
        self._audit_trail = audit_trail
        self._domain = domain

        # Equity tracking
        self._peak_equity_cents = initial_equity_cents
        self._current_equity_cents = initial_equity_cents
        self._day_start_equity_cents = initial_equity_cents
        self._current_day: str = self._day_key()
        # The ruin anchor: the bankroll as constructed (the book's `[risk]
        # bankroll_cents` on the factory path). Deliberately never written by a
        # rebase, a restore or a reset, and not checkpointed, so no recovery path
        # can move it. A non-positive bankroll disables the check (ad-hoc and
        # test instances built with 0).
        self._ruin_bankroll_cents = initial_equity_cents

        # Error tracking
        self._consecutive_errors = 0

        # Volatility scaling state
        self._realized_vol: float | None = None

        # Velocity tracking (slow bleed detection)
        self._daily_pnl_history: list[float] = []  # last 7 days of daily PnL %

        # Kill switch state
        self._triggered = False
        self._trigger_event: KillSwitchEvent | None = None
        self._events: list[KillSwitchEvent] = []
        # Trip reason recovered from a checkpoint when the in-memory trigger
        # event is not reconstructed on restore (restore_state doesn't fabricate
        # a full KillSwitchEvent — it has no honest timestamp/value). Consulted
        # by `last_trigger_reason` so the reconciliation auto-clear gate survives
        # a daemon restart (2026-06-05 stuck-latch fix).
        self._restored_trigger_reason: str | None = None

    def set_event_bus(self, event_bus: Any | None) -> None:
        """Late-bind the PG event bus (the trader sometimes builds it
        after the KillSwitch instance — paper trader bootstrap sequence)."""
        self._event_bus = event_bus

    def set_audit_trail(self, audit_trail: Any | None) -> None:
        """Late-bind the audit trail. See ``set_event_bus`` for rationale."""
        self._audit_trail = audit_trail

    def set_realized_vol(self, daily_vol: float) -> None:
        """Update realized volatility for threshold scaling.

        Call this periodically (e.g., once per scan cycle) with the
        current asset's realized daily vol (e.g., 0.02 for 2%).
        """
        import time as _time

        self._realized_vol = daily_vol
        self._realized_vol_updated_at = _time.monotonic()

    @property
    def _vol_scale_factor(self) -> float:
        """Compute vol-based threshold multiplier.

        Uses sqrt scaling (risk ~ sqrt(variance)), capped at 2x.
        Returns 1.0 when vol scaling is disabled, no vol data, or vol is stale (>1hr).
        """
        import time as _time

        if not self.config.vol_scaling_enabled or self._realized_vol is None:
            return 1.0
        # Stale vol → use base thresholds (audit C9: don't loosen limits on old data)
        vol_age = _time.monotonic() - getattr(self, "_realized_vol_updated_at", 0)
        if vol_age > 3600:  # 1 hour staleness threshold
            return 1.0
        if self.config.vol_reference <= 0 or self._realized_vol <= 0:
            return 1.0
        raw = math.sqrt(self._realized_vol / self.config.vol_reference)
        return min(raw, 2.0)

    @property
    def effective_daily_loss_limit(self) -> float:
        """Daily loss limit after vol scaling."""
        return self.config.max_daily_loss_pct * self._vol_scale_factor

    @property
    def effective_drawdown_limit(self) -> float:
        """Drawdown limit after vol scaling."""
        return self.config.max_drawdown_pct * self._vol_scale_factor

    @property
    def is_triggered(self) -> bool:
        """Check if the kill switch has been activated."""
        return self._triggered

    @property
    def trigger_event(self) -> KillSwitchEvent | None:
        """Get the event that caused the kill switch to trigger."""
        return self._trigger_event

    @property
    def last_trigger_reason(self) -> str | None:
        """Reason string of the active trip, or None if not triggered.

        Null-safe convenience for callers that branch on the trip cause (e.g.
        the reconciliation auto-clear, which only re-arms a
        ``reconciliation_escalation`` latch).

        Falls back to the reason recovered from the checkpoint
        (``_restored_trigger_reason``) when the in-memory event was not
        rebuilt on restore — without this the auto-clear gate is dead after
        a restart and recon latches stick forever (2026-06-05 fix).
        """
        if self._trigger_event is not None:
            return self._trigger_event.reason
        return self._restored_trigger_reason if self._triggered else None

    @property
    def events(self) -> list[KillSwitchEvent]:
        """History of all kill switch events."""
        return list(self._events)

    @staticmethod
    def _parse_day_key(key: str) -> tuple[_date, str] | None:
        """``"2026-09-08@KALSHI_ET"`` -> ``(date(2026, 9, 8), "KALSHI_ET")``.

        ``None`` when the string is not a well-formed day key.

        Checking the tag with ``endswith`` alone is not enough, and the gap is in
        the silencing direction: ``"@KALSHI_ET"`` and ``"1xxx@KALSHI_ET"`` both
        carry the right tag with no usable date, and a caller that accepts them
        seats a key the next comparison reads as a day roll. Worse, the reset
        script's date compare is lexicographic, and ``"1xxx" < "2026-09-09"`` is
        true — so a corrupted checkpoint could clear a live halt.
        """
        day_part, sep, basis_part = key.partition("@")
        if not sep or not basis_part:
            return None
        try:
            return _date.fromisoformat(day_part), basis_part
        except ValueError:
            return None

    def _day_key(self, *, now: datetime | None = None) -> str:
        """This book's civil day, TAGGED with the basis that produced it.

        The tag is load-bearing, not decoration. Between 20:00 and 24:00 Eastern
        the string "2026-09-08" is a valid day under both the old UTC rule and the
        new Eastern one, and it means different days. An untagged key restored
        across that window would compare unequal to the new key, take the day-roll
        branch, and re-anchor the budget mid-slate — the deploy itself causing the
        defect it is fixing. Tagging makes the two distinguishable.
        """
        day = civil_day(now or datetime.now(UTC), self._basis)
        return f"{day.isoformat()}@{self._basis.name}"

    @property
    def daily_pnl_pct(self) -> float:
        """Current daily P&L as percentage of day-start equity."""
        if self._day_start_equity_cents == 0:
            return 0.0
        return (
            self._current_equity_cents - self._day_start_equity_cents
        ) / self._day_start_equity_cents

    @property
    def drawdown_pct(self) -> float:
        """Current drawdown from peak equity as a percentage."""
        if self._peak_equity_cents == 0:
            return 0.0
        return (self._peak_equity_cents - self._current_equity_cents) / self._peak_equity_cents

    @property
    def ruin_floor_cents(self) -> int | None:
        """Equity at or below which the book is ruined; None when the check is off."""
        if self._ruin_bankroll_cents <= 0:
            return None
        return round(self._ruin_bankroll_cents * (1.0 - self.config.max_ruin_loss_pct))

    def check_ruin(
        self,
        equity_cents: int,
        positions_open: int = 0,
        orders_open: int = 0,
    ) -> KillSwitchEvent | None:
        """Trip ``ruin`` when ``equity_cents`` is at or below :attr:`ruin_floor_cents`.

        :meth:`update_equity` runs this first, before the day-anchored checks, so
        a book that crosses the floor on a bad day is recorded as ruined rather
        than as a ``daily_loss`` the next day's reset would clear. The factory
        also calls it at boot, because a poll cycle checks signals before its own
        mark-to-market update.
        """
        if self._triggered:
            return None
        floor = self.ruin_floor_cents
        if floor is None or equity_cents > floor:
            return None
        self._current_equity_cents = equity_cents
        return self._trigger(
            reason="ruin",
            value=(self._ruin_bankroll_cents - equity_cents) / self._ruin_bankroll_cents,
            threshold=self.config.max_ruin_loss_pct,
            positions_open=positions_open,
            orders_open=orders_open,
        )

    def update_equity(
        self,
        current_equity_cents: int,
        positions_open: int = 0,
        orders_open: int = 0,
    ) -> KillSwitchEvent | None:
        """Update equity and check all kill conditions.

        Call this on every equity update (fills, price changes, settlements).

        Returns a KillSwitchEvent if the kill switch was triggered, None otherwise.
        """
        if self._triggered:
            return None  # Already triggered, don't double-fire

        self._current_equity_cents = current_equity_cents

        # Ruin first: measured against the fixed bankroll, not a movable anchor.
        ruin = self.check_ruin(current_equity_cents, positions_open, orders_open)
        if ruin is not None:
            return ruin

        # Check daily loss BEFORE day reset (prevents overnight loss absorption).
        # Must happen before day-boundary equity reset to catch end-of-day losses.
        daily_limit = self.effective_daily_loss_limit
        if self.daily_pnl_pct <= -daily_limit:
            return self._trigger(
                reason="daily_loss",
                value=abs(self.daily_pnl_pct),
                threshold=daily_limit,
                positions_open=positions_open,
                orders_open=orders_open,
            )

        # Check for new trading day, on THIS BOOK'S civil day.
        today = self._day_key()
        if today != self._current_day:
            # Record previous day's PnL for velocity / rolling-realized tracking
            if self.config.velocity_enabled or self.config.rolling_realized_loss_enabled:
                self._daily_pnl_history.append(self.daily_pnl_pct)
                # Keep enough history for both checks (velocity 7d,
                # rolling uses configured window).
                cap = max(7, self.config.rolling_realized_loss_window_days)
                if len(self._daily_pnl_history) > cap:
                    self._daily_pnl_history = self._daily_pnl_history[-cap:]
            if current_equity_cents > 0:
                self._day_start_equity_cents = current_equity_cents
                self._current_day = today
            # If equity <= 0 on new day, don't reset baseline —
            # let drawdown/daily-loss checks below handle the halt cleanly.

        # Update peak — M5: Peak equity intentionally never decays. This is a
        # design choice: drawdown is measured from the all-time high water mark,
        # matching the standard hedge fund drawdown convention. A decaying peak
        # would hide slow bleed losses; the velocity check above handles that.
        if current_equity_cents > self._peak_equity_cents:
            self._peak_equity_cents = current_equity_cents

        # Check drawdown (vol-scaled threshold)
        dd_limit = self.effective_drawdown_limit
        if self.drawdown_pct >= dd_limit:
            return self._trigger(
                reason="drawdown",
                value=self.drawdown_pct,
                threshold=dd_limit,
                positions_open=positions_open,
                orders_open=orders_open,
            )

        # Velocity check: slow bleed over multiple days
        if self.config.velocity_enabled and len(self._daily_pnl_history) >= 3:
            # Consecutive losing days
            losing_streak = 0
            for pnl in reversed(self._daily_pnl_history):
                if pnl < 0:
                    losing_streak += 1
                else:
                    break
            if losing_streak >= self.config.max_consecutive_losing_days:
                return self._trigger(
                    reason="velocity_losing_streak",
                    value=float(losing_streak),
                    threshold=float(self.config.max_consecutive_losing_days),
                    positions_open=positions_open,
                    orders_open=orders_open,
                )

            # Rolling 7d Sharpe
            if len(self._daily_pnl_history) >= 5:
                import statistics

                mean_pnl = statistics.mean(self._daily_pnl_history)
                std_pnl = statistics.stdev(self._daily_pnl_history)
                if std_pnl > 0:
                    rolling_sharpe = mean_pnl / std_pnl
                    if rolling_sharpe < self.config.min_rolling_7d_sharpe:
                        return self._trigger(
                            reason="velocity_low_sharpe",
                            value=rolling_sharpe,
                            threshold=self.config.min_rolling_7d_sharpe,
                            positions_open=positions_open,
                            orders_open=orders_open,
                        )

        # Rolling-realized-loss check: sum of last N days' PnL%.
        # Catches alternating-sign patterns that net to a heavy loss but
        # never form a streak (so velocity_losing_streak misses them).
        if self.config.rolling_realized_loss_enabled:
            window = self.config.rolling_realized_loss_window_days
            if len(self._daily_pnl_history) >= window:
                window_pnl = sum(self._daily_pnl_history[-window:])
                if window_pnl <= -self.config.max_rolling_realized_loss_pct:
                    return self._trigger(
                        reason="rolling_realized_loss",
                        value=abs(window_pnl),
                        threshold=self.config.max_rolling_realized_loss_pct,
                        positions_open=positions_open,
                        orders_open=orders_open,
                    )

        return None

    def record_error(self, positions_open: int = 0, orders_open: int = 0) -> KillSwitchEvent | None:
        """Record an API/exchange error. Triggers after N consecutive errors."""
        if self._triggered:
            return None  # Already triggered — caller should already be halted
        self._consecutive_errors += 1

        if self._consecutive_errors >= self.config.max_consecutive_errors:
            return self._trigger(
                reason="consecutive_errors",
                value=float(self._consecutive_errors),
                threshold=float(self.config.max_consecutive_errors),
                positions_open=positions_open,
                orders_open=orders_open,
            )
        return None

    def record_success(self) -> None:
        """Record a successful API call (resets error counter).

        M6: Resets to 0 on any single success. This is intentional — we track
        *consecutive* errors to detect sustained outages, not intermittent
        flakiness. A single success proves connectivity is restored. Transient
        error bursts are expected in production (e.g., rate limits, timeouts)
        and should not accumulate toward the kill switch threshold.

        #2373: a no-op while triggered, mirroring ``record_error``. The per-contract
        loop now runs under a trip and records a success per contract, which would
        otherwise zero a ``consecutive_errors`` trip's count in the checkpoint.
        """
        if self._triggered:
            return
        self._consecutive_errors = 0

    def manual_trigger(
        self, reason: str = "manual", positions_open: int = 0, orders_open: int = 0
    ) -> KillSwitchEvent:
        """Manually trigger the kill switch."""
        return self._trigger(
            reason=f"manual: {reason}",
            value=0.0,
            threshold=0.0,
            positions_open=positions_open,
            orders_open=orders_open,
        )

    def reset(self) -> None:
        """Re-arm the kill switch after manual review.

        Call this to resume trading after a kill switch event.
        Resets the day-start equity but preserves peak and event history.
        Also clears velocity history (H5) to prevent stale PnL data from
        immediately re-triggering.
        """
        if not self._triggered:
            logger.warning("Kill switch reset called but was not triggered")
            return

        logger.info(
            "Kill switch re-armed. Previous trigger: %s",
            self._trigger_event.reason if self._trigger_event else "unknown",
        )
        floor = self.ruin_floor_cents
        if floor is not None and self._current_equity_cents <= floor:
            logger.warning(
                "Kill switch re-armed at equity $%.2f, at or below the ruin floor $%.2f "
                "(%.0f%% of the $%.2f bankroll): the next equity update trips 'ruin' "
                "again unless the book is recapitalized.",
                self._current_equity_cents / 100,
                floor / 100,
                (1.0 - self.config.max_ruin_loss_pct) * 100,
                self._ruin_bankroll_cents / 100,
            )
        self._triggered = False
        self._trigger_event = None
        self._restored_trigger_reason = None
        self._consecutive_errors = 0
        self._day_start_equity_cents = self._current_equity_cents
        self._daily_pnl_history.clear()

    def rebase_for_paper_reset(
        self,
        current_equity_cents: int,
        basis_day: str | None = None,
    ) -> None:
        """Atomic paper-mode rebase — clear triggered + rebaseline peak/day/etc.

        Postmortem 2026-05-13 PM #6 fix. Replaces the buggy 3-call sequence
        (``restore_state`` → ``update_equity`` → ``reset`` → manual peak
        override in the snapshot dict) that the daily-reset script previously
        used. That sequence could re-trip inside ``update_equity`` if the
        restored peak was significantly higher than ``current_equity_cents``
        (which is exactly what caused the original trip), persisting a fresh
        trip event to PG ``sibyl_events`` via :meth:`_trigger` → ``_persist_trip``
        BEFORE ``reset()`` then cleared in-memory ``_triggered``. The
        operator saw the daily reset cycle land a new trip event every
        morning even though paper traders were untripped within seconds.

        This method bypasses the trigger path entirely: it clears
        ``_triggered`` BEFORE any equity comparison happens, then atomically
        rebases peak + current + day_start + current_day to the operator-
        provided values. The trigger path is never entered during reset.

        Use ONLY from paper-mode reset scripts. Live trading should always
        go through the standard :meth:`update_equity` + :meth:`reset` flow
        so trips remain operator-supervised.

        Args:
            current_equity_cents: The equity to use as the new peak / day-
                start / current. Must be positive.
            basis_day: Optional day key, tagged with THIS book's basis
                (``"2026-09-08@KALSHI_ET"``). Defaults to this book's own
                current key. Accepted as a parameter so the calling reset
                script can pin "today" from its outer loop, avoiding
                midnight-edge skew between several domain resets in one
                invocation.

                Renamed from ``today_utc``: a caller still computing a UTC
                day now dies with a ``TypeError`` instead of silently
                re-anchoring this book's budget on the wrong clock. The
                VALUE is checked too, because a caller that adopted the new
                name and kept passing a bare date would do the same damage —
                the next :meth:`update_equity` would compare its own tagged
                key against the bare one, read a day roll, and re-anchor the
                loss budget to whatever the balance happened to be.

        Raises:
            ValueError: If ``current_equity_cents`` is zero or negative, or
                if ``basis_day`` is not a key on this book's basis.
            RuinLatchedError: If the switch is latched for ``ruin``. A rebase
                re-anchors the very baselines ruin exists to look past, so it
                may not clear one. The operator's path is in ``RUIN_REASON``'s note.
        """
        if self._triggered and self.last_trigger_reason == RUIN_REASON:
            raise RuinLatchedError(
                "Refusing to rebase a kill switch latched for 'ruin': only an operator "
                "clears it (`sibyl kill-switches clear <book> --ruin`, then a restart), "
                "and the boot re-checks it against the bankroll."
            )
        if current_equity_cents <= 0:
            raise ValueError(
                f"Cannot rebase paper trader with non-positive equity "
                f"{current_equity_cents}¢ — deposit funds or check checkpoint."
            )
        # Validate BEFORE any mutation. This method clears the trip first and
        # rebaselines equity after, so a raise partway through would leave the
        # switch in a state neither the caller nor the checkpoint describes.
        if basis_day is not None:
            parsed = self._parse_day_key(basis_day)
            if parsed is None or parsed[1] != self._basis.name:
                raise ValueError(
                    f"rebase_for_paper_reset got day key {basis_day!r}, which is not a "
                    f"well-formed day on this book's basis "
                    f"(expected 'YYYY-MM-DD@{self._basis.name}'). A day key means "
                    f"nothing without the calendar that produced it, and a key with the "
                    f"right tag but no usable date is worse than one with neither: the "
                    f"next update_equity reads it as a day roll and re-anchors the loss "
                    f"budget to the current balance."
                )
        was_triggered = self._triggered
        prior_reason = self._trigger_event.reason if self._trigger_event else None
        # Clear trigger state FIRST so no subsequent equity comparison can
        # re-enter the trigger path.
        self._triggered = False
        self._trigger_event = None
        self._restored_trigger_reason = None
        self._consecutive_errors = 0
        # Rebaseline equity tracking — peak=current eliminates the drawdown
        # delta that caused the original trip.
        self._peak_equity_cents = current_equity_cents
        self._current_equity_cents = current_equity_cents
        self._day_start_equity_cents = current_equity_cents
        self._current_day = basis_day or self._day_key()
        # Clear velocity history so the slow-bleed detector doesn't fire on
        # stale PnL from before the rebase.
        self._daily_pnl_history.clear()
        logger.info(
            "Kill switch rebased for paper reset (was_triggered=%s, prior=%s, "
            "equity=$%.2f, day=%s)",
            was_triggered,
            prior_reason,
            current_equity_cents / 100,
            self._current_day,
        )

    def rebase_baseline_scale(self, *, current_equity_cents: int, peak_equity_cents: int) -> bool:
        """Re-anchor the equity baselines onto a new accounting scale.

        The narrow, fail-closed sibling of :meth:`rebase_for_paper_reset`, for
        the boot-time checkpoint baseline-desync guard (#2250). Two differences,
        and both are the point of the method:

        1. **It cannot lower the high-water mark.** ``_peak_equity_cents`` is
           floored at its own current value, so no caller — and no mutation of
           one — can hand this book a fresh drawdown budget by moving its peak
           down. Drawdown is measured from the all-time high water mark (the M5
           convention in :meth:`update_equity`); a bookkeeping guard does not
           get to edit history. A downward rebase is the dangerous direction —
           the one that kept ``max_drawdown_pct`` at 0.0 on the MLB paper book
           for the whole of its $1,000 → $0.05 bleed.
        2. **It cannot clear a latched halt.** ``rebase_for_paper_reset``
           deliberately clears ``_triggered`` first — it is the daily
           operator-reset path. This one REFUSES outright while triggered and
           returns ``False``: a trip is a decision, and the stale equity a
           latched switch carries (:meth:`update_equity` early-returns BEFORE
           writing ``_current_equity_cents``) is itself what makes a desync
           guard's predicate fire. Clearing the trip from that signal is a loop
           that erases its own evidence — observed 2026-09-10T19:48:09-04:00 on
           ``sibyl-paper-mlb`` (``was_triggered=True``).
        3. **It does not touch the day anchor at all** — neither
           ``_day_start_equity_cents`` nor ``_current_day``. The anchor is not a
           high-water mark, but moving it down is the same fail-open one level
           lower, and it is reachable on the branch this guard still APPLIES.
           Measured (day_start $1,000.00, snapshot $900.00, ledger $940.00 — an
           UPWARD desync, so the plan applies): re-anchoring turned a 6%
           same-day loss into a 0% one, and the 10% drawdown gate was too far
           away to catch what the 5% daily gate stopped seeing.

           Two review rounds were needed to get this right, which is worth
           recording. Round one said "only re-anchor when the civil day rolls",
           and that is still wrong: :meth:`update_equity` rolls a day by
           CHECKING the old anchor first and re-anchoring second, deliberately,
           to stop overnight loss absorption. Re-anchoring here copies the
           second half without the first, so the caller's own boot-time
           ``update_equity`` then measures 0%. Measured again, same numbers with
           ``current_day`` set to YESTERDAY:

               desynced boot (apply + rolled): day_start=94000 trip=None
               clean boot    (same truth)    : day_start=100000 trip=daily_loss

           The desynced boot was strictly more permissive than a clean boot of
           the identical economic state — the guard's purpose, inverted. So the
           roll belongs to ``update_equity`` alone, which the caller invokes
           immediately after this method and which also appends the true
           prior-day P&L to ``_daily_pnl_history`` (the velocity and
           rolling-realized-loss windows) instead of dropping it.

        Args:
            current_equity_cents: Authoritative current equity. Becomes
                ``current`` only. Must be positive.
            peak_equity_cents: Proposed high-water mark. Raised to
                ``max(peak, current, existing peak)`` — never adopted below
                any of them.

        Returns:
            True if the baselines were rebased, False if the rebase was
            refused (latched halt). A refusal mutates nothing.

        Raises:
            ValueError: If either equity is zero or negative.
        """
        if current_equity_cents <= 0:
            raise ValueError(
                f"Cannot rebase baselines with non-positive equity "
                f"{current_equity_cents}¢ — deposit funds or check checkpoint."
            )
        if peak_equity_cents <= 0:
            raise ValueError(
                f"Cannot rebase baselines with non-positive peak {peak_equity_cents}¢."
            )
        if self._triggered:
            logger.critical(
                "Baseline-scale rebase REFUSED: kill switch is latched (reason=%s). "
                "A latched halt is an operator decision, and a latched switch stops "
                "updating its own equity — the staleness a desync guard detects is the "
                "trip itself. Baselines left as restored; clear the halt explicitly.",
                self.last_trigger_reason,
            )
            return False
        peak = max(peak_equity_cents, current_equity_cents, self._peak_equity_cents)
        self._peak_equity_cents = peak
        self._current_equity_cents = current_equity_cents
        # The day anchor is NOT touched — not the equity, not the key. Rolling a
        # day means "check the old anchor, THEN re-anchor", and only
        # update_equity does both halves. See rule 3.
        logger.warning(
            "Kill switch baselines rebased to scale (equity=$%.2f, peak=$%.2f). "
            "Trip state, error count, velocity history and the day anchor "
            "(day_start=$%.2f, day=%s) untouched.",
            current_equity_cents / 100,
            peak / 100,
            self._day_start_equity_cents / 100,
            self._current_day,
        )
        return True

    def new_trading_day(self, equity_cents: int | None = None) -> None:
        """Reset daily tracking for a new trading day.

        Call at market open or at the start of each trading session.
        No-op if the kill switch is triggered (H6) -- must reset() first.

        Raises:
            ValueError: If equity is zero or negative -- system should not
                trade with no capital.
        """
        if self._triggered:
            logger.warning(
                "new_trading_day() called while kill switch is triggered — "
                "call reset() first to re-arm before starting a new day"
            )
            return
        day_equity = equity_cents if equity_cents is not None else self._current_equity_cents
        if day_equity <= 0:
            raise ValueError(
                f"Cannot start trading day with equity={day_equity}¢ "
                f"(zero or negative). Deposit funds or check checkpoint."
            )
        self._day_start_equity_cents = day_equity
        self._current_day = self._day_key()
        self._consecutive_errors = 0

    def status(self) -> dict:
        """Get current kill switch status."""
        return {
            "triggered": self._triggered,
            "trigger_reason": self._trigger_event.reason if self._trigger_event else None,
            "current_equity_cents": self._current_equity_cents,
            "peak_equity_cents": self._peak_equity_cents,
            "day_start_equity_cents": self._day_start_equity_cents,
            "daily_pnl_pct": round(self.daily_pnl_pct, 4),
            "drawdown_pct": round(self.drawdown_pct, 4),
            "ruin_floor_cents": self.ruin_floor_cents,
            "consecutive_errors": self._consecutive_errors,
            "total_events": len(self._events),
        }

    # ------------------------------------------------------------------
    # Checkpoint / restore
    # ------------------------------------------------------------------

    def snapshot_state(self) -> dict:
        """Serialize critical state for crash recovery.

        Returns a dict suitable for embedding in the PnL checkpoint JSON.
        On restart the factory passes this dict to :meth:`restore_state` so
        peak equity, triggered flag, and day-start equity survive restarts.
        """
        return {
            "triggered": self._triggered,
            # Persist the trip reason so `last_trigger_reason` survives the
            # restart — the reconciliation auto-clear gate depends on it
            # (2026-06-05 stuck-latch fix). None when not triggered.
            "trigger_reason": self.last_trigger_reason,
            "peak_equity_cents": self._peak_equity_cents,
            "current_equity_cents": self._current_equity_cents,
            "day_start_equity_cents": self._day_start_equity_cents,
            "current_day": self._current_day,
            "consecutive_errors": self._consecutive_errors,
        }

    def restore_state(self, state: dict) -> None:
        """Restore state from a checkpoint dict.

        This is the counterpart to :meth:`snapshot_state`. Silently
        ignores missing keys for forward compatibility (old checkpoints
        won't have kill_switch state).

        Validates restored values to prevent corrupted checkpoints from
        disabling drawdown protection (audit C8).
        """
        if not state:
            return
        if "triggered" in state:
            self._triggered = bool(state["triggered"])
        # Recover the trip reason so the recon auto-clear gate works after a
        # restart. Only meaningful while triggered; a non-triggered restore
        # leaves it None (and the property guards on _triggered anyway).
        if "trigger_reason" in state and state["trigger_reason"]:
            self._restored_trigger_reason = str(state["trigger_reason"])
        if "peak_equity_cents" in state:
            val = int(state["peak_equity_cents"])
            if val > 0:
                self._peak_equity_cents = val
            else:
                logger.warning("Ignoring invalid peak_equity_cents=%d from checkpoint", val)
        if "current_equity_cents" in state:
            val = int(state["current_equity_cents"])
            if val > 0:
                self._current_equity_cents = val
            else:
                logger.warning("Ignoring invalid current_equity_cents=%d from checkpoint", val)
        if "day_start_equity_cents" in state:
            val = int(state["day_start_equity_cents"])
            if val > 0:
                self._day_start_equity_cents = val
            else:
                logger.warning("Ignoring invalid day_start_equity_cents=%d from checkpoint", val)
        if "current_day" in state:
            self._restore_day(str(state["current_day"]))
        if "consecutive_errors" in state:
            self._consecutive_errors = max(0, int(state["consecutive_errors"]))
        # Ensure peak >= current (prevents drawdown bypass)
        if self._peak_equity_cents < self._current_equity_cents:
            logger.warning(
                "Correcting peak < current (%d < %d) from checkpoint",
                self._peak_equity_cents,
                self._current_equity_cents,
            )
            self._peak_equity_cents = self._current_equity_cents

        if self._triggered:
            logger.warning(
                "Kill switch restored in TRIGGERED state — trading halted "
                "until manual reset. Peak=$%.2f, current=$%.2f",
                self._peak_equity_cents / 100,
                self._current_equity_cents / 100,
            )

    def _restore_day(self, restored: str) -> None:
        """Adopt a checkpointed day key, or decide what an unreadable one means.

        **A key on this book's basis** is adopted verbatim. If its date is past,
        the next :meth:`update_equity` rolls and re-anchors, which is correct
        because a day really did pass.

        **A key this book cannot interpret** — untagged (written before day keys
        carried a basis) or tagged with a different one — cannot be adopted as-is:
        the next comparison would read a day roll and re-anchor the budget to
        current equity. Between 20:00 and 24:00 Eastern that is mid-slate, the
        deploy itself handing a losing book a fresh budget.

        But replacing it with *today's* key strands the day-start anchor, and that
        is its own defect: the book would measure a new day's budget against an old
        day's equity, and since the daily-loss check runs BEFORE the day reset, a
        book that lost money before going down trips on its first update. A false
        halt whose reason misdescribes its cause.

        So when the stored date is unambiguously in the past, we keep the DATE and
        re-tag it with this book's basis. The ordinary roll path then handles it
        exactly as it handles a tagged key — no second re-anchoring mechanism, no
        new branch in ``update_equity``.

        "Unambiguously" means two or more days back. An untagged key is
        UTC-derived, so the event it describes falls on this book's day ``D``,
        ``D-1`` or ``D+1``; inside that window we fall back to today's key and hold
        the anchor, which fails toward halting — the safe direction.

        **A key on this basis dated AFTER today** is the one shape "adopted
        verbatim" gets wrong. A forward-skewed host clock, a restored backup, a
        hand edit: the next :meth:`update_equity` compares its own key against the
        future one, reads a day roll, and re-anchors the budget inside the live
        session — the mid-slate re-anchor this whole mechanism exists to prevent.
        The reset script already refuses a future key (``_day_has_rolled`` is an
        ordering); the restore path now does too. It is clamped to today's key
        with the anchor HELD, which fails toward halting.
        """
        today = civil_day(datetime.now(UTC), self._basis)
        own = f"{today.isoformat()}@{self._basis.name}"

        parsed = self._parse_day_key(restored)
        if parsed is not None and parsed[1] == self._basis.name:
            if parsed[0] > today:
                self._current_day = own
                logger.warning(
                    "kill switch: checkpoint day %r is on this book's basis (%s) but %d "
                    "day(s) AHEAD of today — adopting %r and HOLDING the restored "
                    "day-start budget of $%.2f, because adopting a future key makes the "
                    "next equity update read a day roll and re-anchor mid-session",
                    restored,
                    self._basis.name,
                    (parsed[0] - today).days,
                    self._current_day,
                    self._day_start_equity_cents / 100,
                )
                return
            self._current_day = restored
            return

        # Parse the date part on its own, NOT via _parse_day_key. An untagged key
        # has no "@" at all, so a parser that requires the tag returns None for it
        # — and the untagged key is the migration case this branch exists to
        # handle. Requiring the tag makes the staleness test dead code for the only
        # inputs that reach it in production.
        day_part = restored.partition("@")[0]
        try:
            stored_date: _date | None = _date.fromisoformat(day_part)
        except ValueError:
            stored_date = None

        # Signed, deliberately: a stored date AHEAD of today gives a negative
        # difference, which is not >= 2 and so falls through to the hold branch
        # below. Wrapping this in abs() would re-tag a future foreign key with this
        # basis and invite exactly the mid-session roll the clamp above refuses.
        if stored_date is not None and (today - stored_date).days >= 2:
            self._current_day = f"{stored_date.isoformat()}@{self._basis.name}"
            logger.warning(
                "kill switch: checkpoint day %r is not on this book's basis (%s) but is "
                "%d days old — re-tagging it as %r so the ordinary day roll re-anchors "
                "the budget, rather than measuring a new day against a stale anchor",
                restored,
                self._basis.name,
                (today - stored_date).days,
                self._current_day,
            )
            return

        self._current_day = own
        logger.warning(
            "kill switch: checkpoint day %r is not on this book's basis (%s) — adopting "
            "%r and HOLDING the restored day-start budget of $%.2f, because this may "
            "still be the same session the key was written in",
            restored,
            self._basis.name,
            self._current_day,
            self._day_start_equity_cents / 100,
        )

    def trigger(self, reason: str) -> KillSwitchEvent:
        """Public: manually activate the kill switch (e.g. supervisor emergency)."""
        return self._trigger(
            reason=reason,
            value=0.0,
            threshold=0.0,
            positions_open=0,
            orders_open=0,
        )

    def _trigger(
        self,
        reason: str,
        value: float,
        threshold: float,
        positions_open: int,
        orders_open: int,
    ) -> KillSwitchEvent:
        """Internal: activate the kill switch."""
        event = KillSwitchEvent(
            reason=reason,
            trigger_value=value,
            threshold=threshold,
            equity_at_trigger_cents=self._current_equity_cents,
            peak_equity_cents=self._peak_equity_cents,
            positions_open=positions_open,
            orders_open=orders_open,
        )

        self._triggered = True
        self._trigger_event = event
        # A live event supersedes any reason recovered from a checkpoint.
        self._restored_trigger_reason = None
        self._events.append(event)

        logger.critical(
            "KILL SWITCH TRIGGERED: %s (value=%s, threshold=%s, equity=$%.2f)",
            reason,
            format_trigger_metric(reason, value),
            format_trigger_metric(reason, threshold),
            self._current_equity_cents / 100,
        )

        # Audit R-P0-1 / postmortem P1 §7. Persist the trip BEFORE invoking
        # the user-provided on_trigger callback so a callback exception
        # doesn't prevent the durable record. Both writes are best-effort —
        # persistence failure must never propagate, because the trip itself
        # (self._triggered = True above) is the load-bearing invariant.
        self._persist_trip(event, reason=reason, value=value, threshold=threshold)

        # Audit 2026-05-21 L1: best-effort consult against the lessons
        # table — surface the N most recent matching lessons inline with
        # the trip log so the operator (or OpenClaw advisor) sees prior
        # incident context without a manual lookup. Wrapped in
        # `lookup_by_topic` which catches all errors → on PG outage,
        # missing table, or test env without DB this is a silent no-op.
        try:
            from sibyl.learning.lessons import lookup_by_topic

            consulted = lookup_by_topic(topic=reason, limit=5)
            if consulted:
                logger.info(
                    "KILL SWITCH consult: %d prior lessons for reason=%r",
                    len(consulted),
                    reason,
                )
                for prior in consulted:
                    logger.info(
                        "  lesson #%s (%s): %s",
                        prior.get("id"),
                        prior.get("created_at"),
                        prior.get("summary"),
                    )
        except Exception:  # noqa: BLE001 — advisory forensic enrichment; a failure must not block the trip
            logger.warning("KillSwitch lessons-consult failed", exc_info=True)

        if self._on_trigger is not None:
            try:
                self._on_trigger(event)
            except Exception:  # noqa: BLE001 — callback is third-party; its failure must not block the trip
                logger.warning("Kill switch on_trigger callback failed", exc_info=True)

        return event

    def _persist_trip(
        self,
        event: KillSwitchEvent,
        *,
        reason: str,
        value: float,
        threshold: float,
    ) -> None:
        """Write the trip to audit JSONL + PG event bus.

        Audit R-P0-1 / postmortem P1 §7. The 2026-05-13 outage's
        ``halt with reason=null`` black hole was caused by neither
        persistence layer being wired — a trip in the destructor path
        left nothing queryable. Wiring both here closes that gap.

        Defensive: each call is wrapped so a single layer's failure
        doesn't lose the other. The kill-switch state in memory
        (``self._triggered``) is the source of truth; these writes are
        for cross-process observability and forensics, not for the trip
        itself.
        """
        # Best-effort grab of the current trace_id from structlog
        # contextvars — when the trip fires inside a LiveTrader poll
        # cycle (audit §4 — 2,583 of 18,844 prod trades.jsonl lines
        # carry one) this lets analysts join the kill row against
        # the originating signal trace. None during teardown / restart.
        trace_id: str | None = None
        try:
            import structlog.contextvars

            ctx = structlog.contextvars.get_contextvars()
            tid = ctx.get("trace_id")
            if isinstance(tid, str):
                trace_id = tid
        except Exception:  # noqa: BLE001 — forensic enrichment only; trace_id stays None (expected during teardown)
            # Debug, not warning: a missing trace_id is the documented norm on
            # teardown/restart (no active LiveTrader poll), so this must not be
            # noisy — but it is no longer a silent `pass`.
            logger.debug("KillSwitch: trace_id contextvar unavailable for trip row", exc_info=True)

        # Audit JSONL — both the dedicated KILL_SWITCH event AND a
        # companion RISK_CHECK event (layer="KillSwitch", approved=False)
        # so the Live-page risk-gates panel surfaces the trip. See
        # AuditTrail.log_kill_switch for the dual-write rationale.
        try:
            if self._audit_trail is not None:
                self._audit_trail.log_kill_switch(
                    reason=reason,
                    equity_cents=event.equity_at_trigger_cents,
                    trigger_value=value,
                    threshold=threshold,
                    domain=self._domain,
                )
        except Exception:  # noqa: BLE001 — observability write; in-memory trip is SoT, must not be lost
            logger.warning(
                "KillSwitch: audit_trail.log_kill_switch failed",
                exc_info=True,
            )

        # PG sibyl_events — closes postmortem P1 §7. Subscribers + replayers
        # of the event bus see kill-switch trips on channel="kill_switch".
        try:
            if self._event_bus is not None:
                self._event_bus.publish_kill_switch(
                    reason=reason,
                    value=value,
                    threshold=threshold,
                    equity_at_trigger_cents=event.equity_at_trigger_cents,
                    peak_equity_cents=event.peak_equity_cents,
                    positions_open=event.positions_open,
                    orders_open=event.orders_open,
                    domain=self._domain,
                    trace_id=trace_id,
                )
        except Exception:  # noqa: BLE001 — observability write; in-memory trip is SoT, must not be lost
            logger.warning(
                "KillSwitch: event_bus.publish_kill_switch failed",
                exc_info=True,
            )
