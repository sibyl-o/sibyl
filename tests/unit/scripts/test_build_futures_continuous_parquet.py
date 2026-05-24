"""Tests for the continuous-futures parquet builder (#55)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SCRIPT = _REPO_ROOT / "scripts" / "build_futures_continuous_parquet.py"


@pytest.fixture(scope="module")
def builder():
    spec = importlib.util.spec_from_file_location("build_futures_continuous_parquet", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["build_futures_continuous_parquet"] = module
    spec.loader.exec_module(module)
    return module


class TestRootMapping:
    def test_all_paper_futures_enabled_roots_covered(self, builder):
        # configs/paper_futures.toml enabled_roots = ES, MES, ZN, ZB, VX.
        # All five must be in ROOT_TO_YF or TSMOM will silently skip them.
        for root in ("ES", "MES", "ZN", "ZB", "VX"):
            assert root in builder.ROOT_TO_YF, f"missing yfinance mapping for {root}"

    def test_micro_contracts_mirror_parent(self, builder):
        # MES/MNQ/M2K/MYM share their parent's yfinance series — TSMOM
        # is contract-size-agnostic. If this pairing breaks, downstream
        # signals will differ between micros and parents.
        assert builder.ROOT_TO_YF["MES"] == builder.ROOT_TO_YF["ES"]
        assert builder.ROOT_TO_YF["MNQ"] == builder.ROOT_TO_YF["NQ"]
        assert builder.ROOT_TO_YF["M2K"] == builder.ROOT_TO_YF["RTY"]
        assert builder.ROOT_TO_YF["MYM"] == builder.ROOT_TO_YF["YM"]
        # VXM (Micro VIX) also shares the ^VIX proxy with VX.
        assert builder.ROOT_TO_YF["VXM"] == builder.ROOT_TO_YF["VX"]

    def test_all_specs_mapped(self, builder):
        """Every root in configs/futures_specs.json must have a yfinance
        mapping (FU1 PR-2, audit 2026-05-24). Catches the recurring
        "spec adds a root but builder forgets the mapping" drift."""
        import json
        from pathlib import Path

        repo = Path(__file__).resolve().parents[3]
        specs = json.loads((repo / "configs" / "futures_specs.json").read_text())
        spec_roots = set(specs["families"].keys())
        mapped = set(builder.ROOT_TO_YF.keys())
        missing = spec_roots - mapped
        assert not missing, (
            f"{len(missing)} root(s) in configs/futures_specs.json have no yfinance "
            f"mapping in ROOT_TO_YF: {sorted(missing)}. Add =F mapping or document the "
            f"IBKR-fallback case in docs/scoping/2026-05-24_fu1_root_list.md."
        )


class TestWriteParquet:
    def test_round_trip(self, builder, tmp_path):
        # Output shape must match what parquet_series_fetcher.py:48
        # reads — the four ContinuousPoint fields.
        rows = [
            {
                "observation_date": "2026-05-19",
                "adjusted_settle_cents": 527800,
                "raw_settle_cents": 527800,
                "front_month": "continuous",
            },
            {
                "observation_date": "2026-05-20",
                "adjusted_settle_cents": 528100,
                "raw_settle_cents": 528100,
                "front_month": "continuous",
            },
        ]
        out = tmp_path / "ES_continuous.parquet"
        n = builder._write_parquet(rows, out)
        assert n == 2
        assert out.exists()

        import pyarrow.parquet as pq

        table = pq.read_table(out)
        got = table.to_pylist()
        assert len(got) == 2
        # Must be sorted by observation_date ascending
        assert got[0]["observation_date"] == "2026-05-19"
        assert got[1]["observation_date"] == "2026-05-20"
        assert got[0]["adjusted_settle_cents"] == 527800

    def test_empty_rows_writes_empty_parquet(self, builder, tmp_path):
        # Defensive: even an empty rows list should not raise. The
        # consumer's `if not path.exists()` guard skips empty files;
        # an existing empty parquet just means yfinance returned 0
        # rows for that root that day.
        out = tmp_path / "empty.parquet"
        n = builder._write_parquet([], out)
        assert n == 0
