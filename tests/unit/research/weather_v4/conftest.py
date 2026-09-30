"""Fixtures are REAL bytes (NBM text bulletins from AWS noaa-nbm-grib2-pds, IEM asos.py METAR
responses), trimmed to a few stations, each with a `#` provenance header."""

from __future__ import annotations

from pathlib import Path

import pytest

FIXTURES = Path(__file__).parent / "fixtures"


def load_fixture(name: str) -> str:
    """The fixture's product bytes: its `#` provenance header removed, nothing else."""
    lines = (FIXTURES / name).read_text().splitlines(keepends=True)
    return "".join(line for line in lines if not line.startswith("#"))


@pytest.fixture
def fixture_text():
    return load_fixture
