"""Weather domain plugin for Sibyl prediction market trading."""

from sibyl.domains.weather.contract_generator import generate_paper_contracts
from sibyl.domains.weather.feature_extractor import WeatherFeatureExtractor
from sibyl.domains.weather.market_scanner import WeatherMarketScanner
from sibyl.domains.weather.model import WeatherPredictionModel
from sibyl.domains.weather.parser import WeatherContractParser
from sibyl.domains.weather.plugin import WeatherDomainPlugin
from sibyl.domains.weather.trainer import WeatherModelTrainer

__all__ = [
    "WeatherDomainPlugin",
    "WeatherPredictionModel",
    "WeatherContractParser",
    "WeatherMarketScanner",
    "WeatherFeatureExtractor",
    "WeatherModelTrainer",
    "generate_paper_contracts",
]
