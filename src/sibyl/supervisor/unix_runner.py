"""Unix-style pipeline runner for supervisor components.

Wraps each supervisor component (watcher, retrainer, analyst) as a pure
``run(input) -> RunResult`` function, enabling composable Unix-pipe-style
orchestration.

Inspired by McIlroy's Unix philosophy of small programs connected by pipes,
this module treats each supervisor stage as a self-contained transformation.
The PipelineRunner provides sequential piping, parallel fan-out, timeout
enforcement, and retry logic.

References
----------
- Thompson, K. & Ritchie, D. (1974). "The UNIX Time-Sharing System."
  Communications of the ACM, 17(7), 365-375.
"""

from __future__ import annotations

import concurrent.futures
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import Any

import structlog

logger = structlog.get_logger(__name__)


# ── Configuration ────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class PipelineConfig:
    """Configuration for pipeline execution."""

    timeout_s: float = 300.0
    dry_run: bool = False
    stop_on_error: bool = True
    max_retries: int = 1
    log_intermediate: bool = True


# ── Data types ───────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class RunInput:
    """Immutable input to a pipeline step."""

    data: dict[str, Any]
    metadata: dict[str, str] = field(default_factory=dict)
    step_name: str = ""


@dataclass
class RunResult:
    """Mutable result from a pipeline step."""

    success: bool
    output: dict[str, Any]
    error: str | None = None
    duration_s: float = 0.0
    step_name: str = ""
    retries: int = 0


# ── Step function type alias ─────────────────────────────────────────────────

StepFunction = Callable[[RunInput], RunResult]


# ── Individual runners ───────────────────────────────────────────────────────


class WatcherRunner:
    """Wraps supervisor watcher logic into a pure run() interface.

    In production the watcher scans paper state files and queues refits.
    This runner provides a stub-compatible entry point so that watcher
    logic can participate in pipeline composition.

    Festina integration (ADR-002 discipline pattern #1): if a
    `festina_probe` is injected, its `check()` result is folded into
    the alerts list so a stale weekly cadence surfaces alongside
    domain-level drawdown alerts.
    """

    def __init__(
        self,
        config: PipelineConfig | None = None,
        festina_probe: Any | None = None,
    ) -> None:
        self._config = config or PipelineConfig()
        # festina_probe is duck-typed: any object with `check() -> report`
        # where `report` has `is_stale`, `probe_error`, `message`.
        # Default None = skip the check (keeps the runner pure for tests
        # and for supervisor configurations that don't enable Festina).
        self._festina_probe = festina_probe

    def run(self, input: RunInput) -> RunResult:
        """Execute watcher step.

        Parameters
        ----------
        input : RunInput
            Must contain ``data`` dict.  Expects optional keys:
            ``domains`` (list of domain names to scan) and
            ``data_dir`` (path to paper state directory).

        Returns
        -------
        RunResult
            Output contains ``domains_scanned``, ``alerts``, and
            ``refits_queued`` keys on success.
        """
        t0 = time.monotonic()
        step = input.step_name or "watcher"

        if not isinstance(input.data, dict):
            return RunResult(
                success=False,
                output={},
                error="input.data must be a dict",
                duration_s=time.monotonic() - t0,
                step_name=step,
            )

        logger.info("watcher_step_start", step=step, dry_run=self._config.dry_run)

        if self._config.dry_run:
            return RunResult(
                success=True,
                output={"dry_run": True, "domains_scanned": [], "alerts": [], "refits_queued": []},
                duration_s=time.monotonic() - t0,
                step_name=step,
            )

        domains = input.data.get("domains", [])
        alerts: list[str] = []
        refits: list[str] = []

        for domain in domains:
            metrics = input.data.get(f"{domain}_metrics", {})
            drawdown = metrics.get("drawdown_pct", 0.0)
            if drawdown > 0.10:
                alerts.append(f"{domain}: drawdown {drawdown:.1%}")
                refits.append(domain)

        festina_stale = False
        festina_probe_error = False
        if self._festina_probe is not None:
            try:
                report = self._festina_probe.check()
                # probe_error means "staleness unknown due to DB issue" — it's
                # mutually exclusive with a real staleness finding. elif (not
                # if/if) prevents double-alerts if a future probe implementation
                # ever sets both flags.
                if report.probe_error:
                    alerts.append(f"festina-probe: {report.message}")
                    festina_probe_error = True
                elif report.is_stale:
                    alerts.append(f"festina: {report.message}")
                    festina_stale = True
            except Exception as exc:  # noqa: BLE001 — probe must not poison watcher
                alerts.append(f"festina-probe: unexpected error {exc}")
                festina_probe_error = True

        return RunResult(
            success=True,
            output={
                "domains_scanned": domains,
                "alerts": alerts,
                "refits_queued": refits,
                "festina_stale": festina_stale,
                "festina_probe_error": festina_probe_error,
            },
            duration_s=time.monotonic() - t0,
            step_name=step,
        )


class RetrainerRunner:
    """Wraps supervisor retrainer logic into a pure run() interface.

    In production the retrainer spawns training subprocesses and validates
    candidate models.  This runner provides a stub-compatible entry point.
    """

    def __init__(self, config: PipelineConfig | None = None) -> None:
        self._config = config or PipelineConfig()

    def run(self, input: RunInput) -> RunResult:
        """Execute retrainer step.

        Parameters
        ----------
        input : RunInput
            Expects ``data`` with optional ``refits_queued`` key
            (list of domain names needing retrain).

        Returns
        -------
        RunResult
            Output contains ``retrained`` and ``skipped`` keys.
        """
        t0 = time.monotonic()
        step = input.step_name or "retrainer"

        if not isinstance(input.data, dict):
            return RunResult(
                success=False,
                output={},
                error="input.data must be a dict",
                duration_s=time.monotonic() - t0,
                step_name=step,
            )

        logger.info("retrainer_step_start", step=step, dry_run=self._config.dry_run)

        if self._config.dry_run:
            return RunResult(
                success=True,
                output={"dry_run": True, "retrained": [], "skipped": []},
                duration_s=time.monotonic() - t0,
                step_name=step,
            )

        refits = input.data.get("refits_queued", [])
        retrained = list(refits)
        return RunResult(
            success=True,
            output={"retrained": retrained, "skipped": []},
            duration_s=time.monotonic() - t0,
            step_name=step,
        )


class AnalystRunner:
    """Wraps supervisor analyst logic into a pure run() interface.

    In production the analyst generates LLM-powered diagnostics.
    This runner provides a stub-compatible entry point.
    """

    def __init__(self, config: PipelineConfig | None = None) -> None:
        self._config = config or PipelineConfig()

    def run(self, input: RunInput) -> RunResult:
        """Execute analyst step.

        Parameters
        ----------
        input : RunInput
            Expects ``data`` with optional ``retrained`` key
            (list of domains that were retrained).

        Returns
        -------
        RunResult
            Output contains ``diagnosis`` key with summary text.
        """
        t0 = time.monotonic()
        step = input.step_name or "analyst"

        if not isinstance(input.data, dict):
            return RunResult(
                success=False,
                output={},
                error="input.data must be a dict",
                duration_s=time.monotonic() - t0,
                step_name=step,
            )

        logger.info("analyst_step_start", step=step, dry_run=self._config.dry_run)

        if self._config.dry_run:
            return RunResult(
                success=True,
                output={"dry_run": True, "diagnosis": "dry_run: no diagnosis"},
                duration_s=time.monotonic() - t0,
                step_name=step,
            )

        retrained = input.data.get("retrained", [])
        diagnosis = f"analyzed {len(retrained)} retrained domain(s)"
        return RunResult(
            success=True,
            output={"diagnosis": diagnosis},
            duration_s=time.monotonic() - t0,
            step_name=step,
        )


# ── Pipeline orchestrator ────────────────────────────────────────────────────


class PipelineRunner:
    """Orchestrates supervisor steps in sequence or parallel.

    Provides Unix-pipe-style composition where the output of one step
    becomes the input data for the next, with timeout enforcement and
    retry logic at each stage.
    """

    def __init__(self, config: PipelineConfig | None = None) -> None:
        self._config = config or PipelineConfig()

    def pipe(
        self,
        steps: list[tuple[str, Callable[[RunInput], RunResult]]],
        initial_input: RunInput,
    ) -> list[RunResult]:
        """Execute steps sequentially, piping output forward.

        Each step receives a new ``RunInput`` whose ``data`` is the previous
        step's ``output`` dict.  If ``stop_on_error`` is set and a step fails,
        remaining steps are skipped and a failure ``RunResult`` is appended
        for each.

        Parameters
        ----------
        steps : list[tuple[str, Callable]]
            List of ``(name, step_function)`` pairs.
        initial_input : RunInput
            Input for the first step.

        Returns
        -------
        list[RunResult]
            One result per step, in order.
        """
        results: list[RunResult] = []
        current_data = dict(initial_input.data)
        current_metadata = dict(initial_input.metadata)

        for name, fn in steps:
            step_input = RunInput(
                data=current_data,
                metadata=current_metadata,
                step_name=name,
            )
            result = self._with_retry(name, fn, step_input)
            results.append(result)

            if self._config.log_intermediate:
                logger.info(
                    "pipe_step_complete",
                    step=name,
                    success=result.success,
                    duration_s=round(result.duration_s, 4),
                )

            if not result.success and self._config.stop_on_error:
                # Append skip results for remaining steps
                for skip_name, _ in steps[len(results) :]:
                    results.append(
                        RunResult(
                            success=False,
                            output={},
                            error=f"skipped: previous step '{name}' failed",
                            step_name=skip_name,
                        )
                    )
                break

            # Pipe output forward: merge into current data
            current_data = {**current_data, **result.output}

        return results

    def run_step(
        self,
        name: str,
        fn: Callable[[RunInput], RunResult],
        input: RunInput,
    ) -> RunResult:
        """Run a single step with timeout and retry.

        Parameters
        ----------
        name : str
            Human-readable step name for logging.
        fn : Callable
            Step function.
        input : RunInput
            Input data for the step.

        Returns
        -------
        RunResult
            The step result, possibly after retries.
        """
        return self._with_retry(name, fn, input)

    def run_parallel(
        self,
        steps: list[tuple[str, Callable[[RunInput], RunResult]]],
        input: RunInput,
    ) -> list[RunResult]:
        """Run steps in parallel, each receiving the same input.

        Uses a thread pool to execute all steps concurrently.
        Results are returned in the same order as the input steps.

        Parameters
        ----------
        steps : list[tuple[str, Callable]]
            List of ``(name, step_function)`` pairs.
        input : RunInput
            Shared input for all steps.

        Returns
        -------
        list[RunResult]
            One result per step, ordered to match ``steps``.
        """
        if not steps:
            return []

        results: dict[int, RunResult] = {}

        with ThreadPoolExecutor(max_workers=len(steps)) as executor:
            future_to_idx = {}
            for idx, (name, fn) in enumerate(steps):
                step_input = RunInput(
                    data=dict(input.data),
                    metadata=dict(input.metadata),
                    step_name=name,
                )
                future = executor.submit(self._with_retry, name, fn, step_input)
                future_to_idx[future] = idx

            for future in as_completed(future_to_idx):
                idx = future_to_idx[future]
                try:
                    results[idx] = future.result()
                except Exception as exc:  # noqa: BLE001
                    results[idx] = RunResult(
                        success=False,
                        output={},
                        error=f"parallel execution error: {exc}",
                        step_name=steps[idx][0],
                    )

        return [results[i] for i in range(len(steps))]

    # ── Internal helpers ─────────────────────────────────────────────────

    def _with_timeout(
        self,
        fn: Callable[[RunInput], RunResult],
        input: RunInput,
        timeout_s: float,
    ) -> RunResult:
        """Run a step function with a timeout enforced via thread pool.

        Parameters
        ----------
        fn : Callable
            Step function to execute.
        input : RunInput
            Step input.
        timeout_s : float
            Maximum wall-clock seconds.

        Returns
        -------
        RunResult
            Step result or a timeout error result.
        """
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(fn, input)
            try:
                return future.result(timeout=timeout_s)
            except (TimeoutError, concurrent.futures.TimeoutError):
                return RunResult(
                    success=False,
                    output={},
                    error=f"timeout after {timeout_s}s",
                    step_name=input.step_name,
                )
            except Exception as exc:  # noqa: BLE001
                return RunResult(
                    success=False,
                    output={},
                    error=str(exc),
                    step_name=input.step_name,
                )

    def _with_retry(
        self,
        name: str,
        fn: Callable[[RunInput], RunResult],
        input: RunInput,
    ) -> RunResult:
        """Run a step with timeout, retrying on failure up to max_retries.

        Parameters
        ----------
        name : str
            Step name for logging.
        fn : Callable
            Step function.
        input : RunInput
            Step input.

        Returns
        -------
        RunResult
            Final result after all attempts.
        """
        last_result: RunResult | None = None

        for attempt in range(self._config.max_retries + 1):
            result = self._with_timeout(fn, input, self._config.timeout_s)
            result.step_name = name
            result.retries = attempt

            if result.success:
                return result

            last_result = result
            if attempt < self._config.max_retries:
                logger.warning(
                    "step_retry",
                    step=name,
                    attempt=attempt + 1,
                    max_retries=self._config.max_retries,
                    error=result.error,
                )

        assert last_result is not None  # noqa: S101
        return last_result
