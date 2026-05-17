"""Train + register one v17 cohort member end-to-end.

Phase 1 of the v17 cohort training plan
(``.serena/memories/plans/2026-05-17_v17-cohort-training.md``).

The five DL architectures (TFT / Mamba / iTransformer / KAN / WaveNet)
already have working ``XxxTrainer.train(df, feature_cols, ...)`` methods
plus a matching ``XxxModel.save(path)`` method on the trained model. The
gap PR #158 left open is the **registration** layer: nothing in the
crypto trainer path writes a ``ModelEntry`` into
``models/registry.json``, which means the v17 cohort challengers
registered by ``scripts/seed_crypto_v17_cohort.py`` have no matching
registry rows for the tournament's auto-promote step to point at.

This module is the thin glue. It exposes one function:

    train_and_register(
        architecture="tft",
        sample_df=...,
        feature_cols=[...],
        model_id="crypto_tft_v17",
        output_root="models",
        registry=ModelRegistry(),
    ) -> ModelEntry

which:

1. Looks up the right Trainer class + model subdir from ``ARCH_SPEC``.
2. Calls ``Trainer.train(df, feature_cols, **kwargs)``.
3. Saves the trained model to ``output_root/<model_id>/<subdir>/`` so
   ``CryptoPredictionModel._EXPERT_SPECS`` can later load it as a
   sub-expert if needed, *and* a single-expert wrapper can load it
   directly (Phase 2).
4. Builds a ``ModelEntry`` (status=experimental, domain=crypto) and
   registers it.

Why one helper instead of five ``train_and_register`` methods (one per
trainer): the five differ only in (a) which Trainer class to invoke,
(b) which subdir name to write to, (c) which hyperparam defaults to use.
A single dict + dispatch keeps trainer modules focused on training and
makes adding a sixth architecture one line.

Idempotency: callers that pass an already-registered ``model_id`` get
the existing :class:`ModelEntry` back without re-training (cheap if you
re-run the cohort driver after a partial failure). Pass
``overwrite=True`` to force retrain.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sibyl.models.registry import ModelEntry, ModelRegistry

if TYPE_CHECKING:
    import pandas as pd

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ArchSpec:
    """Static spec for one cohort architecture.

    ``trainer_module`` + ``trainer_class`` are import targets, not
    eagerly-imported references, so the optional ``torch`` dependency is
    only required when a caller actually trains an arch (importing the
    module otherwise would force ``torch`` on every consumer that just
    touches the registry).

    ``subdir`` matches the corresponding ``_ExpertSpec.subdir`` in
    ``crypto/model.py`` so the same directory layout supports both
    ensemble-load (production) and single-expert-load (cohort Phase 2).
    """

    architecture: str
    subdir: str
    trainer_module: str
    trainer_class: str
    default_lookback: int
    default_epochs: int
    default_batch: int
    extra_train_kwargs: dict[str, Any] = field(default_factory=dict)


ARCH_SPEC: dict[str, ArchSpec] = {
    "tft": ArchSpec(
        architecture="tft",
        subdir="tft",
        trainer_module="sibyl.domains.crypto.tft_trainer",
        trainer_class="TFTTrainer",
        default_lookback=30,
        default_epochs=40,
        default_batch=64,
    ),
    "mamba": ArchSpec(
        architecture="mamba",
        subdir="mamba",
        trainer_module="sibyl.domains.crypto.mamba_trainer",
        trainer_class="MambaTrainer",
        default_lookback=30,
        default_epochs=50,
        default_batch=64,
    ),
    "itransformer": ArchSpec(
        architecture="itransformer",
        subdir="itransformer",
        trainer_module="sibyl.domains.crypto.itransformer_trainer",
        trainer_class="ITransformerTrainer",
        # iTransformer trainer's default lookback is 24, not 30 — match
        # the trainer to avoid a confusing kwarg-vs-default mismatch.
        default_lookback=24,
        default_epochs=40,
        default_batch=64,
    ),
    "kan": ArchSpec(
        architecture="kan",
        subdir="kan",
        trainer_module="sibyl.domains.crypto.kan_trainer",
        trainer_class="KANTrainer",
        default_lookback=30,
        default_epochs=50,
        default_batch=64,
    ),
    "wavenet": ArchSpec(
        architecture="wavenet",
        subdir="wavenet",
        trainer_module="sibyl.domains.crypto.wavenet_trainer",
        trainer_class="WaveNetTrainer",
        # WaveNet's dilated conv stack benefits from a longer receptive
        # field; doubled lookback per the v17 cohort plan §Per-architecture.
        default_lookback=60,
        default_epochs=30,
        default_batch=32,
    ),
}


SUPPORTED_ARCHITECTURES: frozenset[str] = frozenset(ARCH_SPEC.keys())


def default_model_id(architecture: str, *, cohort_version: str = "v17") -> str:
    """Canonical model_id for a cohort member.

    Convention: ``crypto_<arch>_<cohort_version>``. The seed script
    (``scripts/seed_crypto_v17_cohort.py``) hard-codes the same string
    as ``ChallengerSpec.model_id_filter``, so the tournament leaderboard
    and the registry agree on the identifier with no extra mapping.
    """
    if architecture not in SUPPORTED_ARCHITECTURES:
        raise KeyError(
            f"unknown architecture {architecture!r} (supported: {sorted(SUPPORTED_ARCHITECTURES)})"
        )
    return f"crypto_{architecture}_{cohort_version}"


def _load_trainer(spec: ArchSpec) -> Any:
    """Import + instantiate one trainer. Deferred to avoid eager torch."""
    import importlib

    module = importlib.import_module(spec.trainer_module)
    trainer_cls = getattr(module, spec.trainer_class)
    return trainer_cls()


def _build_train_kwargs(
    spec: ArchSpec,
    overrides: dict[str, Any] | None,
) -> dict[str, Any]:
    """Merge per-arch defaults with caller overrides.

    Caller's ``train_kwargs`` win over spec defaults. ``feature_cols``
    and ``label_col`` are filled in by ``train_and_register``; this
    helper only handles the hyperparameter layer.
    """
    kwargs: dict[str, Any] = {
        "lookback": spec.default_lookback,
        "n_epochs": spec.default_epochs,
        "batch_size": spec.default_batch,
    }
    kwargs.update(spec.extra_train_kwargs)
    if overrides:
        kwargs.update(overrides)
    return kwargs


def _model_dir(output_root: Path, model_id: str, subdir: str) -> Path:
    """Where the trained model's weights + config land.

    Layout: ``<output_root>/<model_id>/<subdir>/`` — mirrors the
    ``_EXPERT_SPECS`` convention so the same directory is loadable as a
    sub-expert of a parent crypto model and as a standalone
    single-expert.
    """
    return output_root / model_id / subdir


def train_and_register(
    *,
    architecture: str,
    sample_df: pd.DataFrame,
    feature_cols: list[str],
    label_col: str = "label",
    model_id: str | None = None,
    output_root: str | Path = "models",
    registry: ModelRegistry | None = None,
    train_kwargs: dict[str, Any] | None = None,
    description: str | None = None,
    overwrite: bool = False,
) -> ModelEntry:
    """Train one v17 cohort architecture end-to-end and register it.

    Parameters
    ----------
    architecture
        One of :data:`SUPPORTED_ARCHITECTURES` (``"tft"``, ``"mamba"``,
        ``"itransformer"``, ``"kan"``, ``"wavenet"``).
    sample_df
        Time-sorted samples with at minimum a ``label_col``, an
        ``as_of`` column, and every column in ``feature_cols``. Produced
        upstream by ``sibyl.domains.crypto.training.sample_generation``.
    feature_cols
        Feature column names. Becomes the model's ``input_dim``.
    model_id
        Registry key; defaults to ``crypto_<arch>_v17``. Override only
        for experimentation (the seed script's
        ``ChallengerSpec.model_id_filter`` expects the default).
    output_root
        Parent directory under which ``<model_id>/<subdir>/`` is created
        and the trained model's weights saved. Defaults to ``models``.
    registry
        ``ModelRegistry`` instance — uses default JSON registry when
        omitted. Tests inject a tmp-pathed registry.
    train_kwargs
        Overrides for the trainer's hyperparams. Caller wins over the
        arch-spec defaults.
    description
        Free text stored in the registry entry. Sensible default
        derived from the architecture name when omitted.
    overwrite
        When True, retrains and re-registers even if ``model_id``
        already has an entry. Default False — re-running on an existing
        ``model_id`` returns the cached entry without retraining.

    Returns
    -------
    ModelEntry
        The registry entry written for this model. ``status`` is
        ``"experimental"`` so the cohort never accidentally routes
        through ``LiveTrader.get_production`` even after registration.
    """
    if architecture not in SUPPORTED_ARCHITECTURES:
        raise KeyError(
            f"unknown architecture {architecture!r} (supported: {sorted(SUPPORTED_ARCHITECTURES)})"
        )

    spec = ARCH_SPEC[architecture]
    resolved_model_id = model_id or default_model_id(architecture)
    out_root = Path(output_root)
    target_dir = _model_dir(out_root, resolved_model_id, spec.subdir)

    if registry is None:
        registry = ModelRegistry()

    existing = registry.get(resolved_model_id)
    if existing is not None and not overwrite:
        logger.info(
            "train_and_register: %s already registered (path=%s); "
            "skipping retrain. Pass overwrite=True to force.",
            resolved_model_id,
            existing.path,
        )
        return existing

    trainer = _load_trainer(spec)
    kwargs = _build_train_kwargs(spec, train_kwargs)

    logger.info(
        "training %s as model_id=%s (kwargs=%s)",
        architecture,
        resolved_model_id,
        kwargs,
    )
    model = trainer.train(
        df=sample_df,
        feature_cols=list(feature_cols),
        label_col=label_col,
        **kwargs,
    )

    target_dir.mkdir(parents=True, exist_ok=True)
    model.save(str(target_dir))

    # Train hyperparams sidecar — useful for the dashboard's "what was
    # this model trained with" pane and for the v17 calibration step
    # in Phase 2 that needs to know lookback to build inference seqs.
    # Bind trained_at locally so the ModelEntry call below sees a `str`
    # (mypy widens the sidecar value type to Collection[str] otherwise).
    trained_at = datetime.now(UTC).isoformat()
    sidecar = {
        "architecture": architecture,
        "trainer_class": spec.trainer_class,
        "model_id": resolved_model_id,
        "feature_cols": list(feature_cols),
        "label_col": label_col,
        "train_kwargs": kwargs,
        "trained_at": trained_at,
    }
    (target_dir / "train_meta.json").write_text(json.dumps(sidecar, indent=2))

    entry = ModelEntry(
        model_id=resolved_model_id,
        domain="crypto",
        # v17 cohort versioning: the parent number is 17. Sub-arch is
        # encoded in model_id, not the version integer, so the registry
        # can still sort by (domain, version) and have all five cohort
        # members ranked together.
        version=17,
        path=str(target_dir.parent),
        status="experimental",
        trained_at=trained_at,
        registered_at=datetime.now(UTC).isoformat(),
        n_features=len(feature_cols),
        features=list(feature_cols),
        hyperparams=kwargs,
        description=description or f"v17 cohort member — {architecture}",
        parent_version="crypto_v16b",
    )
    registry.register(entry)
    logger.info(
        "registered %s at %s (status=experimental)",
        resolved_model_id,
        target_dir,
    )
    return entry
