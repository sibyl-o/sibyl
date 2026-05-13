"""Tests for OCaml-DX-backed Festina adapters.

The heavy lifting (artifact parsing, normalization, acceleration,
decay) is shared via FileBackedSource and tested in
test_festina_sources_common.py / test_equities_v7_source.py. These
tests just confirm name + halflife contract and protocol adherence,
mirroring tests/unit/trading/test_uw_sources.py.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from sibyl.domains.equities.festina.ocaml_sources import (
    OcamlStressHeadroomSource,
    OcamlVolTermSource,
    OcamlVrpSource,
)
from sibyl.trading.festina.sources import SignalSource

NOW = datetime(2026, 4, 18, 12, 0, 0, tzinfo=UTC)


def _write_artifact(path: Path, scores: dict[str, float]) -> None:
    path.write_text(json.dumps({"as_of": NOW.isoformat(), "scores": scores}))


class TestProtocolAdherence:
    @pytest.mark.parametrize(
        "cls",
        [OcamlVolTermSource, OcamlVrpSource, OcamlStressHeadroomSource],
    )
    def test_satisfies_signal_source_protocol(self, cls, tmp_path):
        adapter = cls(tmp_path / "any.json")
        assert isinstance(adapter, SignalSource)


class TestNamesAndHalflives:
    def test_vol_term_name_and_halflife(self, tmp_path):
        s = OcamlVolTermSource(tmp_path / "x.json")
        assert s.name == "vol_term"
        # Vol term-structure regimes shift slowly — half-life on the order of weeks.
        assert s.halflife_days == pytest.approx(21.0)

    def test_vrp_name_and_halflife(self, tmp_path):
        s = OcamlVrpSource(tmp_path / "x.json")
        assert s.name == "vrp"
        assert s.halflife_days == pytest.approx(14.0)

    def test_stress_headroom_name_and_halflife(self, tmp_path):
        s = OcamlStressHeadroomSource(tmp_path / "x.json")
        assert s.name == "stress_headroom"
        # Tail-risk perception decays fastest — ~1 week.
        assert s.halflife_days == pytest.approx(7.0)

    def test_halflife_ordering(self, tmp_path):
        # Physics check: vol_term > vrp > stress_headroom by design.
        vol_term = OcamlVolTermSource(tmp_path / "x.json").halflife_days
        vrp = OcamlVrpSource(tmp_path / "x.json").halflife_days
        stress = OcamlStressHeadroomSource(tmp_path / "x.json").halflife_days
        assert vol_term > vrp > stress


class TestEndToEndFetch:
    def test_vol_term_fetches_from_artifact(self, tmp_path):
        # Spot-check that the shared fetch() machinery works with an OCaml adapter.
        path = tmp_path / "vol_term.json"
        _write_artifact(path, {"AAPL": 1.0, "MSFT": 0.0, "XOM": -1.0})
        s = OcamlVolTermSource(path)
        result = s.fetch(["AAPL", "XOM"], as_of=NOW)
        assert result["AAPL"].source == "vol_term"
        assert result["AAPL"].magnitude == pytest.approx(1.0)
        assert result["XOM"].magnitude == pytest.approx(-1.0)

    def test_stress_headroom_short_halflife_visible_in_decay(self, tmp_path):
        from datetime import timedelta

        path = tmp_path / "stress.json"
        stale = NOW - timedelta(days=7)  # one stress_headroom halflife
        path.write_text(
            json.dumps({"as_of": stale.isoformat(), "scores": {"AAPL": 1.0, "MSFT": 0.0}})
        )
        s = OcamlStressHeadroomSource(path)
        result = s.fetch(["AAPL"], as_of=NOW)
        # One halflife old → decay 0.5.
        assert result["AAPL"].decay == pytest.approx(0.5, abs=1e-6)

    def test_missing_artifact_returns_empty(self, tmp_path):
        # Mirrors uw_sources behavior: missing files don't raise, they
        # log + return {} so the composite's min_sources guard handles it.
        s = OcamlVrpSource(tmp_path / "does_not_exist.json")
        result = s.fetch(["AAPL"], as_of=NOW)
        assert result == {}


class TestAllExportedFromPackage:
    def test_imported_via_package_init(self):
        # Stream 2's foundational job: repair the broken import in
        # src/sibyl/domains/equities/festina/__init__.py. Re-exports
        # should resolve without ImportError.
        from sibyl.domains.equities.festina import (
            OcamlStressHeadroomSource as PkgStress,
        )
        from sibyl.domains.equities.festina import (
            OcamlVolTermSource as PkgVolTerm,
        )
        from sibyl.domains.equities.festina import (
            OcamlVrpSource as PkgVrp,
        )

        assert PkgVolTerm is OcamlVolTermSource
        assert PkgVrp is OcamlVrpSource
        assert PkgStress is OcamlStressHeadroomSource
