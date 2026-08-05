"""Tests for the shadow-vs-production parity probe (the #35 class detector)."""

from __future__ import annotations

import pytest

from sibyl.doctor.probe import Finding, Severity, SkipProbe
from sibyl.doctor.probes.parity import ParityProbe


class FakeDB:
    """Dispatches the table-present, identities, and pairs queries."""

    def __init__(self, identities=None, pairs=None, *, table_present=True, raises=None):
        self.identities = identities if identities is not None else []
        self.pairs = pairs if pairs is not None else {}
        self.table_present = table_present
        self.raises = raises
        self.queries: list[str] = []
        self.pair_params: list[tuple] = []

    def fetch_all_dicts(self, query, params=None):
        self.queries.append(query)
        if self.raises is not None:
            raise self.raises
        if "to_regclass" in query:
            return [{"table_present": self.table_present}]
        if "GROUP BY domain" in query:
            return self.identities
        # pairs query: dispatch by domain (params[0])
        self.pair_params.append(params)
        return self.pairs.get(params[0], [])


def _identity(domain, model_id, version, n_rows):
    return {"domain": domain, "model_id": model_id, "model_version": version, "n_rows": n_rows}


def _pairs(deltas, base=0.4):
    return [{"p_prod": base, "p_shadow": base + d} for d in deltas]


def _run(db) -> list[Finding]:
    return list(ParityProbe(db=db).run())


def _one(findings, domain) -> Finding:
    matches = [f for f in findings if f.headline.startswith(f"{domain}:")]
    assert len(matches) == 1, [f.headline for f in findings]
    return matches[0]


class TestSkips:
    def test_skips_when_db_unreachable(self):
        with pytest.raises(SkipProbe):
            _run(FakeDB(raises=ConnectionError("nope")))

    def test_skips_when_table_missing(self):
        with pytest.raises(SkipProbe):
            _run(FakeDB(table_present=False))


class TestVerdicts:
    def test_identical_forecasts_are_critical(self):
        db = FakeDB(
            identities=[
                _identity("crypto", "crypto_v16b", 0, 800_000),
                _identity("crypto", "crypto_20260704_1900", 0, 500_000),
            ],
            pairs={"crypto": _pairs([0.0] * 150)},
        )
        f = _one(_run(db), "crypto")
        assert f.severity is Severity.CRITICAL
        assert f.measured["max_abs_delta_prob"] == 0.0
        assert f.measured["zero_delta_share"] == 1.0
        assert f.measured["n_pairs"] == 150
        assert "#35" in (f.inferred or "")

    def test_the_35_residual_is_still_critical(self):
        # The live #35 shape: 93% exactly zero, residual ≤1.5e-6.
        deltas = [0.0] * 140 + [1.5e-6] * 10
        db = FakeDB(
            identities=[
                _identity("crypto", "a", 0, 100_000),
                _identity("crypto", "b", 0, 90_000),
            ],
            pairs={"crypto": _pairs(deltas)},
        )
        f = _one(_run(db), "crypto")
        assert f.severity is Severity.CRITICAL
        assert 0 < f.measured["max_abs_delta_prob"] < 1e-5
        assert f.measured["zero_delta_share"] < 1.0

    def test_near_identical_warns(self):
        db = FakeDB(
            identities=[_identity("mlb", "m", 1, 500), _identity("mlb", "m", 2, 400)],
            pairs={"mlb": _pairs([5e-5] * 120)},
        )
        f = _one(_run(db), "mlb")
        assert f.severity is Severity.WARN

    def test_distinct_forecasts_are_ok_with_evidence(self):
        db = FakeDB(
            identities=[_identity("mlb", "m", 1, 500), _identity("mlb", "m", 2, 400)],
            pairs={"mlb": _pairs([0.02, 0.05, -0.01] * 40)},
        )
        f = _one(_run(db), "mlb")
        assert f.severity is Severity.OK
        # The conclusion never travels without its operands (the probe contract).
        assert f.measured["n_pairs"] == 120
        assert f.measured["max_abs_delta_prob"] == pytest.approx(0.05)

    def test_single_identity_is_a_note_not_silence(self):
        db = FakeDB(identities=[_identity("equities", "v7", 1, 300)])
        f = _one(_run(db), "equities")
        assert f.severity is Severity.NOTE
        assert "no shadow" in f.headline

    def test_underpowered_pairing_is_a_note(self):
        db = FakeDB(
            identities=[_identity("nfl", "n", 1, 50), _identity("nfl", "n", 2, 40)],
            pairs={"nfl": _pairs([0.0] * 5)},  # 5 identical pairs prove NOTHING
        )
        f = _one(_run(db), "nfl")
        assert f.severity is Severity.NOTE
        assert "underpowered" in f.headline

    def test_empty_window_is_a_note(self):
        db = FakeDB(identities=[])
        findings = _run(db)
        assert len(findings) == 1
        assert findings[0].severity is Severity.NOTE
        assert findings[0].measured["rows_examined"] == 0

    def test_pairs_top_two_identities_by_volume(self):
        db = FakeDB(
            identities=[
                _identity("crypto", "big", 3, 900),
                _identity("crypto", "mid", 2, 500),
                _identity("crypto", "old", 1, 10),
            ],
            pairs={"crypto": _pairs([0.02] * 150)},
        )
        _run(db)
        params = db.pair_params[0]
        assert params[2] == "big" and params[4] == "mid"  # never the 10-row relic

    def test_multiple_domains_each_get_a_finding(self):
        db = FakeDB(
            identities=[
                _identity("crypto", "a", 0, 900),
                _identity("crypto", "b", 0, 800),
                _identity("mlb", "m", 1, 500),
            ],
            pairs={"crypto": _pairs([0.0] * 150)},
        )
        findings = _run(db)
        assert {f.headline.split(":")[0] for f in findings} == {"crypto", "mlb"}
