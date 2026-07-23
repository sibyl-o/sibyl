"""tests/unit/research/test_strategy_trials.py — fail-LOUD n_trials helpers (fake db)."""

import pytest

from sibyl.research.strategy_trials import (
    SEED_REASON,
    current_n_trials,
    domain_n_trials,
    register_seed_trial,
)


class _FakeDb:
    def __init__(self, *, insert_returns=(1,), count=0, raise_on_execute=False):
        self._insert_returns = insert_returns
        self._count = count
        self._raise = raise_on_execute
        self.calls: list[tuple[str, tuple]] = []

    def execute_returning(self, query, params=None):
        if self._raise:
            raise RuntimeError("db down")
        self.calls.append((query, params))
        return self._insert_returns

    def fetch_one_dict(self, query, params=None):
        self.calls.append((query, params))
        return {"n": self._count}


def test_register_seed_trial_inserts_and_returns_true():
    db = _FakeDb(insert_returns=(7,))
    assert register_seed_trial(db, strategy="dispersion", domain="options") is True
    sql, params = db.calls[0]
    assert "INSERT INTO strategy_trials" in sql
    # Idempotency is keyed (strategy, domain) — a same-named strategy in a
    # DIFFERENT domain must insert (distinct trial), not silently no-op.
    assert "ON CONFLICT (strategy, domain)" in sql
    assert "DO NOTHING" in sql and "RETURNING" in sql
    assert params == ("dispersion", "options", SEED_REASON)


def test_register_seed_trial_conflict_returns_false():
    db = _FakeDb(insert_returns=None)  # ON CONFLICT DO NOTHING -> no row returned
    assert register_seed_trial(db, strategy="dispersion", domain="options") is False


def test_register_seed_trial_fails_loud():
    db = _FakeDb(raise_on_execute=True)
    with pytest.raises(RuntimeError, match="db down"):
        register_seed_trial(db, strategy="dispersion", domain="options")


def test_current_n_trials_counts():
    db = _FakeDb(count=17)
    assert current_n_trials(db) == 17
    sql, _ = db.calls[0]
    assert "COUNT(*)" in sql.upper() and "strategy_trials" in sql


def test_domain_n_trials_counts_via_execute_returning():
    # execute_returning is fetchone()-shaped: ONE row tuple, e.g. (9,) for a
    # COUNT(*) — NOT a list of rows. Mirrors register_seed_trial's shape.
    db = _FakeDb(insert_returns=(9,))
    assert domain_n_trials(db, "rstrat") == 9
    sql, params = db.calls[0]
    assert "COUNT(*)" in sql.upper() and "WHERE domain" in sql
    assert params == ("rstrat",)


def test_domain_n_trials_no_row_returns_zero():
    db = _FakeDb(insert_returns=None)
    assert domain_n_trials(db, "rstrat") == 0
