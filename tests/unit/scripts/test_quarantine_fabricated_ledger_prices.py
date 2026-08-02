"""The quarantine must be keyed on STRATEGY, never on the value alone.

50c is a legitimate market price. A blanket `WHERE market_price_cents = 50`
would destroy real quotes — measured on production 2026-08-01 there are 484 of
them, from five strategy/domain pairs that genuinely quoted even money. The two
synthesizers, by contrast, sit at 88-94% exactly-50, which is a constant rather
than a market.

These tests exist because the broadening is a one-word edit (dropping the
strategy predicate) and the damage would be silent and irreversible in aggregate
— the surviving rows would look exactly like the fabricated ones.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "quarantine_fabricated_ledger_prices.py"
_spec = importlib.util.spec_from_file_location("quarantine_mod", _SCRIPT)
assert _spec and _spec.loader
quarantine = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(quarantine)


def test_only_the_two_synthesizers_are_in_scope():
    """Adding a strategy here silently widens a destructive UPDATE."""
    assert set(quarantine.SENTINEL_STRATEGIES) == {
        "crypto_full_ladder",
        "shadow_forecaster",
    }


def test_the_sentinel_value_matches_the_producer():
    from sibyl.execution.live_trader import _CRYPTO_LADDER_UNKNOWN_PRICE_CENTS

    assert quarantine.SENTINEL_VALUE == _CRYPTO_LADDER_UNKNOWN_PRICE_CENTS


@pytest.mark.parametrize(
    "sql_name",
    ["_SELECT_AFFECTED", "_COUNT_BY_DAY", "_UPDATE_DAY"],
)
def test_every_targeting_query_is_strategy_scoped(sql_name):
    """A query that matches on price alone would sweep up real quotes."""
    sql = getattr(quarantine, sql_name)
    assert "strategy = ANY(%(strategies)s)" in sql, sql_name
    assert "market_price_cents = %(sentinel)s" in sql, sql_name


def test_the_update_only_touches_rows_still_holding_the_sentinel():
    """This is what makes a re-run after a partial failure safe."""
    assert "market_price_cents = %(sentinel)s" in quarantine._UPDATE_DAY
    assert "SET market_price_cents = NULL" in quarantine._UPDATE_DAY


def test_the_update_is_partitioned_by_day():
    """One statement over ~1M rows would hold a long lock and burst WAL."""
    assert "created_at::date = %(day)s" in quarantine._UPDATE_DAY


def test_the_preserved_query_is_the_exact_complement():
    """It reports what we are NOT touching; if it drifts, the report lies."""
    assert "strategy <> ALL(%(strategies)s)" in quarantine._COUNT_PRESERVED
    assert "market_price_cents = %(sentinel)s" in quarantine._COUNT_PRESERVED


def test_params_passes_a_list_not_a_tuple():
    """psycopg2 adapts a list to a Postgres array; a tuple becomes a record."""
    p = quarantine._params()
    assert isinstance(p["strategies"], list)
    assert p["sentinel"] == quarantine.SENTINEL_VALUE


class TestCutoverBound:
    """The script must never reach a row recorded AFTER quote recovery shipped.

    Before that change both synthesizers were structurally incapable of holding a
    real quote — no quote client at all — which is what makes a strategy-keyed
    predicate exact rather than merely distributional. After it,
    `crypto_full_ladder` records the REAL two-sided Kalshi touch, so a genuine 50c
    quote from that strategy is now possible and an unbounded re-run would destroy
    exactly the data the recovery exists to create.
    """

    def test_a_cutover_constant_exists_and_is_a_date(self):
        from datetime import date

        assert date.fromisoformat(quarantine.QUOTE_RECOVERY_CUTOVER)

    @pytest.mark.parametrize("sql_name", ["_SELECT_AFFECTED", "_COUNT_BY_DAY", "_UPDATE_DAY"])
    def test_every_targeting_query_is_time_bounded(self, sql_name):
        """An unbounded UPDATE is the destructive case; all three must be bounded."""
        sql = getattr(quarantine, sql_name)
        assert "created_at < %(cutover)s::date" in sql, sql_name

    def test_the_cutover_is_passed_as_a_param(self):
        assert quarantine._params()["cutover"] == quarantine.QUOTE_RECOVERY_CUTOVER
