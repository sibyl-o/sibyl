"""alpha_event_ledger: persist BOTH touch sides + when the quote was observed.

Two pre-merge panel findings, one root cause: `market_price_cents` is the only
quote fact the ledger stores, and it is the TRADED-SIDE price — so the market
half of every comparison is lossy in two different ways.

1. THE BENCHMARK IS ENDOGENOUS TO THE MODEL BEING BENCHMARKED.

   `canonical_market_p_yes_cents` recovers the ask from a YES row and the bid
   from a NO row. Side is chosen by `model >= mid`. So the canonical "market
   ladder" for an event is *ask on the brackets this model likes, bid on the ones
   it doesn't* — a different benchmark vector for production than for shadow even
   with byte-identical cache contents, wherever their side choices differ.

   `rps_skill = market_rps - model_rps` requires `market_rps` to be a property of
   the MARKET. Today each model is scored against a baseline partly constructed
   from its own opinions, and the two identities of the ADR-023 paired comparison
   are therefore not scored against the same thing. `canonical_market_p_yes_cents`
   already documents the bid/ask mixing as a caveat and argues the bias direction
   is conservative — true for ONE model in isolation, but it is not a fixed bias
   across models, which is exactly what a PAIRED comparison needs. Where the two
   models straddle the mid is precisely where their disagreement is interesting,
   and that is exactly where their baselines diverge.

2. NOTHING DOWNSTREAM COULD APPLY A FRESHNESS RULE.

   The scan cache is written hourly (`contract_refresh_interval_seconds = 3600`)
   while ladders are written every poll cycle, so a recorded quote is 0-60 min old.
   That is tolerable ONLY if a scorer can see the age and decide. It could not:
   `record_prediction` builds its INSERT from a fixed `_INSERT_COLUMNS` tuple and
   `Signal.metadata` is NEVER persisted, so the `quote_observed_at` stamped into
   metadata went nowhere. A comment justifying the staleness bound asserted the
   opposite. (Second time in one session that a wrong comment justified a bound —
   the first cost a fix that made the recovery 96.7% inert.)

WHY NOW, AS A COLUMN, RATHER THAN AS A FOLLOW-UP: this is the half that is
UNRECOVERABLE. A quote not captured at decision time cannot be reconstructed
later at any price — Kalshi does not serve historical touch. Changing how the
SCORER consumes these columns is, by contrast, pure recomputation over rows we
already hold. So capture now, decide later.

DELIBERATELY ADDITIVE AND UNREAD. `market_price_cents` keeps its exact current
meaning (traded-side, the executed block's fill cost basis — see
`canonical_market_p_yes_cents`: "Do not 'fix' this by canonicalizing at the write
site"). No reader changes in this migration, so nothing can regress; the worst
case is three NULL columns. Switching `_market_rps_for_event` to a side-independent
convention built from these columns is the follow-up, and it will be able to run
over history because the history will finally exist.
"""

from __future__ import annotations

from alembic import op

revision: str = "061"
down_revision: str | None = "060"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

# The columns, and what each one is FOR:
#
#   quote_bid_cents / quote_ask_cents
#       The raw two-sided touch, exactly as the venue showed it. NOT side-relative:
#       the bid is always the YES bid and the ask always the YES ask, whichever side
#       the model took. That is the whole point — a benchmark built from these is
#       independent of the model's choice, which `market_price_cents` can never be.
#
#   quote_observed_at
#       When the venue showed it — NOT when the row was written. The gap between
#       this and `predicted_at` is the staleness a scorer needs in order to apply
#       any freshness rule at all.
#
# Written as raw DDL rather than `op.add_column` per column so all three share ONE
# lock acquisition (see below).


def upgrade() -> None:
    # ONE `ALTER TABLE`, not three. A nullable no-default ADD COLUMN is catalog-only
    # (no rewrite) on every supported PG, so the lock is held for milliseconds — but
    # ACQUIRING `ACCESS EXCLUSIVE` conflicts with everything, including a routine
    # SELECT's ACCESS SHARE. The hazard is the QUEUE, not the hold: if any backend is
    # mid-transaction on this table, the ALTER waits, and every subsequent request —
    # INCLUDING THE SETTLE-PATH WRITERS — queues behind the waiting ALTER. One slow
    # analytics read can therefore stall live writes for its whole duration. Three
    # separate statements meant three independent chances to do that.
    #
    # `lock_timeout` bounds it: on contention this aborts in 3s and the deploy retries,
    # instead of forming a writer-blocking queue. SET LOCAL because alembic already
    # wraps upgrade() in a transaction, so it reverts on its own.
    op.execute("SET LOCAL lock_timeout = '3s'")
    op.execute(
        "ALTER TABLE alpha_event_ledger "
        "ADD COLUMN quote_bid_cents SMALLINT, "
        "ADD COLUMN quote_ask_cents SMALLINT, "
        "ADD COLUMN quote_observed_at TIMESTAMPTZ"
    )


def downgrade() -> None:
    # SAFETY: this DROPS captured quote history that cannot be re-fetched from the
    # venue. Reversible only in the schema sense. `market_price_cents` is untouched,
    # so every existing reader keeps working either way.
    #
    # Same single-statement + bounded-wait discipline; DROP COLUMN is likewise
    # catalog-only, but takes the identical lock.
    op.execute("SET LOCAL lock_timeout = '3s'")
    op.execute(
        "ALTER TABLE alpha_event_ledger "
        "DROP COLUMN quote_observed_at, "
        "DROP COLUMN quote_ask_cents, "
        "DROP COLUMN quote_bid_cents"
    )
