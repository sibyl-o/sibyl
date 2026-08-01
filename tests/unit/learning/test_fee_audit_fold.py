from datetime import UTC, datetime

from sibyl.execution.trade_executor import KALSHI_COSTS
from sibyl.learning.paper_ledger import (
    LedgerEvent,
    fold_to_tracker,
    fold_with_synthetic_fees,
)


def _fill(cid, side, price, qty):
    return LedgerEvent(
        domain="crypto",
        account="paper",
        event_type="fill",
        contract_id=cid,
        side=side,
        quantity=qty,
        price_cents=price,
        fee_cents=0,
        occurred_at=datetime(2026, 6, 10, tzinfo=UTC),
        idempotency_key=cid + side + str(price),
    )


def test_synthetic_fees_reduce_realized_by_total_fee():
    # Kalshi's fee is ceil(0.07*C*P*(1-P)) on the ORDER aggregate:
    # ceil(7 * 100 * 50 * 50 / 10_000) = ceil(175) = 175c per 100-lot fill.
    # (Was 200c under the old round()-per-contract model — 2c x 100.)
    events = [
        _fill("KXBTC-A-B1", "yes", 50, 100),  # fee 175
        _fill("KXBTC-A-B1", "no", 50, 100),  # close; fee 175
    ]
    gross = fold_to_tracker(events, 1_000_000)
    net = fold_with_synthetic_fees(events, 1_000_000, KALSHI_COSTS)
    expected_fees = sum(KALSHI_COSTS.fee_cents(e.price_cents, e.quantity) for e in events)
    assert expected_fees == 350
    assert net._cumulative_fees_cents == 350
    assert gross.realized_pnl_cents - net.realized_pnl_cents == 350
