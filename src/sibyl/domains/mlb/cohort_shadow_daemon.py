"""Daemon that loops the MLB cohort shadow runner against live MLB contracts.

W5.3 (2026-05-20). Mirrors ``sibyl.domains.nfl.cohort_shadow_daemon``
with an MLB-flavored extract callable signature (MLB features are
extracted from a per-game dict rather than four positional scalars).

Process model: ``run_forever()`` is a sleep-loop wrapping ``cycle()``.
Each cycle:

  1. Scan today's MLB Kalshi contracts via ``MLBMarketScanner``.
  2. For each contract: extract feature dict via the injected
     ``extract_features`` callable, fan out to
     ``MLBCohortShadowRunner.record_contract``.
  3. Sleep ``cycle_seconds``.

Failure isolation matches NFL: per-contract + per-cycle + per-
predictor failures all caught + counted; the cycle never raises.

Architecture (matches NFL Phase-3b decision):

  * **Option B** — daemon runs in its own process, not as a hook into
    the production MLB paper trader. A cohort crash never poisons
    production.
  * Predictors + scanner + extractor are **injected** so unit tests
    don't need DB / network / models on disk.

Config file: ``configs/paper_mlb_cohort.toml`` (loaded via
:meth:`MLBCohortShadowDaemonConfig.from_toml`).
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from sibyl.domains.mlb.cohort_shadow import MLBCohortShadowRunner

logger = logging.getLogger(__name__)


ContractScanFn = Callable[[], list[dict[str, Any]]]
"""Returns scanner rows with at least contract_id + a game-context dict the extractor accepts."""

FeatureExtractFn = Callable[[dict[str, Any]], dict[str, float]]
"""``(game_dict) -> dict[str, float]``. MLB extractor takes a game dict, not positional args."""


@dataclass
class MLBCohortShadowDaemonConfig:
    """Parsed view of ``configs/paper_mlb_cohort.toml``."""

    cohort_version: str
    models_root: Path
    decisions_path: Path
    cycle_seconds: int
    predictors: tuple[dict[str, str], ...]
    base_signal: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_toml(cls, path: str | Path) -> MLBCohortShadowDaemonConfig:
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
class MLBCohortShadowDaemonStats:
    cycles_started: int = 0
    cycles_succeeded: int = 0
    contracts_seen: int = 0
    contracts_processed: int = 0
    extract_failures: int = 0
    last_cycle_at: str = ""


class MLBCohortShadowDaemon:
    """End-to-end loop driving MLBCohortShadowRunner from live contracts.

    Construction takes injectable callables for the scanner and
    feature extractor so unit tests don't need DB / network / models
    on disk.
    """

    def __init__(
        self,
        *,
        runner: MLBCohortShadowRunner,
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
        self.stats = MLBCohortShadowDaemonStats()
        self._stop = False

    def cycle(self) -> int:
        """Run one cycle. Returns the number of contracts processed.

        Never raises — per-contract failures are logged + counted. A
        scanner-level failure logs + returns 0 (the daemon loop
        continues into the next cycle).
        """
        from datetime import UTC, datetime

        self.stats.cycles_started += 1
        try:
            contracts = self._scan_contracts()
        except Exception:  # noqa: BLE001
            logger.exception("mlb cohort daemon: contract scan failed")
            return 0

        n_processed = 0
        for c in contracts:
            self.stats.contracts_seen += 1
            try:
                contract_id = str(c["contract_id"])
                game = c.get("game") or {}
                if not isinstance(game, dict):
                    raise TypeError(f"contract {contract_id} has non-dict game payload")
            except (KeyError, TypeError, ValueError):
                logger.debug("mlb cohort daemon: malformed contract row %r", c, exc_info=True)
                continue

            try:
                features = self._extract_features(game)
            except Exception:  # noqa: BLE001
                self.stats.extract_failures += 1
                logger.debug("mlb cohort daemon: extract failed for %s", contract_id, exc_info=True)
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
                strategy="mlb_cohort_shadow",
                # NO orient, deliberately: MLBModel records P(home wins) on BOTH contracts
                # (#2315, open), and the paired gate keeps the min contract_id per event,
                # which is often the AWAY ticker. Flipping only the cohort would compare a
                # correct challenger with a wrong-event incumbent. #2315 flips both together.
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
        config: MLBCohortShadowDaemonConfig,
        *,
        bayesian_loader_cls: type | None = None,
    ) -> list[Any]:
        """Construct TabularSingleExpertPredictor list from parsed config.

        Used by the CLI entry point. Kept separate from a full
        from_config factory because the live MLBMarketScanner +
        MLBFeatureExtractor constructor signatures need a Kalshi client
        + PG connection not available in the test sandbox.
        """
        from sibyl.domains.shared.tabular_single_expert import (
            TabularSingleExpertPredictor,
        )

        return [
            TabularSingleExpertPredictor(
                model_id=p["model_id"],
                domain="mlb",
                models_root=config.models_root,
                model_kind=p.get("model_kind"),  # type: ignore[arg-type]
                bayesian_loader_cls=bayesian_loader_cls,
            )
            for p in config.predictors
        ]
