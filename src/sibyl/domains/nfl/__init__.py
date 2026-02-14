"""NFL domain plugin for Sibyl prediction market trading."""

from sibyl.domains.nfl.model import NFLPredictionModel
from sibyl.domains.nfl.parser import NFLContractParser
from sibyl.domains.nfl.plugin import NFL_FEATURE_GROUPS, NFLDomainPlugin

__all__ = [
    "NFLDomainPlugin",
    "NFLPredictionModel",
    "NFLContractParser",
    "NFL_FEATURE_GROUPS",
]
