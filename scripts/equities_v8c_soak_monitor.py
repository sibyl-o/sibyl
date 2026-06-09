"""Shadow-soak monitor for Equities v8c — offline walk-forward Rank IC.

Runs periodically via ``deploy/systemd-user/sibyl-equities-v8c-soak.timer``.

Purpose
-------
Compare the v8c shadow candidate against the v7 production model on the
metric equities is *actually* evaluated by: **walk-forward Rank IC**.

Equities alpha is a weekly cross-sectional LambdaRank (relative ranks,
v7 IC≈0.139), consumed by the Festina discipline — NOT a per-poll
directional edge. The previous version of this monitor tried to read
"filled" recommendations tagged ``equities_baseline`` / ``equities_v8c_shadow``
out of the ``RecommendationQueue``; equities never produces such recs
(the live queue is ``{festina, put_write}`` × ``{approved, rejected,
expired}``), so n_fills was structurally 0 for every row and the soak
produced no signal. A continuous directional paper-daemon over tickers
likewise only ever emits ``no_edge`` (the v8c daemon logged trade_count=0
for its whole life) — see E1-OP-2.

This rewrite computes IC the same way :class:`EquityTournament` scores
every equity challenger: :func:`sibyl.research.tournament.score_round_for_challenger`
replays a model dir over a historical ``as_of`` date against realized
forward returns and returns the Spearman rank IC. We score both the v7
and v8c model dirs (resolved from ``models/registry.json``) over a set of
trailing month-end as_of dates and write one row per (as_of, variant) to:

    data/validation/equities_v8c_soak.parquet

Schema: ``as_of, variant, n_dates, n_names, rank_ic, metric`` plus, on
the v8c rows, ``ic_v7`` / ``ic_delta`` / ``rank_ic_ratio`` so the canary
decision can gate on the IC ratio directly.

Metric provenance (E1-OP-5b residual)
-------------------------------------
``metric`` records which IC definition produced a row. PR #567 switched
``score_round_for_challenger`` to the **adjusted** rank_ic (sector-median-
neutralized / vol-adjusted / percentile-rank — the trainer's metric, v7
≈ 0.139); rows written before 2026-06-01 hold the legacy **raw**-return
Spearman (v7 ≈ 0.02) and have no ``metric`` value. The two scales must
never be averaged together, so every aggregation here and in the canary
filters to ``metric == "adjusted"``. Legacy rows are kept as history but
excluded from decisions; the first post-#567 monitor run re-tags the whole
trailing window because rows are overwritten per (as_of, variant).

Early-stop gate
---------------
If v8c's Rank IC drops below the floor for two consecutive scored dates,
append a ``RECOMMENDED_DEMOTE`` line to
``data/validation/equities_v8c_decisions.jsonl`` and fire a webhook.

Scope
-----
This pipeline (monitor → soak parquet → ``equities_v8c_canary_decision.py``)
feeds the v8c canary PROMOTE/DEMOTE call only (GA criterion C12). It is
**independent of the autonomous flywheel**, whose validator outcomes come
from the settlement-driven ``ValidatorOutcomeRecorder`` /
``validator_outcome_ledger.py`` and never read this parquet.

Idempotency
-----------
Re-running overwrites any existing (as_of, variant) row, so timer retries
are safe. The decision file is append-only with same-day dedup.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import typer

if TYPE_CHECKING:
    import pandas as pd  # pragma: no cover — typing only

logger = logging.getLogger("equities_v8c_soak_monitor")

app = typer.Typer(help="Equities v8c shadow-soak walk-forward IC monitor.")


# --------------------------------------------------------------------- paths

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT_PARQUET = REPO_ROOT / "data" / "validation" / "equities_v8c_soak.parquet"
DEFAULT_DECISIONS_JSONL = REPO_ROOT / "data" / "validation" / "equities_v8c_decisions.jsonl"
DEFAULT_REGISTRY = REPO_ROOT / "models" / "registry.json"
DEFAULT_DATA_DIR = REPO_ROOT / "data" / "equities"

V7_VARIANT = "equities_baseline"
V8C_VARIANT = "equities_v8c_shadow"

# Walk-forward horizon for the IC replay (matches the equities production
# horizon / tournament default).
DEFAULT_HORIZON_DAYS = 252
# How many trailing month-end as_of dates to score per run.
DEFAULT_N_DATES = 3

# Early-stop gate
EARLY_STOP_IC_FLOOR = 0.08
EARLY_STOP_CONSECUTIVE = 2


# A scorer takes (challenger_name, model_dir, as_of, horizon_days, data_dir)
# and returns an object with ``.ic`` (float | None) and ``.n_observations``.
ScoreFn = Callable[..., Any]


# --------------------------------------------------------------- date helpers


def trailing_month_end_dates(*, now: datetime, n: int) -> list[date]:
    """Return the last ``n`` month-end dates strictly before ``now``.

    Uses the last calendar day of each prior month, newest first reversed
    to oldest-first so the parquet appends in chronological order. The
    horizon-end forward price must already exist, so we only emit dates
    whose 252d horizon has elapsed — i.e. month-ends at least
    ``DEFAULT_HORIZON_DAYS`` in the past. This keeps the IC honest (no
    look-ahead, no truncated forward window).
    """
    import pandas as pd

    cutoff = pd.Timestamp(now).normalize() - pd.Timedelta(days=DEFAULT_HORIZON_DAYS)
    # Month-end offsets walking backwards from the cutoff.
    ends = pd.date_range(end=cutoff, periods=n, freq="ME")
    return [d.date() for d in ends]


# --------------------------------------------------------------- IC scoring


# The IC definition every soak row is computed with (E1-OP-5b). Passed
# explicitly to score_round_for_challenger — relying on its default
# already bit once when #567 changed it under this script.
SOAK_METRIC = "adjusted"


@dataclass
class VariantIC:
    """One walk-forward IC reading for a variant at an as_of date."""

    variant: str
    as_of: date
    rank_ic: float
    n_names: int
    metric: str = SOAK_METRIC

    def to_row(self) -> dict[str, Any]:
        return {
            "as_of": self.as_of.isoformat(),
            "variant": self.variant,
            "n_names": self.n_names,
            "rank_ic": self.rank_ic,
            "metric": self.metric,
        }


def _default_score_fn() -> ScoreFn:
    """Resolve the canonical equities walk-forward IC scorer lazily.

    Imported lazily so unit tests can inject a stub without pulling the
    full equities backtest stack (pandas/lightgbm/data dirs).
    """
    from sibyl.research.tournament import score_round_for_challenger

    fn: ScoreFn = score_round_for_challenger
    return fn


def _resolve_model_dir(registry_path: Path, model_id: str) -> str:
    """Look up a model_id's artifact path in the registry."""
    registry = json.loads(registry_path.read_text())
    entry = registry.get(model_id)
    if not isinstance(entry, dict) or not entry.get("path"):
        raise KeyError(f"model {model_id!r} not found (or missing 'path') in {registry_path}")
    return str(entry["path"])


def score_variant(
    *,
    variant: str,
    model_dir: str,
    as_of: date,
    score_fn: ScoreFn,
    horizon_days: int = DEFAULT_HORIZON_DAYS,
    data_dir: str = str(DEFAULT_DATA_DIR),
) -> VariantIC:
    """Compute one walk-forward Rank IC for ``model_dir`` at ``as_of``.

    Delegates to ``score_round_for_challenger`` (the same scorer
    EquityTournament uses). A None IC (too few names with PIT data) maps
    to 0.0 so the parquet/early-stop math stays numeric.
    """
    result = score_fn(
        challenger_name=variant,
        model_dir=model_dir,
        as_of=as_of.isoformat(),
        horizon_days=horizon_days,
        data_dir=data_dir,
        target_metric=SOAK_METRIC,
    )
    ic = getattr(result, "ic", None)
    n_names = int(getattr(result, "n_observations", 0) or 0)
    return VariantIC(
        variant=variant,
        as_of=as_of,
        rank_ic=float(ic) if ic is not None else 0.0,
        n_names=n_names,
        metric=SOAK_METRIC,
    )


# ------------------------------------------------------------- parquet write

_COLUMNS = [
    "as_of",
    "variant",
    "n_names",
    "rank_ic",
    "metric",
    "ic_v7",
    "ic_delta",
    "rank_ic_ratio",
]


def _read_existing_rows(parquet_path: Path) -> pd.DataFrame:
    import pandas as pd

    if not parquet_path.exists():
        return pd.DataFrame(columns=_COLUMNS)
    return pd.read_parquet(parquet_path)


def append_rows_idempotent(parquet_path: Path, rows: list[dict[str, Any]]) -> None:
    """Append rows, overwriting any existing (as_of, variant) tuple."""
    import pandas as pd

    parquet_path.parent.mkdir(parents=True, exist_ok=True)
    existing = _read_existing_rows(parquet_path)
    new_df = pd.DataFrame(rows)
    if existing.empty:
        combined = new_df
    else:
        keys = {(r["as_of"], r["variant"]) for r in rows}
        mask = existing.apply(lambda r: (r["as_of"], r["variant"]) in keys, axis=1)
        combined = pd.concat([existing[~mask], new_df], ignore_index=True)
    tmp = parquet_path.with_suffix(parquet_path.suffix + ".tmp")
    combined.to_parquet(tmp, index=False)
    os.replace(tmp, parquet_path)


# ----------------------------------------------------------- early-stop gate


def _v8c_ic_series(parquet_path: Path) -> list[tuple[str, float]]:
    """Return ``[(as_of, rank_ic)]`` for v8c rows, ordered by date.

    Adjusted-metric rows only (E1-OP-5b): legacy raw-scale rows (written
    pre-#567, no ``metric`` column/value) sit ~7x lower and would trip
    the early-stop floor spuriously if mixed in. With no adjusted rows
    yet, the early-stop gate reports "insufficient history" — fail-safe.
    """
    import pandas as pd

    if not parquet_path.exists():
        return []
    df = pd.read_parquet(parquet_path)
    df = df[df["variant"] == V8C_VARIANT]
    if df.empty or "metric" not in df.columns:
        return []
    df = df[df["metric"] == SOAK_METRIC]
    if df.empty:
        return []
    df = df.sort_values("as_of")
    return list(zip(df["as_of"].tolist(), df["rank_ic"].tolist(), strict=False))


def check_early_stop(
    parquet_path: Path,
    *,
    ic_floor: float = EARLY_STOP_IC_FLOOR,
    consecutive: int = EARLY_STOP_CONSECUTIVE,
) -> tuple[bool, str]:
    """Trip if v8c Rank IC has been below ``ic_floor`` for the last
    ``consecutive`` scored as_of dates."""
    ts = _v8c_ic_series(parquet_path)
    if len(ts) < consecutive:
        return False, "insufficient history"
    tail = ts[-consecutive:]
    offenders = [(d, ic) for d, ic in tail if ic < ic_floor]
    if len(offenders) >= consecutive:
        reason = f"v8c Rank IC below {ic_floor} for {consecutive} consecutive dates: " + ", ".join(
            f"{d}={ic:.4f}" for d, ic in offenders
        )
        return True, reason
    return False, "v8c still within IC floor"


def _already_recommended_today(decisions_path: Path, today: date) -> bool:
    if not decisions_path.exists():
        return False
    try:
        with decisions_path.open("r", encoding="utf-8") as fh:
            for line in fh:
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if rec.get("as_of", "").startswith(today.isoformat()) and (
                    rec.get("decision") == "RECOMMENDED_DEMOTE"
                ):
                    return True
    except OSError:
        return False
    return False


def _write_demote_decision(decisions_path: Path, *, today: date, reason: str) -> None:
    decisions_path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "as_of": today.isoformat(),
        "ts": datetime.now(UTC).isoformat(),
        "variant": V8C_VARIANT,
        "decision": "RECOMMENDED_DEMOTE",
        "reason": reason,
        "source": "equities_v8c_soak_monitor",
    }
    with decisions_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, sort_keys=True) + "\n")
        fh.flush()
        os.fsync(fh.fileno())


def _fire_webhook(reason: str) -> None:
    try:
        from sibyl.monitoring.webhooks import WebhookNotifier

        WebhookNotifier.from_env().notify_sync(
            "model_degradation",
            f"Equities v8c soak: RECOMMENDED_DEMOTE — {reason}",
            {"variant": V8C_VARIANT, "floor": EARLY_STOP_IC_FLOOR},
        )
    except Exception as exc:  # noqa: BLE001 — best-effort alerting
        logger.warning("Webhook dispatch failed: %s", exc)


# -------------------------------------------------------------- main routine


def run(
    *,
    now: datetime | None = None,
    parquet_path: Path = DEFAULT_OUT_PARQUET,
    decisions_path: Path = DEFAULT_DECISIONS_JSONL,
    registry_path: Path = DEFAULT_REGISTRY,
    data_dir: str = str(DEFAULT_DATA_DIR),
    n_dates: int = DEFAULT_N_DATES,
    horizon_days: int = DEFAULT_HORIZON_DAYS,
    score_fn: ScoreFn | None = None,
    v7_model_id: str = "equities_v7",
    v8c_model_id: str = "equities_v8c",
    fire_webhook: bool = True,
) -> dict[str, Any]:
    """Score v7 + v8c walk-forward IC over trailing month-end dates."""
    now = now or datetime.now(UTC)
    today = now.date()
    score_fn = score_fn or _default_score_fn()

    v7_dir = _resolve_model_dir(registry_path, v7_model_id)
    v8c_dir = _resolve_model_dir(registry_path, v8c_model_id)
    as_of_dates = trailing_month_end_dates(now=now, n=n_dates)

    out_rows: list[dict[str, Any]] = []
    per_date: list[dict[str, Any]] = []
    for as_of in as_of_dates:
        v7 = score_variant(
            variant=V7_VARIANT,
            model_dir=v7_dir,
            as_of=as_of,
            score_fn=score_fn,
            horizon_days=horizon_days,
            data_dir=data_dir,
        )
        v8c = score_variant(
            variant=V8C_VARIANT,
            model_dir=v8c_dir,
            as_of=as_of,
            score_fn=score_fn,
            horizon_days=horizon_days,
            data_dir=data_dir,
        )
        ic_delta = v8c.rank_ic - v7.rank_ic
        ratio = (v8c.rank_ic / v7.rank_ic) if v7.rank_ic not in (0.0, -0.0) else 0.0

        v7_row = v7.to_row()
        v7_row.update({"ic_v7": v7.rank_ic, "ic_delta": 0.0, "rank_ic_ratio": 1.0})
        v8c_row = v8c.to_row()
        v8c_row.update({"ic_v7": v7.rank_ic, "ic_delta": ic_delta, "rank_ic_ratio": ratio})
        out_rows.extend([v7_row, v8c_row])
        per_date.append(
            {
                "as_of": as_of.isoformat(),
                "ic_v7": v7.rank_ic,
                "ic_v8c": v8c.rank_ic,
                "ic_delta": ic_delta,
                "rank_ic_ratio": ratio,
                "n_names_v7": v7.n_names,
                "n_names_v8c": v8c.n_names,
            }
        )

    append_rows_idempotent(parquet_path, out_rows)

    tripped, reason = check_early_stop(parquet_path)
    demote_written = False
    if tripped and not _already_recommended_today(decisions_path, today):
        _write_demote_decision(decisions_path, today=today, reason=reason)
        demote_written = True
        if fire_webhook:
            _fire_webhook(reason)

    return {
        "as_of": today.isoformat(),
        "rows_written": len(out_rows),
        "n_dates": len(as_of_dates),
        "per_date": per_date,
        "early_stop_tripped": tripped,
        "early_stop_reason": reason,
        "demote_recommended": demote_written,
    }


# ------------------------------------------------------------------- CLI


@app.command("run")
def cli_run(
    parquet: Path = typer.Option(DEFAULT_OUT_PARQUET, "--parquet"),
    decisions: Path = typer.Option(DEFAULT_DECISIONS_JSONL, "--decisions"),
    registry: Path = typer.Option(DEFAULT_REGISTRY, "--registry"),
    data_dir: str = typer.Option(str(DEFAULT_DATA_DIR), "--data-dir"),
    n_dates: int = typer.Option(DEFAULT_N_DATES, "--n-dates", help="Trailing month-ends to score."),
    no_webhook: bool = typer.Option(False, "--no-webhook"),
) -> None:
    """Run one walk-forward IC soak tick."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    summary = run(
        parquet_path=parquet,
        decisions_path=decisions,
        registry_path=registry,
        data_dir=data_dir,
        n_dates=n_dates,
        fire_webhook=not no_webhook,
    )
    typer.echo(json.dumps(summary, indent=2, sort_keys=True))


@app.command("status")
def cli_status(
    parquet: Path = typer.Option(DEFAULT_OUT_PARQUET, "--parquet"),
) -> None:
    """Print the latest soak rows (one per variant)."""
    import pandas as pd

    if not parquet.exists():
        typer.echo(f"No soak data at {parquet}")
        raise typer.Exit(0)
    df = pd.read_parquet(parquet)
    if df.empty:
        typer.echo("Soak parquet is empty")
        raise typer.Exit(0)
    latest = df.sort_values("as_of").groupby("variant").tail(1)
    typer.echo(latest.to_string(index=False))


if __name__ == "__main__":  # pragma: no cover
    app()
