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
mode (audit 2026-06-20) is a *silent* degradation — a missing package, a script
error, or a stale/malformed artifact that could let a hollow entrant masquerade
as the incumbent. Here those cases return an explicit ``ok=False`` result with
the captured error. A freshly created empty series remains a valid no-signal
result, but is skipped by the scorer rather than recorded as a zero score.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path
from uuid import uuid4

from sibyl.research.strategy_tournament import (
    RoundResult,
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


_ISO_DATE_RE = re.compile(r"\A\d{4}-\d{2}-\d{2}\Z")


def _parse_iso_date(value: object, *, field: str) -> date:
    if not isinstance(value, str) or _ISO_DATE_RE.fullmatch(value) is None:
        raise ValueError(f"{field} must be an ISO date in YYYY-MM-DD form")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{field} is not a valid calendar date: {value!r}") from exc


def _jsonl_rows(path: Path) -> list[tuple[int, dict[str, object]]]:
    """Load nonblank JSONL rows without accepting JSON's non-standard NaN values."""

    def reject_constant(value: str) -> None:
        raise ValueError(f"non-standard numeric constant {value}")

    def reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
        row: dict[str, object] = {}
        for key, value in pairs:
            if key in row:
                raise ValueError(f"duplicate object key {key!r}")
            row[key] = value
        return row

    rows: list[tuple[int, dict[str, object]]] = []
    for line_number, raw_line in enumerate(path.read_text().splitlines(), start=1):
        if not raw_line.strip():
            continue
        try:
            row = json.loads(
                raw_line,
                parse_constant=reject_constant,
                object_pairs_hook=reject_duplicate_keys,
            )
        except (json.JSONDecodeError, ValueError) as exc:
            raise ValueError(f"line {line_number} is not valid JSON: {exc}") from exc
        if not isinstance(row, dict):
            raise ValueError(f"line {line_number} must be a JSON object")
        rows.append((line_number, row))
    return rows


def _validate_dated_rows(
    rows: list[tuple[int, dict[str, object]]], *, as_of_date: date
) -> list[tuple[int, dict[str, object], str]]:
    validated: list[tuple[int, dict[str, object], str]] = []
    previous: date | None = None
    for line_number, row in rows:
        if "date" not in row:
            raise ValueError(f"line {line_number} is missing required field 'date'")
        parsed = _parse_iso_date(row["date"], field=f"line {line_number} date")
        if parsed > as_of_date:
            raise ValueError(
                f"line {line_number} date {parsed.isoformat()} is after as_of "
                f"{as_of_date.isoformat()}"
            )
        if previous is not None and parsed <= previous:
            raise ValueError(f"line {line_number} dates must be unique and strictly ascending")
        previous = parsed
        validated.append((line_number, row, parsed.isoformat()))
    return validated


def _validate_returns(path: Path, *, as_of_date: date) -> list[tuple[str, float]]:
    returns: list[tuple[str, float]] = []
    for line_number, row, row_date in _validate_dated_rows(
        _jsonl_rows(path), as_of_date=as_of_date
    ):
        if "return" not in row:
            raise ValueError(f"line {line_number} is missing required field 'return'")
        value = row["return"]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"line {line_number} return must be numeric and non-boolean")
        try:
            numeric = float(value)
        except OverflowError as exc:
            raise ValueError(f"line {line_number} return is outside the supported range") from exc
        if not math.isfinite(numeric):
            raise ValueError(f"line {line_number} return must be finite")
        returns.append((row_date, numeric))
    return returns


def _validate_weights(path: Path, *, as_of_date: date) -> list[tuple[str, dict[str, float]]]:
    weights: list[tuple[str, dict[str, float]]] = []
    for line_number, row, row_date in _validate_dated_rows(
        _jsonl_rows(path), as_of_date=as_of_date
    ):
        if "weights" not in row:
            raise ValueError(f"line {line_number} is missing required field 'weights'")
        raw_weights = row["weights"]
        if not isinstance(raw_weights, dict):
            raise ValueError(f"line {line_number} weights must be a JSON object")
        parsed_weights: dict[str, float] = {}
        for ticker, value in raw_weights.items():
            if not isinstance(ticker, str) or not ticker.strip():
                raise ValueError(f"line {line_number} ticker keys must be nonempty strings")
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(
                    f"line {line_number} weight for {ticker!r} must be numeric and non-boolean"
                )
            try:
                numeric = float(value)
            except OverflowError as exc:
                raise ValueError(
                    f"line {line_number} weight for {ticker!r} is outside the supported range"
                ) from exc
            if not math.isfinite(numeric):
                raise ValueError(f"line {line_number} weight for {ticker!r} must be finite")
            parsed_weights[ticker] = numeric
        weights.append((row_date, parsed_weights))
    return weights


def _new_staging_path(destination: Path) -> Path:
    """Return an initially absent path beside ``destination`` for atomic publish."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    if not destination.parent.is_dir():
        raise OSError(f"destination parent is not a directory: {destination.parent}")
    for _ in range(10):
        candidate = destination.parent / f".{destination.name}.{uuid4().hex}.tmp"
        if not candidate.exists():
            return candidate
    raise OSError(f"could not allocate a unique staging path beside {destination}")


def _publish_artifacts(artifacts: list[tuple[Path, Path]]) -> None:
    """Atomically replace validated artifacts, restoring canonical bytes on failure."""
    originals: dict[Path, bytes | None] = {}
    for _, destination in artifacts:
        originals[destination] = destination.read_bytes() if destination.exists() else None

    try:
        for staging, destination in artifacts:
            os.replace(staging, destination)
    except OSError:
        for _, destination in artifacts:
            original = originals[destination]
            restore: Path | None = None
            try:
                if original is None:
                    destination.unlink(missing_ok=True)
                else:
                    restore = _new_staging_path(destination)
                    restore.write_bytes(original)
                    os.replace(restore, destination)
            except OSError:
                logger.exception(
                    "could not restore canonical artifact %s after publish failure", destination
                )
            finally:
                if restore is not None:
                    try:
                        restore.unlink(missing_ok=True)
                    except OSError:
                        logger.warning("could not remove restore staging file %s", restore)
        raise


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
    cost_bps, assumed_daily_turnover = _validate_legacy_cost_inputs(
        cost_bps, assumed_daily_turnover
    )
    if cost_bps == 0:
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


def _validate_legacy_cost_inputs(
    cost_bps: object, assumed_daily_turnover: object
) -> tuple[float, float]:
    """Validate exploratory legacy drag assumptions on every code path."""

    values: list[float] = []
    for label, raw, upper in (
        ("cost_bps", cost_bps, 10000.0),
        ("assumed_daily_turnover", assumed_daily_turnover, 100.0),
    ):
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            raise ValueError(f"{label} must be numeric and non-boolean")
        value = float(raw)
        if not math.isfinite(value) or value < 0 or value > upper:
            raise ValueError(f"{label} must be finite and between 0 and {upper:g}")
        values.append(value)
    return values[0], values[1]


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

    def failure(message: str) -> RStrategyResult:
        logger.warning("run_r_strategy[%s]: %s", name, message)
        return RStrategyResult(
            name=name, returns_path=out_path, n_returns=0, ok=False, error=message
        )

    try:
        as_of_date = _parse_iso_date(as_of, field="as_of")
    except ValueError as exc:
        return failure(f"invalid as_of: {exc}")

    if shutil.which(rscript) is None and not os.path.exists(rscript):
        msg = f"Rscript binary {rscript!r} not found on PATH"
        return failure(msg)

    returns_destination = Path(out_path)
    weights_destination = Path(weights_out) if weights_out is not None else None
    if weights_destination is not None:
        try:
            destinations_alias = returns_destination.resolve() == weights_destination.resolve()
        except (OSError, RuntimeError) as exc:
            return failure(f"could not resolve output destinations: {exc}")
        if destinations_alias:
            return failure("returns and weights destinations must be different files")

    staging_paths: list[Path] = []
    try:
        try:
            returns_staging = _new_staging_path(returns_destination)
            staging_paths.append(returns_staging)
            weights_staging = (
                _new_staging_path(weights_destination) if weights_destination is not None else None
            )
            if weights_staging is not None:
                staging_paths.append(weights_staging)
        except OSError as exc:
            return failure(f"could not prepare output staging: {exc}")

        cmd = [
            rscript,
            script_path,
            "--as-of",
            as_of,
            "--data-dir",
            data_dir,
            "--out",
            str(returns_staging),
        ]
        if weights_staging is not None:
            cmd += ["--weights-out", str(weights_staging)]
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
            return failure(f"timed out after {timeout_s}s")
        except OSError as exc:
            return failure(f"failed to start Rscript: {exc}")

        if proc.returncode != 0:
            tail = _stderr_tail(proc.stderr)
            # The single most common — and most dangerous — failure: an uninstalled
            # specialist package. Call it out explicitly so it is never mistaken for
            # a no-edge result.
            if "there is no package called" in proc.stderr:
                msg = f"missing R package — install it on this host:\n{tail}"
            else:
                msg = f"exited {proc.returncode}:\n{tail}"
            return failure(msg)

        if not returns_staging.is_file():
            return failure("Rscript exited 0 but did not create a fresh returns artifact")
        if weights_staging is not None and not weights_staging.is_file():
            return failure("Rscript exited 0 but did not create a fresh requested weights artifact")

        try:
            returns = _validate_returns(returns_staging, as_of_date=as_of_date)
        except (OSError, ValueError) as exc:
            return failure(f"invalid returns artifact: {exc}")

        weights: list[tuple[str, dict[str, float]]] = []
        if weights_staging is not None:
            try:
                weights = _validate_weights(weights_staging, as_of_date=as_of_date)
            except (OSError, ValueError) as exc:
                return failure(f"invalid weights artifact: {exc}")

        artifacts = [(returns_staging, returns_destination)]
        if weights_staging is not None and weights_destination is not None:
            artifacts.append((weights_staging, weights_destination))
        try:
            _publish_artifacts(artifacts)
        except OSError as exc:
            return failure(f"could not publish validated artifacts: {exc}")

        return RStrategyResult(
            name=name,
            returns_path=out_path,
            n_returns=len(returns),
            ok=True,
            error=None,
            weights_path=weights_out,
            n_weights=len(weights),
        )
    finally:
        for staging in staging_paths:
            try:
                staging.unlink(missing_ok=True)
            except OSError:
                logger.warning(
                    "run_r_strategy[%s]: could not remove staging file %s", name, staging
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
    cost_bps, assumed_daily_turnover = _validate_legacy_cost_inputs(
        cost_bps, assumed_daily_turnover
    )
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
        return replace(
            rr,
            notes=(
                rr.notes
                + f" net_of_cost(cost_bps={cost_bps:g})"
                + " exploratory_legacy(non_promotable)"
            ),
        )
    rr = score_round_for_strategy_pnl(
        challenger_name=challenger_name,
        as_of=as_of,
        domain=domain,
        returns_path=out_path,
        n_trials=n_trials,
        cohort_label=cohort_label,
    )
    return replace(rr, notes=rr.notes + " exploratory_legacy(non_promotable)")
