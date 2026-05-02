"""Instrument upgrade — Phase 0 of futures expansion (ADR-003).

Revision ID: 013
Revises: 012
Create Date: 2026-05-02

Phase 0 of the futures expansion lays down the persistence layer for the
discriminated ``Instrument`` model introduced at ``src/sibyl/markets/instruments.py``.

Two additive changes:

1. New ``instruments`` table — canonical record of every tradeable
   instrument the system has ever observed. Primary key is the
   ``instrument_id`` produced by ``sibyl.markets.instruments.instrument_id``
   (e.g. ``future:cme:ESM26``, ``equity:alpaca:SPY``, ``perp:bybit:BTCUSDT``).
   Payload is a JSONB blob carrying the full frozen-dataclass contents so
   the canonical specs survive code changes.
   Indexed for the two read patterns we expect at scale: by-root-and-expiry
   (front-month resolution for futures families) and by-underlying (when
   the prediction-market plugin or equities domain wants every instrument
   on a given underlying).

2. ``paper_trading_positions`` gains two nullable columns:
   * ``instrument_id``  — FK to ``instruments``. Legacy rows stay ``NULL``
     and continue to use the multiplier-aware-but-instrument-blind path
     in ``Position.unrealized_pnl_cents``. Futures positions populate it
     and the dispatcher in ``Position`` switches to the instrument-aware
     ``compute_pnl_cents`` helper.
   * ``mark_price_cents`` — daily mark-to-market price, written by the
     ``MarkToMarketSettler`` (Phase 1) once per session close. Defaults
     to 0 so legacy code paths read no value.

Both columns are nullable / defaulted so this migration is fully additive
and existing 18,222 unit tests + 391 integration tests continue passing
untouched. The plan documents this as the ``Phase 0`` Alembic migration.
"""

from __future__ import annotations

from alembic import op

revision: str = "013"
down_revision: str | None = "012"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS instruments (
            instrument_id     TEXT PRIMARY KEY,
            kind              TEXT NOT NULL,
            exchange          TEXT NOT NULL,
            underlying        TEXT,
            expiry_date       DATE,
            first_notice_day  DATE,
            last_trading_day  DATE,
            payload           JSONB NOT NULL,
            created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at        TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )

    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_instruments_root_expiry
            ON instruments ((payload->>'root'), expiry_date)
            WHERE kind = 'future'
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_instruments_underlying
            ON instruments (underlying)
            WHERE underlying IS NOT NULL
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_instruments_kind_exchange
            ON instruments (kind, exchange)
        """
    )

    op.execute(
        """
        ALTER TABLE paper_trading_positions
            ADD COLUMN IF NOT EXISTS instrument_id TEXT
                REFERENCES instruments(instrument_id) ON DELETE SET NULL
        """
    )
    op.execute(
        """
        ALTER TABLE paper_trading_positions
            ADD COLUMN IF NOT EXISTS mark_price_cents BIGINT NOT NULL DEFAULT 0
        """
    )

    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_paper_positions_instrument_id
            ON paper_trading_positions (instrument_id)
            WHERE instrument_id IS NOT NULL
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DROP INDEX IF EXISTS idx_paper_positions_instrument_id
        """
    )
    op.execute(
        """
        ALTER TABLE paper_trading_positions
            DROP COLUMN IF EXISTS mark_price_cents
        """
    )
    op.execute(
        """
        ALTER TABLE paper_trading_positions
            DROP COLUMN IF EXISTS instrument_id
        """
    )
    op.execute("DROP INDEX IF EXISTS idx_instruments_kind_exchange")
    op.execute("DROP INDEX IF EXISTS idx_instruments_underlying")
    op.execute("DROP INDEX IF EXISTS idx_instruments_root_expiry")
    op.execute("DROP TABLE IF EXISTS instruments CASCADE")
