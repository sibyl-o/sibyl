"""NHL futures predictions: Stanley Cup, Conference, Division winners.

Built on existing `NHLEloRatings` + 16-team playoff bracket Monte Carlo.
"""

from .model import NHLFuturesModel
from .simulator import (
    DEFAULT_N_SIMS,
    BracketSimulationResults,
    PlayoffBracket,
    PlayoffSimulator,
)

__all__ = [
    "BracketSimulationResults",
    "DEFAULT_N_SIMS",
    "NHLFuturesModel",
    "PlayoffBracket",
    "PlayoffSimulator",
]
