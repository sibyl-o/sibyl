"""live_gate_decisions + model_registry_transitions: the single-look gate's own records.

Revision ID: 072
Revises: 071
Create Date: 2026-09-27

WHY
---
RSI S3 (`.claude/handoff/2026-09-26/rsi-consumer/S3_DESIGN_v3_2_1.md`). Weather decides
once, at look-1 (RSI S2'). S2's canary recomputed look-1 on every run and acted on the
archive write's own status. That meant:
- a look-1 PASS that the soak or the interlock held on its FIRST sighting could never
  advance, since every later run was DUPLICATE (B1);
- a write that committed but was reported otherwise (`execute_returning` retries after
  a commit, N13) could hold a first FAIL forever.

S3's actuator reads the FIRST DURABLE decision on every run and acts on it. That record
cannot live in `research_verdicts`: that archive's spec (§6.1.1) says it is "never used to
compute ... live verdicts". So the gate path owns a store of its own.

WHAT THIS ADDS
--------------
- `live_gate_decisions`: one row per trial key (`live_look1:<metric_kind>:<model>:v<n>`,
  the S2' idempotency key), UNIQUE, so the first durable write wins. Written only by the
  canary, in ONE transaction with its `research_verdicts` archive copy.
- `model_registry_transitions`: one row per conditional tier transition that
  `ModelRegistry.transition()` makes, in the same transaction as the status change. It is
  the durable record of, e.g., when a θ entered paper_active; `model_registry` itself
  keeps no status-change timestamp.
- Both are append-only by trigger (UPDATE, DELETE and TRUNCATE raise), as in 063.
- Two partial UNIQUE indexes on `model_registry`. `transition(require_tier_empty=True)`
  serialises its own writers on an advisory lock (`FOR UPDATE` on an empty tier locks
  nothing); these indexes refuse a second holder on the two tiers they cover even from a
  writer that bypasses `transition()`:
  - at most one `paper_active` row per domain. Measured on gmk 2026-09-27T14:16:43Z,
    read-only: 0 paper_active rows in any domain.
  - at most one WEATHER `shadow_production` row. Weather held 0 then. NOT global:
    hedging holds 3 legitimate per-underlying shadows (deep_hedger_btc/eth/spy).

DOWNGRADE
---------
REFUSES while either table holds a row: those rows are durable records (the first look-1
decisions, the tier-transition log) that a downgrade would destroy. Export them first,
then set `SIBYL_MIGRATION_072_DROP_POPULATED=1` to drop them (the tables go CASCADE). The
check LOCKS both tables (ACCESS EXCLUSIVE, fixed order) before counting, and the locks hold
through the drops in the same migration transaction: no row commits in between.
"""

from __future__ import annotations

import os

from alembic import op

revision: str = "072"
down_revision: str | None = "071"
branch_labels = None
depends_on = None

_TABLES = ("live_gate_decisions", "model_registry_transitions")

#: Set to "1" to let the downgrade drop POPULATED tables (see DOWNGRADE above).
DROP_POPULATED_ENV = "SIBYL_MIGRATION_072_DROP_POPULATED"

_REFUSE_IF_POPULATED = """
    DO $$
    DECLARE
        n_decisions bigint := 0;
        n_transitions bigint := 0;
    BEGIN
        -- LOCK FIRST, then count: held (ACCESS EXCLUSIVE, fixed order) through the drops in
        -- this same migration transaction, so no row can commit between the count and the
        -- DROP.
        IF to_regclass('live_gate_decisions') IS NOT NULL THEN
            LOCK TABLE live_gate_decisions IN ACCESS EXCLUSIVE MODE;
        END IF;
        IF to_regclass('model_registry_transitions') IS NOT NULL THEN
            LOCK TABLE model_registry_transitions IN ACCESS EXCLUSIVE MODE;
        END IF;
        IF to_regclass('live_gate_decisions') IS NOT NULL THEN
            SELECT count(*) INTO n_decisions FROM live_gate_decisions;
        END IF;
        IF to_regclass('model_registry_transitions') IS NOT NULL THEN
            SELECT count(*) INTO n_transitions FROM model_registry_transitions;
        END IF;
        IF n_decisions > 0 OR n_transitions > 0 THEN
            RAISE EXCEPTION
                '072 downgrade REFUSED: live_gate_decisions holds % row(s) and '
                'model_registry_transitions % row(s), durable records a downgrade would '
                'destroy. Export them, then set SIBYL_MIGRATION_072_DROP_POPULATED=1.',
                n_decisions, n_transitions;
        END IF;
    END $$
"""


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS live_gate_decisions (
            decision_id      BIGSERIAL PRIMARY KEY,
            decision_key     TEXT NOT NULL,
            domain           TEXT NOT NULL,
            model_id         TEXT NOT NULL,
            model_version    INTEGER NOT NULL,
            metric_kind      TEXT NOT NULL,
            outcome          TEXT NOT NULL
                CHECK (outcome IN ('PASS', 'FAIL', 'INSUFFICIENT')),
            reason_code      TEXT NOT NULL,
            event_set_sha256 TEXT,
            window_start     TIMESTAMPTZ,
            window_end       TIMESTAMPTZ,
            detail           JSONB,
            decided_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
            written_by       TEXT NOT NULL,
            CONSTRAINT live_gate_decisions_key UNIQUE (decision_key)
        )
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_live_gate_decisions_model
            ON live_gate_decisions (domain, model_id, model_version)
        """
    )
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS model_registry_transitions (
            transition_id BIGSERIAL PRIMARY KEY,
            model_id      TEXT NOT NULL,
            model_version INTEGER NOT NULL,
            domain        TEXT NOT NULL,
            from_status   TEXT NOT NULL,
            to_status     TEXT NOT NULL,
            at            TIMESTAMPTZ NOT NULL DEFAULT now(),
            written_by    TEXT NOT NULL,
            reason        TEXT
        )
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_model_registry_transitions_model
            ON model_registry_transitions (model_id, model_version, at DESC)
        """
    )
    for table in _TABLES:
        op.execute(
            f"""
            CREATE OR REPLACE FUNCTION {table}_append_only()
            RETURNS TRIGGER AS $$
            BEGIN
                RAISE EXCEPTION '{table} is append-only: % rejected.', TG_OP;
            END;
            $$ LANGUAGE plpgsql
            """
        )
        # DROP-then-CREATE: CREATE TRIGGER has no IF NOT EXISTS, so a re-run on a
        # partially-applied database would otherwise abort here.
        op.execute(f"DROP TRIGGER IF EXISTS {table}_no_mutate ON {table}")
        op.execute(
            f"""
            CREATE TRIGGER {table}_no_mutate
                BEFORE UPDATE OR DELETE ON {table}
                FOR EACH ROW EXECUTE FUNCTION {table}_append_only()
            """
        )
        # A FOR EACH ROW trigger does not fire on TRUNCATE; this statement-level one does.
        op.execute(f"DROP TRIGGER IF EXISTS {table}_no_truncate ON {table}")
        # SAFETY: this statement DESTROYS NO DATA. The word TRUNCATE is the trigger's
        # event (`BEFORE TRUNCATE`): it BLOCKS truncation; its function only RAISEs.
        op.execute(
            f"""
            CREATE TRIGGER {table}_no_truncate
                BEFORE TRUNCATE ON {table}
                FOR EACH STATEMENT EXECUTE FUNCTION {table}_append_only()
            """
        )
    op.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS idx_model_registry_domain_paper_active
            ON model_registry (domain) WHERE status = 'paper_active'
        """
    )
    op.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS idx_model_registry_weather_shadow
            ON model_registry (domain)
            WHERE status = 'shadow_production' AND domain = 'weather'
        """
    )


def downgrade() -> None:
    if os.environ.get(DROP_POPULATED_ENV) != "1":
        op.execute(_REFUSE_IF_POPULATED)  # raises, and drops nothing, while rows exist
    # SAFETY: 072's own additive objects only, created empty (the two indexes carry no
    # data). Nothing earlier depends on them.
    op.execute("DROP INDEX IF EXISTS idx_model_registry_weather_shadow")
    # SAFETY: as above.
    op.execute("DROP INDEX IF EXISTS idx_model_registry_domain_paper_active")
    for table in _TABLES:
        # SAFETY: 072's own tables; the triggers and functions go with them.
        op.execute(f"DROP TRIGGER IF EXISTS {table}_no_truncate ON {table}")
        # SAFETY: as above.
        op.execute(f"DROP TRIGGER IF EXISTS {table}_no_mutate ON {table}")
        # SAFETY: 072's own append-only table (the store / the transition log).
        op.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
        # SAFETY: as above.
        op.execute(f"DROP FUNCTION IF EXISTS {table}_append_only()")
