"""One declared CPI holdout and retained inputs for both autopilot contenders."""

from __future__ import annotations

import hashlib
import json
import math
import os
from copy import deepcopy
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any

from sibyl.domains.economics.backtest import EconomicsBacktester, EconomicsBacktestEvent
from sibyl.domains.economics.data.official_releases import load_cpi_releases
from sibyl.domains.economics.data.vintage_archive import VERSION, VintageArchive
from sibyl.domains.economics.historical_context import CPI_FEATURES, CPIHistoricalContext
from sibyl.domains.economics.targets import CPI_MOM_TARGET

PLAN_VERSION = "cpi_pit_holdout_v1"


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, allow_nan=False, default=lambda d: d.isoformat())


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode()).hexdigest()


def _stamp(value: str) -> datetime:
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        raise ValueError("training cutoff must have timezone")
    return stamp


class _FrozenHistory(CPIHistoricalContext):
    """Validated once; every prediction receives a private copy, never an archive reread."""

    def __init__(self, history: CPIHistoricalContext, events: list[EconomicsBacktestEvent]):
        # The inherited training materializer uses these validated original releases.
        self._releases = deepcopy(history._releases)
        self._contexts = {_canonical(asdict(e)): deepcopy(history.for_event(e)) for e in events}

    def for_event(self, event: Any) -> dict[str, Any]:
        try:
            return deepcopy(self._contexts[_canonical(asdict(event))])
        except KeyError:
            raise ValueError("event outside frozen historical cohort") from None


class CPIEvaluationPlan:
    """Historical predictive scores; midpoint PnL remains an execution simulation.

    Cutoff and training-input claims are validated against retained source data.
    This is not evidence of when a training process actually ran or traded.
    """

    def __init__(self, events: list[EconomicsBacktestEvent], history: _FrozenHistory):
        self._events = deepcopy(events)
        self._history = history
        self._proofs = [history.for_event(e)["historical_input_proof"] for e in events]
        self.cohort_sha256 = _digest([asdict(e) for e in events])
        self.input_sha256 = _digest(self._proofs)
        self.first_decision = min(e.event_date for e in events)

    @classmethod
    def load(cls, path: str | Path | None = None) -> CPIEvaluationPlan:
        configured = path or os.environ.get("SIBYL_ECONOMICS_EVALUATION_PLAN")
        if not configured:
            raise ValueError("explicit common CPI evaluation plan required")
        path = Path(configured)
        data = json.loads(path.read_bytes())
        if not isinstance(data, dict) or data.get("version") != PLAN_VERSION:
            raise ValueError("unsupported CPI evaluation plan")
        periods = data.get("holdout_periods")
        thresholds = data.get("thresholds")
        if (
            not isinstance(periods, list)
            or not periods
            or len(periods) > 240
            or any(
                not isinstance(p, list)
                or len(p) != 2
                or any(type(v) is not int for v in p)
                or not 1 <= p[1] <= 12
                for p in periods
            )
            or periods != sorted(periods)
            or len({tuple(p) for p in periods}) != len(periods)
            or not isinstance(thresholds, list)
            or not thresholds
            or len(thresholds) > 100
            or any(type(t) not in (float, int) or not math.isfinite(t) for t in thresholds)
            or thresholds != sorted(set(thresholds))
        ):
            raise ValueError("explicit ordered unique holdout periods and thresholds required")
        releases = load_cpi_releases(path.parent / data["original_releases"])
        history = CPIHistoricalContext(releases, VintageArchive(path.parent / data["vintage_dir"]))
        thresholds = [float(t) for t in thresholds]
        selected = []
        for period in periods:
            release = history._releases.get((period[0], period[1]))
            if release is None:
                raise ValueError("missing original holdout release")
            selected.append(release)
        events = EconomicsBacktester.generate_cpi_events(selected, thresholds=thresholds)
        # Freeze eligible training rows too: metadata verification must not reread
        # mutable archive files between production and candidate evaluation.
        freeze_events = []
        for (year, month), release in sorted(history._releases.items()):
            prior = (year - 1, 12) if month == 1 else (year, month - 1)
            if prior in history._releases:
                freeze_events.extend(
                    EconomicsBacktester.generate_cpi_events(
                        [release], thresholds=sorted(set([*thresholds, 0.0]))
                    )
                )
        return cls(events, _FrozenHistory(history, freeze_events))

    def validate_model(self, model_dir: str | Path) -> Any:
        from sibyl.domains.economics.bayesian_expert import EconomicsBayesianExpert
        from sibyl.domains.economics.model import EconomicsPredictionModel

        model = EconomicsPredictionModel(model_dir=str(model_dir))
        expert = model._per_indicator_experts.get("CPI")
        if (
            type(expert) is not EconomicsBayesianExpert
            or not expert.is_fitted
            or not expert.is_distributional
            or expert.indicator != "CPI"
            or expert.target_contract != CPI_MOM_TARGET
            or expert.training_provenance != "bls_original_release"
            or expert.feature_vintage != VERSION
            or tuple(expert.feature_names) != CPI_FEATURES
        ):
            raise ValueError("compatible loaded monthly CPI posterior required; no fallback")
        cutoff, trained = _stamp(expert.fit_before), _stamp(expert.trained_through)
        if not trained < cutoff < self.first_decision:
            raise ValueError("training cutoff overlaps declared holdout")
        training = self._history.training_payload(cutoff)
        if (
            _stamp(training["trained_through"]) != trained
            or expert.training_input_sha256 != training["input_sha256"]
            or expert.training_release_hashes
            != [row["proof"]["outcome_release_sha256"] for row in training["rows"]]
        ):
            raise ValueError("posterior training inputs differ from retained historical proof")
        return model

    def evaluate(self, model_dir: str | Path) -> dict[str, Any]:
        model = self.validate_model(model_dir)
        result = EconomicsBacktester(model).run(
            deepcopy(self._events), historical_context=self._history
        )
        if result.n_events != len(self._events) or result.historical_input_proofs != self._proofs:
            raise ValueError("evaluation changed the frozen cohort or input evidence")
        return {
            "hit_rate": float(result.accuracy),
            "ic": float(1 - result.brier_score / 0.25),
            "n_events": result.n_events,
            "oos_verified": True,
            "cohort_sha256": self.cohort_sha256,
            "input_sha256": self.input_sha256,
            "input_basis": result.input_basis,
            "pnl_basis": result.pnl_basis,
            "training_basis": "declared_cutoff_and_reproduced_training_inputs",
        }

    def require_matching(self, *metrics: dict[str, Any]) -> None:
        for result in metrics:
            if (
                result.get("oos_verified") is not True
                or result.get("cohort_sha256") != self.cohort_sha256
                or result.get("input_sha256") != self.input_sha256
                or result.get("n_events") != len(self._events)
            ):
                raise ValueError("economics comparison lacks identical proved holdout inputs")
