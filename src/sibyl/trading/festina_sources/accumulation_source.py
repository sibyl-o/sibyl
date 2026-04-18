"""Backward-compat shim: AccumulationSource moved to the equities domain.

The canonical location is `sibyl.domains.equities.festina.accumulation_source`.
Safe to remove once downstream code is migrated.
"""

from __future__ import annotations

from sibyl.domains.equities.festina.accumulation_source import AccumulationSource

__all__ = ["AccumulationSource"]
