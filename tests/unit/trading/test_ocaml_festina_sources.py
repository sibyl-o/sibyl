"""Tests for OCaml-derived Festina source adapters.

Heavy lifting (artifact parsing, normalization, acceleration, decay) is
exercised in test_festina_sources_common.py / test_equities_v7_source.py.
These tests confirm name + halflife contract, protocol adherence, and
the physics-ordered halflife hierarchy.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from sibyl.domains.equities.festina.ocaml_sources import (
    OcamlStressHeadroomSource,
    OcamlVolTermSource,
    OcamlVrpSource,
)
from sibyl.trading.festina.sources import SignalSource

NOW = datetime(2026, 5, 9, 22, 0, 0, tzinfo=UTC)


def _write_artifact(path: Path, scores: dict[str, float], as_of: datetime = NOW) -> None:
    path.write_text(json.dumps({"as_of": as_of.isoformat(), "scores": scores}))


class TestProtocolAdherence:
    @pytest.mark.parametrize("cls", [OcamlVolTermSource, OcamlVrpSource, OcamlStressHeadroomSource])
    def test_satisfies_signal_source_protocol(self, cls, tmp_path):
        adapter = cls(tmp_path / "any.json")
        assert isinstance(adapter, SignalSource)


class TestNamesAndHalflives:
    def test_vol_term_name_and_halflife(self, tmp_path):
        s = OcamlVolTermSource(tmp_path / "x.json")
        assert s.name == "vol_term"
        assert s.halflife_days == pytest.approx(3.0)

    def test_vrp_name_and_halflife(self, tmp_path):
        s = OcamlVrpSource(tmp_path / "x.json")
        assert s.name == "vrp"
        assert s.halflife_days == pytest.approx(5.0)

    def test_stress_headroom_name_and_halflife(self, tmp_path):
        s = OcamlStressHeadroomSource(tmp_path / "x.json")
        assert s.name == "stress_headroom"
        assert s.halflife_days == pytest.approx(7.0)

    def test_halflife_ordering(self, tmp_path):
        # Physics: surface curvature moves fastest, then VRP, then stress regimes.
        vol_term = OcamlVolTermSource(tmp_path / "x.json").halflife_days
        vrp = OcamlVrpSource(tmp_path / "x.json").halflife_days
        stress = OcamlStressHeadroomSource(tmp_path / "x.json").halflife_days
        assert vol_term < vrp < stress


class TestEndToEndFetch:
    def test_vol_term_fetches_from_artifact(self, tmp_path):
        path = tmp_path / "vol_term.json"
        _write_artifact(path, {"AAPL": 1.0, "MSFT": 0.0, "XOM": -1.0})
        s = OcamlVolTermSource(path)
        result = s.fetch(["AAPL", "XOM"], as_of=NOW)
        assert result["AAPL"].source == "vol_term"
        assert result["AAPL"].magnitude == pytest.approx(1.0)
        assert result["XOM"].magnitude == pytest.approx(-1.0)

    def test_stress_headroom_one_halflife_old_decays_to_half(self, tmp_path):
        path = tmp_path / "stress.json"
        stale = NOW - timedelta(days=7)  # exactly one halflife
        _write_artifact(path, {"AAPL": 1.0, "MSFT": 0.0}, as_of=stale)
        s = OcamlStressHeadroomSource(path)
        result = s.fetch(["AAPL"], as_of=NOW)
        assert result["AAPL"].decay == pytest.approx(0.5, abs=1e-6)

    def test_missing_artifact_returns_empty(self, tmp_path):
        s = OcamlVrpSource(tmp_path / "does-not-exist.json")
        result = s.fetch(["AAPL"], as_of=NOW)
        assert result == {}
