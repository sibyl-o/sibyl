"""Per-model feature schema artifact (Phase B #22, audit F3).

Each trainer emits a ``feature_schema.json`` alongside ``metadata.json``
describing the contract its predictor needs at inference time:

* ordered list of feature names
* per-feature dtype (one of: ``int``, ``float``, ``bool``, ``str``,
  ``category``)
* per-feature nullable flag (``True`` if the trainer accepted NaN/None
  during training)
* model version + emit timestamp for cross-reference

``PredictionModel.predict()`` reads the schema at startup and validates
inputs against it. Catches the silent schema-drift class that hit
crypto pre-PR ``ee5187de`` (4 plugin-context keys missing → 8 features
silently NaN'd → model degraded without escalation).

This module ships the schema substrate (writer + reader + dataclass).
Per-trainer wiring is intentionally **separate** PRs (one per domain;
seven total) so each can be reviewed against its trainer's specific
feature shape, NaN policy, and dtype conventions.

Usage from a trainer::

    from sibyl.models.feature_schema import (
        FeatureSpec,
        FeatureSchema,
        write_feature_schema,
    )

    schema = FeatureSchema(
        model_id=model_id,
        model_version=str(version),
        features=[
            FeatureSpec(name="sma_50_ratio", dtype="float", nullable=False),
            FeatureSpec(name="rsi_14", dtype="float", nullable=True),
            ...
        ],
    )
    write_feature_schema(model_dir, schema)

Usage from a predictor::

    schema = read_feature_schema(model_dir)
    if schema is None:
        logger.warning("no feature_schema.json — predict-time drift unchecked")
    else:
        schema.validate(input_dict)  # raises FeatureSchemaError on drift
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

SCHEMA_NAME = "feature_schema.json"
SCHEMA_VERSION = 1  # bump on incompatible JSON-shape changes

# Allowed dtype tokens. Kept narrow on purpose — predictors should
# convert to/from numpy/pandas types at the boundary, not push
# implementation details into the schema.
ALLOWED_DTYPES: frozenset[str] = frozenset({"int", "float", "bool", "str", "category"})


class FeatureSchemaError(ValueError):
    """Raised when an input dict doesn't conform to the trained-model schema."""


@dataclass(frozen=True)
class FeatureSpec:
    """One feature's contract."""

    name: str
    dtype: str
    nullable: bool = False

    def __post_init__(self) -> None:
        if not self.name:
            msg = "FeatureSpec.name must be non-empty"
            raise ValueError(msg)
        if self.dtype not in ALLOWED_DTYPES:
            msg = f"FeatureSpec.dtype must be one of {sorted(ALLOWED_DTYPES)}, got {self.dtype!r}"
            raise ValueError(msg)


@dataclass
class FeatureSchema:
    """The full schema artifact for one trained model."""

    model_id: str
    model_version: str
    features: list[FeatureSpec]
    schema_version: int = SCHEMA_VERSION
    written_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())

    def __post_init__(self) -> None:
        if not self.model_id:
            msg = "FeatureSchema.model_id must be non-empty"
            raise ValueError(msg)
        # Enforce unique feature names — duplicates would silently overwrite
        # in a dict-based validator.
        names = [f.name for f in self.features]
        if len(names) != len(set(names)):
            seen: set[str] = set()
            dupes = sorted({n for n in names if n in seen or seen.add(n) is not None})  # type: ignore
            msg = f"FeatureSchema.features has duplicate names: {dupes}"
            raise ValueError(msg)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "model_id": self.model_id,
            "model_version": self.model_version,
            "written_at": self.written_at,
            "features": [asdict(f) for f in self.features],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> FeatureSchema:
        if not isinstance(data, dict):
            msg = f"FeatureSchema.from_dict expected dict, got {type(data).__name__}"
            raise ValueError(msg)
        sv = int(data.get("schema_version", 0))
        if sv > SCHEMA_VERSION:
            msg = (
                f"feature_schema.json claims schema_version={sv} but this "
                f"reader only supports up to {SCHEMA_VERSION}. Upgrade sibyl."
            )
            raise ValueError(msg)
        feats_raw = data.get("features") or []
        if not isinstance(feats_raw, list):
            msg = "features must be a list"
            raise ValueError(msg)
        feats = [
            FeatureSpec(
                name=str(f["name"]),
                dtype=str(f["dtype"]),
                nullable=bool(f.get("nullable", False)),
            )
            for f in feats_raw
        ]
        return cls(
            model_id=str(data.get("model_id", "")),
            model_version=str(data.get("model_version", "")),
            features=feats,
            schema_version=sv or SCHEMA_VERSION,
            written_at=str(data.get("written_at") or datetime.now(UTC).isoformat()),
        )

    def feature_names(self) -> list[str]:
        return [f.name for f in self.features]

    def validate(self, inputs: dict[str, Any], *, allow_unknown: bool = False) -> None:
        """Validate an input dict against the schema.

        Raises :class:`FeatureSchemaError` on:
          * missing required feature (in schema, not in inputs)
          * unknown feature (in inputs, not in schema) — unless ``allow_unknown``
          * non-nullable feature with None / NaN value

        ``allow_unknown=True`` relaxes ONLY the unknown/extra-feature check. It
        is for the predict-time guard: trainers prune features (Boruta-SHAP /
        importance), so the saved schema is a strict subset of the live
        extractor output, and the predictor projects onto its trained
        ``feature_names`` anyway — extra extractor columns are harmless. The
        valuable signals (genuinely *missing* features, non-nullable None/NaN)
        still raise, so this never masks a real degradation — only the
        structural "extra extractor column" noise.

        Does NOT enforce dtype at runtime — type-coercion at the
        predictor boundary (pandas DataFrame, numpy array) catches
        dtype drift more cleanly than a per-key isinstance check.
        Dtype lives in the schema so a separate static check (CI lint)
        can compare the trainer-emitted dtype against the predictor's
        expected dtype.
        """
        expected = {f.name for f in self.features}
        actual = set(inputs)

        missing = expected - actual
        if missing:
            msg = (
                f"feature_schema validation failed: {len(missing)} missing "
                f"feature(s): {sorted(missing)[:5]}"
                f"{'…' if len(missing) > 5 else ''}"
            )
            raise FeatureSchemaError(msg)

        if not allow_unknown:
            unknown = actual - expected
            if unknown:
                msg = (
                    f"feature_schema validation failed: {len(unknown)} unknown "
                    f"feature(s) not in trained schema: {sorted(unknown)[:5]}"
                    f"{'…' if len(unknown) > 5 else ''}"
                )
                raise FeatureSchemaError(msg)

        for spec in self.features:
            if spec.nullable:
                continue
            value = inputs[spec.name]
            if value is None:
                msg = (
                    f"feature_schema validation failed: feature {spec.name!r} "
                    f"is non-nullable but got None"
                )
                raise FeatureSchemaError(msg)
            # NaN check via inequality (float('nan') != float('nan'))
            try:
                if isinstance(value, float) and value != value:
                    msg = (
                        f"feature_schema validation failed: feature "
                        f"{spec.name!r} is non-nullable but got NaN"
                    )
                    raise FeatureSchemaError(msg)
            except TypeError:
                # Non-comparable values (e.g. arbitrary objects) — leave
                # to the predictor's downstream type coercion.
                pass


def write_feature_schema(model_dir: Path | str, schema: FeatureSchema) -> Path:
    """Write a feature_schema.json into the model directory.

    Returns the full path. Atomic via tmp + replace, matching the
    pattern in :mod:`sibyl.monitoring.strategy_kill_switch`.
    """
    model_dir = Path(model_dir)
    model_dir.mkdir(parents=True, exist_ok=True)
    target = model_dir / SCHEMA_NAME
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(schema.to_dict(), indent=2))
    tmp.replace(target)
    logger.info(
        "wrote feature_schema for %s (%d features) → %s",
        schema.model_id,
        len(schema.features),
        target,
    )
    return target


def read_feature_schema(model_dir: Path | str) -> FeatureSchema | None:
    """Read feature_schema.json from a model directory.

    Returns ``None`` if the file is absent — callers should warn and
    fall back to legacy behavior (no validation). Returning a sentinel
    instead of raising lets callers gracefully degrade for models
    trained before this artifact was wired in.

    Raises :class:`ValueError` only on malformed JSON / unknown schema_version
    (i.e. the file IS there but unusable — operator needs to fix or delete).
    """
    model_dir = Path(model_dir)
    path = model_dir / SCHEMA_NAME
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        msg = f"feature_schema.json at {path} unreadable: {exc}"
        raise ValueError(msg) from exc
    return FeatureSchema.from_dict(data)
