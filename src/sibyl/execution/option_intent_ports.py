"""Wire the OptionExecutionEngine's injected ports to real components (Phase 3 / WS-D).

The :class:`~sibyl.execution.option_execution_engine.OptionExecutionEngine` (#800)
is deliberately decoupled — its ``risk_check`` / ``spot_provider`` / ``broker_submit``
are injected. These factories produce those ports from the concrete pieces:

* **spot**   ← the canonical book (:class:`~sibyl.ipc.book_state.BookReader`, #796)
* **risk**   ← the KillSwitch (system halt) + the multi-leg net-Greeks checker (#799)
* **broker** ← a dry-run shim here (D0); a live options-order client replaces it.

Risk note (the deliberate design call): an option **execution** intent is not a
binary prediction :class:`~sibyl.trading.signal.Signal`, so it does **not** go
through ``RiskManager.check_signal``'s prediction-oriented layers — CVaR / drift /
feature-health assume a ``model_prob``/``edge`` signal and don't apply to a hedge
order. The gates that *do* apply to an execution intent are the **KillSwitch**
(is the system halted?) and the **multi-leg net-Greeks cap** (is the resulting
combination jointly naked?) — which is exactly what :func:`build_intent_risk_check`
enforces. The TTL + stale-spot + idempotency gates live in the engine itself.
"""

from __future__ import annotations

from sibyl.execution.option_execution_engine import (
    BrokerSubmit,
    LegFill,
    RiskCheck,
    RiskVerdict,
    SpotProvider,
)
from sibyl.ipc.book_state import BookPosition, BookReader
from sibyl.ipc.message import OptionIntent, OptionIntentLeg
from sibyl.risk.kill_switch import KillSwitch
from sibyl.risk.multi_leg_option_limits import MultiLegOptionLimitChecker

#: US-listed options are 100 shares/contract.
_OPTION_MULTIPLIER = 100


def book_spot_provider(reader: BookReader) -> SpotProvider:
    """A :data:`SpotProvider` that reads the canonical book's ``spot_by_underlying``.

    Returns ``None`` (→ the engine's fail-closed stale-spot reject) when the book
    is absent or carries no spot for the underlying.
    """

    def _spot(underlying: str) -> int | None:
        book = reader.read()
        if book is None:
            return None
        return book.spot_by_underlying.get(underlying)

    return _spot


def leg_to_book_position(leg: OptionIntentLeg, *, leg_group_id: str) -> BookPosition:
    """Project an intent leg to a :class:`BookPosition` for the net-Greeks check.

    Signed quantity: ``BUY`` → ``+``, ``SELL`` → ``−``. Carries the intent's
    ``leg_group_id`` so the proposed legs net against any existing same-group
    book positions (e.g. the underlying hedge).
    """
    signed_qty = leg.quantity if leg.side == "BUY" else -leg.quantity
    return BookPosition(
        instrument_id=f"option:{leg.symbol}",
        quantity=signed_qty,
        avg_price_cents=leg.limit_price_cents,
        multiplier=_OPTION_MULTIPLIER,
        kind="option",
        leg_group_id=leg_group_id,
        underlying=leg.underlying,
        option_type=leg.option_type,
        strike_cents=leg.strike_cents,
        expiry=leg.expiry,
    )


def build_intent_risk_check(
    *,
    kill_switch: KillSwitch,
    multi_leg_checker: MultiLegOptionLimitChecker,
    book_reader: BookReader,
) -> RiskCheck:
    """A :data:`RiskCheck` = KillSwitch halt + multi-leg net-Greeks.

    The multi-leg checker nets the proposed intent legs against the existing book
    (its Greeks pricer was injected when the checker was built) so a combination
    that's jointly naked is blocked. Either gate failing **quarantines** the
    intent with a reason — the engine writes a ``rejected`` ack, never a silent
    drop.
    """

    def _check(intent: OptionIntent) -> RiskVerdict:
        if kill_switch.is_triggered:  # @property — system halted
            return RiskVerdict(approved=False, reason="kill_switch:triggered")
        book = book_reader.read()
        existing = list(book.positions) if book is not None else []
        spot = book.spot_by_underlying if book is not None else {}
        proposed = [
            leg_to_book_position(leg, leg_group_id=intent.leg_group_id) for leg in intent.legs
        ]
        res = multi_leg_checker.check_with_proposed(existing, proposed, spot_by_underlying=spot)
        if not res.approved:
            return RiskVerdict(approved=False, reason=f"multi_leg:{res.reason}")
        return RiskVerdict(approved=True)

    return _check


def dry_run_broker_submit(*, fill: bool = True) -> BrokerSubmit:
    """A paper/dry-run :data:`BrokerSubmit` — accepts each leg at its limit.

    For the D0 dry-run (no live exchange; NN off). A live exchange shim replaces
    this with a real options-order client that returns the broker order id +
    actual filled quantity.
    """

    def _submit(leg: OptionIntentLeg, intent: OptionIntent) -> LegFill:
        return LegFill(
            accepted=True,
            broker_order_id=f"dryrun-{intent.intent_id}-{leg.symbol}",
            filled_quantity=leg.quantity if fill else 0,
        )

    return _submit
