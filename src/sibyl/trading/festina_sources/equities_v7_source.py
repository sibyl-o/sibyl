"""Backward-compat shim: EquitiesV7Source moved to the equities domain.

The canonical location is `sibyl.domains.equities.festina.v7_source` —
equities-specific adapters live with the equities domain per the
architecture review. This module re-exports the class so existing
imports continue to resolve. Safe to remove once downstream code is
migrated.
"""

from __future__ import annotations

from sibyl.domains.equities.festina.v7_source import EquitiesV7Source

__all__ = ["EquitiesV7Source"]
