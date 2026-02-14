"""NFL data ingestion — R scripts for nflverse, Python for APIs."""

from sibyl.domains.nfl.ingestion.odds_ingest import OddsConfig, OddsIngester
from sibyl.domains.nfl.ingestion.qbr_ingest import QBRIngester
from sibyl.domains.nfl.ingestion.scores_ingest import ScoresIngester

__all__ = [
    "OddsConfig",
    "OddsIngester",
    "QBRIngester",
    "ScoresIngester",
]
