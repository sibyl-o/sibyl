"""Test that factory creates WeatherPaperPriceFeed and CompositePaperPriceFeed."""

import pytest
from unittest.mock import MagicMock

from sibyl.execution.price_feed import (
    CompositePaperPriceFeed,
    WeatherPaperPriceFeed,
)


def test_weather_price_feed_has_update_prices():
    """WeatherPaperPriceFeed exposes update_prices interface."""
    assert hasattr(WeatherPaperPriceFeed, "update_prices")


class TestCompositePaperPriceFeed:
    def test_update_prices_delegates_to_all_feeds(self):
        """Composite feed calls update_prices on all child feeds."""
        feed_a = MagicMock()
        feed_b = MagicMock()
        composite = CompositePaperPriceFeed([feed_a, feed_b])

        composite.update_prices(["CONTRACT-1", "CONTRACT-2"])

        feed_a.update_prices.assert_called_once_with(["CONTRACT-1", "CONTRACT-2"])
        feed_b.update_prices.assert_called_once_with(["CONTRACT-1", "CONTRACT-2"])

    def test_empty_feeds_list_noop(self):
        """Composite with no feeds doesn't crash."""
        composite = CompositePaperPriceFeed([])
        composite.update_prices(["CONTRACT-1"])  # no error

    def test_feed_exception_doesnt_block_others(self):
        """If one feed errors, other feeds still run."""
        feed_a = MagicMock()
        feed_a.update_prices.side_effect = RuntimeError("boom")
        feed_b = MagicMock()
        composite = CompositePaperPriceFeed([feed_a, feed_b])

        composite.update_prices(["C-1"])

        # feed_b still called despite feed_a's error
        feed_b.update_prices.assert_called_once_with(["C-1"])
