"""Load + run exactly one v17 cohort architecture, stamped with its model_id.

Phase 2 of the v17 cohort training plan
(``.serena/memories/plans/2026-05-17_v17-cohort-training.md``).

The production :class:`CryptoPredictionModel` loads all five DL
architectures as sub-experts of an ensemble and emits one combined
probability. The tournament substrate that PR #158 shipped expects a
per-row ``model_id`` field — every cohort member needs to score against
its own predictions, not the ensemble's. This module fills that gap.

:class:`SingleExpertPredictor` does three things:

1. Reads ``models/<model_id>/train_meta.json`` (written by
   :func:`sibyl.domains.crypto.cohort_training.train_and_register`) to
   discover which architecture was trained.
2. Loads exactly that architecture's model class via
   :data:`SINGLE_EXPERT_SPEC` (a focused subset of ``crypto/model.py``'s
   ``_EXPERT_SPECS`` covering just the five v17 architectures).
3. Exposes ``predict(feature_sequence) -> SingleExpertPrediction``
   returning the raw probability + the ``metadata`` dict the caller
   should splice into ``Signal.metadata`` (notably
   ``metadata["model_id"]``).

The wrapper deliberately does *not* construct a Signal. Signal
assembly needs contract-specific fields (contract_id, side, price,
edge) that live with the caller — the strategy layer that runs the
wrapper is responsible for stitching them together with this
prediction's ``metadata`` so the tournament's validator-outcome
ledger picks up the right ``model_id``.
"""

from __future__ import annotations

import importlib
import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sibyl.domains.crypto.rolling_calibration import ROLLING_SIDECAR
from sibyl.learning.beta_calibration import BetaCalibrator
from sibyl.learning.calibration import BayesianCalibrationTracker

if TYPE_CHECKING:
    import numpy as np

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _SingleExpertSpec:
    """Static load/predict spec for one v17 cohort architecture.

    Mirrors the relevant subset of ``crypto/model.py``'s ``_ExpertSpec``
    — the fields we actually need to load + run one architecture
    standalone. Keeping it private here (rather than reusing the
    ``_EXPERT_SPECS`` list) avoids coupling the wrapper to internal
    ensemble-loading details.
    """

    architecture: str
    subdir: str
    module_path: str
    class_name: str
    # WaveNet's ``lookback`` is on ``model.config``; the other four
    # expose it directly. Reading it is necessary because the wrapper
    # validates incoming feature_sequence shape before calling predict.
    lookback_via_config: bool = False


SINGLE_EXPERT_SPEC: dict[str, _SingleExpertSpec] = {
    "tft": _SingleExpertSpec(
        architecture="tft",
        subdir="tft",
        module_path="sibyl.domains.crypto.tft_model",
        class_name="TFTCryptoModel",
    ),
    "mamba": _SingleExpertSpec(
        architecture="mamba",
        subdir="mamba",
        module_path="sibyl.domains.crypto.mamba_model",
        class_name="MambaCryptoModel",
    ),
    "itransformer": _SingleExpertSpec(
        architecture="itransformer",
        subdir="itransformer",
        module_path="sibyl.domains.crypto.itransformer_model",
        class_name="ITransformerModel",
    ),
    "kan": _SingleExpertSpec(
        architecture="kan",
        subdir="kan",
        module_path="sibyl.domains.crypto.kan_model",
        class_name="KANModel",
    ),
    "wavenet": _SingleExpertSpec(
        architecture="wavenet",
        subdir="wavenet",
        module_path="sibyl.domains.crypto.wavenet_model",
        class_name="WaveNetCryptoModel",
        lookback_via_config=True,
    ),
}


SUPPORTED_ARCHITECTURES: frozenset[str] = frozenset(SINGLE_EXPERT_SPEC.keys())


@dataclass(frozen=True)
class SingleExpertPrediction:
    """Output of :meth:`SingleExpertPredictor.predict`.

    ``probability`` is the raw model output in [0, 1]. ``metadata``
    contains exactly the fields a caller should splice into
    ``Signal.metadata`` — at minimum ``model_id`` and ``architecture``,
    plus any forward-compat keys (``cohort_version``) future consumers
    care about. ``lookback`` is exposed so callers building feature
    sequences know how much history to assemble.
    """

    probability: float
    model_id: str
    architecture: str
    lookback: int
    metadata: dict[str, Any] = field(default_factory=dict)


class ModelNotTrainedError(RuntimeError):
    """Raised when the on-disk model is present but ``is_fitted`` is False.

    Distinct from a missing-directory error so callers can distinguish
    "v17 cohort member exists in the registry but its weights weren't
    written" (training bug) from "no model at that path" (operator
    didn't run the cohort driver yet).
    """


class SingleExpertPredictor:
    """Load one v17 cohort architecture and run inference standalone.

    Construction is the load step — passing ``model_id`` opens the
    on-disk artifact eagerly so a stale path fails fast at startup
    rather than at first prediction.

    Two construction modes:

    * From a model_id + models_root: discovers the architecture via
      ``train_meta.json`` (the canonical Phase-1 path).
    * From an explicit ``architecture`` + a custom load path: useful
      for tests, cross-version experiments, or loading a model that
      was trained outside the cohort driver.

    Example::

        pred = SingleExpertPredictor(model_id="crypto_tft_v17")
        result = pred.predict(feature_seq)
        # Stitch into Signal:
        sig.metadata.update(result.metadata)
    """

    def __init__(
        self,
        *,
        model_id: str,
        models_root: str | Path = "models",
        architecture: str | None = None,
    ) -> None:
        self.model_id = model_id
        self.models_root = Path(models_root)

        if architecture is None:
            architecture = self._detect_architecture()
        if architecture not in SUPPORTED_ARCHITECTURES:
            raise KeyError(
                f"unknown architecture {architecture!r} "
                f"(supported: {sorted(SUPPORTED_ARCHITECTURES)})"
            )
        self.architecture = architecture
        self._spec = SINGLE_EXPERT_SPEC[architecture]
        self._expert = self._load_expert()
        self.lookback = self._read_lookback()
        self._cohort_version = self._read_cohort_version()
        # E12 — beta-calibration sidecar. Optional; absent on models
        # trained before Phase E or when the cohort_training helper
        # decided the cal set was too small to fit reliably. None means
        # predict() returns raw expert probabilities.
        self._calibrator = self._load_calibrator()
        # Rolling recalibrator sidecar (diagnosed base-rate drift). Default-off/
        # shadow: present-but-not-applied unless SIBYL_CRYPTO_ROLLING_RECAL is set.
        self._rolling_tracker = self._load_rolling_tracker()
        # P0-1 (a), 2026-07-15: the exact feature columns (names AND order) this
        # model trained on. Serving MUST build sequences on these — the extractor's
        # full feature list GROWS over time (223 by 2026-07 vs the frozen trained
        # 106), and a width-mismatched sequence makes every predict() raise, which
        # the old cohort daemon silently converted into 0.5 stubs (the dead-stream
        # postmortem). None when no train_meta records them (caller falls back).
        self.feature_cols: list[str] | None = self._read_feature_cols()

    # ── construction helpers ─────────────────────────────────────────

    def _meta_path(self) -> Path:
        return self.models_root / self.model_id / "train_meta.json"

    def _read_feature_cols(self) -> list[str] | None:
        """The training feature columns from train_meta.json.

        The arch SUBDIR sidecar is canonical (the cohort trainer writes it next
        to the weights); the top-level path is the legacy Phase-1 location and
        is consulted only when the subdir has none. The chosen path is
        debug-logged so a stale-sidecar dispute is auditable.
        """
        for path in (self._model_dir() / "train_meta.json", self._meta_path()):
            if path.is_file():
                try:
                    cols = json.loads(path.read_text()).get("feature_cols")
                    if cols:
                        logger.debug(
                            "%s: feature_cols (%d) loaded from %s",
                            self.model_id,
                            len(cols),
                            path,
                        )
                        return [str(c) for c in cols]
                except Exception:  # noqa: BLE001 — optional sidecar, never fatal
                    logger.debug("feature_cols unreadable at %s", path, exc_info=True)
        return None

    def _model_dir(self) -> Path:
        return self.models_root / self.model_id / self._spec.subdir

    def _detect_architecture(self) -> str:
        """Read architecture from the Phase-1 train_meta.json sidecar.

        Falls back to parsing ``model_id`` only if the sidecar is
        missing — operators training outside the cohort driver may
        skip the sidecar. Naming convention: ``crypto_<arch>_v17``.
        """
        meta_path = self._meta_path()
        if meta_path.is_file():
            try:
                meta = json.loads(meta_path.read_text())
                arch = meta.get("architecture")
                if arch:
                    return str(arch)
            except (OSError, json.JSONDecodeError):
                logger.debug("train_meta.json unreadable at %s", meta_path, exc_info=True)

        # Fallback: parse from model_id. crypto_<arch>_<version> →
        # arch is everything between the first and last underscore.
        parts = self.model_id.split("_")
        if len(parts) >= 3 and parts[0] == "crypto":
            return "_".join(parts[1:-1])
        raise ValueError(
            f"cannot determine architecture for model_id={self.model_id!r}: "
            f"no train_meta.json at {meta_path} and id doesn't match "
            f"'crypto_<arch>_<version>' convention. Pass architecture= explicitly."
        )

    def _load_expert(self) -> Any:
        """Import the model class and call its .load() classmethod."""
        model_dir = self._model_dir()
        if not model_dir.is_dir():
            raise FileNotFoundError(
                f"model dir not found: {model_dir} "
                f"(did you run scripts/train_crypto_v17_cohort.py --arch {self.architecture}?)"
            )
        try:
            module = importlib.import_module(self._spec.module_path)
            cls = getattr(module, self._spec.class_name)
        except (ImportError, AttributeError) as exc:
            raise RuntimeError(
                f"failed to import {self._spec.module_path}.{self._spec.class_name} "
                f"(torch optional dep missing?): {exc}"
            ) from exc

        expert = cls.load(str(model_dir))
        if not getattr(expert, "is_fitted", False):
            raise ModelNotTrainedError(
                f"loaded {self.architecture} expert from {model_dir} but "
                "is_fitted=False — weights weren't written or training was aborted."
            )
        return expert

    def _read_lookback(self) -> int:
        """Architecture-agnostic lookback accessor."""
        if self._spec.lookback_via_config:
            return int(self._expert.config.lookback)
        return int(self._expert.lookback)

    def _read_cohort_version(self) -> str | None:
        """Best-effort cohort_version from model_id or train_meta.

        Convention: ``crypto_<arch>_<version>``. Used to populate
        ``metadata`` so downstream consumers can group cohort runs by
        version without re-parsing.
        """
        parts = self.model_id.split("_")
        if len(parts) >= 3 and parts[0] == "crypto":
            return parts[-1]
        return None

    def _load_calibrator(self) -> BetaCalibrator | None:
        """Load the beta calibrator sidecar if present, else ``None``.

        Sidecar lives at ``<model_dir>/beta_calibrator.json`` — written
        by ``cohort_training.train_and_register`` when the cal set was
        large enough for a stable fit. Absent on models trained before
        Phase E or when the helper decided to skip calibration.
        """
        cal_path = self._model_dir() / "beta_calibrator.json"
        if not cal_path.is_file():
            return None
        try:
            return BetaCalibrator.load(cal_path)
        except (OSError, ValueError, KeyError) as exc:
            logger.warning(
                "failed to load beta_calibrator.json at %s (%s); "
                "predictor will return raw probabilities.",
                cal_path,
                exc,
            )
            return None

    def _load_rolling_tracker(self) -> BayesianCalibrationTracker | None:
        """Load the rolling recalibrator sidecar if present, else ``None``.

        Sidecar lives at ``<model_dir>/rolling_calibrator.json`` — rebuilt
        periodically from recent settled outcomes by
        ``scripts/refit_rolling_calibrators.py``. Fail-soft: a missing or corrupt
        sidecar → ``None`` → the rolling layer is skipped entirely (no-op).
        """
        path = self._model_dir() / ROLLING_SIDECAR
        if not path.is_file():
            return None
        try:
            return BayesianCalibrationTracker.load(path)
        except (OSError, ValueError, KeyError) as exc:
            logger.warning("failed to load %s (%s); skipping rolling recalibration.", path, exc)
            return None

    @property
    def rolling_tracker(self) -> BayesianCalibrationTracker | None:
        """The loaded per-model rolling recalibrator (sidecar), or ``None``.

        Applied at the cohort RECORDING boundary (CohortShadowRunner._apply_rolling)
        to the recorded probability — NOT inside predict() — because the live cohort
        records event-ladder band probabilities, not raw predict() output.
        """
        return self._rolling_tracker

    # ── inference ────────────────────────────────────────────────────

    def predict(self, feature_sequence: np.ndarray) -> SingleExpertPrediction:
        """Run inference on one feature sequence.

        Parameters
        ----------
        feature_sequence
            Array of shape ``(lookback, n_features)`` — same convention
            the production ensemble's ``_build_feature_sequence`` uses.
            iTransformer / KAN tolerate shorter sequences (they pad
            internally), but passing the exact lookback removes the
            ambiguity and lets the wrapper validate up-front.

        Returns
        -------
        SingleExpertPrediction
            ``probability`` is in [0, 1]; ``metadata`` is suitable for
            ``Signal.metadata.update(...)``.
        """
        if feature_sequence.ndim != 2:
            raise ValueError(
                f"feature_sequence must be 2D (lookback, n_features); got "
                f"shape {feature_sequence.shape}"
            )
        try:
            raw_prob = float(self._expert.predict_single(feature_sequence))
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"{self.architecture} predict_single failed: {exc}") from exc
        # Clamp to [0, 1] defensively — individual experts may return
        # slightly out-of-range values due to float drift; downstream
        # Brier/calibration math assumes probabilities.
        raw_prob = max(0.0, min(1.0, raw_prob))
        # E12: apply beta-calibration if the model carries a sidecar.
        # Stamps the raw value into metadata so audits can compare
        # pre/post calibration.
        if self._calibrator is not None:
            prob = max(0.0, min(1.0, float(self._calibrator.transform(raw_prob))))
        else:
            prob = raw_prob
        metadata: dict[str, Any] = {
            "model_id": self.model_id,
            "architecture": self.architecture,
            "cohort_version": self._cohort_version,
            "raw_probability": raw_prob,
            "calibrated": self._calibrator is not None,
        }
        # NOTE: rolling recalibration is applied at the COHORT RECORDING BOUNDARY
        # (CohortShadowRunner._apply_rolling), NOT here. The live crypto cohort
        # records event-ladder BAND probabilities via record_known_prediction —
        # predict() is used only for P(S>boundary), so a rolling layer here would be
        # inert for real brackets (and would recalibrate the wrong quantity). The
        # predictor still loads its sidecar (self._rolling_tracker, exposed via the
        # rolling_tracker property) for the recording layer to apply.
        return SingleExpertPrediction(
            probability=prob,
            model_id=self.model_id,
            architecture=self.architecture,
            lookback=self.lookback,
            metadata=metadata,
        )

    def predict_batch(
        self,
        feature_sequences: np.ndarray,
    ) -> list[SingleExpertPrediction]:
        """Run inference on a batch — convenience over a Python loop.

        ``feature_sequences`` of shape ``(N, lookback, n_features)``.
        Each prediction carries the same ``metadata`` so callers can
        stitch them into per-row Signals without re-checking the
        wrapper's identity.
        """
        if feature_sequences.ndim != 3:
            raise ValueError(
                f"feature_sequences must be 3D (batch, lookback, n_features); "
                f"got shape {feature_sequences.shape}"
            )
        return [self.predict(seq) for seq in feature_sequences]


def stamp_signal_metadata(
    signal_metadata: dict[str, Any],
    prediction: SingleExpertPrediction,
) -> dict[str, Any]:
    """Splice prediction.metadata into a signal's metadata dict.

    Convenience for the strategy layer that constructs a Signal from
    one v17 cohort wrapper's output. Returns the (mutated) signal
    metadata so callers can chain:

        sig = Signal(..., metadata=stamp_signal_metadata({}, pred))

    Without this helper the strategy layer is one ``.update()`` call,
    so the helper exists mostly to document the contract — splicing in
    ``model_id`` is what makes the validator-outcome ledger attribute
    the eventual outcome to the right tournament challenger.
    """
    signal_metadata.update(prediction.metadata)
    return signal_metadata
