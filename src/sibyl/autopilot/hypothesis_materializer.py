"""HYPOTHESIS → candidate-feature materializer.

Bridges the synthesizer-produced HYPOTHESIS tickets into the FeatureStore
candidate pool. Closes the gap identified in the alpha-discovery audit:
the synthesizer used to emit ``feature_additions=["bare_name"]`` strings
that the materializer would silently fail to map to runnable code.

With Wedge 3C, ``feature_additions`` items can be EITHER:

* **Legacy bare-name string** — ``"vol_ratio_signed"``. Used as-is for
  the ChallengerSpec; assumes the feature already exists in the store.
* **New formula dict** — ``{"name": "vol_ratio_signed", "formula":
  "ratio(volume_30d, volume_90d)"}``. The materializer parses + validates
  the formula via the same DSL the autopilot uses, registers it in
  FeatureStore tagged ``["candidate", "llm", domain, "from_hypothesis"]``,
  and returns the bare name for the ChallengerSpec.

This makes a HYPOTHESIS ticket fully self-contained: synthesizer →
formula → validated candidate → tournament → eligible for Wedge 3A's
auto-promote rule. No more "ticket says feature_X but feature_X doesn't
exist anywhere" failures.

Designed as a pure module (no I/O of its own) so unit tests can fake
the store + validator + historical-data loader.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import pandas as pd

    from sibyl.learning.feature_store import FeatureStore

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class FeatureAddition:
    """One parsed feature_additions entry.

    ``formula`` is ``None`` for legacy bare-name entries; non-None when
    the synthesizer emitted a DSL formula and the materializer should
    validate + register it.
    """

    name: str
    formula: str | None = None


@dataclass(frozen=True)
class MaterializationResult:
    """What the materializer did with a feature_additions list.

    Attributes:
        names: Names suitable for ``ChallengerSpec.feature_additions``.
            Always a subset of the input — items that fail to register
            are dropped, not propagated.
        registered: Newly-registered candidate names (subset of names).
        skipped: List of (name, reason) tuples for items that were
            dropped (e.g. invalid formula, validator rejection).
    """

    names: list[str]
    registered: list[str] = field(default_factory=list)
    skipped: list[tuple[str, str]] = field(default_factory=list)


def parse_feature_addition(item: Any) -> FeatureAddition | None:
    """Normalize one ``feature_additions`` entry.

    Returns ``None`` when the entry can't be interpreted (truly junk).
    Bare strings → legacy form. Dicts → require ``name``, optional
    ``formula``.
    """
    if isinstance(item, str):
        name = item.strip()
        return FeatureAddition(name=name) if name else None
    if isinstance(item, dict):
        name = str(item.get("name") or "").strip()
        if not name:
            return None
        formula = item.get("formula")
        if formula is not None:
            formula = str(formula).strip() or None
        return FeatureAddition(name=name, formula=formula)
    return None


def materialize(
    feature_additions: list[Any],
    *,
    domain: str,
    historical_df: pd.DataFrame | None = None,
    target_col: str = "target",
    store: FeatureStore | None = None,
    validator: Any | None = None,
    extra_tag: str = "from_hypothesis",
) -> MaterializationResult:
    """Process a HYPOTHESIS payload's ``feature_additions``.

    Bare-string items pass through unchanged. Formula-dict items are
    parsed, evaluated against ``historical_df`` (when available), run
    through the validator, and registered as a one-column candidate
    feature set in ``store``.

    Args:
        feature_additions: Raw payload list.
        domain: Owning domain (e.g. ``"crypto"``). Used for tagging.
        historical_df: DataFrame to evaluate formulas against. If
            ``None``, formula-style items are skipped (not registered)
            but bare names still pass through.
        target_col: Target column name in ``historical_df``.
        store: FeatureStore to register validated candidates into. If
            ``None``, formula-style items are skipped.
        validator: Optional validator (defaults to lazy
            ``FeatureValidator()``). Caller can inject a fake.
        extra_tag: Additional tag added to registered candidates so
            HYPOTHESIS-sourced ones are filterable.

    Returns:
        :class:`MaterializationResult`.
    """
    names: list[str] = []
    registered: list[str] = []
    skipped: list[tuple[str, str]] = []

    parsed_items: list[FeatureAddition] = []
    for raw in feature_additions:
        item = parse_feature_addition(raw)
        if item is None:
            skipped.append((str(raw), "unparseable"))
            continue
        parsed_items.append(item)

    for item in parsed_items:
        if item.formula is None:
            # Legacy bare-name path — just pass through.
            names.append(item.name)
            continue

        # Formula-style: needs registration.
        if store is None or historical_df is None:
            skipped.append((item.name, "no_store_or_data"))
            continue

        outcome = _register_formula_candidate(
            item,
            domain=domain,
            historical_df=historical_df,
            target_col=target_col,
            store=store,
            validator=validator,
            extra_tag=extra_tag,
        )
        if outcome is None:
            # Already failed-with-skip-message inside _register_*
            # (logged there); just drop from the names list.
            skipped.append((item.name, "register_failed"))
            continue
        if isinstance(outcome, str):
            # Returned a skip reason
            skipped.append((item.name, outcome))
            continue
        # Successfully registered.
        names.append(item.name)
        registered.append(item.name)

    return MaterializationResult(
        names=names,
        registered=registered,
        skipped=skipped,
    )


def _register_formula_candidate(
    item: FeatureAddition,
    *,
    domain: str,
    historical_df: pd.DataFrame,
    target_col: str,
    store: FeatureStore,
    validator: Any | None,
    extra_tag: str,
) -> bool | str | None:
    """Validate + register one formula candidate.

    Returns:
        True on success; a skip-reason string on rejection; None on a
        truly unexpected error (already logged).
    """
    import pandas as pd  # local — keeps the module light when unused

    from sibyl.autopilot.formula_parser import FormulaError, parse_and_evaluate
    from sibyl.learning.feature_validator import FeatureValidator

    if validator is None:
        validator = FeatureValidator()

    # Cheap-fail first: refuse duplicate names before parsing+validating.
    # This matches the autopilot's existing-name check and avoids running
    # the validator pipeline on inputs that can't be persisted anyway.
    existing = {m.name for m in store.list_features()}
    if item.name in existing:
        return "already_registered"

    try:
        series = parse_and_evaluate(item.formula or "", historical_df)
    except FormulaError as exc:
        logger.info(
            "hypothesis_materializer: formula parse failed for %s: %s",
            item.name,
            exc,
        )
        return f"formula_error:{exc}"

    enriched = historical_df.copy()
    enriched[item.name] = series.reindex(enriched.index)

    if target_col not in enriched.columns:
        return f"target_missing:{target_col}"

    try:
        report = validator.validate_all(enriched, target_col, item.name)
    except Exception as exc:  # noqa: BLE001 — validator must not crash flow
        logger.warning(
            "hypothesis_materializer: validator crashed for %s: %s",
            item.name,
            exc,
        )
        return f"validator_error:{exc}"

    if not report.passed:
        return f"validator_rejected:{','.join(report.reasons)[:80]}"

    feature_df = pd.DataFrame({item.name: enriched[item.name].astype(float)})
    tags = ["candidate", "llm", domain, extra_tag]
    try:
        store.register(
            name=item.name,
            df=feature_df,
            domain=domain,
            description=f"HYPOTHESIS-materialized formula: {item.formula!r}",
            extractor_class="sibyl.autopilot.hypothesis_materializer",
            tags=tags,
            formula=item.formula,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "hypothesis_materializer: store.register failed for %s: %s",
            item.name,
            exc,
        )
        return None

    return True
