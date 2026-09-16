"""Tabular single-expert predictor — sports cohort companion to crypto's wrapper.

W5.1 (2026-05-18) of the activation roadmap. The crypto cohort runner
ships ``sibyl.domains.crypto.single_expert_predictor.SingleExpertPredictor``
which loads one of five PyTorch sequence-model architectures (TFT /
Mamba / iTransformer / KAN / WaveNet) from
``models/<model_id>/<arch>/`` and exposes per-row inference for the
tournament scorer.

Sports models (NFL / MLB / NHL) are tabular: XGBoost binary
classifiers trained on per-game feature vectors, optionally paired
with a Bayesian posterior under ``models/<model_id>/bayesian/``.
Reusing the crypto wrapper would require gymnastics (lookback,
feature_sequence shape, PyTorch model loader for plain XGBoost) so
this module ships a thinner tabular sibling instead.

Two model kinds are supported:

* ``xgboost_binary`` — single ``win_prob_model.json`` (NFL/NHL
  convention) or arbitrary path; predicted via
  ``XGBClassifier.predict_proba``.
* ``bayesian`` — domain-specific subclass of
  :class:`sibyl.learning.bayesian_expert.BayesianExpert`. The
  subclass class is provided via ``bayesian_loader_cls`` at
  construction (NFL passes ``NFLBayesianExpert``, MLB passes
  ``MLBBayesianExpert``, etc.).

Output shape mirrors crypto's :class:`SingleExpertPrediction` so the
tournament's per-row ``model_id``-stamped Signal can be assembled
uniformly across domains.
"""

from __future__ import annotations

import importlib
import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    pass

logger = logging.getLogger(__name__)


TabularModelKind = Literal["xgboost_binary", "bayesian"]
"""Discriminator written into ``train_meta.json`` by the cohort trainer."""


@dataclass(frozen=True)
class TabularSingleExpertPrediction:
    """Output of :meth:`TabularSingleExpertPredictor.predict`.

    Shape mirrors :class:`SingleExpertPrediction` from the crypto wrapper
    so the tournament scorer is uniform across the cohort domains.
    """

    probability: float
    model_id: str
    architecture: str  # e.g. "xgboost_binary", "bayesian"
    metadata: dict[str, Any] = field(default_factory=dict)


class TabularModelNotLoadedError(RuntimeError):
    """Raised when the on-disk artifact exists but cannot be invoked.

    Distinct from a missing-directory error so callers can distinguish
    "model registered but artifact corrupt / unreadable" from "no model
    at that path" (operator hasn't run the trainer yet).
    """


class TabularSingleExpertPredictor:
    """Load one tabular sports model and run inference standalone.

    Construction is the load step — passing ``model_id`` opens the
    on-disk artifact eagerly so a stale path fails fast at startup
    rather than at first prediction.

    Example::

        from sibyl.domains.nfl.bayesian_expert import NFLBayesianExpert

        pred = TabularSingleExpertPredictor(
            model_id="nfl_v3",
            domain="nfl",
            model_kind="xgboost_binary",
            xgb_artifact_name="win_prob_model.json",
        )
        result = pred.predict({"home_elo": 1500.0, "spread": -3.0, ...})
        # Stitch into Signal:
        sig.metadata.update(result.metadata)
    """

    def __init__(
        self,
        *,
        model_id: str,
        domain: str,
        models_root: str | Path = "models",
        model_kind: TabularModelKind | None = None,
        xgb_artifact_name: str = "win_prob_model.json",
        bayesian_subdir: str = "bayesian",
        bayesian_loader_cls: type | None = None,
        cohort_version: str | None = None,
    ) -> None:
        self.model_id = model_id
        self.domain = domain
        self.models_root = Path(models_root)
        self._xgb_artifact_name = xgb_artifact_name
        self._bayesian_subdir = bayesian_subdir
        self._bayesian_loader_cls = bayesian_loader_cls
        self._cohort_version = cohort_version or self._read_cohort_version()

        kind = model_kind or self._detect_kind()
        if kind not in ("xgboost_binary", "bayesian"):
            raise KeyError(f"unknown model_kind {kind!r} (supported: 'xgboost_binary', 'bayesian')")
        self.architecture = kind
        self._feature_names = self._read_feature_names()
        self._model = self._load_model(kind)

    # ── construction helpers ─────────────────────────────────────────

    def _model_dir(self) -> Path:
        return self.models_root / self.model_id

    def _meta_path(self) -> Path:
        return self._model_dir() / "train_meta.json"

    def _detect_kind(self) -> TabularModelKind:
        """Read model_kind from train_meta.json sidecar.

        Falls back to file-existence inference: a ``bayesian/posterior.json``
        signals Bayesian, otherwise XGBoost-binary. Trainers should write
        the sidecar to make this explicit.
        """
        meta_path = self._meta_path()
        if meta_path.is_file():
            try:
                meta = json.loads(meta_path.read_text())
                kind = meta.get("model_kind")
                if kind == "xgboost_binary" or kind == "bayesian":
                    return kind  # type: ignore[no-any-return]
            except (OSError, json.JSONDecodeError):
                logger.debug(
                    "train_meta.json unreadable at %s — falling back to file probe",
                    meta_path,
                    exc_info=True,
                )

        bayesian_marker = self._model_dir() / self._bayesian_subdir / "posterior.json"
        if bayesian_marker.is_file():
            return "bayesian"
        return "xgboost_binary"

    def _read_cohort_version(self) -> str | None:
        """Best-effort cohort_version from model_id or train_meta sidecar.

        Convention: ``<domain>_<arch>_<version>`` or ``<domain>_<version>``.
        Used to populate ``metadata`` so downstream consumers can group
        cohort runs by version without re-parsing.
        """
        meta_path = self._meta_path()
        if meta_path.is_file():
            try:
                meta = json.loads(meta_path.read_text())
                v = meta.get("cohort_version")
                if v:
                    return str(v)
            except (OSError, json.JSONDecodeError):
                pass
        parts = self.model_id.split("_")
        if len(parts) >= 2:
            return parts[-1]
        return None

    def _read_feature_names(self) -> list[str]:
        path = self._model_dir() / "feature_names.json"
        if not path.is_file():
            return []
        try:
            data = json.loads(path.read_text())
            if isinstance(data, list):
                return [str(x) for x in data]
        except (OSError, json.JSONDecodeError):
            logger.debug("feature_names.json unreadable at %s", path, exc_info=True)
        return []

    def _load_model(self, kind: TabularModelKind) -> Any:
        model_dir = self._model_dir()
        if not model_dir.is_dir():
            raise FileNotFoundError(
                f"model dir not found: {model_dir} "
                f"(register {self.model_id!r} or run the {self.domain} trainer)"
            )
        if kind == "xgboost_binary":
            return self._load_xgboost(model_dir)
        return self._load_bayesian(model_dir)

    def _load_xgboost(self, model_dir: Path) -> Any:
        artifact = model_dir / self._xgb_artifact_name
        if not artifact.is_file():
            raise FileNotFoundError(
                f"XGBoost artifact not found: {artifact} "
                f"(expected {self._xgb_artifact_name!r} for {self.model_id})"
            )
        try:
            xgb = importlib.import_module("xgboost")
        except ImportError as exc:
            raise RuntimeError("xgboost not installed; install via the domain's extra") from exc
        try:
            clf = xgb.XGBClassifier()
            clf.load_model(str(artifact))
            return clf
        except Exception as exc:  # noqa: BLE001
            raise TabularModelNotLoadedError(
                f"failed to load XGBoost artifact at {artifact}: {exc}"
            ) from exc

    def _load_bayesian(self, model_dir: Path) -> Any:
        bayesian_dir = model_dir / self._bayesian_subdir
        if not (bayesian_dir / "posterior.json").is_file():
            raise FileNotFoundError(
                f"Bayesian posterior not found: {bayesian_dir / 'posterior.json'} "
                f"(operator must run train_{self.domain}.R)"
            )
        if self._bayesian_loader_cls is None:
            raise RuntimeError(
                "bayesian_loader_cls is required for model_kind='bayesian'; "
                "pass the domain's BayesianExpert subclass (e.g. NFLBayesianExpert)"
            )
        try:
            # mypy can't introspect a runtime-injected loader class; the
            # docstring contract requires it to expose a .load classmethod.
            expert = self._bayesian_loader_cls.load(bayesian_dir)  # type: ignore[attr-defined]
        except Exception as exc:  # noqa: BLE001
            raise TabularModelNotLoadedError(
                f"failed to load Bayesian expert at {bayesian_dir}: {exc}"
            ) from exc
        if not getattr(expert, "is_fitted", False):
            raise TabularModelNotLoadedError(
                f"Bayesian expert at {bayesian_dir} loaded but is_fitted=False "
                "— posterior.json is malformed or empty"
            )
        return expert

    # ── inference ────────────────────────────────────────────────────

    def predict(self, features: dict[str, float]) -> TabularSingleExpertPrediction:
        """Run inference on one feature vector.

        Parameters
        ----------
        features
            Feature name → value dict for this row. Caller is
            responsible for producing every feature the trained model
            expects. XGBoost receives NaN for missing inputs, as in sports
            training/serving, and refuses vectors below the shared feature
            availability floor.

        Returns
        -------
        TabularSingleExpertPrediction
            ``probability`` is in [0, 1]; ``metadata`` is suitable for
            ``Signal.metadata.update(...)``.
        """
        if self.architecture == "xgboost_binary":
            prob = self._predict_xgboost(features)
        else:
            prob = self._predict_bayesian(features)

        metadata: dict[str, Any] = {
            "model_id": self.model_id,
            "architecture": self.architecture,
            "domain": self.domain,
        }
        if self._cohort_version is not None:
            metadata["cohort_version"] = self._cohort_version
        return TabularSingleExpertPrediction(
            probability=prob,
            model_id=self.model_id,
            architecture=self.architecture,
            metadata=metadata,
        )

    def _predict_xgboost(self, features: dict[str, float]) -> float:
        import numpy as np

        from sibyl.domains.shared.starvation_guard import is_starved

        ordered = self._feature_names or sorted(features.keys())
        vector = np.array(
            [[features.get(name, np.nan) for name in ordered]],
            dtype=np.float32,
        )
        vector[~np.isfinite(vector)] = np.nan
        starved, nan_ratio = is_starved(vector)
        if starved:
            raise ValueError(f"{self.model_id} feature vector is starved ({nan_ratio:.0%} missing)")
        try:
            probs = self._model.predict_proba(vector)
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"XGBoost predict_proba failed for {self.model_id}: {exc}") from exc
        # Binary classifier: column 1 is P(class=1).
        return float(probs[0, 1])

    def _predict_bayesian(self, features: dict[str, float]) -> float:
        feature_names = self._feature_names or list(features.keys())
        try:
            return float(self._model.predict_single(features, feature_names))
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(
                f"Bayesian predict_single failed for {self.model_id}: {exc}"
            ) from exc
