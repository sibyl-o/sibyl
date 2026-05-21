"""Tests for the AnalystSource FileBackedSource adapter (#53)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from sibyl.domains.equities.festina import AnalystSource


class TestAnalystSource:
    def test_name_and_halflife(self):
        # Half-life is the contract that determines decay shape — pinned
        # to 21d per the doc-string rationale (between insider 28d and
        # options_flow 7d). If this changes, the rationale needs a
        # matching update in analyst_source.py.
        assert AnalystSource.name == "analyst"
        assert AnalystSource.halflife_days == 21.0

    def test_fetch_returns_signed_magnitudes(self, tmp_path: Path):
        # The base class _normalize cross-sectional-mins-and-maxes the
        # raw revision-delta values to signed [-1, +1]. Top-ranked
        # ticker lands near +1, bottom near -1.
        artifact = tmp_path / "analyst.json"
        payload = {
            "as_of": datetime.now(UTC).isoformat(),
            "source": "analyst",
            "scores": {
                "AAPL": 0.10,  # +10% revision → top of universe
                "MSFT": 0.00,
                "NVDA": -0.05,  # -5% revision → bottom
            },
        }
        artifact.write_text(json.dumps(payload))

        source = AnalystSource(artifact)
        readings = source.fetch(["AAPL", "MSFT", "NVDA"], datetime.now(UTC))

        assert set(readings.keys()) == {"AAPL", "MSFT", "NVDA"}
        # Min-max: 0.10 → +1, -0.05 → -1
        assert readings["AAPL"].magnitude == 1.0
        assert readings["NVDA"].magnitude == -1.0
        # MSFT is between → some interior value
        assert -1.0 < readings["MSFT"].magnitude < 1.0
        # Decay is freshness-dependent — fresh artifact → close to 1.0
        assert all(0.99 <= r.decay <= 1.0 for r in readings.values())

    def test_missing_artifact_returns_empty(self, tmp_path: Path):
        # FileBackedSource contract: missing predictions file returns {}
        # so the composite's min_sources guard handles the gap rather
        # than the producer's downtime tearing down the run.
        source = AnalystSource(tmp_path / "missing.json")
        readings = source.fetch(["AAPL"], datetime.now(UTC))
        assert readings == {}
