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


class TestQuarantineExclusion:
    """Quarantined rows are non-trials and must not deflate a DSR.

    Context (2026-07-31): a unit test wrote 23 rows into PRODUCTION
    `strategy_trials` — `alpha`, `beta`, `strat_00..13`, `aaa`/`bbb`/`ccc`,
    `flaky`, `heavy`, `listed_strat`, `unlisted_strat`, every one a literal in
    tests/unit/scripts/test_run_r_strategies.py. They inflated the rstrat floor
    from 40 real strategies to 63, an input to the pre-registered 2026-08-19
    decision look. See docs/preregistration/2026-08-19-decision-protocol-
    amendment-01.md.
    """

    def test_global_count_excludes_quarantined(self):
        db = _FakeDb(count=40)
        assert current_n_trials(db) == 40
        sql, _ = db.calls[0]
        assert "NOT starts_with(reason, 'quarantine:')" in sql

    def test_domain_count_excludes_quarantined(self):
        db = _FakeDb(insert_returns=(40,))
        assert domain_n_trials(db, "rstrat") == 40
        sql, params = db.calls[0]
        assert "NOT starts_with(reason, 'quarantine:')" in sql
        assert params == ("rstrat",)

    def test_no_literal_percent_in_either_count(self):
        """A `LIKE 'quarantine:%'` would need `%%` in the parameterized
        statement and a bare `%` in the unparameterized one — opposite
        escapes for the same predicate, which is how that bug ships.
        `starts_with` keeps both statements identical."""
        from sibyl.research.strategy_trials import _COUNT, _COUNT_DOMAIN

        assert "%" not in _COUNT
        assert _COUNT_DOMAIN.count("%") == 1, "only the psycopg2 %s placeholder"
        assert "%s" in _COUNT_DOMAIN

    def test_quarantine_is_not_a_delete(self):
        """Quarantining must never remove a row: the table's monotonicity
        invariant holds because nothing is ever deleted. A DELETE-based fix
        would have silently broken the guarantee the module docstring makes."""
        import sibyl.research.strategy_trials as mod

        src = mod.__doc__ or ""
        assert "DELETE" not in mod._COUNT.upper()
        assert "DELETE" not in mod._COUNT_DOMAIN.upper()
        assert mod.QUARANTINE_PREFIX == "quarantine:"
        assert src, "module docstring documents the append-only invariant"
