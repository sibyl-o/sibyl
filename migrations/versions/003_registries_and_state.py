"""Registries, paper trading state, allocation, and event bus tables.

Revision ID: 003
Revises: 002
Create Date: 2026-03-26

Migrates model registry, research registry, paper trading state, and
portfolio allocation from JSON files to PostgreSQL.  Also creates the
sibyl_events table for the PG-backed event bus (LISTEN/NOTIFY).
"""

from __future__ import annotations

from alembic import op

revision: str = "003"
down_revision: str | None = "002"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    # ── Model Registry ────────────────────────────────────────────

    op.execute("""
        CREATE TABLE IF NOT EXISTS model_registry (
            model_id            TEXT PRIMARY KEY,
            domain              TEXT NOT NULL,
            version             INTEGER NOT NULL,
            path                TEXT NOT NULL,
            status              TEXT NOT NULL CHECK (status IN (
                                    'production', 'staging', 'deprecated', 'experimental')),
            trained_at          TIMESTAMPTZ,
            registered_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
            n_features          INTEGER NOT NULL DEFAULT 0,
            features            JSONB NOT NULL DEFAULT '[]'::jsonb,
            n_features_original INTEGER,
            assets              JSONB NOT NULL DEFAULT '[]'::jsonb,
            val_year            INTEGER,
            n_train             INTEGER,
            n_val               INTEGER,
            metrics             JSONB NOT NULL DEFAULT '{}'::jsonb,
            platt               JSONB,
            feature_importance  JSONB,
            hyperparams         JSONB,
            model_size_bytes    BIGINT NOT NULL DEFAULT 0,
            description         TEXT NOT NULL DEFAULT '',
            parent_version      TEXT,
            updated_at          TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """)

    op.execute("""
        CREATE INDEX IF NOT EXISTS idx_model_registry_domain_status
            ON model_registry (domain, status)
    """)

    # Enforce at most ONE production model per domain
    op.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_model_registry_domain_production
            ON model_registry (domain) WHERE status = 'production'
    """)

    op.execute("""
        CREATE OR REPLACE FUNCTION update_model_registry_timestamp()
        RETURNS TRIGGER AS $$
        BEGIN
            NEW.updated_at = now();
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql
    """)

    op.execute("""
        DROP TRIGGER IF EXISTS trg_model_registry_updated_at ON model_registry
    """)
    op.execute("""
        CREATE TRIGGER trg_model_registry_updated_at
            BEFORE UPDATE ON model_registry
            FOR EACH ROW EXECUTE FUNCTION update_model_registry_timestamp()
    """)

    # ── Research Registry ─────────────────────────────────────────

    op.execute("""
        CREATE TABLE IF NOT EXISTS research_registry (
            item_id             TEXT PRIMARY KEY,
            title               TEXT NOT NULL,
            category            TEXT NOT NULL,
            status              TEXT NOT NULL CHECK (status IN (
                                    'proposed', 'evaluating', 'implementing',
                                    'implemented', 'rejected', 'deferred', 'superseded')),
            priority            SMALLINT NOT NULL CHECK (priority BETWEEN 1 AND 4),
            effort              TEXT NOT NULL DEFAULT 'medium',
            ev_impact           TEXT NOT NULL DEFAULT 'moderate',
            papers              JSONB NOT NULL DEFAULT '[]'::jsonb,
            code_targets        JSONB NOT NULL DEFAULT '[]'::jsonb,
            depends_on          JSONB NOT NULL DEFAULT '[]'::jsonb,
            blocks              JSONB NOT NULL DEFAULT '[]'::jsonb,
            new_deps            JSONB NOT NULL DEFAULT '[]'::jsonb,
            domains             JSONB NOT NULL DEFAULT '[]'::jsonb,
            notes_file          TEXT NOT NULL DEFAULT '',
            proposed_at         TIMESTAMPTZ,
            evaluated_at        TIMESTAMPTZ,
            implemented_at      TIMESTAMPTZ,
            implemented_in_session INTEGER,
            benchmark           JSONB,
            updated_at          TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """)

    op.execute("""
        CREATE INDEX IF NOT EXISTS idx_research_registry_status
            ON research_registry (status)
    """)
    op.execute("""
        CREATE INDEX IF NOT EXISTS idx_research_registry_category
            ON research_registry (category)
    """)
    op.execute("""
        CREATE INDEX IF NOT EXISTS idx_research_registry_priority
            ON research_registry (priority)
    """)
    op.execute("""
        CREATE INDEX IF NOT EXISTS idx_research_registry_domains
            ON research_registry USING gin (domains)
    """)

    op.execute("""
        CREATE OR REPLACE FUNCTION update_research_registry_timestamp()
        RETURNS TRIGGER AS $$
        BEGIN
            NEW.updated_at = now();
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql
    """)

    op.execute("""
        DROP TRIGGER IF EXISTS trg_research_registry_updated_at ON research_registry
    """)
    op.execute("""
        CREATE TRIGGER trg_research_registry_updated_at
            BEFORE UPDATE ON research_registry
            FOR EACH ROW EXECUTE FUNCTION update_research_registry_timestamp()
    """)

    # ── Paper Trading State ───────────────────────────────────────

    op.execute("""
        CREATE TABLE IF NOT EXISTS paper_trading_state (
            state_id                TEXT PRIMARY KEY,
            domain                  TEXT NOT NULL,
            initial_equity_cents    BIGINT NOT NULL DEFAULT 0,
            cash_cents              BIGINT,
            realized_pnl_cents      BIGINT NOT NULL DEFAULT 0,
            unrealized_pnl_cents    BIGINT NOT NULL DEFAULT 0,
            day_start_equity_cents  BIGINT,
            trade_count             INTEGER NOT NULL DEFAULT 0,
            winning_trades          INTEGER NOT NULL DEFAULT 0,
            start_time              TIMESTAMPTZ,
            kill_switch             JSONB NOT NULL DEFAULT '{}'::jsonb,
            drawdown                JSONB NOT NULL DEFAULT '{}'::jsonb,
            extras                  JSONB NOT NULL DEFAULT '{}'::jsonb,
            updated_at              TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """)

    op.execute("""
        CREATE INDEX IF NOT EXISTS idx_paper_trading_state_domain
            ON paper_trading_state (domain)
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS paper_trading_positions (
            id                  BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            state_id            TEXT NOT NULL REFERENCES paper_trading_state(state_id)
                                    ON DELETE CASCADE,
            contract_id         TEXT NOT NULL,
            side                TEXT NOT NULL,
            quantity            INTEGER NOT NULL,
            avg_price           INTEGER,
            entry_time          TIMESTAMPTZ,
            fills_fifo          JSONB NOT NULL DEFAULT '[]'::jsonb,
            extras              JSONB NOT NULL DEFAULT '{}'::jsonb,
            UNIQUE (state_id, contract_id)
        )
    """)

    op.execute("""
        CREATE INDEX IF NOT EXISTS idx_paper_positions_state_id
            ON paper_trading_positions (state_id)
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS paper_pnl_history (
            id                  BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            state_id            TEXT NOT NULL REFERENCES paper_trading_state(state_id)
                                    ON DELETE CASCADE,
            ts                  TIMESTAMPTZ NOT NULL,
            equity_cents        BIGINT NOT NULL
        )
    """)

    op.execute("""
        CREATE INDEX IF NOT EXISTS idx_paper_pnl_history_state_ts
            ON paper_pnl_history (state_id, ts)
    """)

    op.execute("""
        CREATE TABLE IF NOT EXISTS paper_tracked_orders (
            id                  BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            state_id            TEXT NOT NULL REFERENCES paper_trading_state(state_id)
                                    ON DELETE CASCADE,
            order_id            TEXT NOT NULL,
            contract_id         TEXT NOT NULL,
            side                TEXT NOT NULL,
            price_cents         INTEGER NOT NULL,
            quantity            INTEGER NOT NULL,
            edge_cents          INTEGER,
            model_prob          REAL,
            strategy            TEXT,
            status              TEXT NOT NULL DEFAULT 'open',
            submitted_at        TIMESTAMPTZ,
            attempts            INTEGER NOT NULL DEFAULT 1,
            UNIQUE (state_id, order_id)
        )
    """)

    op.execute("""
        CREATE INDEX IF NOT EXISTS idx_paper_tracked_orders_state
            ON paper_tracked_orders (state_id)
    """)

    op.execute("""
        CREATE OR REPLACE FUNCTION update_paper_trading_state_timestamp()
        RETURNS TRIGGER AS $$
        BEGIN
            NEW.updated_at = now();
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql
    """)

    op.execute("""
        DROP TRIGGER IF EXISTS trg_paper_trading_state_updated_at ON paper_trading_state
    """)
    op.execute("""
        CREATE TRIGGER trg_paper_trading_state_updated_at
            BEFORE UPDATE ON paper_trading_state
            FOR EACH ROW EXECUTE FUNCTION update_paper_trading_state_timestamp()
    """)

    # ── Allocation State ──────────────────────────────────────────

    op.execute("""
        CREATE TABLE IF NOT EXISTS allocation_state (
            id                      SMALLINT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
            updated_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
            total_bankroll_cents    BIGINT NOT NULL DEFAULT 0,
            correlation_regime      SMALLINT NOT NULL DEFAULT -1,
            exposure_factor         REAL NOT NULL DEFAULT 1.0,
            vol_target_leverage     REAL NOT NULL DEFAULT 1.0,
            domain_allocations      JSONB NOT NULL DEFAULT '{}'::jsonb
        )
    """)

    # ── Event Bus ─────────────────────────────────────────────────

    op.execute("""
        CREATE TABLE IF NOT EXISTS sibyl_events (
            id              BIGSERIAL PRIMARY KEY,
            channel         VARCHAR(40) NOT NULL,
            event_type      VARCHAR(60) NOT NULL,
            domain          VARCHAR(30),
            payload         JSONB NOT NULL,
            created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
            producer_id     VARCHAR(80)
        )
    """)

    op.execute("""
        CREATE INDEX IF NOT EXISTS idx_sibyl_events_channel
            ON sibyl_events (channel)
    """)
    op.execute("""
        CREATE INDEX IF NOT EXISTS idx_sibyl_events_created
            ON sibyl_events (created_at)
    """)
    op.execute("""
        CREATE INDEX IF NOT EXISTS idx_sibyl_events_domain
            ON sibyl_events (domain)
    """)

    # Auto-NOTIFY on insert: any process listening on 'sibyl_{channel}'
    # receives a lightweight JSON notification with the event id/type/domain.
    op.execute("""
        CREATE OR REPLACE FUNCTION sibyl_event_notify() RETURNS trigger AS $$
        BEGIN
            PERFORM pg_notify(
                'sibyl_' || NEW.channel,
                json_build_object(
                    'id', NEW.id,
                    'event_type', NEW.event_type,
                    'domain', NEW.domain
                )::text
            );
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql
    """)

    op.execute("""
        DROP TRIGGER IF EXISTS trg_sibyl_event_notify ON sibyl_events
    """)
    op.execute("""
        CREATE TRIGGER trg_sibyl_event_notify
            AFTER INSERT ON sibyl_events
            FOR EACH ROW EXECUTE FUNCTION sibyl_event_notify()
    """)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS sibyl_events CASCADE")
    op.execute("DROP TABLE IF EXISTS allocation_state CASCADE")
    op.execute("DROP TABLE IF EXISTS paper_tracked_orders CASCADE")
    op.execute("DROP TABLE IF EXISTS paper_pnl_history CASCADE")
    op.execute("DROP TABLE IF EXISTS paper_trading_positions CASCADE")
    op.execute("DROP TABLE IF EXISTS paper_trading_state CASCADE")
    op.execute("DROP TABLE IF EXISTS research_registry CASCADE")
    op.execute("DROP TABLE IF EXISTS model_registry CASCADE")
    op.execute("DROP FUNCTION IF EXISTS update_model_registry_timestamp() CASCADE")
    op.execute("DROP FUNCTION IF EXISTS update_research_registry_timestamp() CASCADE")
    op.execute("DROP FUNCTION IF EXISTS update_paper_trading_state_timestamp() CASCADE")
    op.execute("DROP FUNCTION IF EXISTS sibyl_event_notify() CASCADE")
