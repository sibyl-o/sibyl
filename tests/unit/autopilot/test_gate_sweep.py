"""Tests for the armed-challenger gate sweep.

The sweep's whole job is to make verdicts happen unattended, so the tests
pin the properties that matter when nobody is watching: it never mutates,
it never lets one bad challenger hide the others, and a gate that DIED is
never reported as a gate that PASSED.
"""

from __future__ import annotations

from typing import Any

import pytest

from sibyl.autopilot import gate_sweep as gs

_ARMED = [
    {"domain": "crypto", "model_id": "crypto_20260704_1900", "version": 0},
    {"domain": "equities", "model_id": "equities_v8_meta", "version": 8},
    {"domain": "hedging", "model_id": "deep_hedger_btc", "version": 1},
]


class _FakeDb:
    """Records every statement so a mutation attempt is detectable."""

    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self.rows = _ARMED if rows is None else rows
        self.statements: list[str] = []

    def fetch_all_dicts(self, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
        self.statements.append(sql)
        return list(self.rows)

    # Any write path the sweep might accidentally reach.
    def execute(self, sql: str, params: tuple = ()) -> None:  # pragma: no cover
        self.statements.append(sql)
        raise AssertionError("gate_sweep must never write")


def _verdict(**over: Any) -> dict[str, Any]:
    base = {
        "verdict": "fail_superiority",
        "passed": False,
        "pre_registered": True,
        "n_matched": 1050,
        "reason": "FAIL (superiority): delta_ci_low=-0.0021 <= margin +0.0050",
    }
    base.update(over)
    return base


class _Ret:
    def __init__(self, d: dict[str, Any]) -> None:
        self._d = d

    def to_dict(self) -> dict[str, Any]:
        return self._d


def test_sweep_is_read_only(monkeypatch) -> None:
    """The sweep answers a question; it must not change the answer."""
    db = _FakeDb()
    monkeypatch.setattr(gs, "live_confirmation", lambda *a, **k: _Ret(_verdict()))
    gs.sweep(db)
    joined = " ".join(db.statements).lower()
    for forbidden in ("insert", "update", "delete", "drop"):
        assert forbidden not in joined


def test_records_the_real_reject_verdict(monkeypatch) -> None:
    """The 2026-08-07 crypto result: a fully-powered, decisive REJECT.

    n=1050 with a CI entirely below zero is NOT 'insufficient data' — the
    challenger was genuinely worse. Preserved as a regression because it is
    the finding that reframed the whole diagnosis.
    """
    db = _FakeDb(rows=[_ARMED[0]])
    monkeypatch.setattr(gs, "live_confirmation", lambda *a, **k: _Ret(_verdict()))
    (result,) = gs.sweep(db)
    assert result.verdict == "fail_superiority"
    assert result.n_matched == 1050
    assert result.pre_registered is True
    assert result.passed is False
    assert result.actionable is False


def test_unregistered_challenger_is_not_a_pass(monkeypatch) -> None:
    """An unregistered trial cannot be confirmed — anti-hypothesis-shopping.

    Four of five armed shadows sit here. It must read as 'cannot decide',
    never as approval.
    """
    db = _FakeDb(rows=[_ARMED[2]])
    monkeypatch.setattr(
        gs,
        "live_confirmation",
        lambda *a, **k: _Ret(
            _verdict(
                verdict="insufficient_no_pre_registration",
                pre_registered=False,
                n_matched=0,
                reason="INSUFFICIENT: no pre-registration",
            )
        ),
    )
    (result,) = gs.sweep(db)
    assert result.actionable is False
    assert result.pre_registered is False


def test_a_raising_gate_is_never_actionable(monkeypatch) -> None:
    """'The checker died' must never read as 'the checker approved'."""
    db = _FakeDb(rows=[_ARMED[0]])

    def boom(*a: Any, **k: Any) -> Any:
        raise RuntimeError("ledger unavailable")

    monkeypatch.setattr(gs, "live_confirmation", boom)
    (result,) = gs.sweep(db)
    assert result.verdict is None
    assert result.passed is False
    assert result.actionable is False
    assert "ledger unavailable" in (result.error or "")


def test_one_bad_challenger_does_not_blind_the_others(monkeypatch) -> None:
    """A gate that dies on row 1 must still report rows 2..N."""
    db = _FakeDb()
    calls = {"n": 0}

    def flaky(*a: Any, **k: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("transient")
        return _Ret(_verdict())

    monkeypatch.setattr(gs, "live_confirmation", flaky)
    results = gs.sweep(db)
    assert len(results) == 3
    assert results[0].error is not None
    assert all(r.error is None for r in results[1:])


def test_summarize_surfaces_ineligible_as_first_class(monkeypatch) -> None:
    """Ineligible is the throughput constraint, so it gets its own count."""
    db = _FakeDb()
    seq = [
        _verdict(),  # rejected, registered
        _verdict(verdict="insufficient_no_pre_registration", pre_registered=False, n_matched=0),
        _verdict(verdict="pass_superiority", passed=True),
    ]
    it = iter(seq)
    monkeypatch.setattr(gs, "live_confirmation", lambda *a, **k: _Ret(next(it)))
    summary = gs.summarize(gs.sweep(db))
    assert summary["n_armed"] == 3
    assert summary["n_passed"] == 1
    assert summary["n_rejected"] == 1
    assert summary["ineligible"] == 1
    assert summary["errors"] == 0
    assert summary["n_decisive"] == 2


def test_registered_insufficiency_is_not_a_rejection(monkeypatch) -> None:
    """THE misreport the panel found (5 legs, verified).

    A pre-registered challenger whose trial has too few matched events
    satisfies "registered and not passed" — the old arithmetic called that a
    REJECTION, claiming the gate rejected a challenger when it had declined to
    decide. That inflates the rejection count and, worse, corrupts the
    denominator of any acceptance rate derived from it.
    """
    db = _FakeDb(rows=[_ARMED[0]])
    monkeypatch.setattr(
        gs,
        "live_confirmation",
        lambda *a, **k: _Ret(
            _verdict(
                verdict="insufficient",
                passed=False,
                pre_registered=True,  # registered — but undecided
                n_matched=4,
                reason="INSUFFICIENT: n_matched=4 < min_n=12",
            )
        ),
    )
    summary = gs.summarize(gs.sweep(db))
    assert summary["n_rejected"] == 0, "an undecided trial is not a rejection"
    assert summary["n_insufficient"] == 1
    assert summary["n_decisive"] == 0


def test_buckets_are_a_true_partition(monkeypatch) -> None:
    """Every result lands in exactly one bucket — pinned by the assertion in
    summarize(). Catches gate-contract drift the moment it appears."""
    db = _FakeDb()
    seq = [
        _verdict(verdict="pass_superiority", passed=True),
        _verdict(verdict="insufficient", passed=False, pre_registered=True, n_matched=2),
        _verdict(verdict="insufficient_no_pre_registration", pre_registered=False),
    ]
    it = iter(seq)
    monkeypatch.setattr(gs, "live_confirmation", lambda *a, **k: _Ret(next(it)))
    s = gs.summarize(gs.sweep(db))
    assert (
        s["n_passed"] + s["n_rejected"] + s["n_insufficient"] + s["ineligible"] + s["errors"]
        == s["n_armed"]
    )


def test_pass_without_pre_registration_is_not_actionable(monkeypatch) -> None:
    """The one condition the whole edifice exists to prevent.

    If the gate ever returned passed=True on an unregistered challenger — a
    bug or contract drift — the sweep must NOT report an actionable pass."""
    db = _FakeDb(rows=[_ARMED[0]])
    monkeypatch.setattr(
        gs,
        "live_confirmation",
        lambda *a, **k: _Ret(
            _verdict(verdict="pass_superiority", passed=True, pre_registered=False)
        ),
    )
    (result,) = gs.sweep(db)
    assert result.actionable is False
    assert gs.summarize([result])["n_passed"] == 0


def test_a_truthy_non_boolean_cannot_fail_the_gate_open(monkeypatch) -> None:
    """bool("false") is True. Actionability derives from a verdict allowlist,
    never from a truthy field, so schema drift cannot open the gate."""
    db = _FakeDb(rows=[_ARMED[0]])
    monkeypatch.setattr(
        gs,
        "live_confirmation",
        lambda *a, **k: _Ret(_verdict(verdict="something_unrecognized", passed="false")),
    )
    (result,) = gs.sweep(db)
    assert result.actionable is False


def test_null_version_is_not_collapsed_into_zero(monkeypatch) -> None:
    """version 0 is a REAL identity in this repo — mlb and nhl are both
    registered at version 0 and their ledger rows key on it. A NULL version is
    a different fact and must not masquerade as theirs."""
    db = _FakeDb(rows=[{"domain": "crypto", "model_id": "c1", "version": None}])
    monkeypatch.setattr(gs, "live_confirmation", lambda *a, **k: _Ret(_verdict()))
    (result,) = gs.sweep(db)
    assert result.challenger_version is None


def test_query_does_not_collapse_null_version_in_sql(monkeypatch) -> None:
    """The DB half of the same invariant.

    Guarding only the Python side is insufficient: a `COALESCE(version, 0)`
    in the query means the DB never returns NULL, so the Python guard never
    fires and a versionless row is swept as if it were a genuine version 0.
    """
    db = _FakeDb(rows=[])
    monkeypatch.setattr(gs, "live_confirmation", lambda *a, **k: _Ret(_verdict()))
    gs.sweep(db)
    sql = " ".join(db.statements).lower()
    assert "coalesce" not in sql, "the query must not collapse NULL version into 0"


def test_error_path_does_not_fabricate_measurements(monkeypatch) -> None:
    """A raised gate never measured pre-registration or n — reporting False/0
    would assert facts nobody established."""
    db = _FakeDb(rows=[_ARMED[0]])
    monkeypatch.setattr(
        gs, "live_confirmation", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
    )
    (result,) = gs.sweep(db)
    assert result.pre_registered is None
    assert result.n_matched is None
    assert gs.summarize([result])["complete"] is False


@pytest.mark.parametrize("domains,expected", [(("crypto",), 1), (("crypto", "hedging"), 2)])
def test_domain_filter(monkeypatch, domains: tuple[str, ...], expected: int) -> None:
    db = _FakeDb()
    monkeypatch.setattr(gs, "live_confirmation", lambda *a, **k: _Ret(_verdict()))
    assert len(gs.sweep(db, domains=domains)) == expected
