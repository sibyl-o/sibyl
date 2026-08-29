"""#1845 — the deferral's premises are evaluated, not remembered.

A 7-leg panel unanimously said don't build the durable outbox, and the issue was
closed "deferred with tripwires". Written tripwires rot: the conditions sit in
an issue nobody re-reads while the world moves. That is how #2007's gap grew
from -1242c to -5906c behind a parked adjudication.

This check reports whether the deferral still holds. It never says "build it".
"""

from __future__ import annotations

from sibyl.auditing.checks.outbox_tripwires import check_outbox_deferral_premises as check


class _Db:
    def __init__(self, live_rows=0, repairs=0, boom=False, boom_repairs_only=False):
        self._live, self._repairs = live_rows, repairs
        self._boom, self._boom_repairs = boom, boom_repairs_only

    def execute_returning(self, q, p=None):
        live_query = "<>" in q
        if self._boom or (self._boom_repairs and not live_query):
            raise RuntimeError("pg down")
        return (self._live,) if live_query else (self._repairs,)


def test_a_paper_only_world_keeps_the_deferral():
    f = check(db=_Db())
    assert f.ok is True and f.severity == "info"


def test_money_on_the_dual_write_trips_it():
    """The panel's condition: build the outbox where money is real, first."""
    f = check(db=_Db(live_rows=7))
    assert f.ok is False and "NON-paper account" in f.actual


def test_too_many_repairs_trips_it():
    """Manual remediation stops being the cheaper option past ~2/quarter."""
    f = check(db=_Db(repairs=5))
    assert f.ok is False and "5 stamped remediations" in f.actual


def test_two_repairs_is_within_budget():
    """Boundary: the threshold is 'more than', not 'at'."""
    assert check(db=_Db(repairs=2)).ok is True


def test_an_unreadable_store_is_UNKNOWN_not_fine():
    """THE POINT of the whole module. Defaulting an unreadable premise to
    'holds' would make the tripwire quietly un-trippable — the failure it
    exists to prevent."""
    f = check(db=_Db(boom=True))
    assert f.ok is False
    assert "absence of evidence" in f.summary


def test_no_db_handle_is_also_unknown():
    f = check()
    assert f.ok is False and "unknown" in f.summary


def test_it_never_tells_you_to_build_the_outbox():
    """A tripwire that prescribes is a tripwire that gets ignored when its
    prescription is wrong. It reports; the operator re-argues."""
    f = check(db=_Db(live_rows=7))
    assert "re-argument" in f.summary
    assert "do not build the outbox reflexively" in f.remediation


def test_a_prose_mention_cannot_trip_it():
    """SELF-CAUGHT TWICE. The first version grepped live_trader.py for
    'append_event(' and tripped on a DOCSTRING. The AST rewrite then tripped
    CORRECTLY and PERMANENTLY, because LiveTrader genuinely appends and serves
    the PAPER books too — a condition that is always true is a standing false
    alarm. The premise is now measured from ledger DATA, so source prose cannot
    reach it at all."""
    import ast
    import inspect

    import sibyl.auditing.checks.outbox_tripwires as m

    # Assert the PROPERTY (no filesystem reads), not a substring — this file's
    # own docstring mentions live_trader while explaining the history, and a
    # naive grep would fail on prose. That is the same mistake, one level up.
    tree = ast.parse(inspect.getsource(m))
    reads = {"read_text", "open", "read_bytes", "iterdir", "glob"}
    found = [
        n.func.attr if hasattr(n.func, "attr") else getattr(n.func, "id", "")
        for n in ast.walk(tree)
        if isinstance(n, ast.Call)
    ]
    assert not (reads & set(found)), (
        f"the premise must come from data, not files: {reads & set(found)}"
    )


def test_an_unreadable_REPAIR_count_alone_is_still_unknown():
    """DISCRIMINATING CASE, added after mutation testing.

    The blanket-boom test fails BOTH queries, so it could not tell whether the
    repair path specifically defaults to 0 — the fail-soft that would make this
    tripwire quietly un-trippable. Mutation proved the gap: changing
    `_remediation_rows`'s except to `return 0` reddened nothing. Fail only the
    repair query.
    """
    f = check(db=_Db(boom_repairs_only=True))
    assert f.ok is False
    assert "repair rate unknown" in f.actual


def test_the_framework_style_call_is_not_permanently_unknown(monkeypatch):
    """SELF-CAUGHT. The framework invokes checks as `check.fn()` with NO
    arguments. An injected-only `db` would therefore be None in production on
    every run, reporting "unknown" forever — a PERMANENT WARN, which is exactly
    the standing false alarm this module exists to prevent.

    Under pytest the ambient pool is deliberately NOT resolved (it would read
    whatever the shell points at — production, on this host), so the honest
    assertion is that the resolver is CONSULTED, not that it returns rows.
    """
    import sibyl.auditing.checks.outbox_tripwires as m

    consulted: list[bool] = []

    def _fake_ambient():
        consulted.append(True)
        return _Db()

    monkeypatch.setattr(m, "_ambient_db", _fake_ambient)
    f = m.check_outbox_deferral_premises()
    assert consulted, "the check must resolve a db itself, not rely on injection"
    assert f.ok is True


def test_under_pytest_the_ambient_pool_is_refused(monkeypatch):
    """An un-injected test must not silently read production."""
    import sibyl.auditing.checks.outbox_tripwires as m

    monkeypatch.setenv("PYTEST_CURRENT_TEST", "x")
    assert m._ambient_db() is None
