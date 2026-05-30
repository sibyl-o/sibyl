"""TradeRecorder — write-side wrapper around the ``trades`` table.

Two methods front the table:

* ``record_fill(...)`` — insert a row at decision/fill time with full
  attribution (feature snapshot, model version, active lessons, regime,
  decision path).
* ``mark_settled(trade_id, ...)`` — fill in the outcome columns once
  the contract resolves.

Wiring into existing emit paths (``TradeLogger.log_fill``,
domain-specific simulators, the live order pipeline) is a follow-up.
This commit ships the API + tests so callers can adopt it
incrementally without touching the JSONL/events writes that already
work.

Usage::

    from sibyl.positions import RegimeTagger  # if added later
    from sibyl.positions.trade_recorder import TradeRecorder
    from sibyl.positions.regime import now_tag

    recorder = TradeRecorder()
    trade_id = recorder.record_fill(
        account="paper:economics",
        domain="economics",
        broker="paper",
        contract_id="KXCPI-26MAY-T3.0",
        side="YES",
        qty=37,
        price_cents=55,
        feature_snapshot={"edge_cents": 12, "predicted_prob": 0.62},
        model_version_id="economics_v3",
        active_lesson_ids=[312, 415],
        regime_tag=now_tag("economics"),
        decision_path="should_trade:edge>5cents",
        strategy="kalshi_directional",
    )

    # Later, when the contract settles:
    recorder.mark_settled(
        trade_id=trade_id,
        pnl_cents=4070,
        win=True,
        settle_reason="contract_yes",
    )
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from typing import Any

from sibyl.db import get_db
from sibyl.positions.ledger import VALID_BROKERS, VALID_SIDES

logger = logging.getLogger(__name__)


class TradeRecorder:
    """Append + settle rows in the ``trades`` table."""

    def __init__(self) -> None:
        self._db = get_db()

    def record_fill(
        self,
        *,
        account: str,
        domain: str,
        broker: str,
        contract_id: str,
        side: str,
        qty: int,
        price_cents: int,
        ts: datetime | None = None,
        order_id: str | None = None,
        strategy: str | None = None,
        feature_snapshot: dict[str, Any] | None = None,
        model_version_id: str | None = None,
        active_lesson_ids: list[int] | None = None,
        active_playbook_ids: list[int] | None = None,
        regime_tag: str | None = None,
        decision_path: str | None = None,
        extras: dict[str, Any] | None = None,
    ) -> int:
        """Insert a fill row. Returns the new ``trades.id``.

        ``ts`` defaults to ``now()``. All attribution columns are
        optional — emitters can adopt incrementally. The ledger schema
        check-constraints validate broker/side/qty/price.
        """
        if broker not in VALID_BROKERS:
            raise ValueError(f"unknown broker {broker!r}; expected one of {sorted(VALID_BROKERS)}")
        if side not in VALID_SIDES:
            raise ValueError(f"unknown side {side!r}; expected one of {sorted(VALID_SIDES)}")
        if qty <= 0:
            raise ValueError(f"qty must be > 0, got {qty}")
        if price_cents < 0:
            raise ValueError(f"price_cents must be >= 0, got {price_cents}")

        ts = ts or datetime.now(UTC)
        # Playbook attribution rides in extras (no schema change) so
        # ConditioningEval can later slice lift by playbook alongside lesson.
        extras_payload = dict(extras or {})
        if active_playbook_ids:
            extras_payload["active_playbook_ids"] = [int(p) for p in active_playbook_ids]
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO trades (
                    ts, account, domain, broker, contract_id, side,
                    qty, price_cents, order_id, strategy,
                    feature_snapshot, model_version_id, active_lesson_ids,
                    regime_tag, decision_path, extras
                ) VALUES (
                    %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s,
                    %s::jsonb, %s, %s,
                    %s, %s, %s::jsonb
                )
                RETURNING id
                """,
                (
                    ts,
                    account,
                    domain,
                    broker,
                    contract_id,
                    side,
                    qty,
                    price_cents,
                    order_id,
                    strategy,
                    json.dumps(feature_snapshot) if feature_snapshot is not None else None,
                    model_version_id,
                    active_lesson_ids,
                    regime_tag,
                    decision_path,
                    json.dumps(extras_payload),
                ),
            )
            row = cur.fetchone()
            return int(row[0])

    def mark_settled(
        self,
        *,
        trade_id: int,
        pnl_cents: int,
        win: bool,
        settle_reason: str,
        settled_at: datetime | None = None,
    ) -> bool:
        """Fill in the outcome columns. Returns True iff the row existed."""
        settled_at = settled_at or datetime.now(UTC)
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(
                """
                UPDATE trades SET
                    pnl_cents = %s,
                    win = %s,
                    settle_reason = %s,
                    settled_at = %s
                WHERE id = %s
                """,
                (pnl_cents, win, settle_reason, settled_at, trade_id),
            )
            return bool(cur.rowcount > 0)
