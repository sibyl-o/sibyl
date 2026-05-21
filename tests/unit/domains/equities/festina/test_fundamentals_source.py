"""Tests for the FundamentalsSource FileBackedSource adapter (#54)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from sibyl.domains.equities.festina import FundamentalsSource


class TestFundamentalsSource:
    def test_name_and_halflife(self):
        # 90-day half-life is the longest of any Festina source —
        # balance sheets only refresh quarterly. If this changes, the
        # quarterly-vs-weekly producer-cadence rationale in
        # fundamentals_source.py + the systemd timer schedule both need
        # matching updates.
        assert FundamentalsSource.name == "fundamentals"
        assert FundamentalsSource.halflife_days == 90.0

    def test_fetch_returns_signed_magnitudes(self, tmp_path: Path):
        # Top decile of fcf_yield-weighted composite lands at +1, bottom
        # at -1 after cross-sectional min-max in the base class.
        artifact = tmp_path / "fundamentals.json"
        payload = {
            "as_of": datetime.now(UTC).isoformat(),
            "source": "fundamentals",
            "scores": {
                "AAPL": 0.15,  # 15% composite → top
                "MSFT": 0.08,
                "NVDA": -0.02,  # negative composite → bottom (cash-burning)
            },
        }
        artifact.write_text(json.dumps(payload))

        source = FundamentalsSource(artifact)
        readings = source.fetch(["AAPL", "MSFT", "NVDA"], datetime.now(UTC))

        assert readings["AAPL"].magnitude == 1.0
        assert readings["NVDA"].magnitude == -1.0
        assert -1.0 < readings["MSFT"].magnitude < 1.0

    def test_missing_artifact_returns_empty(self, tmp_path: Path):
        source = FundamentalsSource(tmp_path / "missing.json")
        assert source.fetch(["AAPL"], datetime.now(UTC)) == {}
