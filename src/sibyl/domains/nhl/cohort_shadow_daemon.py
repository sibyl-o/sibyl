"""Daemon that loops the NHL cohort shadow runner against live NHL contracts.

W5.3 (2026-05-20). Mirrors ``sibyl.domains.mlb.cohort_shadow_daemon``
(same shape — both NHL + MLB extractors take a per-game dict, not the
NFL's positional scalar signature).

Process model + failure isolation + injection pattern all match MLB.

Config file: ``configs/paper_nhl_cohort.toml`` (loaded via
:meth:`NHLCohortShadowDaemonConfig.from_toml`).
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sibyl.domains.shared.cohort_runner import home_frame_orient

if TYPE_CHECKING:
    from sibyl.domains.nhl.cohort_shadow import NHLCohortShadowRunner

logger = logging.getLogger(__name__)


ContractScanFn = Callable[[], list[dict[str, Any]]]
FeatureExtractFn = Callable[[dict[str, Any]], dict[str, float]]


@dataclass
class NHLCohortShadowDaemonConfig:
    cohort_version: str
    models_root: Path
    decisions_path: Path
    cycle_seconds: int
    predictors: tuple[dict[str, str], ...]
    base_signal: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_toml(cls, path: str | Path) -> NHLCohortShadowDaemonConfig:
        import tomllib

        path = Path(path)
        with path.open("rb") as fh:
            data = tomllib.load(fh)

        required = ("cohort_version", "decisions_path", "models_root", "cycle_seconds")
        missing = [k for k in required if k not in data]
        if missing:
            raise ValueError(f"cohort config {path} missing required keys: {missing}")

        predictors = data.get("predictors") or []
        if not predictors:
            raise ValueError(
                f"cohort config {path} has no [[predictors]] entries; at least one is required"
            )

        return cls(
            cohort_version=str(data["cohort_version"]),
            models_root=Path(data["models_root"]),
            decisions_path=Path(data["decisions_path"]),
            cycle_seconds=int(data["cycle_seconds"]),
            predictors=tuple(predictors),
            base_signal=data.get("base_signal") or {},
        )


@dataclass
class NHLCohortShadowDaemonStats:
    cycles_started: int = 0
    cycles_succeeded: int = 0
    contracts_seen: int = 0
    contracts_processed: int = 0
    extract_failures: int = 0
    last_cycle_at: str = ""


class NHLCohortShadowDaemon:
    """End-to-end loop driving NHLCohortShadowRunner from live contracts."""

    def __init__(
        self,
        *,
        runner: NHLCohortShadowRunner,
        scan_contracts: ContractScanFn,
        extract_features: FeatureExtractFn,
        base_signal: dict[str, Any] | None = None,
        cycle_seconds: int = 1800,
    ) -> None:
        self._runner = runner
        self._scan_contracts = scan_contracts
        self._extract_features = extract_features
        self._base_signal = dict(base_signal or {})
        self._cycle_seconds = max(int(cycle_seconds), 60)
        self.stats = NHLCohortShadowDaemonStats()
        self._stop = False

    def cycle(self) -> int:
        from datetime import UTC, datetime

        self.stats.cycles_started += 1
        try:
            contracts = self._scan_contracts()
        except Exception:  # noqa: BLE001
            logger.exception("nhl cohort daemon: contract scan failed")
            return 0

        n_processed = 0
        for c in contracts:
            self.stats.contracts_seen += 1
            try:
                contract_id = str(c["contract_id"])
                game = c.get("game") or {}
                is_home = c["is_home"]
                if not isinstance(is_home, bool):
                    raise TypeError(f"is_home must be a bool, got {is_home!r}")
                if not isinstance(game, dict):
                    raise TypeError(f"contract {contract_id} has non-dict game payload")
            except (KeyError, TypeError, ValueError):
                logger.debug("nhl cohort daemon: malformed contract row %r", c, exc_info=True)
                continue

            try:
                features = self._extract_features(game)
            except Exception:  # noqa: BLE001
                self.stats.extract_failures += 1
                logger.debug("nhl cohort daemon: extract failed for %s", contract_id, exc_info=True)
                continue

            features_by_model = {model_id: dict(features) for model_id in self._runner.model_ids}
            base = dict(self._base_signal)
            base.setdefault("side", c.get("side", "yes"))
            base.setdefault("price_cents", int(c.get("price_cents", 0)))
            base.setdefault("edge_cents", int(c.get("edge_cents", 0)))

            self._runner.record_contract(
                contract_id=contract_id,
                features=features_by_model,
                base_signal=base,
                strategy="nhl_cohort_shadow",
                # the game model outputs P(home wins); record P(YES of THIS contract)
                orient=home_frame_orient(is_home),
            )
            self.stats.contracts_processed += 1
            n_processed += 1

        self.stats.cycles_succeeded += 1
        self.stats.last_cycle_at = datetime.now(UTC).isoformat()
        return n_processed

    def run_forever(self, *, max_cycles: int | None = None) -> None:
        n = 0
        while not self._stop:
            self.cycle()
            n += 1
            time.sleep(self._cycle_seconds)
            if max_cycles is not None and n >= max_cycles:
                return

    def stop(self) -> None:
        self._stop = True

    @classmethod
    def build_predictors(
        cls,
        config: NHLCohortShadowDaemonConfig,
        *,
        bayesian_loader_cls: type | None = None,
    ) -> list[Any]:
        from sibyl.domains.shared.tabular_single_expert import (
            TabularSingleExpertPredictor,
        )

        return [
            TabularSingleExpertPredictor(
                model_id=p["model_id"],
                domain="nhl",
                models_root=config.models_root,
                model_kind=p.get("model_kind"),  # type: ignore[arg-type]
                bayesian_loader_cls=bayesian_loader_cls,
            )
            for p in config.predictors
        ]
