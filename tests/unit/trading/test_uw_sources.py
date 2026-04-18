"""Tests for UW-backed Festina adapters.

The heavy lifting (artifact parsing, normalization, acceleration,
decay) is shared via FileBackedSource and tested in
test_festina_sources_common.py / test_equities_v7_source.py. These
tests just confirm name + halflife contract and protocol adherence.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from sibyl.domains.equities.festina.uw_sources import (
    UWDarkPoolSource,
    UWInsiderSource,
    UWOptionsFlowSource,
)
from sibyl.trading.festina.sources import SignalSource

NOW = datetime(2026, 4, 18, 12, 0, 0, tzinfo=UTC)


def _write_artifact(path: Path, scores: dict[str, float]) -> None:
    path.write_text(json.dumps({"as_of": NOW.isoformat(), "scores": scores}))


class TestProtocolAdherence:
    @pytest.mark.parametrize("cls", [UWInsiderSource, UWDarkPoolSource, UWOptionsFlowSource])
    def test_satisfies_signal_source_protocol(self, cls, tmp_path):
        adapter = cls(tmp_path / "any.json")
        assert isinstance(adapter, SignalSource)


class TestNamesAndHalflives:
    def test_insider_name_and_halflife(self, tmp_path):
        s = UWInsiderSource(tmp_path / "x.json")
        assert s.name == "insider"
        # Insider activity is a slow signal — half-life should be weeks.
        assert s.halflife_days == pytest.approx(28.0)

    def test_dark_pool_name_and_halflife(self, tmp_path):
        s = UWDarkPoolSource(tmp_path / "x.json")
        assert s.name == "dark_pool"
        assert s.halflife_days == pytest.approx(14.0)

    def test_options_flow_name_and_halflife(self, tmp_path):
        s = UWOptionsFlowSource(tmp_path / "x.json")
        assert s.name == "options_flow"
        # Options flow decays fastest — ~1 week.
        assert s.halflife_days == pytest.approx(7.0)

    def test_halflife_ordering(self, tmp_path):
        # Physics check: insider > dark_pool > options_flow by design.
        insider = UWInsiderSource(tmp_path / "x.json").halflife_days
        dark = UWDarkPoolSource(tmp_path / "x.json").halflife_days
        opts = UWOptionsFlowSource(tmp_path / "x.json").halflife_days
        assert insider > dark > opts


class TestEndToEndFetch:
    def test_insider_fetches_from_artifact(self, tmp_path):
        # Spot-check that the shared fetch() machinery works with a UW adapter.
        path = tmp_path / "insider.json"
        _write_artifact(path, {"AAPL": 1.0, "MSFT": 0.0, "XOM": -1.0})
        s = UWInsiderSource(path)
        result = s.fetch(["AAPL", "XOM"], as_of=NOW)
        assert result["AAPL"].source == "insider"
        assert result["AAPL"].magnitude == pytest.approx(1.0)
        assert result["XOM"].magnitude == pytest.approx(-1.0)

    def test_options_flow_short_halflife_visible_in_decay(self, tmp_path):
        from datetime import timedelta

        path = tmp_path / "opts.json"
        stale = NOW - timedelta(days=7)  # one options_flow halflife
        _write_artifact(path, {"AAPL": 1.0, "MSFT": 0.0, "XOM": -1.0})
        path.write_text(
            json.dumps({"as_of": stale.isoformat(), "scores": {"AAPL": 1.0, "MSFT": 0.0}})
        )
        s = UWOptionsFlowSource(path)
        result = s.fetch(["AAPL"], as_of=NOW)
        # One halflife old → decay 0.5.
        assert result["AAPL"].decay == pytest.approx(0.5, abs=1e-6)
