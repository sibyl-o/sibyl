"""Alpha event ledger + per-model performance series (ADR-021 Phase-1).

Revision ID: 039
Revises: 038
Create Date: 2026-06-28

The measurement-first flywheel keystone (ADR-021 / docs/adr/021-phase1-scoreboard-spec.md).

Two tables:

(1) ``alpha_event_ledger`` — one immutable row per **prediction** (minted at
    decision time, *including* gate-rejected / unfilled WATCH/HOLD names: we
    measure the **model**, not the executor). Settlement is back-filled on
    resolve (two-phase write). This is the join target that finally ties a
    settlement back to the (model_id, model_version) that produced it — the
    root gap ADR-021 fixes (``SettlementEvent`` carries no model identity, and
    ``PerModelTracker`` buckets by domain not model, so per-(model,version)
    rolling IC is structurally impossible today).

    Idempotency spine: ``UNIQUE (model_id, model_version, contract_id,
    predicted_at)`` is the natural key (one prediction per model per contract
    per decision time). PgEventBus replays the last 24h on every restart +
    NOTIFY-fans cross-process, so the DB UNIQUE is the backstop behind the
    application-level ``(contract_id, settled_at)`` dedup (the exact mechanism
    behind the prior 11x economics double-count).

(2) ``model_performance_series`` — the longitudinal, cost/regime/horizon-aware
    metric series with bootstrap CIs. Created now; **written in PR-2** (the
    ScoreboardSubscriber). PR-1 only WRITES to ``alpha_event_ledger``.

Schema notes
------------
- ``model_id`` FK → ``model_registry(model_id)`` (TEXT PRIMARY KEY, migration
  003). Referential integrity for the join target. Challengers not yet in the
  registry carry ``model_dir`` + ``challenger_name`` so no provenance is lost
  (the formal per-challenger registration is sequenced as PR-4).
- All monetary columns are *_cents (BIGINT for pnl/cost — they aggregate).
- ``is_backtest`` partitions synthetic settlements (walk_forward_live publishes
  through the same bus) out of the production scoreboard.
- ``cost_cents`` comes from the venue CostModel/TCA at join time and is NULL
  when unknown — a NULL is the explicit "un-costed / gross" flag (never trust
  gross as net: the crypto +78% zero-fee incident). ``realized_pnl_cents`` =
  gross - cost when cost is known.
"""

from __future__ import annotations

from alembic import op

revision: str = "039"
down_revision: str | None = "038"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    # ── (1) Alpha event ledger ────────────────────────────────────────
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS alpha_event_ledger (
            -- IDENTITY / PROVENANCE SPINE
            prediction_id        UUID PRIMARY KEY,
            trace_id             TEXT,
            model_id             TEXT NOT NULL REFERENCES model_registry(model_id),
            model_version        INTEGER NOT NULL,
            model_dir            TEXT,
            challenger_name      TEXT,
            feature_set_id       TEXT,
            domain               TEXT NOT NULL,
            strategy             TEXT,
            regime_id            TEXT,
            -- PREDICTION
            contract_id          TEXT NOT NULL,
            event_ticker         TEXT,
            predicted_prob       DOUBLE PRECISION NOT NULL,
            predicted_rank       INTEGER,
            market_price_cents   INTEGER,
            edge_cents           INTEGER,
            side                 TEXT,
            side_known           BOOLEAN NOT NULL DEFAULT TRUE,
            predicted_at         TIMESTAMPTZ NOT NULL,
            horizon_bucket       TEXT,
            -- SCALAR-BRACKET GEOMETRY (carried from SettlementEvent)
            strike_type          TEXT,
            floor_strike         DOUBLE PRECISION,
            cap_strike           DOUBLE PRECISION,
            feature_snapshot     JSONB,
            -- SETTLEMENT (NULL = open)
            outcome              BOOLEAN,
            settled_price_cents  INTEGER,
            gross_pnl_cents      BIGINT,
            cost_cents           BIGINT,
            realized_pnl_cents   BIGINT,
            settled_at           TIMESTAMPTZ,
            settle_reason        TEXT,
            time_to_resolution_hours DOUBLE PRECISION,
            is_backtest          BOOLEAN NOT NULL DEFAULT FALSE,
            created_at           TIMESTAMPTZ NOT NULL DEFAULT now(),

            CONSTRAINT alpha_event_ledger_natural_key
                UNIQUE (model_id, model_version, contract_id, predicted_at)
        )
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_ael_model_settled
            ON alpha_event_ledger (model_id, model_version, settled_at)
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_ael_domain_pred
            ON alpha_event_ledger (domain, predicted_at)
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_ael_horizon_settled
            ON alpha_event_ledger (horizon_bucket, settled_at)
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_ael_open
            ON alpha_event_ledger (contract_id) WHERE settled_at IS NULL
        """
    )

    # ── (2) Per-model performance series (written in PR-2) ─────────────
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS model_performance_series (
            series_id      BIGSERIAL PRIMARY KEY,
            computed_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
            model_id       TEXT NOT NULL,
            model_version  INTEGER NOT NULL,
            domain         TEXT NOT NULL,
            horizon_bucket TEXT NOT NULL,
            window_days    INTEGER NOT NULL,
            regime_id      TEXT,
            n_observations INTEGER NOT NULL,
            rank_ic         DOUBLE PRECISION,
            rank_ic_ci_low  DOUBLE PRECISION,
            rank_ic_ci_high DOUBLE PRECISION,
            brier           DOUBLE PRECISION,
            brier_ci_low    DOUBLE PRECISION,
            brier_ci_high   DOUBLE PRECISION,
            log_loss        DOUBLE PRECISION,
            calibration_mae DOUBLE PRECISION,
            hit_rate        DOUBLE PRECISION,
            edge_vs_market  DOUBLE PRECISION,
            realized_return_after_costs DOUBLE PRECISION,
            metric_kind    TEXT NOT NULL,

            CONSTRAINT model_performance_series_natural_key
                UNIQUE (model_id, model_version, domain, horizon_bucket,
                        window_days, regime_id, computed_at)
        )
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_mps_model_computed
            ON model_performance_series (model_id, model_version, computed_at)
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_mps_domain_horizon
            ON model_performance_series (domain, horizon_bucket, computed_at)
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS model_performance_series CASCADE")
    op.execute("DROP TABLE IF EXISTS alpha_event_ledger CASCADE")
