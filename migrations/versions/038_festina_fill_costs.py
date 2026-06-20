"""Festina realized fill-cost TCA + shadow-PnL net-of-cost columns.

Revision ID: 038
Revises: 037
Create Date: 2026-06-20

Lever 1 (net-of-cost TCA + turnover). Two honest pieces:

(a) **Realized decision→fill slippage** on actual broker orders. The
    Festina execute loop places limit orders against a real broker
    (Alpaca paper / Public.com); `intent.limit_price_cents` is the
    honest decision price (= quote last_price at plan time, no slippage
    buffer). After placement we query `get_fills(order_id)` and record
    the realized slippage + a modeled est-cost. One row per placed
    order in ``festina_fill_costs``. ``fill_price_cents`` /
    ``slippage_cents`` are nullable because `place_order` is async — the
    limit may not have filled by the time we query, so we store the
    pending order with a NULL fill.

(b) **Modeled round-trip cost haircut + turnover** on the hypothetical
    ``festina_shadow_pnl`` cohorts. Those cohorts are NOT 1:1 with
    broker fills — they're seeded at composite-run time from close
    prices — so you cannot join real fills there. Instead we apply a
    modeled bps haircut (``cost_model_for("us_equity")``) sized as a
    fraction of the position notional, giving ``net_pnl_cents`` =
    gross hypothetical PnL − ``turnover_cost_cents`` (round-trip).

Schema notes
------------
- ``decision_price_cents`` / ``est_cost_cents`` are NOT NULL (always
  known at placement time). ``fill_price_cents`` + ``slippage_cents``
  are nullable (async fill may be pending).
- UNIQUE(run_id, ticker, side, order_id) keys the row so a retry after
  a partial execute upserts rather than duplicates.
- Foreign key declared separately so the migration tolerates an
  environment where the FK target is missing during partial setup.
- ``festina_shadow_pnl`` gains ``net_pnl_cents`` + ``turnover_cost_cents``
  (additive; gross ``hypothetical_pnl_cents`` is unchanged).
"""

from __future__ import annotations

from alembic import op

revision: str = "038"
down_revision: str | None = "037"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS festina_fill_costs (
            id                    BIGSERIAL   PRIMARY KEY,
            run_id                BIGINT      NOT NULL,
            ticker                TEXT        NOT NULL,
            side                  TEXT        NOT NULL,
            quantity              INT         NOT NULL,
            decision_price_cents  BIGINT      NOT NULL,
            fill_price_cents      BIGINT,
            slippage_cents        BIGINT,
            est_cost_cents        BIGINT      NOT NULL,
            paper                 BOOLEAN     NOT NULL,
            broker_label          TEXT,
            order_id              TEXT,
            placed_at             TIMESTAMPTZ NOT NULL DEFAULT now(),
            UNIQUE (run_id, ticker, side, order_id)
        )
        """
    )
    # Foreign key declared separately so the migration tolerates an
    # environment where the FK target is missing during partial setup.
    # Guarded so a re-run / partial-apply recovery is idempotent — Postgres
    # has no ADD CONSTRAINT IF NOT EXISTS.
    op.execute(
        """
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname = 'festina_fill_costs_run_id_fkey'
            ) THEN
                ALTER TABLE festina_fill_costs
                ADD CONSTRAINT festina_fill_costs_run_id_fkey
                FOREIGN KEY (run_id) REFERENCES festina_runs(run_id) ON DELETE CASCADE;
            END IF;
        END $$
        """
    )
    # Read path: per-run rollup for the TCA summary endpoint.
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS festina_fill_costs_run_idx
        ON festina_fill_costs (run_id)
        """
    )
    # Net-of-cost columns on the hypothetical-cohort table. Additive —
    # gross hypothetical_pnl_cents is unchanged; net is gross minus the
    # modeled round-trip turnover cost.
    op.execute(
        """
        ALTER TABLE festina_shadow_pnl
        ADD COLUMN IF NOT EXISTS net_pnl_cents       BIGINT,
        ADD COLUMN IF NOT EXISTS turnover_cost_cents BIGINT
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS festina_fill_costs CASCADE")
    op.execute(
        """
        ALTER TABLE festina_shadow_pnl
        DROP COLUMN IF EXISTS net_pnl_cents,
        DROP COLUMN IF EXISTS turnover_cost_cents
        """
    )
