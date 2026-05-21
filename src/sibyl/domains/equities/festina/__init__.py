"""Equities-domain Festina SignalSource adapters.

These live in the equities domain because their scoring inputs (prices,
fundamentals, A/D line, v7 LambdaRank) are equities-specific. The
cross-domain `SignalSource` Protocol and the `FileBackedSource` base
stay under `src/sibyl/trading/festina_sources/` so future non-equity
sources (macro, weather, crypto regime) don't have to depend on this
package.

Adapters currently here:

    EquitiesV7Source   — LightGBM LambdaRank cross-sectional ranker
    AccumulationSource — A/D-line-based institutional flow proxy

UW-driven adapters (insider, dark_pool, options_flow) also live here
once their scoring jobs exist.
"""

from __future__ import annotations

from sibyl.domains.equities.festina.accumulation_source import AccumulationSource
from sibyl.domains.equities.festina.analyst_source import AnalystSource
from sibyl.domains.equities.festina.fundamentals_source import FundamentalsSource
from sibyl.domains.equities.festina.ocaml_sources import (
    OcamlStressHeadroomSource,
    OcamlVolTermSource,
    OcamlVrpSource,
)
from sibyl.domains.equities.festina.uw_sources import (
    UWDarkPoolSource,
    UWInsiderSource,
    UWOptionsFlowSource,
)
from sibyl.domains.equities.festina.v7_source import EquitiesV7Source

__all__ = [
    "AccumulationSource",
    "AnalystSource",
    "EquitiesV7Source",
    "FundamentalsSource",
    "OcamlStressHeadroomSource",
    "OcamlVolTermSource",
    "OcamlVrpSource",
    "UWDarkPoolSource",
    "UWInsiderSource",
    "UWOptionsFlowSource",
]
