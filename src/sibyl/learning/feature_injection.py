"""Inject FeatureStore-adopted candidates into a trainer's feature matrix.

Closes the last hop of the alpha-discovery loop: candidates promoted by
:func:`sibyl.learning.feature_promotion.evaluate_promotion` (Wedge 3A)
land in FeatureStore tagged ``"adopted"`` but, until this module, were
never read by any trainer. As a result, retrains produced byte-identical
accuracy across runs — the asymptote that prompted the 2026-04-30
alpha-discovery push, observed in production for crypto on 2026-05-01.

Design choice — re-evaluate, not reload:

The naive approach is to load each adopted feature's cached parquet
from FeatureStore and join positionally into the trainer DataFrame.
That breaks the moment training-data shape drifts (one new row added →
all positional joins corrupt). Instead, this module re-evaluates the
adopted feature's *formula* against the current training DataFrame
using the existing :mod:`sibyl.autopilot.formula_parser` DSL parser.

Re-evaluation is robust because:
  * Row alignment is guaranteed — the formula is computed on the
    caller's actual training data.
  * Fresh data points are automatically included.
  * Row deletions (e.g. NaN-filtering) don't break the join.
  * The formula is stored alongside the parquet (FeatureMetadata.formula
    field, added 2026-05-01).

Trade-off: the cached parquet becomes essentially a SHAP-scoring
artifact, not the source of truth. That's fine — by the time a feature
is *adopted*, it's already passed validation + 2 walk-forward retrains.

Used by every domain trainer to surface the same hop without duplicate
boilerplate. See trainer call sites for usage.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import pandas as pd

    from sibyl.learning.feature_store import FeatureStore

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class InjectionResult:
    """What :func:`inject_adopted_features` did to the input DataFrame.

    Attributes:
        injected: List of feature names successfully appended as columns.
        skipped: ``[(name, reason), ...]`` for adopted features that
            could not be injected (no formula recorded, formula parse
            error, name collision, etc.).
        domain: Echo of the domain queried — useful for logging.
    """

    domain: str
    injected: list[str] = field(default_factory=list)
    skipped: list[tuple[str, str]] = field(default_factory=list)


def inject_adopted_features(
    df: pd.DataFrame,
    *,
    domain: str,
    store: FeatureStore | None = None,
    skip_deprecated: bool = True,
) -> tuple[pd.DataFrame, InjectionResult]:
    """Append all FeatureStore-adopted features for *domain* to *df*.

    Soft-fails on every error path: a malformed formula, missing column
    reference, or FeatureStore outage drops one column but never raises.
    This matches the rest of the trainer's "log and continue" contract.

    Args:
        df: Trainer's feature DataFrame. Must contain the columns
            referenced by the adopted feature formulas (these are the
            base extractor features). Other columns are ignored.
        domain: Domain string matching the FeatureStore tag (``"crypto"``,
            ``"equities"``, etc.).
        store: Optional FeatureStore handle (lazy default: ``FeatureStore()``).
        skip_deprecated: Skip features tagged ``"deprecated"`` even if
            also tagged ``"adopted"``. Defaults to True — the
            deprecation rule was the operator's last word.

    Returns:
        ``(augmented_df, result)``. The DataFrame is *always* a new
        object (never mutates the input). When no features are
        injected, the returned DataFrame is structurally identical to
        the input (caller can ignore the result if not needed).
    """
    from sibyl.autopilot.formula_parser import FormulaError, parse_and_evaluate

    result = InjectionResult(domain=domain)
    out = df.copy()

    if store is None:
        try:
            from sibyl.learning.feature_store import FeatureStore

            store = FeatureStore()
        except Exception as exc:  # noqa: BLE001 — logged below
            logger.info("inject_adopted_features: cannot init FeatureStore (%s)", exc)
            return out, result

    try:
        all_meta = store.list_features(domain=domain)
    except Exception as exc:  # noqa: BLE001
        logger.info("inject_adopted_features: list_features failed (%s)", exc)
        return out, result

    # Filter to adopted candidates that aren't also deprecated.
    adopted = []
    for meta in all_meta:
        tags = set(meta.tags or [])
        if "adopted" not in tags:
            continue
        if skip_deprecated and "deprecated" in tags:
            continue
        adopted.append(meta)

    if not adopted:
        return out, result

    existing_cols = set(out.columns)
    for meta in adopted:
        name = meta.name
        if name in existing_cols:
            result.skipped.append((name, "name_collision"))
            continue
        formula = meta.formula
        if not formula:
            # Pre-2026-05-01 features were registered without formulas.
            # Skip — re-running the autopilot will re-register them with
            # formulas attached.
            result.skipped.append((name, "no_formula_recorded"))
            continue
        try:
            series = parse_and_evaluate(formula, out)
        except FormulaError as exc:
            logger.info("inject_adopted_features: formula error for %s: %s", name, exc)
            result.skipped.append((name, f"formula_error:{exc}"))
            continue
        try:
            out[name] = series.reindex(out.index)
        except Exception as exc:  # noqa: BLE001
            logger.warning("inject_adopted_features: reindex failed for %s: %s", name, exc)
            result.skipped.append((name, f"reindex_error:{exc}"))
            continue
        result.injected.append(name)

    if result.injected:
        logger.info(
            "inject_adopted_features: domain=%s injected=%d skipped=%d",
            domain,
            len(result.injected),
            len(result.skipped),
        )

    return out, result
