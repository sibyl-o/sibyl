"""Sleeve producer primitives — the sizing authority, and the smoke trade.

WHY THIS EXISTS
---------------
The ADR-023 Phase-4 producer tier never worked. Measured 2026-08-17: of 11
pre-registered arms, 9 had never placed a single order in the campaign's life,
and the 2 that did (`gamma_scalp`, `butterfly`) destroyed their NAV in 8 days
and were killed. Full post-mortem:
``docs/audits/2026-08-17-dx-paper-deep-dive-and-producer-plan.md``.

Two failures produced that outcome, and this module exists to make each one
unrepresentable rather than merely fixed:

1. **The sizing authority was the wrong number.** Orders were sized against the
   SHARED ~$97.8k broker equity instead of the sleeve's $10k measurement base,
   while `max_position_pct = 8.0` parsed as a fraction (800%). The effective
   per-position ceiling was $978,147 on a $97,815 account. ``max_order_notional_cents``
   makes the sleeve base the authority and lets broker equity only REDUCE it.

2. **Nothing refused the order at the last moment.** Config was the only guard,
   and config was wrong. ``assert_max_loss_within_sleeve`` runs in the order
   path, immediately before submit, on a max loss the caller must compute. It
   is deliberately redundant with config validation, because config parsing
   will be wrong again some day and the order path is the last place that can
   say no.

THE SMOKE TRADE
---------------
A producer that is "active" proves nothing — `sibyl-dx-paper` cycled 390 times
placing zero orders while reporting healthy. ``smoke_trade`` is the admission
test: submit one real minimal order, poll it to a terminal state, and return
what actually happened. A producer that cannot complete it is not a producer,
and its sleeve must not accrue measurement rows.

All money is integer cents (`.claude/rules/positions-ledger.md`).
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, Protocol
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

# Fraction of the sleeve base a SINGLE position may risk. A fraction in (0, 1],
# never a whole percent — the unit confusion that read 8.0 as 800% is the
# reason this constant lives in code with a test rather than in a TOML
# (#1859, lint at scripts/check_risk_pct_units.py).
SIZING_CAP_PCT = 0.10


class SleeveSizingError(RuntimeError):
    """An order that must never reach the broker."""


def max_order_notional_cents(*, sleeve_base_cents: int, broker_equity_cents: int) -> int:
    """Largest notional a single position may take, in integer cents.

    ``min(sleeve_base, broker_equity) * SIZING_CAP_PCT``. The asymmetry is the
    whole point:

    * broker equity ABOVE the base is ignored — a sleeve cannot borrow the
      account's size just because the account is large. That is precisely how a
      $10k sleeve came to hold $39,886 of exposure;
    * broker equity BELOW the base does reduce it — sizing against a base the
      account can no longer fund is fictional in the other direction.

    A non-positive base raises rather than returning 0: a zero cap is
    indistinguishable from a legitimate no-trade decision, and a non-positive
    base is exactly the state that froze `control_1n` for a month.
    """
    if not isinstance(sleeve_base_cents, int) or isinstance(sleeve_base_cents, bool):
        raise SleeveSizingError(f"sleeve base must be integer cents, got {sleeve_base_cents!r}")
    if sleeve_base_cents <= 0:
        raise SleeveSizingError(
            f"non-positive sleeve base ({sleeve_base_cents}c) — refusing to size an order; "
            "returns are undefined on a non-positive base and a 0 cap would look like a no-trade"
        )
    effective = min(sleeve_base_cents, max(0, int(broker_equity_cents)))
    return int(effective * SIZING_CAP_PCT)


def assert_max_loss_within_sleeve(*, max_loss_cents: int, sleeve_base_cents: int) -> None:
    """Refuse, in the order path, any order that can lose more than the cap.

    ``max_loss_cents`` is the caller's COMPUTED worst case for the structure
    (for a long single leg, the premium paid). Deliberately redundant with
    config validation: config was the only guard in 2026-07 and it was wrong,
    so this is the assertion that would still have refused the order.
    """
    if not isinstance(max_loss_cents, int) or isinstance(max_loss_cents, bool):
        raise SleeveSizingError(f"max loss must be integer cents, got {max_loss_cents!r}")
    cap = max_order_notional_cents(
        sleeve_base_cents=sleeve_base_cents, broker_equity_cents=sleeve_base_cents
    )
    if max_loss_cents > cap:
        raise SleeveSizingError(
            f"REFUSED: max loss {max_loss_cents}c exceeds the sleeve cap {cap}c "
            f"({SIZING_CAP_PCT:.0%} of a {sleeve_base_cents}c base). This assertion is the "
            "last line before the broker — see the 2026-07 sizing incident."
        )


# The AGGREGATE complement to the per-order cap above. Panel finding
# (2026-08-18, two legs independently, confirmed against source): every order
# passed its 10%-of-sleeve check and nothing bounded their SUM — one position
# per day at 25-50 DTE accumulates to ~30 concurrent spreads, ~128% of the
# sleeve in defined risk, each individually legal. The 2026-07 incident
# ($39,886 of exposure on a $10k sleeve) was the same shape: locally-legal
# decisions, unbounded sum. Value frozen by §9 amendment #2.
AGGREGATE_OPEN_RISK_CAP_PCT = 0.10


def max_open_risk_cents(*, sleeve_base_cents: int) -> int:
    """Largest summed worst case the arm's OPEN book may reach, integer cents."""
    return int(sleeve_base_cents * AGGREGATE_OPEN_RISK_CAP_PCT)


def _all_legs_expired(symbol: str, cutoff: date) -> bool:
    """True ONLY when every leg is provably dead.

    Every non-empty leg must parse AND have expired strictly before ``cutoff``.
    The first version collected only the PARSEABLE expiries, so a row with one
    expired-parseable leg and one corrupt leg aged out on the subset — quietly
    releasing budget while a leg of unknown expiry might still be live (panel,
    5 of 7 legs, round 2). Fail-closed means ALL legs, not the legible ones.
    """
    from sibyl.trading.sleeves.options_sleeve import _occ_expiry

    legs = [s for s in symbol.split("+") if s]
    if not legs:
        return False  # no information is not evidence of death
    parsed = [_occ_expiry(s) for s in legs]
    if any(e is None for e in parsed):
        return False  # an unparseable leg is a bug upstream, not a licence
    return max(e for e in parsed if e is not None) < cutoff


def _latest_per_session(outcomes: Iterable[SessionOutcome], *, arm: str) -> list[SessionOutcome]:
    """Collapse to the LAST row per session date — a resolution supersedes.

    ``_already_produced`` makes a second row per (arm, date) unreachable from
    the runner today, but risk accounting must not depend on that invariant
    staying true: the planned reconciler resolves an ``unknown`` by APPENDING a
    superseding terminal row, because the log is append-only and history is
    never edited. Two rows for one session are one position; the later row is
    what became of it.
    """
    latest: dict[str, SessionOutcome] = {}
    for o in outcomes:
        if o.arm == arm:
            latest[o.session_date] = o
    return list(latest.values())


def has_unresolved_partial(outcomes: Iterable[SessionOutcome], *, arm: str, as_of: str) -> bool:
    """Is there a partial fill whose legs may still be live?

    A partial records ``failed`` with max loss 0 — deliberately, because the
    number would describe a hedge that does not exist — which made it INVISIBLE
    to the aggregate cap: a possibly-naked short leg priced as a flat book, the
    cap's one true unbounding path (panel, 5 of 7 legs). A naked short's worst
    case EXCEEDS the plan's max loss, so no number can bound it; the only
    honest gate is to refuse all new risk while the residue may be live.

    The marker is a NON-EMPTY ``symbol`` on a ``failed`` row — the runner
    stamps the legs onto exactly the failures that leave residue, and a plain
    rejection (flat book, broker answered) stays unstamped so it never blocks.
    Self-clearing at leg expiry, the same bound the cap uses, because no
    human-resolution mechanism exists yet.
    """
    cutoff = date.fromisoformat(as_of)
    return any(
        o.status == "failed" and o.symbol and not _all_legs_expired(o.symbol, cutoff)
        for o in _latest_per_session(outcomes, arm=arm)
    )


def open_risk_cents(outcomes: Iterable[SessionOutcome], *, arm: str, as_of: str) -> int:
    """Sum of the arm's open positions' worst cases, from its OWN session rows.

    The broker's positions endpoint is deliberately NOT the source: the paper
    account is shared across strategies, and this cap must never charge one arm
    for another's book. The session log is the arm's own account of what it did.

    What counts as open:

    * ``filled`` rows — a position until every leg expires;
    * ``unknown`` rows — a MAYBE-live position. Not-knowing must cost budget,
      never grant it: treating an unknown as flat is the phantom-flat lie with
      a budget attached. It ages out at expiry exactly like a fill (with
      ``time_in_force=day`` the true exposure is far shorter; expiry is the
      bound we can prove from the row alone).

    A row ages out only when EVERY leg is provably dead — all legs parse and
    all expired strictly before ``as_of`` (the expiry day itself still counts,
    matching the sleeve settlement convention). Any unparseable leg holds the
    row open forever: we write these symbols ourselves, so unparseable means a
    bug upstream, and unparseable risk is counted, not waved through. Rows are
    first collapsed last-wins per session date, so a future superseding
    resolution row replaces its predecessor instead of double-charging.

    Partial fills are NOT modelled: a partial records ``failed`` with max loss
    0 because the number would describe a hedge that does not exist. It is
    non-green, breaks the streak, and demands a human — this function does not
    pretend to price an undefined-risk position.
    """
    cutoff = date.fromisoformat(as_of)
    total = 0
    for o in _latest_per_session(outcomes, arm=arm):
        if o.status not in ("filled", "unknown"):
            continue
        if o.max_loss_cents <= 0:
            continue  # nothing computable to count (legacy rows carry 0)
        if o.symbol and _all_legs_expired(o.symbol, cutoff):
            continue  # every leg provably dead strictly before as_of
        total += o.max_loss_cents
    return total


@dataclass(frozen=True)
class SmokeResult:
    """What a producer's admission test actually did. Never a bare bool.

    ``ok`` is True only when an order reached a terminal FILLED state. Every
    other field is the evidence, so a failure can be diagnosed without
    re-running it — the ``doctor/probe.py`` convention that a verdict ships the
    values it was derived from.
    """

    ok: bool
    reason: str
    symbol: str = ""
    order_id: str = ""
    submitted_qty: int = 0
    limit_price_cents: int = 0
    max_loss_cents: int = 0
    terminal_status: str = ""
    # The BROKER's id, distinct from the client id in ``order_id``. Polling the
    # wrong one 404s — see the note in ``smoke_trade``.
    exchange_order_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "reason": self.reason,
            "symbol": self.symbol,
            "order_id": self.order_id,
            "submitted_qty": self.submitted_qty,
            "limit_price_cents": self.limit_price_cents,
            "max_loss_cents": self.max_loss_cents,
            "terminal_status": self.terminal_status,
            "exchange_order_id": self.exchange_order_id,
        }


class _OrderPort(Protocol):
    async def place_options_order(
        self, symbol: str, side: Any, qty: int, limit_price_cents: int, *, order_id: str = ""
    ) -> Any: ...

    async def get_order(self, order_id: str) -> Any: ...


# Terminal broker states. `filled` is the ONLY one that means the producer
# produced; the rest are terminal failures, and a non-terminal state that never
# resolves is a timeout (also a failure). Nothing here may resolve to success
# by default — the whole point is that silence stopped meaning healthy.
_TERMINAL_OK = "filled"
_TERMINAL_BAD = frozenset({"canceled", "cancelled", "rejected", "expired", "done_for_day"})

# One contract. The admission test proves the PATH works; it must never be a
# position large enough to matter to the sleeve it is admitting.
_SMOKE_QTY = 1

# OCC contract multiplier — premium is quoted per share, risked per contract.
_CONTRACT_MULTIPLIER = 100


async def smoke_trade(
    broker: _OrderPort,
    *,
    symbol: str,
    limit_price_cents: int,
    sleeve_base_cents: int,
    max_polls: int = 30,
    poll_interval_s: float = 2.0,
) -> SmokeResult:
    """Submit ONE minimal order and poll it to a terminal state.

    This is a producer's admission test, not a strategy. It answers exactly one
    question — *can this producer actually place an order that fills?* —
    because "the unit is active" demonstrably does not: `sibyl-dx-paper` ran
    390 cycles placing zero orders while reporting healthy.

    A long single leg is used deliberately: its worst case is the premium paid,
    so ``max_loss`` is exact rather than modelled, and the sizing assertion
    below has something real to refuse.

    Never raises on broker trouble — an unreachable broker is a FAILED
    admission, which is a result the caller must record, not an exception that
    aborts a health sweep. It DOES raise ``SleeveSizingError`` before
    submitting, because an oversized order must not reach the broker at all.
    """
    max_loss_cents = int(limit_price_cents) * _SMOKE_QTY * _CONTRACT_MULTIPLIER
    # Before the broker, always. Config was the only guard in 2026-07.
    assert_max_loss_within_sleeve(
        max_loss_cents=max_loss_cents, sleeve_base_cents=sleeve_base_cents
    )

    base = SmokeResult(
        ok=False,
        reason="",
        symbol=symbol,
        submitted_qty=_SMOKE_QTY,
        limit_price_cents=int(limit_price_cents),
        max_loss_cents=max_loss_cents,
    )

    from dataclasses import replace

    try:
        from sibyl.markets.base import Side

        order = await broker.place_options_order(
            symbol, Side.BUY, _SMOKE_QTY, int(limit_price_cents), order_id=""
        )
    except Exception as exc:  # noqa: BLE001 — a failed admission is a RESULT
        logger.warning("smoke trade: submission failed for %s: %s", symbol, exc)
        return replace(base, reason=f"submission failed: {exc}")

    # An Alpaca order has TWO ids and they are not interchangeable:
    # `order_id` here is the CLIENT id (what we sent, or one Alpaca minted for
    # us) and `exchange_order_id` is the broker's own. `/v2/orders/{id}` accepts
    # ONLY the broker's. Polling the client id returns 404, which a live run on
    # 2026-08-17 proved: the order FILLED while this function reported
    # "poll failed: Not found: /v2/orders/9cac5dc5-...". Every unit test passed,
    # because the fake broker returned one id for both fields — a fake that does
    # not model the real API's shape cannot catch a bug about that shape.
    client_order_id = str(getattr(order, "order_id", "") or "")
    poll_id = str(getattr(order, "exchange_order_id", "") or "") or client_order_id
    status = str(getattr(order, "status", "") or "")
    base = replace(
        base,
        order_id=client_order_id,
        exchange_order_id=str(getattr(order, "exchange_order_id", "") or ""),
        terminal_status=status,
    )

    import asyncio as _asyncio

    for _ in range(max_polls):
        low = status.lower()
        if low == _TERMINAL_OK:
            return replace(base, ok=True, reason="filled", terminal_status=low)
        if low in _TERMINAL_BAD:
            return replace(base, reason=f"terminal without a fill: {low}", terminal_status=low)
        if poll_interval_s:
            await _asyncio.sleep(poll_interval_s)
        try:
            order = await broker.get_order(poll_id)
        except Exception as exc:  # noqa: BLE001
            return replace(base, reason=f"poll failed: {exc}", terminal_status=status)
        status = str(getattr(order, "status", "") or "")
        base = replace(base, terminal_status=status.lower())

    return replace(
        base,
        reason=f"timed out after {max_polls} polls still in '{status}' — not a fill",
        terminal_status=status.lower(),
    )


# ---------------------------------------------------------------------------
# SESSIONS — the five-green-sessions gate (plan step 3)
# ---------------------------------------------------------------------------

# A no-trade outcome is only an OBSERVATION if the producer can say WHY. If any
# string counted, "ok" would count and the gate would be decorative — so the
# vocabulary is closed and pre-declared. It deliberately includes the
# unflattering codes: those are the ones a real producer actually hits, and a
# vocabulary that only admits flattering outcomes teaches the producer to lie.
NO_TRADE_REASONS = frozenset(
    {
        "no_signal",  # the rule evaluated and declined — the honest common case
        "risk_blocked",  # a gate refused it (sizing, max-loss, kill switch)
        "quote_unavailable",  # no usable NBBO to price against
        "market_closed",  # ran outside RTH
        "insufficient_capital",  # sleeve base cannot fund the smallest structure
        "position_limit",  # the arm already holds its permitted exposure
    }
)

# Consecutive sessions an arm must produce before it may be REGISTERED as a
# campaign member. Five is the plan's number; the point is that it is checked
# against sessions, not runs, and BEFORE a 30-day window is committed to an arm.
REQUIRED_GREEN_SESSIONS = 5

# How far behind ``as_of`` the arm's most recent session may be before its
# evidence is stale. One business day, because the gate runs in the morning
# BEFORE that day's session — so "ran yesterday" is normal operation while
# "ran five weeks ago" is a producer that has stopped.
MAX_SESSION_LAG_BDAYS = 1

# How many of the required green sessions may be `quote_unavailable`. Panel
# finding (6/7): market data breaks on Tuesday, the producer appends
# `quote_unavailable` Wed-Fri, and the gate sees five green days while the
# thing has been dead for 80% of the window. A streak of "I could not read the
# market" is not evidence that a producer WORKS — but one bad data day must not
# disqualify a working one either, so the bar is a cap rather than a ban.
MAX_QUOTE_UNAVAILABLE_IN_STREAK = 2


@dataclass(frozen=True)
class SessionOutcome:
    """What one producer session actually did. A fill, or a coded refusal.

    ``status`` and ``reason`` are separate fields on purpose: borrowing a
    legitimate no-trade code must not launder a crash into a green session.
    """

    session_date: str
    arm: str
    status: str  # "filled" | "no_trade" | "failed"
    reason: str
    symbol: str = ""
    exchange_order_id: str = ""
    filled_qty: int = 0
    max_loss_cents: int = 0

    @property
    def green(self) -> bool:
        """Did this session PRODUCE?

        A fill counts only if contracts actually moved — "filled, 0 contracts"
        is "the service is active" wearing better clothes, and that phrase is
        exactly what 40 days of phantom evidence was built on.
        """
        if self.status == "filled":
            return self.filled_qty > 0
        if self.status == "no_trade":
            return self.reason in NO_TRADE_REASONS
        return False

    @property
    def explain(self) -> str:
        """Why this session is or is not green, in the row itself."""
        if self.green:
            return f"{self.arm} {self.session_date}: GREEN ({self.status}/{self.reason})"
        if self.status == "no_trade" and self.reason not in NO_TRADE_REASONS:
            return (
                f"{self.arm} {self.session_date}: NOT green — no_trade reason "
                f"{self.reason!r} is not one of the declared codes "
                f"({', '.join(sorted(NO_TRADE_REASONS))})"
            )
        if self.status == "filled":
            return (
                f"{self.arm} {self.session_date}: NOT green — filled with "
                f"{self.filled_qty} contracts"
            )
        return f"{self.arm} {self.session_date}: NOT green — status {self.status!r}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_date": self.session_date,
            "arm": self.arm,
            "status": self.status,
            "reason": self.reason,
            "symbol": self.symbol,
            "exchange_order_id": self.exchange_order_id,
            "filled_qty": self.filled_qty,
            "max_loss_cents": self.max_loss_cents,
            # Derived, but written down: a reader must be able to see the
            # verdict WITH the values it came from, without re-deriving it.
            "green": self.green,
        }


def append_session(path: Path, outcome: SessionOutcome) -> None:
    """Append one session to the durable log. APPEND-ONLY, deliberately.

    The evidence a gate reads must not be rewritable by the thing it judges, so
    a re-run adds a row rather than replacing one. ``green_session_streak``
    resolves same-session duplicates on read (last write wins), which keeps the
    fix-and-retry case honest without letting the log be edited.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as fh:
        fh.write(json.dumps(outcome.to_dict()) + "\n")


def load_sessions(path: Path) -> list[SessionOutcome]:
    """Read the session log, skipping corrupt lines rather than dying on them."""
    if not path.exists():
        return []
    out: list[SessionOutcome] = []
    try:
        text = path.read_text()
    except (OSError, UnicodeDecodeError):
        return []
    for i, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
            out.append(
                SessionOutcome(
                    session_date=str(row["session_date"]),
                    arm=str(row["arm"]),
                    status=str(row["status"]),
                    reason=str(row.get("reason") or ""),
                    symbol=str(row.get("symbol") or ""),
                    exchange_order_id=str(row.get("exchange_order_id") or ""),
                    filled_qty=int(row.get("filled_qty") or 0),
                    max_loss_cents=int(row.get("max_loss_cents") or 0),
                )
            )
        except (ValueError, KeyError, TypeError):
            logger.warning("producer sessions: corrupt line %d in %s — skipped", i, path)
    return out


def _business_days_between(earlier: date, later: date) -> int:
    """Weekdays strictly after ``earlier`` up to and including ``later``.

    Fri→Mon is 1. Deliberately calendar-only: market holidays are NOT modelled,
    so a holiday reads as a gap and breaks a streak. That errs toward demanding
    more evidence, which is the correct direction for a gate that authorizes
    committing a 30-day measurement window.

    The day-stepping loop is O(days) but BOUNDED: ``date.fromisoformat`` cannot
    produce a year past 9999, so the worst case a corrupt log can force is
    2026→9999, measured at 0.28s. Slow, not a hang — left simple on purpose,
    since an arithmetic rewrite would trade an auditable loop for a formula
    that has to be re-proved.
    """
    if later <= earlier:
        return 0
    n = 0
    cur = earlier
    while cur < later:
        cur = date.fromordinal(cur.toordinal() + 1)
        if cur.weekday() < 5:
            n += 1
    return n


def _not_future(iso: str, cutoff: date) -> bool:
    """Is this session date on or before ``cutoff``? Unparseable stays (the
    streak loop refuses it on its own terms, which keeps that logic in one
    place)."""
    try:
        return date.fromisoformat(iso) <= cutoff
    except ValueError:
        return True


def green_session_streak(
    outcomes: Iterable[SessionOutcome],
    *,
    arm: str | None = None,
    as_of: str | None = None,
) -> int:
    """Consecutive green SESSIONS ending at the most recent one.

    Three deliberate choices, each closing a way to fake five:

    * counted from the END, not the best run anywhere in history — a gate must
      read the CURRENT state, and ten green sessions followed by a failure means
      the arm is broken now;
    * a SKIPPED session breaks the streak. Counting log entries instead of
      sessions would let five runs spread over a month with silent gaps satisfy
      "five consecutive sessions", and a session the producer never ran is
      missing, not green. Adjacency is business-day adjacency, so a weekend is
      not a gap (the same argument the returns writer makes about NAV rows);
    * duplicate rows for one session collapse to the LAST one — a retry inside
      a session is one observation, so five reruns in an afternoon cannot clear
      a five-session gate, while a producer that failed, was fixed, and then
      filled still had a green session.
    """
    # PANEL FINDING (openai, glm): the function neither took an arm nor
    # partitioned by one, so five consecutive dates contributed by five
    # DIFFERENT arms produced a streak of 5 — and the gate registers ONE arm.
    # Same-date rows from different arms also collided in the dedup dict, so
    # whichever was read last silently decided both arms' history.
    by_date: dict[str, SessionOutcome] = {}
    for o in outcomes or ():
        if arm is not None and o.arm != arm:
            continue
        by_date[o.session_date] = o  # last write wins within a session

    # PANEL FINDING (7/7): `date.fromisoformat` accepts any calendar date and
    # nothing checked it against today, so five FUTURE-dated green rows on
    # consecutive business days cleared the gate with sessions that have not
    # happened. A future row is DISREGARDED rather than fatal — clock skew must
    # not destroy legitimate evidence either.
    cutoff: date | None = None
    if as_of is not None:
        try:
            cutoff = date.fromisoformat(as_of)
        except ValueError as exc:
            raise ValueError(f"as_of must be an ISO date, got {as_of!r}") from exc
        by_date = {d: o for d, o in by_date.items() if _not_future(d, cutoff)}
    streak = 0
    prev: date | None = None
    for iso in sorted(by_date, reverse=True):
        try:
            day = date.fromisoformat(iso)
        except ValueError:
            break
        if prev is not None and _business_days_between(day, prev) != 1:
            break  # a session the producer never ran is missing, not green
        if not by_date[iso].green:
            break
        streak += 1
        prev = day
    return streak


# The exchange whose calendar day defines a session. UTC is WRONG here: UTC
# midnight falls at 19:00/20:00 ET, inside the US trading day's after-hours
# window, so two runs ten minutes apart one evening would land on two different
# UTC dates and `green_session_streak` would count one market session twice.
MARKET_TZ = ZoneInfo("America/New_York")


class MarketSessionError(ValueError):
    """An instant that cannot be placed on a market session."""


def market_session_date(when: datetime) -> str:
    """The US market session date for an instant, as ``YYYY-MM-DD``.

    Derived from US/Eastern, never from UTC — see ``MARKET_TZ``. The offset
    follows DST rather than being a fixed -4, because a hardcoded offset is
    wrong for roughly half the year.

    A NAIVE datetime is refused rather than assumed into a zone: guessing is
    exactly how the boundary bug gets back in, and the guess would be silent.

    This is the CALENDAR session date, not a trading-hours check. Whether the
    market was open is a separate question the producer answers with a
    ``market_closed`` no-trade reason; conflating the two would make a
    legitimately-closed-day observation unrecordable.
    """
    if when.tzinfo is None or when.tzinfo.utcoffset(when) is None:
        raise MarketSessionError(
            f"refusing to derive a session date from the naive datetime {when!r}: "
            "a naive instant cannot be placed on a market session, and assuming a "
            "timezone is how the UTC-midnight boundary bug returns silently."
        )
    return when.astimezone(MARKET_TZ).date().isoformat()


# ---------------------------------------------------------------------------
# REGISTRATION — a liveness streak is not a trading record
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RegistrationVerdict:
    """May this arm be registered as a campaign member, and on what evidence.

    Ships the values it was derived from (the ``doctor/probe.py`` convention),
    so a reader can disagree with the verdict without re-running it.
    """

    arm: str
    as_of: str
    green_streak: int
    verified_fills: int
    required_streak: int
    may_register: bool
    reason: str


def _is_verified_fill(o: SessionOutcome, *, sleeve_base_cents: int) -> bool:
    """Does this session record a fill that can be BELIEVED?

    A ``filled`` row is a claim until it carries the two things that make it
    checkable:

    * an EXCHANGE order id — without it there is nothing to reconcile against,
      and anything could write ``status=filled, filled_qty=1`` into the log;
    * a positive max loss WITHIN the sleeve cap. Zero means nobody computed the
      worst case, and an uncomputed max loss cannot be checked against the cap
      at all. A fill that BREACHED the cap is evidence of a sizing failure, not
      of a working producer, and must never be the thing that unlocks a
      measurement window.
    """
    if o.status != "filled" or o.filled_qty <= 0:
        return False
    if not o.exchange_order_id.strip():
        return False
    cap = max_order_notional_cents(
        sleeve_base_cents=sleeve_base_cents, broker_equity_cents=sleeve_base_cents
    )
    return 0 < o.max_loss_cents <= cap


def evaluate_registration(
    outcomes: Iterable[SessionOutcome],
    *,
    arm: str,
    as_of: str,
    sleeve_base_cents: int = 1_000_000,
) -> RegistrationVerdict:
    """Two independent questions, both of which must pass.

    The plan's step 3 requires BOTH a five-session streak and a first trade:
    *"never again commit a 30-day window to an arm that has not traded."* But a
    coded ``no_trade`` day is legitimately green — an arm that evaluated its
    rule and declined has produced a real observation — so five quiet days gave
    a perfect streak from an arm that had never placed an order. That is
    exactly the state 9 of 11 arms were in for 40 days.

    The two are kept SEPARATE rather than folded into one definition of
    "green", deliberately. Making a quiet day non-green would discard a real
    observation and would pressure a producer into trading for the sake of the
    gate — which is how you get 51 buys of the same contract. So: liveness is
    measured by the streak, capability by the trading record, and registration
    needs both.

    A fill ANYWHERE in the arm's history counts toward the trading record, not
    only inside the streak window: an arm that traded in July, went quiet, and
    has now produced five clean sessions genuinely has demonstrated it can
    trade. Recency is the streak's job.

    STALENESS is checked here rather than inside ``green_session_streak``,
    which stays a pure count. The streak is measured from the arm's OWN last
    session, so five green sessions ending five weeks ago still return 5 —
    correct as a measurement, wrong as a gate. Registration commits a 30-day
    window STARTING NOW, so the evidence has to be about a producer running
    now, not one that was. One business day of lag is normal operation (the
    gate runs in the morning, before that day's session).
    """
    rows = [o for o in outcomes or () if o.arm == arm]
    streak = green_session_streak(rows, arm=arm, as_of=as_of)

    cutoff = date.fromisoformat(as_of)
    dated = [o.session_date for o in rows if _not_future(o.session_date, cutoff)]
    last_session = max(dated) if dated else ""
    lag = _business_days_between(date.fromisoformat(last_session), cutoff) if last_session else None
    stale = lag is not None and lag > MAX_SESSION_LAG_BDAYS
    fills = [
        o
        for o in rows
        if _not_future(o.session_date, cutoff)
        and _is_verified_fill(o, sleeve_base_cents=sleeve_base_cents)
    ]
    claimed = [o for o in rows if o.status == "filled" and o.filled_qty > 0]

    # Only the sessions inside the counted window matter here.
    in_window = sorted(
        (o for o in rows if _not_future(o.session_date, cutoff)),
        key=lambda o: o.session_date,
    )[-REQUIRED_GREEN_SESSIONS:]
    blind = [o for o in in_window if o.reason == "quote_unavailable"]
    too_blind = streak >= REQUIRED_GREEN_SESSIONS and len(blind) > MAX_QUOTE_UNAVAILABLE_IN_STREAK

    if too_blind:
        reason = (
            f"{arm}'s {streak}-session streak contains {len(blind)} quote_unavailable "
            f"sessions (max {MAX_QUOTE_UNAVAILABLE_IN_STREAK}). A streak of 'I could not "
            "read the market' is not evidence that a producer works — it is consistent "
            "with the producer being dead and its data feed broken"
        )
    elif stale:
        reason = (
            f"{arm}'s evidence is STALE: its most recent session is {last_session}, {lag} "
            f"business days before {as_of} (max {MAX_SESSION_LAG_BDAYS}). A streak is measured "
            "from the arm's own last session, so a producer that stopped weeks ago still "
            "reports a perfect one — and registration commits a window starting NOW"
        )
    elif streak < REQUIRED_GREEN_SESSIONS and not fills:
        reason = (
            f"{arm} has a {streak}-session streak (needs {REQUIRED_GREEN_SESSIONS}) and has "
            "never placed a verified order"
        )
    elif streak < REQUIRED_GREEN_SESSIONS:
        reason = (
            f"{arm} has {len(fills)} verified fill(s) but only a {streak}-session streak "
            f"(needs {REQUIRED_GREEN_SESSIONS} consecutive)"
        )
    elif not fills and not claimed:
        reason = (
            f"{arm} has a clean {streak}-session streak but has NEVER PLACED AN ORDER — a "
            "liveness streak is not a trading record, and committing a 30-day measurement "
            "window to an untraded arm is the mistake this gate exists to prevent"
        )
    elif not fills:
        cap = max_order_notional_cents(
            sleeve_base_cents=sleeve_base_cents, broker_equity_cents=sleeve_base_cents
        )
        reason = (
            f"{arm} has a clean {streak}-session streak and {len(claimed)} claimed fill(s), but "
            f"no VERIFIED fill: each must carry an exchange order id and a max loss in "
            f"(0, {cap}c]. A fill with no broker evidence is a claim; one over the cap is a "
            "sizing failure"
        )
    else:
        reason = (
            f"{arm} may register: {streak} consecutive green sessions and {len(fills)} "
            f"verified fill(s) as of {as_of}"
        )

    return RegistrationVerdict(
        arm=arm,
        as_of=as_of,
        green_streak=streak,
        verified_fills=len(fills),
        required_streak=REQUIRED_GREEN_SESSIONS,
        may_register=(
            streak >= REQUIRED_GREEN_SESSIONS and bool(fills) and not stale and not too_blind
        ),
        reason=reason,
    )
