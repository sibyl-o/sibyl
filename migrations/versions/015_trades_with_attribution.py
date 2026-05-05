"""Centralized trades table with per-trade attribution.

Revision ID: 015
Revises: 014
Create Date: 2026-05-04

Sibyl previously stored fills only in JSONL (``logs/trading/trades.jsonl``)
and the ``sibyl_events`` audit log. Neither shape supports the central
question Phase 3 needs to answer: *"do trades that fired while lesson
#312 was active outperform trades that didn't?"*

This migration adds a single ``trades`` table whose row schema is built
around that question — every trade carries enough decision context to
attribute its outcome to a specific feature snapshot, model version,
lesson set, regime, and gate path.

Schema:

* Identity:    ``(account, contract_id, side, ts)``  — one row per fill
* Attribution: ``feature_snapshot``  (top-K features at decision time)
               ``model_version_id``  (FK-style link to model registry)
               ``active_lesson_ids`` (lessons that were "in scope")
               ``regime_tag``        (NY/Asia/weekend, vol regime, etc.)
               ``decision_path``     (which gate/branch let this through)
* Outcomes:    ``pnl_cents`` (NULL until settled), ``settled_at``,
               ``settle_reason``, ``win`` (NULL until settled).

The schema is forward-only: existing trade emitters keep writing JSONL
+ events. A future commit (Phase 2.2) adds ``TradeRecorder`` that
writes here too. Until that ships, the table is empty, which is fine —
all attribution queries gate on ``WHERE feature_snapshot IS NOT NULL``.
"""

from __future__ import annotations

from alembic import op

revision: str = "015"
down_revision: str | None = "014"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE IF NOT EXISTS trades (
            id                  BIGSERIAL PRIMARY KEY,

            -- Identity
            ts                  TIMESTAMPTZ NOT NULL DEFAULT now(),
            account             TEXT NOT NULL,
            domain              TEXT NOT NULL,
            broker              TEXT NOT NULL,
            contract_id         TEXT NOT NULL,
            side                TEXT NOT NULL,
            qty                 INTEGER NOT NULL,
            price_cents         INTEGER NOT NULL,
            order_id            TEXT,
            strategy            TEXT,

            -- Attribution (Phase 2.2 will populate these via TradeRecorder)
            feature_snapshot    JSONB,
            model_version_id    TEXT,
            active_lesson_ids   INTEGER[],
            regime_tag          TEXT,
            decision_path       TEXT,

            -- Outcome (Phase 2.4 query helpers expect these to be filled
            -- once the contract settles; NULL means "still open")
            pnl_cents           BIGINT,
            settled_at          TIMESTAMPTZ,
            settle_reason       TEXT,
            win                 BOOLEAN,

            extras              JSONB NOT NULL DEFAULT '{}'::jsonb,

            CHECK (side IN ('YES','NO','BUY','SELL','LONG','SHORT')),
            CHECK (broker IN ('alpaca','kalshi','polymarket','kraken','bybit','paper')),
            CHECK (qty > 0),
            CHECK (price_cents >= 0)
        )
    """)

    # Hot-path index for "trades for this contract".
    op.execute("""
        CREATE INDEX IF NOT EXISTS trades_contract_ts_idx
            ON trades (contract_id, ts DESC)
    """)

    # Domain rollups for the dashboard.
    op.execute("""
        CREATE INDEX IF NOT EXISTS trades_domain_ts_idx
            ON trades (domain, ts DESC)
    """)

    # Strategy attribution.
    op.execute("""
        CREATE INDEX IF NOT EXISTS trades_strategy_ts_idx
            ON trades (strategy, ts DESC)
            WHERE strategy IS NOT NULL
    """)

    # GIN over active_lesson_ids — Phase 3.4 conditioning queries do
    # ``WHERE %s = ANY(active_lesson_ids)``; a GIN index on the array
    # turns that into a subsecond lookup.
    op.execute("""
        CREATE INDEX IF NOT EXISTS trades_active_lessons_gin
            ON trades USING GIN (active_lesson_ids)
            WHERE active_lesson_ids IS NOT NULL
    """)

    # Regime + outcome — for "PnL by regime" rollups.
    op.execute("""
        CREATE INDEX IF NOT EXISTS trades_regime_settled_idx
            ON trades (regime_tag, settled_at)
            WHERE regime_tag IS NOT NULL
    """)

    # Open trades (settled_at IS NULL) for the open-positions sidebar.
    op.execute("""
        CREATE INDEX IF NOT EXISTS trades_open_idx
            ON trades (account, contract_id)
            WHERE settled_at IS NULL
    """)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS trades")
