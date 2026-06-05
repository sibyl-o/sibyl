"""Warm R statistical-service client (ADR-008).

Spawns ONE long-lived ``Rscript`` worker (``src/sibyl/domains/_shared/r_worker.R``)
and speaks newline-delimited JSON-RPC over its stdio — symmetric with the OCaml
:class:`sibyl.ocaml.kernel.DxKernel` (ADR-007). Pays R's ~2-3 s ``library()``
startup ONCE instead of per call, so R statistics (EVT tail risk, and later
GARCH / copulas / cointegration / live posteriors) are callable from a warm
session rather than a fire-and-forget subprocess.

Thread-safe (lock-serialized), self-healing (restart-on-crash), and fail-soft:
raises :class:`RWorkerUnavailable` / :class:`RWorkerError` so callers always keep
a pure-Python fallback (the no-runtime-R guarantee — see ADR-008).

Invocation: ``Rscript <worker>`` by default, so the project ``.Rprofile``
activates renv (where ``evd``/``jsonlite`` are pinned + restored on prod). Pass
``vanilla=True`` (or set ``SIBYL_RWORKER_VANILLA=1``) to bypass renv and use the
default user library — useful in a dev checkout where renv isn't restored.
"""

from __future__ import annotations

import json
import os
import select
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Any

__all__ = [
    "RBridge",
    "RWorkerError",
    "RWorkerUnavailable",
    "get_rbridge",
    "rscript_path",
]

_WORKER_REL = Path("src") / "sibyl" / "domains" / "_shared" / "r_worker.R"


class RWorkerError(RuntimeError):
    """The R worker ran but returned an error payload or a transport failure."""


class RWorkerUnavailable(FileNotFoundError):
    """``Rscript`` or the worker script could not be located."""


def _repo_root() -> Path:
    # src/sibyl/ipc/r_bridge.py -> parents[3] == repo root.
    return Path(__file__).resolve().parents[3]


def rscript_path() -> str:
    """Resolve the ``Rscript`` executable (``$SIBYL_RSCRIPT_BIN`` else PATH)."""
    env = os.environ.get("SIBYL_RSCRIPT_BIN")
    if env:
        if not Path(env).exists():
            raise RWorkerUnavailable(f"SIBYL_RSCRIPT_BIN={env} does not exist")
        return env
    found = shutil.which("Rscript")
    if found is None:
        raise RWorkerUnavailable("Rscript not found on PATH (install R)")
    return found


class RBridge:
    """Warm ``Rscript`` worker client. See module docstring."""

    def __init__(
        self,
        *,
        vanilla: bool | None = None,
        restart_limit: int = 3,
    ) -> None:
        self._rscript = rscript_path()  # fail-fast if R is absent
        self._worker = _repo_root() / _WORKER_REL
        if not self._worker.exists():
            raise RWorkerUnavailable(f"R worker not found at {self._worker}")
        if vanilla is None:
            vanilla = os.environ.get("SIBYL_RWORKER_VANILLA", "") not in ("", "0", "false")
        self._vanilla = vanilla
        self._proc: subprocess.Popen[str] | None = None
        self._lock = threading.Lock()
        self._next_id = 0
        self._restart_limit = max(1, restart_limit)
        # Fail-fast latch (#758). A worker that dies/hangs before EVER returning
        # a result has a broken R env (missing startup deps, un-restored renv) —
        # respawning it just pays the R-startup cost again and dies identically.
        # ``_ever_ok`` flips True on the first successful exchange; until then a
        # transport failure latches ``_unavailable`` so the whole process stops
        # re-spawning a dead env (the 3x restart amplification is what blew the
        # 60s test-timeout). A worker that crashes AFTER succeeding is treated as
        # transient and still gets the full restart budget.
        self._ever_ok = False
        self._unavailable = False

    def _cmd(self) -> list[str]:
        args = [self._rscript]
        if self._vanilla:
            args.append("--vanilla")
        args.append(str(self._worker))
        return args

    def _ensure_proc(self) -> subprocess.Popen[str]:
        if self._proc is None or self._proc.poll() is not None:
            self._proc = subprocess.Popen(  # noqa: S603 - trusted in-repo worker, no shell
                self._cmd(),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,  # R package chatter; stdout is the channel
                text=True,
                bufsize=1,
            )
        return self._proc

    def _kill_proc(self) -> None:
        if self._proc is not None:
            try:
                self._proc.kill()
            except OSError:
                pass
            self._proc = None

    def request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float = 30.0,
    ) -> Any:
        """Send one request, return the ``result`` value (or raise RWorkerError)."""
        with self._lock:
            if self._unavailable:
                # Latched dead-on-startup — don't spawn again (fail-fast, #758).
                raise RWorkerError("R worker unavailable (failed to start earlier; not retrying)")
            last_exc: Exception | None = None
            for _ in range(self._restart_limit):
                try:
                    proc = self._ensure_proc()
                    assert proc.stdin is not None and proc.stdout is not None
                    self._next_id += 1
                    rid = self._next_id
                    line = json.dumps({"id": rid, "method": method, "params": params or {}})
                    proc.stdin.write(line + "\n")
                    proc.stdin.flush()
                    ready, _, _ = select.select([proc.stdout], [], [], timeout)
                    if not ready:
                        raise RWorkerError(f"R worker: '{method}' timed out after {timeout}s")
                    # Skip non-JSON preamble. Under renv (the correct mode on
                    # gmk) R prints an activation banner to stdout on the first
                    # request; it contaminated the JSON channel so EVERY t-copula
                    # call failed "R worker unavailable" and Risk Lens fell back to
                    # Gaussian-only. Read past any non-`{` line to the JSON reply.
                    resp = None
                    for _ in range(8):
                        resp_line = proc.stdout.readline()
                        if not resp_line:
                            raise RWorkerError("R worker closed stdout (died — deps missing?)")
                        stripped = resp_line.strip()
                        if stripped.startswith("{"):
                            resp = json.loads(stripped)
                            break
                    if resp is None:
                        raise RWorkerError(
                            f"R worker: no JSON reply for '{method}' (preamble noise)"
                        )
                    if resp.get("error"):
                        # Handler-level error — a real result, not a transport
                        # failure. Surface without restarting the worker.
                        raise RWorkerError(f"{method}: {resp['error']}")
                    self._ever_ok = True
                    return resp.get("result")
                except RWorkerError as exc:
                    if str(exc).startswith(f"{method}:"):
                        raise
                    last_exc = exc
                    self._kill_proc()
                    if not self._ever_ok:
                        self._unavailable = True
                        break
                except (BrokenPipeError, ValueError, json.JSONDecodeError, OSError) as exc:
                    last_exc = exc
                    self._kill_proc()
                    if not self._ever_ok:
                        self._unavailable = True
                        break
            if self._unavailable:
                # First-ever exchange failed → broken R env, latched (#758).
                raise RWorkerError(f"R worker failed to start, marking unavailable: {last_exc}")
            raise RWorkerError(
                f"R worker failed after {self._restart_limit} attempt(s): {last_exc}"
            )

    def ping(self) -> dict[str, Any]:
        result: dict[str, Any] = self.request("ping")
        return result

    def fit_evt(
        self,
        losses: list[float],
        *,
        quantile: float = 0.95,
        threshold_quantile: float = 0.90,
    ) -> dict[str, Any]:
        """Peaks-Over-Threshold GPD tail risk (evd::fpot).

        ``losses`` are positive loss magnitudes. Returns shape/scale/threshold,
        var/cvar, and — unlike ``scipy.stats.genpareto`` — a shape confidence
        interval (``shape_ci_lo``/``shape_ci_hi``).
        """
        result: dict[str, Any] = self.request(
            "fit_evt",
            {"losses": losses, "quantile": quantile, "threshold_quantile": threshold_quantile},
        )
        return result

    def fit_garch(self, returns: list[float]) -> dict[str, Any]:
        """Fit GARCH(1,1) via rugarch (roadmap Thread C).

        ``returns`` are (zero-mean) period returns. Returns the fitted
        ``omega``/``alpha``/``beta`` + ``log_likelihood``/``converged``.
        rugarch's quasi-ML solver is more robust than the hand-rolled
        ``scipy.optimize`` loop in ``trading.garch_vol``; callers keep that
        loop as the fallback when the worker (or rugarch) is absent.
        """
        result: dict[str, Any] = self.request("fit_garch", {"returns": returns})
        return result

    def fit_copula(self, returns_matrix: list[list[float]]) -> dict[str, Any]:
        """Fit a multivariate Student-t copula via the R ``copula`` package
        (roadmap Thread C). ``returns_matrix`` is rows of per-asset returns
        (n_obs × n_assets). Returns the fitted degrees of freedom ``nu`` — the
        tail-heaviness knob ``risk.stress_scenarios`` uses to draw multivariate-t
        scenarios (heavier joint tails than the Gaussian copula). Callers keep
        the Gaussian path as the fallback when the worker (or copula) is absent.
        """
        result: dict[str, Any] = self.request("fit_copula", {"returns_matrix": returns_matrix})
        return result

    def fit_cointegration(self, series1: list[float], series2: list[float]) -> dict[str, Any]:
        """Engle-Granger cointegration test via ``urca`` (roadmap Thread C):
        OLS hedge ratio + an ADF unit-root test on the residuals. Returns
        ``hedge_ratio`` / ``adf_stat`` / ``adf_crit_5pct`` / ``cointegrated``.
        """
        result: dict[str, Any] = self.request(
            "fit_cointegration", {"series1": series1, "series2": series2}
        )
        return result

    def close(self) -> None:
        with self._lock:
            self._kill_proc()

    def __enter__(self) -> RBridge:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


_default_rbridge: RBridge | None = None
_default_rbridge_lock = threading.Lock()
_rbridge_unavailable = False


def get_rbridge() -> RBridge | None:
    """Process-wide :class:`RBridge` singleton, or ``None`` when R is unavailable.

    The fail-soft counterpart to :func:`sibyl.ocaml.kernel.get_kernel` for callers
    that want the warm R worker but must degrade to their NumPy/scipy fallback
    when R/the worker is absent: every R-stats caller (CVaR EVT, GARCH vol, stat-arb
    cointegration) passes ``rbridge=get_rbridge()`` and treats ``None`` as "use the
    fallback". Lazy + thread-safe; remembers an unavailable worker so we don't pay
    the spawn/resolve cost on every call.
    """
    global _default_rbridge, _rbridge_unavailable
    with _default_rbridge_lock:
        if _rbridge_unavailable:
            return None
        if _default_rbridge is None:
            try:
                _default_rbridge = RBridge()
            except RWorkerUnavailable:
                _rbridge_unavailable = True
                return None
        if _default_rbridge._unavailable:
            # A request latched the worker dead-on-startup (#758). Promote it to
            # the process-wide flag so re-fetching callers skip R entirely rather
            # than holding a bridge that only raises.
            _rbridge_unavailable = True
            return None
        return _default_rbridge
