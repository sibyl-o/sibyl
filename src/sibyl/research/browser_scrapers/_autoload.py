"""Autoload module — imports each scraper so its @register decorator fires.

Add new scraper modules here as they're added to the package.
"""

from __future__ import annotations

# Each import below registers a scraper into REGISTRY via @register decorator.
from sibyl.research.browser_scrapers import sec_8k_recent  # noqa: F401

__all__: list[str] = []
