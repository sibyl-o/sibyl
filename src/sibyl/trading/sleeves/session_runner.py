"""One arm, one session: rule -> order -> poll -> per-leg fills -> log -> outcome.

The last piece of the producer rebuild
(``docs/audits/2026-08-17-dx-paper-deep-dive-and-producer-plan.md`` step 3).
Everything it orchestrates already exists and is independently verified; this
runs once per session and either produces a fill or records exactly why it did
not.

THE INVARIANT: **every** path out of ``run_session`` records a
``SessionOutcome``. `sibyl-dx-paper` cycled 390 times placing zero orders while
reporting healthy, and a session that ends without a row is that failure
exactly — a missing row is indistinguishable from a producer that never ran. So
there is no early ``return`` here that skips the write, and no exception type
that escapes without one.

WHAT IS AND IS NOT GREEN. A fill is green. A CODED decline is green — an arm
that evaluated its rule and refused has produced a real observation, and that
includes an order correctly refused by the sleeve cap. A crash, a broker
rejection, or an order that never reaches a terminal state is NOT green:
reporting any of those as a coded decline would let a permanently broken arm
accrue a perfect liveness streak, which is precisely what
``evaluate_registration`` exists to catch.

The strategy RULE is an injected port on purpose. What the arm trades is a
pre-registration decision frozen by a §9 amendment; the orchestration around it
is not, and must be testable without a market.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from sibyl.exchanges.alpaca.client import (
    OptionLeg,
    _price_string_to_cents,
    multileg_trade_log_legs,
)
from sibyl.execution.options_trade_log import append_trade_log_entry
from sibyl.markets.base import Order, Side
from sibyl.trading.sleeves.broker_seam import SleeveBroker
from sibyl.trading.sleeves.producer import (
    SessionOutcome,
    SleeveSizingError,
    append_session,
    assert_max_loss_within_sleeve,
    has_unresolved_partial,
    load_sessions,
    market_session_date,
    max_open_risk_cents,
    open_risk_cents,
)

logger = logging.getLogger(__name__)

DEFAULT_SLEEVE_BASE_CENTS = 1_000_000  # $10,000

# Marks an order whose handle came from RECOVERY rather than from a submit
# response. It still gets polled; it simply has no `Order` object.
_RECOVERED = "recovered"

# Broker states that end the poll. `filled` is the ONLY producing one; the rest
# are terminal failures, and a state that never resolves is also a failure.
# Nothing here may resolve to success by default.
_TERMINAL_OK = "filled"
_TERMINAL_BAD = frozenset({"canceled", "cancelled", "rejected", "expired", "done_for_day"})

# Recovery sentinels. NOT_FOUND is a FACT (the broker answered); UNREACHABLE
# is the absence of one. `failed` is justified by the first and not by the
# second — 7 of 7 review legs rejected collapsing them.
NOT_FOUND = "not_found"
UNREACHABLE = "unreachable"


_SIDES = {"buy": Side.BUY, "sell": Side.SELL}


def as_option_legs(legs: Iterable[Any]) -> list[OptionLeg]:
    """Plan dicts -> the wire's ``OptionLeg``. The conversion session zero needed.

    FOUND LIVE 2026-08-17, the first time this ran against the real broker:
    ``AttributeError: 'dict' object has no attribute 'ratio_qty'``. A
    ``TradePlan`` carries dicts — serializable, loggable, and what a rule
    naturally produces — while ``place_multileg_options_order`` takes
    ``OptionLeg``. The legs were passed straight through, so the producer could
    never have placed a single order. Every unit test passed because their fake
    brokers accept dicts.

    The conversion lives at the WIRE BOUNDARY on purpose: a plan should stay
    serializable so it can be logged and replayed, and ``OptionLeg`` is an
    Alpaca type. Idempotent, so a caller that already built wire types is not
    punished.

    An unrecognised side is REFUSED rather than guessed — guessing is how a
    spread silently becomes a naked position.
    """
    out: list[OptionLeg] = []
    for leg in legs or ():
        if isinstance(leg, OptionLeg):
            # Idempotent, but NOT a bypass: a pre-built wire type gets the same
            # refusals a dict would, or "already an OptionLeg" becomes a way to
            # smuggle a malformed leg past validation.
            _check_leg(leg.symbol, leg.ratio_qty)
            out.append(leg)
            continue
        if not isinstance(leg, dict):
            raise ValueError(
                f"leg type {type(leg).__name__} is neither a dict nor an OptionLeg: {leg!r}"
            )
        raw = leg.get("side")
        side = _SIDES.get(str(raw or "").strip().lower())
        if side is None:
            raise ValueError(
                f"unrecognised leg side {raw!r} — refusing to guess, because guessing "
                "is how a spread silently becomes a naked position"
            )
        # `or 1` ONLY for an absent ratio. Absent means an ordinary 1:1 leg;
        # a PRESENT-but-invalid ratio is an error and must not be repaired.
        raw_ratio = leg.get("ratio_qty")
        ratio = 1 if raw_ratio is None else _int_ratio(raw_ratio)
        symbol = str(leg.get("symbol") or "").strip()
        _check_leg(symbol, ratio)
        out.append(OptionLeg(symbol=symbol, side=side, ratio_qty=ratio))
    return out


def _int_ratio(raw: Any) -> int:
    try:
        return int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"leg ratio_qty {raw!r} is not an integer") from exc


def _check_leg(symbol: str, ratio: int) -> None:
    """Refuse what the client would refuse — REFUSE, never repair.

    The original conversion wrote ``max(1, int(... or 1))`` and
    ``str(... or "")``, which quietly repaired malformed input: a
    ``ratio_qty`` of 0 or -2 became 1, and an empty symbol passed through. A
    coercion UPSTREAM of a validator means the validator never sees the bad
    value — so a 1x2 spread whose second leg carried ``ratio_qty=0`` would
    silently become 1x1, half the intended size on that leg with a different
    risk profile and no error anywhere. A single empty symbol also slips the
    client's duplicate check (``["", "B"]`` has no repeats) and would reach the
    broker.

    That is the same class as the bug this whole conversion exists to fix — a
    wrong value travelling silently to the wire — so the repair must not
    reintroduce it.
    """
    if not symbol:
        raise ValueError(
            "leg symbol is empty — a single empty symbol slips the duplicate-symbol "
            "check and would reach the broker"
        )
    if ratio <= 0:
        raise ValueError(
            f"leg {symbol} has ratio_qty={ratio}; the client refuses a non-positive ratio, "
            "and clamping it here would silently resize the position (a 1x2 becoming 1x1)"
        )


@dataclass(frozen=True)
class TradePlan:
    """What the rule decided to trade, with its worst case already computed.

    ``max_loss_cents`` is the caller's own number rather than something derived
    here: only the rule knows the structure's payoff, and a max loss the order
    path cannot check is a max loss nobody checked.
    """

    legs: Sequence[dict]
    qty: int
    net_price_cents: int
    side: Side
    max_loss_cents: int
    underlying: str = ""
    metadata: dict = field(default_factory=dict)


# The broker surface is DECLARED once in broker_seam (P5) — the inline
# protocol this replaced carried `legs: Any`, the exact parameter of the
# leg-conversion bug, unchecked.
_Broker = SleeveBroker


def _already_produced(sessions_path: Path, *, arm: str, session_date: str) -> bool:
    """Has this arm ALREADY produced a green session today?

    Idempotency on the money path: a timer that double-fires, or an operator
    re-run, must not double the position. Deliberately keyed on GREEN, not on
    "any row" — a session that failed has no position to double, and a
    fix-and-retry is exactly the recovery the append-only log records. Wedging
    a broken arm until tomorrow would be the wrong trade.
    """
    return any(
        o.arm == arm and o.session_date == session_date and o.green
        for o in load_sessions(sessions_path)
    )


def _filled_packages(legs: Sequence[dict]) -> int:
    """How many complete PACKAGES filled, normalised by each leg's ratio.

    A package is complete iff EVERY leg reached ``qty x ratio_qty``, so the
    count is the minimum over legs of ``filled_qty // ratio``. Taking the max
    (the original) reports the most optimistic leg: a 1x2 ratio spread filling
    fully would read as 2 packages, and a short-only fill would read as a
    complete one.
    """
    if not legs:
        return 0
    per_leg: list[int] = []
    for leg in legs:
        filled = int(leg.get("filled_qty") or 0)
        qty = int(leg.get("qty") or 0)
        # `qty` is already packages x ratio, so the ratio is recoverable only
        # when both are known; fall back to treating the leg as 1:1.
        ratio = 1
        if qty > 0 and filled > 0:
            ratio = max(1, qty // max(1, _packages_hint(legs)))
        per_leg.append(filled // max(1, ratio))
    return max(0, min(per_leg))


def _packages_hint(legs: Sequence[dict]) -> int:
    """Smallest per-leg qty, which is the package count when any ratio is 1."""
    qtys = [int(leg.get("qty") or 0) for leg in legs if int(leg.get("qty") or 0) > 0]
    return min(qtys) if qtys else 1


async def _recover_by_client_id(
    broker: Any,
    client_order_id: str,
    *,
    arm: str,
    not_found_exceptions: tuple[type[BaseException], ...] = (),
) -> dict | str:
    """Ask the broker what became of the order, by the id WE control.

    Returns the raw payload, or one of two SENTINELS. The distinction is the
    point: it previously returned ``None`` for both "the broker answered, no
    such order" and "I could not reach the broker", and the caller turned both
    into ``failed``. Only the first justifies that word.

    ``not_found_exceptions`` is declared by the CALLER because only the adapter
    knows which of its vendor's errors mean absence — this repo's own history
    is full of assumptions about vendors, and guessing here would be another.
    Anything not declared is treated as unreachable, which is the conservative
    epistemic direction: not-knowing is never downgraded to a fact.

    It defaults to EMPTY, not to ``(LookupError,)``. That earlier default was a
    trap panel review caught: ``KeyError`` and ``IndexError`` are ``LookupError``
    subclasses, so an adapter's own parsing bug — a bare ``data["id"]`` against
    an unexpected response shape — was read as the BROKER answering "no such
    order" and recorded ``failed``. A bug in the code making the claim became
    evidence for the claim. With an empty default the only way to assert a
    confirmed absence is to name the vendor's exact exception type.
    """
    fn = getattr(broker, "get_order_by_client_id", None)
    if fn is None:
        return UNREACHABLE  # cannot ask is not the same as answered-no
    try:
        payload = await fn(client_order_id)
    except not_found_exceptions as exc:
        # The broker ANSWERED, and the answer was "no such order". That is a
        # fact, and `failed` is justified by it.
        logger.info("%s: broker has no record of %s (%s)", arm, client_order_id, exc)
        return NOT_FOUND
    except Exception as exc:  # noqa: BLE001 — could not ask
        # NOT the same as "no such order". Collapsing the two is what made an
        # unreachable broker indistinguishable from a confirmed absence, and
        # `failed` then asserted something the producer could not justify.
        logger.warning("%s: recovery by client id %s UNREACHABLE (%s)", arm, client_order_id, exc)
        return UNREACHABLE
    if not isinstance(payload, dict):
        return UNREACHABLE
    logger.info(
        "%s: recovered order %s by client id — broker says %s",
        arm,
        payload.get("id"),
        payload.get("status"),
    )
    return payload


async def run_session(
    *,
    arm: str,
    rule: Any,
    broker: _Broker,
    now: datetime,
    sessions_path: Path,
    trade_log_path: Path,
    sleeve_base_cents: int = DEFAULT_SLEEVE_BASE_CENTS,
    max_polls: int = 30,
    poll_interval_s: float = 2.0,
    no_quote_exceptions: tuple[type[BaseException], ...] = (),
    not_found_exceptions: tuple[type[BaseException], ...] = (),
) -> SessionOutcome:
    """Run one session for one arm and record what happened.

    Returns the recorded ``SessionOutcome``; also appends it to
    ``sessions_path``. Never raises for an operational failure — a failure IS
    an outcome and has to be written down. It DOES raise on a naive ``now``,
    because a session that cannot be dated cannot be recorded correctly, and
    guessing the timezone is how the UTC-midnight double-count returns.
    """
    session_date = market_session_date(now)  # raises on naive — see the docstring

    def _record(outcome: SessionOutcome) -> SessionOutcome:
        append_session(sessions_path, outcome)
        logger.info("session %s", outcome.explain)
        return outcome

    def _no_trade(reason: str) -> SessionOutcome:
        return _record(
            SessionOutcome(session_date=session_date, arm=arm, status="no_trade", reason=reason)
        )

    def _unknown(reason: str, *, symbol: str = "", max_loss_cents: int = 0) -> SessionOutcome:
        """Record what the producer does NOT know, rather than asserting a flat
        book. Non-green by construction (``green`` refuses any status outside
        filled/no_trade), so the gate is unchanged and no streak is built on
        not-knowing.

        ``symbol``/``max_loss_cents`` carry what MAY be live — the structure's
        legs and its computed worst case — so the aggregate risk cap can charge
        the unknown against the budget. An unknown that costs nothing is a
        maybe-live position priced as a flat one."""
        logger.error("%s: UNKNOWN outcome — %s", arm, reason)
        return _record(
            SessionOutcome(
                session_date=session_date,
                arm=arm,
                status="unknown",
                reason=reason,
                symbol=symbol,
                max_loss_cents=max_loss_cents,
            )
        )

    def _failed(reason: str, *, symbol: str = "") -> SessionOutcome:
        """``symbol`` is stamped ONLY on failures that leave RESIDUE — legs that
        may be live (a partial fill). A non-empty symbol on a failed row is the
        machine-readable marker `has_unresolved_partial` blocks new risk on, so
        a plain rejection (flat book, broker answered) must stay unstamped or
        every rejection would freeze the arm."""
        return _record(
            SessionOutcome(
                session_date=session_date, arm=arm, status="failed", reason=reason, symbol=symbol
            )
        )

    if _already_produced(sessions_path, arm=arm, session_date=session_date):
        logger.info("%s already produced a green session on %s — skipping", arm, session_date)
        return _no_trade("position_limit")

    # --- decide ------------------------------------------------------------
    try:
        plan = await rule(arm=arm, now=now, sleeve_base_cents=sleeve_base_cents)
    except no_quote_exceptions as exc:  # caller-declared "no usable market"
        logger.info("%s: no usable quote (%s)", arm, exc)
        return _no_trade("quote_unavailable")
    except Exception as exc:  # noqa: BLE001 — a crash is an outcome, not a decline
        logger.warning("%s: rule FAILED", arm, exc_info=True)
        return _failed(f"rule raised {type(exc).__name__}: {exc}")

    if plan is None:
        return _no_trade("no_signal")

    # --- refuse ------------------------------------------------------------
    # The last line before the broker, deliberately redundant with whatever the
    # rule believes: config was the only guard in 2026-07 and config was wrong.
    try:
        assert_max_loss_within_sleeve(
            max_loss_cents=plan.max_loss_cents, sleeve_base_cents=sleeve_base_cents
        )
    except SleeveSizingError as exc:
        logger.warning("%s: plan REFUSED by the sleeve cap — %s", arm, exc)
        return _no_trade("risk_blocked")

    # An unresolved PARTIAL blocks everything. Its legs may include a naked
    # short whose worst case exceeds any plan's max loss, so it cannot be
    # priced into the aggregate sum below — the only honest gate is refusal
    # until the residue's legs expire (panel round 2, 5 of 7 legs: the cap's
    # one true unbounding path).
    prior_sessions = load_sessions(sessions_path)
    if has_unresolved_partial(prior_sessions, arm=arm, as_of=session_date):
        logger.warning("%s: REFUSED — an unresolved PARTIAL fill's legs may still be live", arm)
        return _no_trade("risk_blocked")

    # The AGGREGATE cap. The check above bounds ONE order; nothing bounded the
    # sum, and one position per day at 25-50 DTE accumulates — ~30 concurrent
    # spreads is ~128% of the sleeve, every order individually legal (panel
    # finding, 2 of 7 legs; the 2026-07 incident was this shape one level
    # down). Open risk is read from the arm's OWN session rows because the
    # broker account is shared across strategies. `unknown` rows count: a
    # maybe-live position must cost budget, never be priced as flat.
    open_risk = open_risk_cents(prior_sessions, arm=arm, as_of=session_date)
    aggregate_cap = max_open_risk_cents(sleeve_base_cents=sleeve_base_cents)
    if open_risk + plan.max_loss_cents > aggregate_cap:
        logger.warning(
            "%s: plan REFUSED by the AGGREGATE risk cap — open %sc + new %sc > cap %sc",
            arm,
            open_risk,
            plan.max_loss_cents,
            aggregate_cap,
        )
        return _no_trade("position_limit")

    # --- submit ------------------------------------------------------------
    client_order_id = f"{arm}-{session_date}"
    # What an `unknown` row will report as maybe-live: the plan's legs and its
    # computed worst case. From the PLAN, not the payload — the whole point of
    # `unknown` is that no payload can be trusted to exist.
    plan_symbol = "+".join(
        sorted(
            str(leg.get("symbol", "")) if isinstance(leg, dict) else getattr(leg, "symbol", "")
            for leg in plan.legs
        )
    )
    payload: dict = {}
    status = ""

    # Convert BEFORE the submit try, so a malformed plan is not reported as a
    # broker failure. Panel finding (kimi): evaluating `as_option_legs(...)` as
    # an argument put its ValueError inside the submit `except`, so the log said
    # "order submission FAILED" and the outcome said "submit raised" for
    # something that never reached the broker — misattribution that would send
    # the next debugger at the network instead of the rule.
    #
    # It stays NON-GREEN, deliberately, against a 2-of-7 minority who wanted
    # `risk_blocked`. A malformed plan is a producer BUG, not a risk refusal,
    # and `risk_blocked` is green: a strategy emitting a bad side every day
    # would record green sessions daily, complete the five-session streak, and
    # register the arm having submitted zero orders ever.
    try:
        wire_legs = as_option_legs(plan.legs)
    except (ValueError, TypeError) as exc:
        logger.warning("%s: plan REFUSED before submit — %s", arm, exc)
        return _failed(f"invalid plan, refused before submit: {exc}")

    try:
        # `Order | str`: the _RECOVERED sentinel rides this variable on the
        # recovery path (predates the typed seam; the sentinel IS the design).
        order: Order | str = await broker.place_multileg_options_order(
            legs=wire_legs,
            qty=plan.qty,
            net_price_cents=plan.net_price_cents,
            side=plan.side,
            order_id=client_order_id,
        )
    except Exception as exc:  # noqa: BLE001
        # A SUBMIT THAT RAISES IS NOT PROOF THE ORDER WAS NEVER PLACED.
        #
        # `AlpacaClient._request` retries the identical body on TimeoutException
        # up to MAX_RETRIES=3, and POST /v2/orders is not idempotent. A read
        # timeout means the request may have been DELIVERED and only the
        # response lost — the broker then rejects the retry with
        # "client_order_id must be unique" (measured live 2026-08-17), and that
        # rejection is what surfaces here. Returning `_failed` on it strands a
        # live filled position with no trade-log entry, no ledger booking and no
        # NAV impact, permanently: `_already_produced` gates on a GREEN row and
        # the client id is stable, so every same-day retry rejects too.
        #
        # This is the identical hole `_recover_by_client_id` was written to
        # close on the POLL path; it was simply never wired one line earlier.
        # Found by the fake-vs-real audit, because every hand-written fake in
        # this repo raises BEFORE recording the order, so a submit exception
        # really did mean nothing was placed — and the suite could only confirm
        # that belief.
        logger.warning("%s: order submission raised — checking by client id", arm, exc_info=True)
        recovered = await _recover_by_client_id(
            broker, client_order_id, arm=arm, not_found_exceptions=not_found_exceptions
        )
        if not isinstance(recovered, dict):
            if recovered is NOT_FOUND:
                # The broker answered: nothing was placed. `failed` is a fact.
                return _failed(f"submit raised {type(exc).__name__}: {exc}")
            # We do not know whether an order exists. Saying `failed` would
            # assert a flat book we cannot see. (An `assert isinstance` would
            # narrow this too, but it evaporates under `python -O` and the
            # narrowing would go with it.)
            return _unknown(
                f"submit raised {type(exc).__name__} and the broker was UNREACHABLE for "
                f"recovery of {client_order_id} — an order may be live and unrecorded",
                symbol=plan_symbol,
                max_loss_cents=plan.max_loss_cents,
            )
        logger.warning(
            "%s: submit raised (%s) but the broker HAS the order — recovering",
            arm,
            type(exc).__name__,
        )
        payload = recovered
        status = str(payload.get("status") or "").lower()
        poll_id = str(payload.get("id") or "") or client_order_id
        # A recovered order is POLLED like any other, not trusted as-is: a
        # recovered `accepted`/`new`/`partially_filled` used to record `failed`
        # with nothing written, so it could fill later untracked.
        order = _RECOVERED

    # The BROKER's id. Polling the client id 404s — the two-ID bug the first
    # live smoke trade exposed by reporting "not found" on a FILLED order.
    # `order is _RECOVERED` means the handle came from the recovery path, so
    # there is no `Order` object to read an id from — but the order is polled
    # exactly like any other, because a recovered non-terminal one is still
    # working. (This comment previously said recovery meant "nothing left to
    # poll", which was true of the code it was written for and false of this.)
    if order is not _RECOVERED:
        poll_id = str(getattr(order, "exchange_order_id", "") or "") or str(
            getattr(order, "order_id", "") or ""
        )

        # --- poll to terminal ----------------------------------------------
        payload = {}
        status = ""
    if status not in (_TERMINAL_OK, *_TERMINAL_BAD):
        for _ in range(max_polls):
            if poll_interval_s:
                await asyncio.sleep(poll_interval_s)
            try:
                fetched = await broker.get_order_raw(poll_id)
            except Exception as exc:  # noqa: BLE001 — one bad poll is not the verdict
                logger.warning("%s: poll failed (%s)", arm, exc)
                continue
            if not isinstance(fetched, dict):
                # `payload.get(...)` used to sit OUTSIDE this try, so a non-dict
                # response threw AttributeError straight out of run_session: no
                # session row, no trade-log entry, and a live order that nothing
                # records — the worst outcome this module can produce, caused by
                # the very code meant to prevent it.
                #
                # Concrete and reachable: an Order carrying neither
                # `exchange_order_id` nor `order_id` leaves poll_id EMPTY, and
                # `GET /v2/orders/` with no id is Alpaca's LIST endpoint, which
                # answers with a JSON array. Treated as a failed poll and never
                # as data — element 0 is somebody else's order, and harvesting a
                # `filled` from it would manufacture a green session.
                logger.warning(
                    "%s: poll of %s returned %s, not an order object",
                    arm,
                    poll_id or "<empty id>",
                    type(fetched).__name__,
                )
                continue
            payload = fetched
            status = str(payload.get("status") or "").lower()
            if status == _TERMINAL_OK or status in _TERMINAL_BAD:
                break

    if status != _TERMINAL_OK:
        # RECOVERY, before concluding anything. Measured against the live API
        # 2026-08-17: Alpaca rejects a re-used client_order_id
        # ("client_order_id must be unique"), and `client_order_id` here is a
        # stable f"{arm}-{session_date}". That combination is what stops a
        # same-session retry from doubling a live position — but it also means
        # that if the order FILLED while polling failed, the retry is rejected
        # and the session stays permanently not-green while a real position
        # sits with no trade-log entry and no NAV impact. An untracked position
        # is strictly worse than a missed session.
        #
        # So: never conclude "did not fill" without asking once more by the id
        # WE control. The exchange id can be unknown (the submit response may
        # have been lost); the client id cannot.
        recovered = await _recover_by_client_id(
            broker, client_order_id, arm=arm, not_found_exceptions=not_found_exceptions
        )
        if isinstance(recovered, dict):
            payload = recovered
            status = str(payload.get("status") or "").lower()
            poll_id = str(payload.get("id") or "") or poll_id

    # --- record whatever ACTUALLY moved, green or not ----------------------
    # The ledger records REALITY; the gate separately refuses to COUNT it.
    #
    # This used to return on a non-fill BEFORE appending, which meant a
    # PARTIALLY filled package — short leg filled, long leg not — left a real
    # NAKED SHORT position at the broker that the trade log never learned
    # about, so the sleeve NAV simply omitted it. A session reading red is
    # recoverable; an untracked live position with undefined risk is not.
    legs = multileg_trade_log_legs(payload)
    leg_fills = [int(leg.get("filled_qty") or 0) for leg in legs]
    any_filled = any(q > 0 for q in leg_fills)
    all_filled = bool(leg_fills) and all(q > 0 for q in leg_fills)
    partial = any_filled and not all_filled

    # PACKAGES filled, not contracts. Panel finding (7/7): `max(filled_qty)`
    # picks the most OPTIMISTIC leg, which is the worst possible aggregation
    # for exactly the case that matters — a 1x2 ratio spread filling completely
    # is ONE package even though a leg shows 2 contracts, and a short-only fill
    # would have read as a complete package. A package is complete iff every
    # leg reached qty x ratio, so the count is the MINIMUM normalised by ratio.
    packages_filled = _filled_packages(legs)

    # The ACTUAL net fill price, not the one we asked for. Panel finding (6/7,
    # ranked #1 by one leg) and my own 2026-08-17 data proves it: submitted at
    # 0.34, filled at -0.52. Booking the plan would record a 52c error on a
    # trade whose entire credit was 52c — and every NAV/PSR/DSR figure is
    # computed downstream of this number. Falls back to the plan only when the
    # broker reported no package price, which is missing data rather than a
    # licence to fabricate.
    # ABS of the package price. `_price_string_to_cents` rejects negatives on
    # purpose — for a LEG a negative price is meaningless — but for the PACKAGE
    # a negative IS the credit ("-0.52" = 52c received), so the sign is stripped
    # here rather than the value discarded. `fill_price_cents` on the trade-log
    # entry is a magnitude, matching Order.price_cents.
    raw_pkg = payload.get("filled_avg_price")
    fill_cents = _price_string_to_cents(str(raw_pkg).lstrip("-") if raw_pkg is not None else None)
    booked_price_cents = fill_cents or abs(plan.net_price_cents)

    if any_filled:
        append_trade_log_entry(
            trade_log_path,
            request_id=client_order_id,
            strategy=arm,
            underlying=plan.underlying,
            legs=legs,
            # "partial" so the ledger and any reader can tell the difference.
            status="filled" if all_filled else "partial",
            # The PACKAGE price belongs on the entry; the per-leg prices the
            # sleeve ledger actually books from are on the legs above.
            fill_price_cents=booked_price_cents,
            filled_quantity=packages_filled or plan.qty,
            order_id=poll_id,
        )

    if status not in (_TERMINAL_OK, *_TERMINAL_BAD):
        # No TERMINAL answer. Two shapes, one epistemic state:
        #
        #   status set   — STILL WORKING after the poll budget. `time_in_force`
        #                  is `day`, so it runs to the close after we exit.
        #   status EMPTY — we never learned anything: every poll RAISED and
        #                  recovery could not reach the broker either (or the
        #                  broker answered without a `status` field).
        #
        # This branch first read `if status and ...`, which let the EMPTY case
        # fall through to `failed`. That was the worst miss of the set, not a
        # marginal one: by this point the submit has SUCCEEDED, so an order is
        # live, and "did not fill" is a stronger false claim than any of the
        # cases the `unknown` status was added for. Found by probing the fix,
        # not by reading it — the guard looked like a harmless empty-check.
        #
        # A partial fill is NOT handled above any more — it is handled BELOW,
        # after this branch, because a half-filled order that is still working
        # is exactly the case that must not read as "did not fill".
        last_said = status or "NOTHING — every poll and recovery failed"
        so_far = ""
        if any_filled:
            # Name the legs already on the book. This row is a human's cue to
            # reconcile, and "1/2 legs filled" is the difference between
            # checking a position and checking whether one exists at all.
            so_far = f", {sum(1 for q in leg_fills if q > 0)}/{len(leg_fills)} legs filled so far"
        return _unknown(
            f"order {poll_id} reached no terminal state after {max_polls} polls "
            f"(broker last said {last_said}{so_far}) — it may be live and may fill "
            "after this process exits, unrecorded",
            symbol=plan_symbol,
            max_loss_cents=plan.max_loss_cents,
        )

    # From here the broker has given a TERMINAL answer, so leg evidence can be
    # read as fact rather than as a snapshot of something still moving.

    if partial:
        # NOT green, and deliberately not carrying `plan.max_loss_cents`: that
        # number describes a hedge that does not exist. A spread whose long leg
        # never filled is a naked short with undefined risk, and it must never
        # be the fill that unlocks a 30-day measurement window.
        #
        # This check used to run BEFORE the terminal test above, so a WORKING
        # order with one leg filled recorded `failed` — "did not fill" about an
        # order that was still live and whose second leg could fill before the
        # close. Panel review, 4 of 7 legs. It is the same defect the `unknown`
        # status was added for, one branch earlier, and I did not see it because
        # I was reviewing my own diff instead of the function.
        return _failed(
            f"order {poll_id} PARTIALLY filled ({sum(1 for q in leg_fills if q > 0)}"
            f"/{len(leg_fills)} legs, terminal status {status}): the position is NOT the "
            "defined-risk structure that was assessed — recorded in the trade log, "
            "refused by the gate",
            # The residue marker. These legs may be live, and a naked short's
            # worst case EXCEEDS the plan's max loss, so no number can bound it
            # — the aggregate gate refuses ALL new risk until they expire.
            symbol=plan_symbol,
        )

    if status == _TERMINAL_OK and not all_filled:
        # The broker's own terminal answer is `filled`, but no leg evidence
        # supports it — `legs` absent, or every leg reporting zero. The old code
        # fell through and recorded the self-contradicting row
        #
        #     "did not fill: terminal status filled"
        #
        # Missing leg detail is missing EVIDENCE, not proof of no fill, and
        # overriding the broker's answer with our failure to parse it inverts
        # exactly the way that treating a lost submit response as proof of no
        # order did. Per-leg prices only appear on a nested re-fetch at all, so
        # a payload without them is an ordinary shape here, not an anomaly.
        return _unknown(
            f"order {poll_id} is TERMINAL {status} but carries no leg evidence "
            f"({len(leg_fills)} legs readable) — the broker says it filled and this "
            "process cannot confirm the shape of the position",
            symbol=plan_symbol,
            max_loss_cents=plan.max_loss_cents,
        )

    if status != _TERMINAL_OK or not all_filled:
        # A rejection is not the producer DECLINING — it is the producer unable
        # to execute. Coding either this or a timeout as `no_trade` would
        # launder an execution fault into a green session. Recovery answers
        # "what happened", never "please say it filled".
        return _failed(
            f"order {poll_id} did not fill: terminal status {status or 'none (poll timeout)'}"
        )

    filled_qty = packages_filled

    return _record(
        SessionOutcome(
            session_date=session_date,
            arm=arm,
            status="filled",
            reason="filled",
            symbol="+".join(sorted(leg.get("symbol", "") for leg in legs)),
            exchange_order_id=poll_id,
            filled_qty=filled_qty,
            max_loss_cents=plan.max_loss_cents,
        )
    )
