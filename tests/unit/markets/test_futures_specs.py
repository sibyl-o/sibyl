"""Coverage-parity guards for futures specs (FU1 substrate, PR-1).

The builder's `ROOT_TO_YF` and the registry's `_families` must agree, or
the operator hits the builder for a root the registry doesn't know about
(silently no-op) or vice versa (FuturesContractRegistry advertises a root
the substrate can't backfill).

Phase 0 had this gap with YM/MYM — they were in `ROOT_TO_YF` (Phase 1 PR
shipped them) but missing from `configs/futures_specs.json`. PR-1 of FU1
closes that gap and these tests pin it shut.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

from sibyl.markets.futures_registry import FuturesContractRegistry

REPO_ROOT = Path(__file__).resolve().parents[3]
BUILDER_PATH = REPO_ROOT / "scripts" / "build_futures_continuous_parquet.py"


@pytest.fixture(scope="module")
def builder():
    """Load the builder script as a module without invoking its CLI."""
    spec = importlib.util.spec_from_file_location("build_futures_continuous_parquet", BUILDER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["build_futures_continuous_parquet"] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def registry() -> FuturesContractRegistry:
    return FuturesContractRegistry()


class TestRootCoverage:
    def test_substrate_count_is_35(self, registry: FuturesContractRegistry) -> None:
        """Phase 0 had 20 seeds; FU1 substrate added 15. Anything outside
        this count means either (a) a deferred root was added prematurely
        or (b) a spec was removed without updating docs/scoping/2026-05-24_fu1_root_list.md."""
        assert len(registry.all_roots()) == 35

    def test_every_yf_root_has_spec(self, builder, registry: FuturesContractRegistry) -> None:
        """Every key in ROOT_TO_YF must also be a registered family."""
        specs = set(registry.all_roots())
        yf_roots = set(builder.ROOT_TO_YF.keys())
        orphans = yf_roots - specs
        assert not orphans, (
            f"ROOT_TO_YF has roots without futures_specs.json entries: {sorted(orphans)}. "
            "Either add the spec or remove from ROOT_TO_YF."
        )

    def test_fu1_substrate_additions_present(
        self, builder, registry: FuturesContractRegistry
    ) -> None:
        """Specific guard against accidentally reverting the FU1 PR-1 additions."""
        fu1_additions = {
            "YM",
            "MYM",
            "ZC",
            "ZW",
            "ZS",
            "ZL",
            "ZM",
            "6A",
            "6C",
            "6S",
            "PL",
            "PA",
            "HO",
            "RB",
            "BZ",
        }
        # Spec coverage
        missing_in_spec = fu1_additions - set(registry.all_roots())
        assert not missing_in_spec, f"missing FU1 specs: {sorted(missing_in_spec)}"
        # yfinance coverage (YM/MYM share `YM=F`, so the substrate's 14 spec
        # additions correspond to 13 ROOT_TO_YF entries — both must be there)
        missing_in_yf = fu1_additions - set(builder.ROOT_TO_YF.keys())
        assert not missing_in_yf, f"missing FU1 ROOT_TO_YF entries: {sorted(missing_in_yf)}"
