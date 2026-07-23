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
from dataclasses import dataclass, replace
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


def _load_dated_returns(path: str | None) -> list[tuple[str, float]]:
    """(date, return) rows — the date-keeping twin of _load_returns (which
    stays untouched for its other callers). Same fail-soft → []."""
    if not path:
        return []
    p = Path(path)
    if not p.exists():
        return []
    out: list[tuple[str, float]] = []
    try:
        for line in p.read_text().splitlines():
            line = line.strip()
            if not line:
                continue
            row = json.loads(line)
            val = row.get("return", row.get("daily_return"))
            if val is not None:
                out.append((str(row.get("date", "")), float(val)))
    except (json.JSONDecodeError, OSError, ValueError, TypeError):
        return []
    return out


def apply_cost_model(
    returns: list[tuple[str, float]],
    weights: list[tuple[str, dict[str, float]]],
    *,
    cost_bps: float,
    assumed_daily_turnover: float,
) -> list[float]:
    """Net a GROSS dated return series by the pre-registered cost model
    (spec 2026-07-23 §3.5). With weights: every weight date's turnover
    (0.5·Σ|Δw|; entry turnover 0.5·Σ|w_0| on the first) is charged on the
    FIRST return row strictly after it. A return row that follows SEVERAL
    weight dates (halt-gap-dropped days) accumulates ALL of them — panel
    finding 2026-07-23: a charge-only-the-latest walker silently stranded
    the intermediate turnovers (cost evasion for churny sleeves). Trailing
    weight dates with no later return row are uncharged by design (w[t]
    pays on the interval it opens; an unrealized interval has no return to
    net). Without weights: flat assumed-turnover drag every day.
    cost_bps=0 → identity."""
    if cost_bps <= 0:
        return [r for _, r in returns]
    if not weights:
        drag = assumed_daily_turnover * cost_bps / 1e4
        return [r - drag for _, r in returns]
    turnover_by_date: dict[str, float] = {}
    prev: dict[str, float] = {}
    for d, w in weights:
        keys = set(prev) | set(w)
        step = 0.5 * sum(abs(w.get(k, 0.0) - prev.get(k, 0.0)) for k in keys)
        # Duplicate weight dates ACCUMULATE — a buggy sleeve emitting two
        # books for one date must not silently lose the first hop's cost.
        turnover_by_date[d] = turnover_by_date.get(d, 0.0) + step
        prev = w
    wdates = sorted(turnover_by_date)
    net: list[float] = []
    wi = -1  # highest weight-date index already charged
    for d, r in returns:
        turned = 0.0
        while wi + 1 < len(wdates) and wdates[wi + 1] < d:
            wi += 1
            turned += turnover_by_date[wdates[wi]]  # each date charged exactly once
        net.append(r - turned * cost_bps / 1e4)
    return net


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
    extra_env: dict[str, str] | None = None,
) -> RStrategyResult:
    """Invoke an R strategy script and load its emitted return series.

    Returns an :class:`RStrategyResult`. ``ok=False`` (with ``error`` populated
    and logged at WARNING) for: a missing ``Rscript`` binary, a non-zero exit, a
    timeout, or a missing R package — never a silent empty success. ``ok=True``
    with ``n_returns`` otherwise (which may legitimately be 0 if the strategy had
    no signal in-window; that is distinct from a *failure*).

    ``extra_env`` (default None) is merged LAST over the base subprocess env —
    the parallel runner uses it to pin the R-side ``SIBYL_RSTRAT_CORES`` and the
    BLAS ``*_NUM_THREADS`` counts per worker so W concurrent sleeves don't
    oversubscribe the box (and BLAS FP reduction order stays stable).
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
    # and absent in those contexts). ``extra_env`` (per-worker thread pins) is
    # merged LAST so it wins over any inherited value.
    env = {**os.environ, "RENV_CONFIG_AUTOLOADER_ENABLED": "FALSE", **(extra_env or {})}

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
    cost_bps: float = 0.0,
    assumed_daily_turnover: float = 0.0,
    extra_env: dict[str, str] | None = None,
) -> RoundResult | None:
    """Run an R strategy and score it as one continuous-PnL tournament round.

    Returns ``None`` (and logs) when the run failed or produced fewer than
    :data:`MIN_SCOREABLE_RETURNS` returns — so a failed/degenerate strategy is
    *omitted* from the leaderboard, not recorded as a zero-PSR round. Otherwise
    returns the :class:`~sibyl.research.strategy_tournament.RoundResult` (``ic`` =
    PSR), ready to feed into the tournament's round/leaderboard machinery.

    ``cost_bps``/``assumed_daily_turnover`` (default 0.0/0.0 — today's gross
    behavior, bit-identical) apply the pre-registered net-of-cost model
    (:func:`apply_cost_model`) to an in-memory copy of the return series before
    scoring. The on-disk JSONL at ``out_path`` stays GROSS either way —
    snapshots and the meta-layer consume gross and apply their own declared
    costs; only the round fed to the tournament here is net.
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
        extra_env=extra_env,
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
    if cost_bps > 0:
        dated = _load_dated_returns(out_path)
        w = load_weights(result.weights_path)
        rets = apply_cost_model(
            dated, w, cost_bps=cost_bps, assumed_daily_turnover=assumed_daily_turnover
        )
        rr = score_round_for_strategy_pnl(
            challenger_name=challenger_name,
            as_of=as_of,
            domain=domain,
            returns=rets,
            n_trials=n_trials,
            cohort_label=cohort_label,
        )
        return replace(rr, notes=rr.notes + f" net_of_cost(cost_bps={cost_bps:g})")
    return score_round_for_strategy_pnl(
        challenger_name=challenger_name,
        as_of=as_of,
        domain=domain,
        returns_path=out_path,
        n_trials=n_trials,
        cohort_label=cohort_label,
    )
