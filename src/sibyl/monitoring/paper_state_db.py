"""PostgreSQL-backed persistence for paper trading state.

Replaces the JSON file checkpoint approach (``data/paper_{domain}_state.json``)
with transactional writes to four tables:

- ``paper_trading_state`` — scalar fields (equity, PnL, counters)
- ``paper_trading_positions`` — open positions with FIFO fills
- ``paper_pnl_history`` — append-only equity snapshots
- ``paper_tracked_orders`` — outstanding order book

Schema lives in migration 003.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any

from sibyl.db import SibylDatabase, get_db

logger = logging.getLogger(__name__)


class PaperTradingStateDB:
    """Read/write paper trading state to PostgreSQL.

    Parameters
    ----------
    state_id:
        Identifier for the trading state, typically the domain name
        (e.g. ``"economics"``, ``"nhl"``).
    domain:
        Domain name used for the ``domain`` column in ``paper_trading_state``.
    db:
        Optional pre-configured :class:`SibylDatabase`.  When ``None``
        (the default), :func:`get_db` provides the shared singleton on
        first use.
    """

    def __init__(
        self,
        state_id: str,
        domain: str,
        db: SibylDatabase | None = None,
    ) -> None:
        self.state_id = state_id
        self.domain = domain
        self._db = db

    @property
    def db(self) -> SibylDatabase:
        """Lazy database accessor."""
        if self._db is None:
            self._db = get_db()
        return self._db

    # ------------------------------------------------------------------
    # save
    # ------------------------------------------------------------------

    def save(
        self,
        *,
        initial_equity_cents: int,
        cash_cents: int | None,
        realized_pnl_cents: int,
        unrealized_pnl_cents: int,
        day_start_equity_cents: int | None,
        trade_count: int,
        winning_trades: int,
        start_time: str | None,
        positions: list[dict[str, Any]],
        pnl_history: list[dict[str, Any]],
        tracked_orders: list[dict[str, Any]],
        kill_switch: dict[str, Any] | None = None,
        drawdown: dict[str, Any] | None = None,
        extras: dict[str, Any] | None = None,
    ) -> None:
        """Persist full trading state in a single transaction.

        Steps (all within one transaction):
        1. UPSERT the scalar row in ``paper_trading_state``.
        2. DELETE + batch INSERT positions.
        3. Append new ``pnl_history`` entries (dedup by max existing ts).
        4. DELETE + batch INSERT ``tracked_orders``.
        """
        with self.db.transaction() as conn:
            with conn.cursor() as cur:
                # 1. Upsert scalar state
                cur.execute(
                    """
                    INSERT INTO paper_trading_state (
                        state_id, domain, initial_equity_cents, cash_cents,
                        realized_pnl_cents, unrealized_pnl_cents,
                        day_start_equity_cents, trade_count, winning_trades,
                        start_time, kill_switch, drawdown, extras, updated_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now()
                    )
                    ON CONFLICT (state_id) DO UPDATE SET
                        domain = EXCLUDED.domain,
                        initial_equity_cents = EXCLUDED.initial_equity_cents,
                        cash_cents = EXCLUDED.cash_cents,
                        realized_pnl_cents = EXCLUDED.realized_pnl_cents,
                        unrealized_pnl_cents = EXCLUDED.unrealized_pnl_cents,
                        day_start_equity_cents = EXCLUDED.day_start_equity_cents,
                        trade_count = EXCLUDED.trade_count,
                        winning_trades = EXCLUDED.winning_trades,
                        start_time = EXCLUDED.start_time,
                        kill_switch = EXCLUDED.kill_switch,
                        drawdown = EXCLUDED.drawdown,
                        extras = EXCLUDED.extras,
                        updated_at = now()
                    """,
                    (
                        self.state_id,
                        self.domain,
                        initial_equity_cents,
                        cash_cents,
                        realized_pnl_cents,
                        unrealized_pnl_cents,
                        day_start_equity_cents,
                        trade_count,
                        winning_trades,
                        start_time,
                        json.dumps(kill_switch or {}),
                        json.dumps(drawdown or {}),
                        json.dumps(extras or {}),
                    ),
                )

                # 2. Replace positions
                cur.execute(
                    "DELETE FROM paper_trading_positions WHERE state_id = %s",
                    (self.state_id,),
                )
                for p in positions:
                    cur.execute(
                        """
                        INSERT INTO paper_trading_positions
                            (state_id, contract_id, side, quantity,
                             avg_price, entry_time, fills_fifo, extras)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                        """,
                        (
                            self.state_id,
                            p["contract_id"],
                            p["side"],
                            p["quantity"],
                            p.get("avg_price"),
                            p.get("entry_time"),
                            json.dumps(p.get("fills_fifo", [])),
                            json.dumps(p.get("extras", {})),
                        ),
                    )

                # 3. Append pnl_history (dedup by max existing ts)
                if pnl_history:
                    cur.execute(
                        """
                        SELECT max(ts) FROM paper_pnl_history
                        WHERE state_id = %s
                        """,
                        (self.state_id,),
                    )
                    row = cur.fetchone()
                    max_ts = row[0] if row and row[0] is not None else None

                    new_entries = []
                    for entry in pnl_history:
                        ts_str = entry["ts"]
                        if max_ts is not None:
                            # Parse the entry ts to compare with the DB max
                            entry_dt = datetime.fromisoformat(ts_str)
                            if entry_dt.tzinfo is None:
                                entry_dt = entry_dt.replace(tzinfo=timezone.utc)
                            if entry_dt <= max_ts:
                                continue
                        new_entries.append((self.state_id, ts_str, entry["equity_cents"]))

                    for ne in new_entries:
                        cur.execute(
                            """
                            INSERT INTO paper_pnl_history
                                (state_id, ts, equity_cents)
                            VALUES (%s, %s, %s)
                            """,
                            ne,
                        )

                # 4. Replace tracked orders
                cur.execute(
                    "DELETE FROM paper_tracked_orders WHERE state_id = %s",
                    (self.state_id,),
                )
                for o in tracked_orders:
                    cur.execute(
                        """
                        INSERT INTO paper_tracked_orders
                            (state_id, order_id, contract_id, side,
                             price_cents, quantity, edge_cents, model_prob,
                             strategy, status, submitted_at, attempts)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        """,
                        (
                            self.state_id,
                            o["order_id"],
                            o["contract_id"],
                            o["side"],
                            o["price_cents"],
                            o["quantity"],
                            o.get("edge_cents"),
                            o.get("model_prob"),
                            o.get("strategy"),
                            o.get("status", "open"),
                            o.get("submitted_at"),
                            o.get("attempts", 1),
                        ),
                    )

        logger.debug(
            "Saved paper state %s: %d positions, %d history, %d orders",
            self.state_id,
            len(positions),
            len(pnl_history),
            len(tracked_orders),
        )

    # ------------------------------------------------------------------
    # load
    # ------------------------------------------------------------------

    def load(self) -> dict[str, Any] | None:
        """Load full trading state, returning a PnLTracker-compatible dict.

        Returns ``None`` if no state exists for this ``state_id``.

        The returned dict has the same keys as
        :meth:`PnLTracker.save_checkpoint` writes to JSON:

        - ``initial_equity_cents``, ``cash_cents``, ``realized_pnl_cents``,
          ``unrealized_pnl_cents``, ``day_start_equity_cents``
        - ``trade_count``, ``winning_trades``, ``start_time``
        - ``positions`` — dict mapping contract_id to position info
        - ``pnl_history`` — list of ``{"ts": ..., "equity_cents": ...}``
        - ``kill_switch``, ``drawdown``, ``tracked_orders``
        """
        # 1. Scalar state
        state_row = self.db.fetch_one_dict(
            "SELECT * FROM paper_trading_state WHERE state_id = %s",
            (self.state_id,),
        )
        if state_row is None:
            return None

        # 2. Positions
        pos_rows = self.db.fetch_all_dicts(
            "SELECT * FROM paper_trading_positions WHERE state_id = %s",
            (self.state_id,),
        )
        positions: dict[str, dict[str, Any]] = {}
        for pr in pos_rows:
            positions[pr["contract_id"]] = {
                "side": pr["side"],
                "quantity": pr["quantity"],
                "avg_price": pr.get("avg_price"),
                "entry_time": pr.get("entry_time"),
                "fills_fifo": pr.get("fills_fifo", []),
                "extras": pr.get("extras", {}),
            }

        # 3. PnL history
        history_rows = self.db.fetch_all_dicts(
            """
            SELECT ts, equity_cents FROM paper_pnl_history
            WHERE state_id = %s ORDER BY ts
            """,
            (self.state_id,),
        )
        pnl_history = [
            {
                "ts": h["ts"].isoformat() if hasattr(h["ts"], "isoformat") else str(h["ts"]),
                "equity_cents": h["equity_cents"],
            }
            for h in history_rows
        ]

        # 4. Tracked orders
        order_rows = self.db.fetch_all_dicts(
            "SELECT * FROM paper_tracked_orders WHERE state_id = %s",
            (self.state_id,),
        )
        tracked_orders = [
            {
                "order_id": o["order_id"],
                "contract_id": o["contract_id"],
                "side": o["side"],
                "price_cents": o["price_cents"],
                "quantity": o["quantity"],
                "edge_cents": o.get("edge_cents"),
                "model_prob": o.get("model_prob"),
                "strategy": o.get("strategy"),
                "status": o["status"],
                "submitted_at": (
                    o["submitted_at"].isoformat()
                    if o.get("submitted_at") and hasattr(o["submitted_at"], "isoformat")
                    else o.get("submitted_at")
                ),
                "attempts": o.get("attempts", 1),
            }
            for o in order_rows
        ]

        # Parse JSONB fields that psycopg2 auto-parses
        kill_switch = state_row.get("kill_switch", {})
        drawdown_val = state_row.get("drawdown", {})
        extras = state_row.get("extras", {})

        # Convert start_time if it's a datetime object
        start_time = state_row.get("start_time")
        if start_time is not None and hasattr(start_time, "isoformat"):
            start_time = start_time.isoformat()

        return {
            "initial_equity_cents": state_row["initial_equity_cents"],
            "cash_cents": state_row["cash_cents"],
            "realized_pnl_cents": state_row["realized_pnl_cents"],
            "unrealized_pnl_cents": state_row["unrealized_pnl_cents"],
            "day_start_equity_cents": state_row.get("day_start_equity_cents"),
            "trade_count": state_row["trade_count"],
            "winning_trades": state_row["winning_trades"],
            "start_time": start_time,
            "positions": positions,
            "pnl_history": pnl_history,
            "kill_switch": kill_switch if kill_switch else None,
            "drawdown": drawdown_val if drawdown_val else None,
            "tracked_orders": tracked_orders,
            "extras": extras if extras else None,
        }

    # ------------------------------------------------------------------
    # append_pnl_snapshot
    # ------------------------------------------------------------------

    def append_pnl_snapshot(self, ts: str, equity_cents: int) -> None:
        """Insert a single equity snapshot into ``paper_pnl_history``.

        This is a lightweight method for frequent periodic snapshots
        without writing the full state.
        """
        self.db.execute(
            """
            INSERT INTO paper_pnl_history (state_id, ts, equity_cents)
            VALUES (%s, %s, %s)
            """,
            (self.state_id, ts, equity_cents),
        )

    # ------------------------------------------------------------------
    # exists
    # ------------------------------------------------------------------

    def exists(self) -> bool:
        """Check whether a saved state exists for this ``state_id``."""
        row = self.db.fetch_one(
            "SELECT 1 FROM paper_trading_state WHERE state_id = %s",
            (self.state_id,),
        )
        return row is not None
