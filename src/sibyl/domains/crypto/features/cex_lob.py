"""CEX LOB order-flow feature family (S5b) — forward-accruing.

Derives 6 microstructure features for the contract's underlying asset
from the latest captured centralized-exchange orderbook snapshot (see
``sibyl.domains.crypto.data.lob_store``; capture venue is Kraken spot —
a CF Benchmarks settlement-index constituent — after the original Bybit
venue proved US-geo-blocked). The three book-shape features delegate to
:class:`~sibyl.domains.crypto.features.lob_features.LOBFeatureExtractor`
(Cont/Kukanov/Stoikov depth imbalance + slope + curvature) and are
re-keyed with the ``lob_cex_`` prefix; the three price-level features
(relative spread, microprice deviation, near-touch depth concentration)
are computed here from the integer-cents book.

The names are deliberately venue-NEUTRAL: the microstructure quantities
are venue-agnostic, and baking a venue into a trained model's feature
schema means renaming the schema every time the capture venue changes.
The venue is recorded where it belongs — the capture parquet path
(``data/lob/<venue>/``) and the capturer's ``exchange`` config.

HONESTY: there is NO historical LOB corpus. Every training sample that
predates the capture daemon (``sibyl-lob-capture``, first enabled
2026-07) has this entire family as NaN — the features accrue value
FORWARD only as the parquet corpus grows. An absent or stale snapshot
yields NaN for all 6 features; nothing is ever imputed.

Feature names (stable schema — guarded by
``tests/unit/domains/crypto/test_cex_lob_features.py``):

- ``lob_cex_depth_imbalance``: (bid_depth − ask_depth) / total over
  top-5 levels, in [−1, 1]. Positive = bid-heavy book.
- ``lob_cex_book_slope``: mean OLS slope of log(depth) on level index
  — depth decay rate away from the touch.
- ``lob_cex_book_curvature``: mean quadratic curvature of the depth
  profile.
- ``lob_cex_relative_spread``: (ask − bid) / mid. Dimensionless.
- ``lob_cex_microprice_dev``: (microprice − mid) / mid, where
  microprice = (ask·q_bid + bid·q_ask) / (q_bid + q_ask) at the touch —
  the depth-weighted fair price. Positive = buy pressure.
- ``lob_cex_near_touch_depth``: (top-level bid+ask depth) / (top-5
  bid+ask depth), in (0, 1]. High = depth concentrated at the touch.
"""

from __future__ import annotations

import logging

from sibyl.domains.crypto.features.lob_features import LOBFeatureConfig, LOBFeatureExtractor
from sibyl.markets.base import OrderBook

logger = logging.getLogger(__name__)

FEATURE_NAMES = [
    "lob_cex_depth_imbalance",
    "lob_cex_book_slope",
    "lob_cex_book_curvature",
    "lob_cex_relative_spread",
    "lob_cex_microprice_dev",
    "lob_cex_near_touch_depth",
]

_N_LEVELS = 5

# Shape-feature extractor is stateless — share one instance.
_SHAPE_EXTRACTOR = LOBFeatureExtractor(LOBFeatureConfig(n_levels=_N_LEVELS))

# lob_features.py name → this family's name.
_SHAPE_RENAME = {
    "lob_depth_imbalance": "lob_cex_depth_imbalance",
    "lob_book_slope": "lob_cex_book_slope",
    "lob_book_curvature": "lob_cex_book_curvature",
}


def extract_cex_lob_features(orderbook: OrderBook | None) -> dict[str, float]:
    """Compute the 6-feature CEX LOB family from a book snapshot.

    Args:
        orderbook: Latest captured snapshot (integer cents/micro-coin
            units per ``lob_store``), or ``None`` when no fresh snapshot
            exists — the honest no-data case.

    Returns:
        Dict of all 6 feature names → float. NaN for anything that
        cannot be computed from the available depth; all-NaN when
        ``orderbook`` is None.
    """
    nan = float("nan")
    result: dict[str, float] = dict.fromkeys(FEATURE_NAMES, nan)
    if orderbook is None:
        return result

    try:
        shape = _SHAPE_EXTRACTOR.extract(orderbook)
        for src, dst in _SHAPE_RENAME.items():
            result[dst] = shape.get(src, nan)

        best_bid = orderbook.best_bid_cents
        best_ask = orderbook.best_ask_cents
        if best_bid is not None and best_ask is not None:
            mid = (best_bid + best_ask) / 2.0
            if mid > 0:
                result["lob_cex_relative_spread"] = (best_ask - best_bid) / mid
                q_bid = float(orderbook.yes_bids[0].quantity)
                q_ask = float(orderbook.yes_asks[0].quantity)
                if q_bid + q_ask > 0:
                    microprice = (best_ask * q_bid + best_bid * q_ask) / (q_bid + q_ask)
                    result["lob_cex_microprice_dev"] = (microprice - mid) / mid

        top_depth = 0.0
        total_depth = 0.0
        if orderbook.yes_bids:
            top_depth += float(orderbook.yes_bids[0].quantity)
            total_depth += float(sum(lv.quantity for lv in orderbook.yes_bids[:_N_LEVELS]))
        if orderbook.yes_asks:
            top_depth += float(orderbook.yes_asks[0].quantity)
            total_depth += float(sum(lv.quantity for lv in orderbook.yes_asks[:_N_LEVELS]))
        if total_depth > 0:
            result["lob_cex_near_touch_depth"] = top_depth / total_depth
    except Exception:  # noqa: BLE001 - feature family is fail-soft, never blocks prediction
        logger.debug("CEX LOB feature extraction failed", exc_info=True)

    return result
