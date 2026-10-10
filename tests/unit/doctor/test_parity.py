"""Tests for the shadow-vs-production parity probe (the #35 class detector)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from sibyl.doctor.probe import Finding, Severity, SkipProbe
from sibyl.doctor.probes.parity import ParityProbe

NOW = datetime(2026, 8, 5, 12, 0, tzinfo=UTC)


class FakeDB:
    """Dispatches table-present, identities, and per-pair queries.

    ``pairs`` maps ``(model_id_a, model_id_b)`` to rows; deliberately has no
    ``transaction`` attribute so the plain fetch path runs (the timeout path
    is exercised via ``raises_on_pairs``).
    """

    def __init__(
        self, identities=None, pairs=None, *, table_present=True, raises=None, raises_on_pairs=None
    ):
        self.identities = identities if identities is not None else []
        self.pairs = pairs if pairs is not None else {}
        self.table_present = table_present
        self.raises = raises
        self.raises_on_pairs = raises_on_pairs
        self.pair_params: list[tuple] = []

    def fetch_all_dicts(self, query, params=None):
        if self.raises is not None:
            raise self.raises
        if "to_regclass" in query:
            return [{"table_present": self.table_present}]
        if "GROUP BY domain" in query:
            return self.identities
        if self.raises_on_pairs is not None:
            raise self.raises_on_pairs
        self.pair_params.append(params)
        return self.pairs.get((params[1], params[6]), [])


def _identity(domain, model_id, version, n_rows):
    return {"domain": domain, "model_id": model_id, "model_version": version, "n_rows": n_rows}


def _rows(deltas, *, base=0.4, span_hours=24.0):
    """One paired tick per delta, spread evenly over ``span_hours``."""
    n = max(len(deltas), 1)
    step = timedelta(hours=span_hours / n)
    return [
        {
            "contract_id": f"C{i}",
            "tick_at": NOW - i * step,
            "p_a": base,
            "p_b": base + d,
        }
        for i, d in enumerate(deltas)
    ]


def _run(db) -> list[Finding]:
    return list(ParityProbe(db=db, now=NOW).run())


def _one(findings, domain) -> Finding:
    matches = [f for f in findings if f.headline.startswith(f"{domain}:")]
    assert len(matches) == 1, [f.headline for f in findings]
    return matches[0]


TWO = [_identity("crypto", "prod", 0, 900), _identity("crypto", "shad", 0, 800)]


class TestSkips:
    def test_skips_when_db_unreachable(self):
        with pytest.raises(SkipProbe):
            _run(FakeDB(raises=ConnectionError("nope")))

    def test_skips_when_table_missing(self):
        with pytest.raises(SkipProbe):
            _run(FakeDB(table_present=False))


class TestVerdicts:
    def test_identical_forecasts_over_a_real_span_are_critical(self):
        db = FakeDB(identities=TWO, pairs={("prod", "shad"): _rows([0.0] * 150, span_hours=24)})
        f = _one(_run(db), "crypto")
        assert f.severity is Severity.CRITICAL
        assert f.measured["max_abs_delta_prob"] == 0.0
        assert f.measured["zero_delta_share"] == 1.0
        assert "#35" in (f.inferred or "")

    def test_the_35_residual_is_still_critical(self):
        # The live #35 shape: 93% exactly zero, residual ≤1.5e-6, weeks-long.
        deltas = [0.0] * 140 + [1.5e-6] * 10
        db = FakeDB(identities=TWO, pairs={("prod", "shad"): _rows(deltas, span_hours=48)})
        f = _one(_run(db), "crypto")
        assert f.severity is Severity.CRITICAL

    def test_partial_vacuity_is_still_critical(self):
        # Panel F16: 99%+ identical with one real outlier must not render OK —
        # a wrapper falling back to production on error looks exactly like this.
        deltas = [0.0] * 199 + [0.3]
        db = FakeDB(identities=TWO, pairs={("prod", "shad"): _rows(deltas, span_hours=24)})
        f = _one(_run(db), "crypto")
        assert f.severity is Severity.CRITICAL
        assert f.measured["zero_delta_share"] >= 0.99
        assert f.measured["max_abs_delta_prob"] == pytest.approx(0.3)

    def test_identical_over_short_span_is_warn_not_critical(self):
        # Panel F20: a deploy-window clamp flap must not page at 3am.
        db = FakeDB(identities=TWO, pairs={("prod", "shad"): _rows([0.0] * 150, span_hours=1.0)})
        f = _one(_run(db), "crypto")
        assert f.severity is Severity.WARN
        assert "short span" in f.headline

    def test_near_identical_p90_warns(self):
        db = FakeDB(identities=TWO, pairs={("prod", "shad"): _rows([5e-5] * 150)})
        f = _one(_run(db), "crypto")
        assert f.severity is Severity.WARN

    def test_distinct_forecasts_are_ok_with_evidence(self):
        db = FakeDB(identities=TWO, pairs={("prod", "shad"): _rows([0.02, 0.05, -0.01] * 50)})
        f = _one(_run(db), "crypto")
        assert f.severity is Severity.OK
        assert f.measured["n_pairs"] == 150
        assert f.measured["p90_abs_delta_prob"] >= 1e-4
        assert f.inferred  # OK still explains itself

    def test_single_identity_is_a_note_not_silence(self):
        db = FakeDB(identities=[_identity("equities", "v7", 1, 300)])
        f = _one(_run(db), "equities")
        assert f.severity is Severity.NOTE
        assert "no shadow" in f.headline

    def test_underpowered_pairing_is_a_note(self):
        db = FakeDB(identities=TWO, pairs={("prod", "shad"): _rows([0.0] * 5)})
        f = _one(_run(db), "crypto")
        assert f.severity is Severity.NOTE
        assert "underpowered" in f.headline

    def test_empty_window_is_a_note(self):
        findings = _run(FakeDB(identities=[]))
        assert len(findings) == 1
        assert findings[0].severity is Severity.NOTE
        assert findings[0].measured["rows_examined"] == 0

    def test_nan_probabilities_cannot_launder_into_ok(self):
        rows = _rows([0.0] * 150, span_hours=24)
        for r in rows[:10]:
            r["p_b"] = float("nan")
        db = FakeDB(identities=TWO, pairs={("prod", "shad"): rows})
        f = _one(_run(db), "crypto")
        assert f.severity is Severity.CRITICAL  # NaN rows dropped, not compared
        assert f.measured["n_pairs"] == 140

    def test_fanout_dedupes_to_one_pair_per_tick(self):
        rows = _rows([0.02] * 150) + _rows([0.9] * 150)  # duplicate (contract, tick) keys
        db = FakeDB(identities=TWO, pairs={("prod", "shad"): rows})
        f = _one(_run(db), "crypto")
        assert f.measured["n_pairs"] == 150  # duplicates collapsed


class TestIdentitySelection:
    def test_worst_pair_wins_not_top_two(self):
        """Panel F10 (unanimous): the week a promotion doubles production
        identities, the identical pair may be ranks (1,3) — top-two-by-volume
        would compare two genuinely-different production epochs and emit a
        false OK on exactly the #35 class."""
        db = FakeDB(
            identities=[
                _identity("crypto", "prod_new", 0, 900),
                _identity("crypto", "prod_old", 0, 850),
                _identity("crypto", "shadow", 0, 500),
            ],
            pairs={
                ("prod_new", "prod_old"): _rows([0.05] * 150),  # epochs differ
                ("prod_new", "shadow"): _rows([0.0] * 150, span_hours=24),  # THE fire
                ("prod_old", "shadow"): _rows([0.05] * 150),
            },
        )
        f = _one(_run(db), "crypto")
        assert f.severity is Severity.CRITICAL
        assert "prod_new" in f.headline and "shadow" in f.headline
        assert f.measured["n_pairs_evaluated"] == 3
        assert len(f.measured["all_pairs_max_abs_delta"]) == 3

    def test_identity_labels_are_ranks_not_roles(self):
        # Panel F11: role assignment is an inference the probe cannot make.
        db = FakeDB(identities=TWO, pairs={("prod", "shad"): _rows([0.02] * 150)})
        f = _one(_run(db), "crypto")
        assert "identity_rank_a" in f.measured and "identity_rank_b" in f.measured
        assert "production_identity" not in f.measured

    def test_pairs_query_failure_is_error_not_skip(self):
        # Panel F2/F18: a mid-incident timeout is the INSTRUMENT breaking —
        # ERROR (cannot rule the fire out), never a silent skip.
        db = FakeDB(identities=TWO, raises_on_pairs=TimeoutError("canceling statement"))
        f = _one(_run(db), "crypto")
        assert f.severity is Severity.ERROR
        assert "unmeasurable" in f.headline
        assert f.measured["query_timeout_ms"] == 5000


def test_the_pooled_path_scopes_its_plan_settings_to_the_query() -> None:
    """The parity queries must not depend on table statistics: with a stale
    histogram the planner picked a rows=1 nested loop and hit the 5 s timeout on
    6 of 6 daily digests (2026-10-10). Both settings are SET LOCAL (a shared pool
    must not leak them) and come BEFORE the query."""
    from contextlib import contextmanager

    from sibyl.doctor.probes.parity import _fetch

    executed: list[str] = []

    class _Cur:
        description = [("a",)]

        def execute(self, sql: str, params: tuple = ()) -> None:
            executed.append(sql)

        def fetchall(self) -> list[tuple]:
            return [(1,)]

    class _Conn:
        @contextmanager
        def cursor(self):  # type: ignore[no-untyped-def]
            yield _Cur()

    class _Pool:
        @contextmanager
        def transaction(self):  # type: ignore[no-untyped-def]
            yield _Conn()

    assert _fetch(_Pool(), "SELECT 1", ()) == [{"a": 1}]
    assert executed[-1] == "SELECT 1"
    assert "SET LOCAL enable_nestloop = off" in executed[:-1]
    assert any(s.startswith("SET LOCAL statement_timeout") for s in executed[:-1])
