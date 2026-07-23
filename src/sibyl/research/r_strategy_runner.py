"""Run R-authored continuous-PnL strategies → ``StrategyTournament`` rounds.

This is the adapter that lets R stop being a fit-sidecar and become a
self-improving strategy *entrant* in the autonomous flywheel. An R strategy is an
``Rscript`` conforming to ``r_strategies/CONTRACT.md``: invoked with
``--as-of``/``--data-dir``/``--out``, it runs a point-in-time walk-forward
backtest on the cached price panel and writes a daily fractional-return series as
JSONL (``{"date": ..., "return": ...}`` per line) — the exact shape
:func:`~sibyl.research.strategy_tournament._load_returns` reads.

The harness invokes the script, **surfaces failure LOUDLY**, and scores the
result as a tournament round. The loudness is the point: the recurring R failure
mode (audit 2026-06-20) is a *silent* degradation — a missing package or a script
error that falls back to an empty/degenerate series, which the PSR scorer cannot
distinguish from a real no-edge strategy and which could let a hollow entrant
masquerade as the incumbent. Here a non-zero exit, a missing-package error, or an
empty series returns an explicit ``ok=False`` result with the captured stderr, so
the failure is visible in logs and the round is *skipped*, never scored as 0.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from sibyl.research.strategy_tournament import (
    RoundResult,
    _load_returns,
    score_round_for_strategy_pnl,
)

logger = logging.getLogger(__name__)

DEFAULT_RSCRIPT = "Rscript"
DEFAULT_DATA_DIR = "data/equities/prices"
# Per-strategy subprocess cap (each strategy runs in its own Rscript, so this is
# NOT a shared budget). Wave-1's heaviest sleeves refit specialist models over the
# full ~455-name panel — copula_pairs ~185s (mclapply-parallel, fits its top-75
# candidate pairs then disjoint-selects the survivors), pca_residual_reversal
# ~141s, rmt_denoised_minvar ~99s on gmk. 900s = ~5x headroom over the slowest,
# so a legit heavy refit on a contended box isn't killed, while a genuinely hung
# strategy still gets reaped. The embarrassingly-parallel sleeves fan out over
# `rstrat_cores()` (all cores by default; SIBYL_RSTRAT_CORES caps it).
DEFAULT_TIMEOUT_S = 900
# Minimum daily returns before a series is scoreable (matches the tournament's
# own PSR guard — fewer than this is "no signal", not "no edge").
MIN_SCOREABLE_RETURNS = 2


@dataclass(frozen=True)
class RStrategyResult:
    """Outcome of one R-strategy invocation."""

    name: str
    returns_path: str
    n_returns: int
    ok: bool
    error: str | None = None
    weights_path: str | None = None
    n_weights: int = 0


def _stderr_tail(stderr: str, max_lines: int = 12) -> str:
    lines = [ln for ln in stderr.splitlines() if ln.strip()]
    return "\n".join(lines[-max_lines:])


def load_weights(path: str | None) -> list[tuple[str, dict[str, float]]]:
    """(date, {ticker: weight}) rows from a contract-v2 weights JSONL,
    ascending. Missing/unreadable/malformed → [] — same fail-soft convention
    as _load_returns (a broken weights file must not fail the RETURNS round;
    it only makes the sleeve promotion-ineligible this run)."""
    if not path:
        return []
    p = Path(path)
    if not p.exists():
        return []
    out: list[tuple[str, dict[str, float]]] = []
    try:
        for line in p.read_text().splitlines():
            line = line.strip()
            if not line:
                continue
            row = json.loads(line)
            w = row.get("weights")
            if not isinstance(w, dict):
                return []
            out.append((str(row["date"]), {str(k): float(v) for k, v in w.items()}))
    except (json.JSONDecodeError, OSError, ValueError, TypeError, KeyError):
        return []
    return sorted(out, key=lambda t: t[0])


def run_r_strategy(
    script_path: str,
    as_of: str,
    out_path: str,
    *,
    data_dir: str = DEFAULT_DATA_DIR,
    rscript: str = DEFAULT_RSCRIPT,
    timeout_s: int = DEFAULT_TIMEOUT_S,
    extra_args: tuple[str, ...] = (),
    weights_out: str | None = None,
) -> RStrategyResult:
    """Invoke an R strategy script and load its emitted return series.

    Returns an :class:`RStrategyResult`. ``ok=False`` (with ``error`` populated
    and logged at WARNING) for: a missing ``Rscript`` binary, a non-zero exit, a
    timeout, or a missing R package — never a silent empty success. ``ok=True``
    with ``n_returns`` otherwise (which may legitimately be 0 if the strategy had
    no signal in-window; that is distinct from a *failure*).
    """
    name = os.path.basename(script_path)
    if shutil.which(rscript) is None and not os.path.exists(rscript):
        msg = f"Rscript binary {rscript!r} not found on PATH"
        logger.warning("run_r_strategy[%s]: %s", name, msg)
        return RStrategyResult(name=name, returns_path=out_path, n_returns=0, ok=False, error=msg)

    cmd = [
        rscript,
        script_path,
        "--as-of",
        as_of,
        "--data-dir",
        data_dir,
        "--out",
        out_path,
    ]
    if weights_out is not None:
        cmd += ["--weights-out", weights_out]
    cmd += list(extra_args)
    # Match the gmk/CI worker convention: disable the renv autoloader so the
    # shared user library is used deterministically (the renv lib is gitignored
    # and absent in those contexts).
    env = {**os.environ, "RENV_CONFIG_AUTOLOADER_ENABLED": "FALSE"}

    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout_s, env=env, check=False
        )
    except subprocess.TimeoutExpired:
        msg = f"timed out after {timeout_s}s"
        logger.warning("run_r_strategy[%s]: %s", name, msg)
        return RStrategyResult(name=name, returns_path=out_path, n_returns=0, ok=False, error=msg)

    if proc.returncode != 0:
        tail = _stderr_tail(proc.stderr)
        # The single most common — and most dangerous — failure: an uninstalled
        # specialist package. Call it out explicitly so it is never mistaken for
        # a no-edge result.
        if "there is no package called" in proc.stderr:
            msg = f"missing R package — install it on this host:\n{tail}"
        else:
            msg = f"exited {proc.returncode}:\n{tail}"
        logger.warning("run_r_strategy[%s]: %s", name, msg)
        return RStrategyResult(name=name, returns_path=out_path, n_returns=0, ok=False, error=msg)

    returns = _load_returns(out_path)
    n_weights = len(load_weights(weights_out)) if weights_out is not None else 0
    return RStrategyResult(
        name=name,
        returns_path=out_path,
        n_returns=len(returns),
        ok=True,
        error=None,
        weights_path=weights_out,
        n_weights=n_weights,
    )


def score_r_strategy(
    script_path: str,
    *,
    challenger_name: str,
    as_of: str,
    out_path: str,
    domain: str = "rstrat",
    data_dir: str = DEFAULT_DATA_DIR,
    rscript: str = DEFAULT_RSCRIPT,
    timeout_s: int = DEFAULT_TIMEOUT_S,
    n_trials: int = 1,
    cohort_label: str = "",
    extra_args: tuple[str, ...] = (),
    weights_out: str | None = None,
) -> RoundResult | None:
    """Run an R strategy and score it as one continuous-PnL tournament round.

    Returns ``None`` (and logs) when the run failed or produced fewer than
    :data:`MIN_SCOREABLE_RETURNS` returns — so a failed/degenerate strategy is
    *omitted* from the leaderboard, not recorded as a zero-PSR round. Otherwise
    returns the :class:`~sibyl.research.strategy_tournament.RoundResult` (``ic`` =
    PSR), ready to feed into the tournament's round/leaderboard machinery.
    """
    result = run_r_strategy(
        script_path,
        as_of,
        out_path,
        data_dir=data_dir,
        rscript=rscript,
        timeout_s=timeout_s,
        extra_args=extra_args,
        weights_out=weights_out,
    )
    if not result.ok:
        logger.warning("score_r_strategy[%s]: run failed — round skipped", challenger_name)
        return None
    if result.n_returns < MIN_SCOREABLE_RETURNS:
        logger.info(
            "score_r_strategy[%s]: only %d returns (< %d) — round skipped",
            challenger_name,
            result.n_returns,
            MIN_SCOREABLE_RETURNS,
        )
        return None
    return score_round_for_strategy_pnl(
        challenger_name=challenger_name,
        as_of=as_of,
        domain=domain,
        returns_path=out_path,
        n_trials=n_trials,
        cohort_label=cohort_label,
    )
