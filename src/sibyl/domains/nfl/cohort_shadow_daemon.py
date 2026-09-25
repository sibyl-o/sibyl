"""Daemon that loops the NFL cohort shadow runner against live NFL contracts.

W5.1-followup (2026-05-18) of the activation roadmap. Mirrors
``sibyl.domains.crypto.cohort_shadow_daemon`` but simpler because NFL
features are tabular per-game (no per-row sequence buffering).

Process model:
  ``run_forever()`` is a sleep-loop wrapping ``cycle()``. Each cycle:
    1. Scan today's NFL Kalshi contracts via ``NFLMarketScanner``.
    2. For each contract: parse to (home, away, season, week), extract
       feature dict via ``NFLFeatureExtractor.extract``, fan out to
       ``NFLCohortShadowRunner.record_contract``.
    3. Sleep ``cycle_seconds``.

Failure isolation:
  * Per-contract failures (parse, extract) are caught + logged; the
    next contract still runs.
  * Per-cycle failures (scanner failure) are logged; the loop
    continues into the next cycle.
  * ``NFLCohortShadowRunner.record_contract`` already isolates
    per-predictor failures.

Architecture (matches crypto Phase-3b decision):
  * **Option B** — daemon runs in its own process, not as a hook into
    the production NFL paper trader. A cohort crash never poisons
    production; restart is independent.
  * Predictors + scanner + extractor are **injected** so unit tests
    don't need DB / network / models on disk. The from_config builder
    constructs the real instances for production.

Config file: ``configs/paper_nfl_cohort.toml`` (loaded via
:meth:`NFLCohortShadowDaemonConfig.from_toml`).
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
    from sibyl.domains.nfl.cohort_shadow import NFLCohortShadowRunner

logger = logging.getLogger(__name__)


# Type alias for the contract-scanner callable. The daemon doesn't
# care about the concrete class — only that it returns a list of
# scanner results with the four fields the daemon needs. Tests inject
# a fake; production injects ``NFLMarketScanner().scan_today``.
ContractScanFn = Callable[[], list[dict[str, Any]]]
"""Returns rows with contract_id / home_team / away_team / season / week / price_cents / side."""

FeatureExtractFn = Callable[[str, str, int, int], dict[str, float]]
"""``(home_team, away_team, season, week) -> dict[str, float]``."""


@dataclass
class NFLCohortShadowDaemonConfig:
    """Parsed view of ``configs/paper_nfl_cohort.toml``.

    Direct construction is the test path; ``from_toml`` is the
    production path. ``predictors`` is a list of dicts each describing
    one cohort member — keys: ``model_id``, ``model_kind``,
    ``architecture`` (optional, defaults to model_kind).
    """

    cohort_version: str
    models_root: Path
    decisions_path: Path
    cycle_seconds: int
    predictors: tuple[dict[str, str], ...]
    base_signal: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_toml(cls, path: str | Path) -> NFLCohortShadowDaemonConfig:
        """Load + parse a paper_nfl_cohort.toml file.

        Strict-mode: missing required keys raise.
        """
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
class NFLCohortShadowDaemonStats:
    """Mutable per-process counters surfaced for monitoring."""

    cycles_started: int = 0
    cycles_succeeded: int = 0
    contracts_seen: int = 0
    contracts_processed: int = 0
    extract_failures: int = 0
    last_cycle_at: str = ""


class NFLCohortShadowDaemon:
    """End-to-end loop driving NFLCohortShadowRunner from live contracts.

    Construction takes injectable callables for the scanner and
    feature extractor so unit tests don't need DB / network / models
    on disk. Production code wires the real instances via
    ``from_config``.
    """

    def __init__(
        self,
        *,
        runner: NFLCohortShadowRunner,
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
        self.stats = NFLCohortShadowDaemonStats()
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
        except Exception:  # noqa: BLE001 — never poison the loop
            logger.exception("nfl cohort daemon: contract scan failed")
            return 0

        n_processed = 0
        for c in contracts:
            self.stats.contracts_seen += 1
            try:
                contract_id = str(c["contract_id"])
                home = str(c["home_team"])
                away = str(c["away_team"])
                season = int(c["season"])
                week = int(c["week"])
                is_home = c["is_home"]
                if not isinstance(is_home, bool):
                    raise TypeError(f"is_home must be a bool, got {is_home!r}")
            except (KeyError, TypeError, ValueError):
                logger.debug("nfl cohort daemon: malformed contract row %r", c, exc_info=True)
                continue

            try:
                features = self._extract_features(home, away, season, week)
            except Exception:  # noqa: BLE001
                self.stats.extract_failures += 1
                logger.debug(
                    "nfl cohort daemon: extract failed for %s vs %s (%s W%s)",
                    home,
                    away,
                    season,
                    week,
                    exc_info=True,
                )
                continue

            # Per-predictor feature dict: same features go to every
            # member of the cohort. XGBoost ignores extras via the
            # feature_names list; Bayesian ignores extras via its
            # internal feature filter. Simpler than per-predictor
            # feature assembly + matches the crypto pattern's intent.
            features_by_model = {model_id: dict(features) for model_id in self._runner.model_ids}
            base = dict(self._base_signal)
            base.setdefault("side", c.get("side", "yes"))
            base.setdefault("price_cents", int(c.get("price_cents", 0)))
            base.setdefault("edge_cents", int(c.get("edge_cents", 0)))

            self._runner.record_contract(
                contract_id=contract_id,
                features=features_by_model,
                base_signal=base,
                strategy="nfl_cohort_shadow",
                # the game model outputs P(home wins); record P(YES of THIS contract)
                orient=home_frame_orient(is_home),
            )
            self.stats.contracts_processed += 1
            n_processed += 1

        self.stats.cycles_succeeded += 1
        self.stats.last_cycle_at = datetime.now(UTC).isoformat()
        return n_processed

    def run_forever(self, *, max_cycles: int | None = None) -> None:
        """Sleep-loop around ``cycle()``. Used as the systemd entry.

        ``max_cycles`` is honored for tests so we don't sleep forever.
        Production passes None.
        """
        n = 0
        while not self._stop:
            self.cycle()
            n += 1
            time.sleep(self._cycle_seconds)
            if max_cycles is not None and n >= max_cycles:
                return

    def stop(self) -> None:
        """Signal the run loop to exit after the current cycle."""
        self._stop = True

    @classmethod
    def build_predictors(
        cls,
        config: NFLCohortShadowDaemonConfig,
        *,
        bayesian_loader_cls: type | None = None,
    ) -> list[Any]:
        """Construct the TabularSingleExpertPredictor list from parsed config.

        Used by the CLI entry point (``scripts/run_nfl_cohort_shadow.py``)
        which then constructs the scanner + extractor + runner with the
        concrete API the operator's gmk environment provides.

        Kept separate from a full from_config factory so the daemon
        stays unit-testable without the NFLMarketScanner / NFLFeatureExtractor
        constructor signatures (which require a Kalshi client + PG conn
        not available in the test sandbox).

        Missing-model resilience (gmk 2026-06-04): a single member whose
        model dir is absent (``FileNotFoundError``) is **skipped with a
        warning**, not fatal — the cohort runs with whichever members
        load. Aborting all three because one was missing (config listed
        ``nfl_bayesian`` while only ``nfl_bayesian_v1`` was on disk) is
        what caused the daemon to exit-0 → Restart= storm → start-limit-hit.
        Genuine config bugs (unknown ``model_kind``, missing
        ``bayesian_loader_cls``) still raise — they are not recoverable by
        retrying and the operator must fix the config.
        """
        from sibyl.domains.shared.tabular_single_expert import (
            TabularSingleExpertPredictor,
        )

        predictors: list[Any] = []
        for p in config.predictors:
            try:
                predictors.append(
                    TabularSingleExpertPredictor(
                        model_id=p["model_id"],
                        domain="nfl",
                        models_root=config.models_root,
                        model_kind=p.get("model_kind"),  # type: ignore[arg-type]
                        bayesian_loader_cls=bayesian_loader_cls,
                    )
                )
            except FileNotFoundError as exc:
                logger.warning(
                    "nfl cohort: skipping predictor %r — model artifact missing "
                    "(%s). Cohort continues with the remaining members.",
                    p.get("model_id"),
                    exc,
                )
        return predictors
