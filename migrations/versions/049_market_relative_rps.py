"""Market-baseline RPS + skill delta on model_performance_series (S3).

Revision ID: 049
Revises: 048
Create Date: 2026-07-02

ADR-021 market-relative scoring for the crypto scalar-bracket path. Every
event-level RPS series point (migration 040) so far answered only "how good is
the model's ladder?" — never "is it better than just taking the MARKET's
ladder?". These columns make the scoreboard answer that natively:

* ``market_rps`` — mean per-event RPS of the MARKET-IMPLIED ladder
  (``market_price_cents / 100`` per bracket, normalized across the partition
  exactly like the model's probability vector) over the market-eligible subset
  of the scored events.
* ``rps_skill`` — the PAIRED mean of ``market_rps − model_rps`` over those same
  market-eligible events (skill = market_rps − rps; RPS is lower-is-better, so
  POSITIVE skill = the model beats the market). Paired per-event, never a
  difference of means over mismatched event sets.

An event is market-INELIGIBLE (excluded from the baseline, still scored for the
model series — the baseline is a sidecar, never a filter) when any bracket
carries a NULL ``market_price_cents`` or the exact-50 paper placeholder.

Provenance of the defaults / why this matters (S1 skill map, live gmk, n=384
side-reconstructed settled v16b contracts): v16b skill vs the Kalshi mid is
+0.017 overall but +0.105 with an 80.6% hit rate in the MID band
|market_prob − 0.5| ∈ [0.15, 0.35] (n=103), ~zero near-money (<0.15) and
NEGATIVE (−0.065) far-OTM (>0.35) — raw RPS alone cannot see any of that
structure; the exact-50 placeholder contaminated 4.9% of rows, hence the
eligibility gate.

Per-family columns rather than overloading ``rps``: a market baseline is not a
model score; a reader keying on one must never pick up the other. All columns
are nullable (additive; every existing row and every binary/crps/strategy row
leaves them NULL; a scored crypto point with zero market-eligible events writes
NULL, never a fabricated 0).
"""

from __future__ import annotations

from alembic import op

revision: str = "049"
down_revision: str | None = "048"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

_MARKET_RPS_COLUMNS = (
    "market_rps DOUBLE PRECISION",
    "rps_skill DOUBLE PRECISION",
)


def upgrade() -> None:
    for col in _MARKET_RPS_COLUMNS:
        op.execute(f"ALTER TABLE model_performance_series ADD COLUMN IF NOT EXISTS {col}")


def downgrade() -> None:
    for col in _MARKET_RPS_COLUMNS:
        name = col.split()[0]
        op.execute(f"ALTER TABLE model_performance_series DROP COLUMN IF EXISTS {name}")
