"""Daily monitor for the Equities v8c shadow soak (2026-04-23 → 2026-05-21).

Runs once per day via ``deploy/systemd/sibyl-equities-v8c-soak.timer``.

Purpose
-------
The round-2 tournament system writes per-variant paper-trading state to:

    data/tournament/equities_baseline/     (v7 — current production)
    data/tournament/equities_v8c_shadow/   (v8c — shadow candidate)

Each variant also tags its fills in the ``RecommendationQueue`` via
``strategy=<variant-name>``.  This script turns those fills into a daily
rolling attribution row for v7 and v8c side-by-side:

    rank_ic_7d, rank_ic_14d, sharpe_7d, sharpe_14d, hit_rate_7d, hit_rate_14d

and appends one row per day (per variant) to
``data/validation/equities_v8c_soak.parquet``.

Rank IC is approximated from the filled-rec stream as the Spearman
correlation between the rec ``confidence`` (v7/v8c model score proxy)
and the subsequent realized cents PnL per fill.  We use Spearman via a
pure-Python rank + Pearson implementation so the script has no hard
SciPy dependency.

Early-stop gate
---------------
If v8c's rolling 14d Rank IC drops below 0.08 for two consecutive
weeks, we append a ``RECOMMENDED_DEMOTE`` decision line to
``data/validation/equities_v8c_decisions.jsonl`` and fire a webhook.

The decision file is a JSONL audit trail.  Downstream tooling
(``equities_v8c_canary_decision.py``) honours it if present.

Idempotency
-----------
Re-running on the same UTC day overwrites that day's row for each
variant so cron retries are safe.  The decision-recommendation file is
append-only and the guard collapses duplicate recommendations within
the same two-week window.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import typer

if TYPE_CHECKING:
    import pandas as pd  # pragma: no cover — typing only

logger = logging.getLogger("equities_v8c_soak_monitor")

app = typer.Typer(help="Daily v8c shadow-soak attribution monitor.")


# --------------------------------------------------------------------- paths

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT_PARQUET = REPO_ROOT / "data" / "validation" / "equities_v8c_soak.parquet"
DEFAULT_DECISIONS_JSONL = REPO_ROOT / "data" / "validation" / "equities_v8c_decisions.jsonl"
DEFAULT_TOURNAMENT_DIR = REPO_ROOT / "data" / "tournament"

V7_VARIANT = "equities_baseline"
V8C_VARIANT = "equities_v8c_shadow"

# Early-stop gate
EARLY_STOP_IC_FLOOR = 0.08
EARLY_STOP_CONSECUTIVE_WEEKS = 2


# --------------------------------------------------------------------- stats


def _rank(values: list[float]) -> list[float]:
    """Average-rank (1-indexed, ties = average) without SciPy."""
    order = sorted(range(len(values)), key=lambda i: values[i])
    ranks = [0.0] * len(values)
    i = 0
    while i < len(order):
        j = i
        # Walk ties
        while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
            j += 1
        avg = (i + j) / 2.0 + 1.0  # 1-indexed
        for k in range(i, j + 1):
            ranks[order[k]] = avg
        i = j + 1
    return ranks


def _pearson(xs: list[float], ys: list[float]) -> float:
    """Pearson correlation — 0.0 if degenerate."""
    n = len(xs)
    if n < 2 or n != len(ys):
        return 0.0
    mx = sum(xs) / n
    my = sum(ys) / n
    num = 0.0
    sx2 = 0.0
    sy2 = 0.0
    for x, y in zip(xs, ys):
        dx = x - mx
        dy = y - my
        num += dx * dy
        sx2 += dx * dx
        sy2 += dy * dy
    denom = (sx2 * sy2) ** 0.5
    if denom == 0.0:
        return 0.0
    return num / denom


def spearman_ic(xs: list[float], ys: list[float]) -> float:
    """Spearman rank IC — xs=model score proxy, ys=realized PnL."""
    if len(xs) < 2:
        return 0.0
    return _pearson(_rank(xs), _rank(ys))


def sharpe_annualized(pnls_cents: list[int], periods_per_year: float = 252.0) -> float:
    """Annualized Sharpe on a per-fill PnL series (cents, any scale OK).

    Returns 0.0 when the series has fewer than two obs or zero variance.
    """
    n = len(pnls_cents)
    if n < 2:
        return 0.0
    mean = sum(pnls_cents) / n
    var = sum((p - mean) ** 2 for p in pnls_cents) / (n - 1)
    if var <= 0:
        return 0.0
    return (mean / (var**0.5)) * (periods_per_year**0.5)


def hit_rate(pnls_cents: list[int]) -> float:
    """Fraction of fills with positive realized PnL."""
    if not pnls_cents:
        return 0.0
    wins = sum(1 for p in pnls_cents if p > 0)
    return wins / len(pnls_cents)


# ---------------------------------------------------------------- attribution


@dataclass
class VariantMetrics:
    """Rolling metrics for one variant at a snapshot time."""

    variant: str
    window_days: int
    n_fills: int
    rank_ic: float
    sharpe: float
    hit_rate: float

    def to_row(self, *, as_of: date) -> dict[str, Any]:
        return {
            "as_of": as_of.isoformat(),
            "variant": self.variant,
            "window_days": self.window_days,
            "n_fills": self.n_fills,
            "rank_ic": self.rank_ic,
            "sharpe": self.sharpe,
            "hit_rate": self.hit_rate,
        }


def _parse_ts(s: str) -> datetime | None:
    """Parse ISO-like timestamp (matches rec-queue format)."""
    for fmt in ("%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ"):
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=UTC)
        except (ValueError, TypeError):
            continue
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None


def collect_fills_for_variant(
    queue: Any,
    variant: str,
    *,
    now: datetime,
    max_window_days: int = 14,
) -> list[tuple[datetime, float, int]]:
    """Walk the rec queue and return ``[(ts, confidence, realized_pnl_cents)]``.

    Only ``status=="filled"`` recs tagged with ``strategy==variant`` and
    occurring within the last ``max_window_days`` are returned.
    """
    cutoff = now - timedelta(days=max_window_days)
    out: list[tuple[datetime, float, int]] = []
    for rec in queue.current_state().values():
        if rec.strategy != variant or rec.status != "filled":
            continue
        ts = _parse_ts(rec.updated_at)
        if ts is None or ts < cutoff:
            continue
        # confidence ∈ [0,1] serves as the model's ranking score proxy.
        out.append((ts, float(rec.confidence), int(rec.realized_pnl_cents)))
    return out


def compute_metrics(
    fills: list[tuple[datetime, float, int]],
    *,
    variant: str,
    now: datetime,
    window_days: int,
) -> VariantMetrics:
    """Filter fills to a window and compute the rolling triple."""
    cutoff = now - timedelta(days=window_days)
    windowed = [(t, c, p) for (t, c, p) in fills if t >= cutoff]
    confs = [c for (_, c, _) in windowed]
    pnls = [p for (_, _, p) in windowed]
    return VariantMetrics(
        variant=variant,
        window_days=window_days,
        n_fills=len(windowed),
        rank_ic=spearman_ic(confs, [float(p) for p in pnls]),
        sharpe=sharpe_annualized(pnls),
        hit_rate=hit_rate(pnls),
    )


# ------------------------------------------------------------- parquet write


def _read_existing_rows(parquet_path: Path) -> pd.DataFrame:
    """Load the prior soak parquet (or empty DataFrame if missing)."""
    import pandas as pd

    if not parquet_path.exists():
        return pd.DataFrame(
            columns=["as_of", "variant", "window_days", "n_fills", "rank_ic", "sharpe", "hit_rate"]
        )
    return pd.read_parquet(parquet_path)


def append_rows_idempotent(
    parquet_path: Path,
    rows: list[dict[str, Any]],
) -> None:
    """Append the day's rows — overwriting any existing (as_of, variant,
    window_days) tuple so cron retries don't duplicate."""
    import pandas as pd

    parquet_path.parent.mkdir(parents=True, exist_ok=True)
    existing = _read_existing_rows(parquet_path)
    new_df = pd.DataFrame(rows)
    if existing.empty:
        combined = new_df
    else:
        keys = set(
            (r["as_of"], r["variant"], r["window_days"])
            for r in new_df.to_dict(orient="records")
        )
        mask = existing.apply(
            lambda r: (r["as_of"], r["variant"], r["window_days"]) in keys, axis=1
        )
        combined = pd.concat([existing[~mask], new_df], ignore_index=True)
    # Atomic write: tmp file + replace
    tmp = parquet_path.with_suffix(parquet_path.suffix + ".tmp")
    combined.to_parquet(tmp, index=False)
    os.replace(tmp, parquet_path)


# ----------------------------------------------------------- early-stop gate


def _rank_ic_14d_timeseries(parquet_path: Path, variant: str) -> list[tuple[str, float]]:
    """Return ``[(as_of, rank_ic)]`` for a variant, ordered by date."""
    import pandas as pd

    if not parquet_path.exists():
        return []
    df = pd.read_parquet(parquet_path)
    df = df[(df["variant"] == variant) & (df["window_days"] == 14)]
    if df.empty:
        return []
    df = df.sort_values("as_of")
    return list(zip(df["as_of"].tolist(), df["rank_ic"].tolist()))


def check_early_stop(
    parquet_path: Path,
    *,
    variant: str = V8C_VARIANT,
    ic_floor: float = EARLY_STOP_IC_FLOOR,
    consecutive_weeks: int = EARLY_STOP_CONSECUTIVE_WEEKS,
) -> tuple[bool, str]:
    """Trip the early-stop gate if 14d Rank IC has been below floor for
    ``consecutive_weeks`` sequential weeks.

    We operate on weekly samples (the latest row per week by ``as_of``)
    to avoid stuttering on a single bad daily reading.
    """
    ts = _rank_ic_14d_timeseries(parquet_path, variant)
    if len(ts) < consecutive_weeks * 7:
        return False, "insufficient history"

    # Reduce to weekly last-of-week samples
    by_week: dict[str, tuple[str, float]] = {}
    for as_of, ic in ts:
        try:
            d = date.fromisoformat(as_of)
        except ValueError:
            continue
        # ISO week key (year, week)
        y, w, _ = d.isocalendar()
        key = f"{y}-W{w:02d}"
        existing = by_week.get(key)
        if existing is None or as_of > existing[0]:
            by_week[key] = (as_of, ic)

    # Sort weeks ascending and inspect the last `consecutive_weeks`
    weekly = sorted(by_week.items())[-consecutive_weeks:]
    if len(weekly) < consecutive_weeks:
        return False, "need at least two weeks of history"

    offenders = [(k, v[1]) for k, v in weekly if v[1] < ic_floor]
    if len(offenders) >= consecutive_weeks:
        reason = (
            f"v8c rolling 14d Rank IC below {ic_floor} for "
            f"{consecutive_weeks} consecutive weeks: "
            + ", ".join(f"{k}={ic:.4f}" for k, ic in offenders)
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
                if rec.get("as_of", "").startswith(today.isoformat()) and rec.get(
                    "decision"
                ) == "RECOMMENDED_DEMOTE":
                    return True
    except OSError:
        return False
    return False


def _write_demote_decision(
    decisions_path: Path,
    *,
    today: date,
    reason: str,
) -> None:
    decisions_path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "as_of": today.isoformat(),
        "ts": datetime.now(UTC).isoformat(),
        "variant": V8C_VARIANT,
        "decision": "RECOMMENDED_DEMOTE",
        "reason": reason,
        "source": "equities_v8c_soak_monitor",
    }
    line = json.dumps(record, sort_keys=True) + "\n"
    with decisions_path.open("a", encoding="utf-8") as fh:
        fh.write(line)
        fh.flush()
        os.fsync(fh.fileno())


def _fire_webhook(reason: str) -> None:
    """Fire a model-degradation webhook; swallow any failure."""
    try:
        from sibyl.monitoring.webhooks import WebhookNotifier

        notifier = WebhookNotifier.from_env()
        notifier.notify_sync(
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
    queue: Any | None = None,
    fire_webhook: bool = True,
) -> dict[str, Any]:
    """Execute one daily tick.

    Returns a summary dict for CLI rendering / test assertions.
    """
    now = now or datetime.now(UTC)
    today = now.date()

    if queue is None:
        from sibyl.monitoring.recommendations import RecommendationQueue

        queue = RecommendationQueue()

    out_rows: list[dict[str, Any]] = []
    per_variant_summary: dict[str, dict[str, Any]] = {}

    for variant in (V7_VARIANT, V8C_VARIANT):
        fills = collect_fills_for_variant(queue, variant, now=now, max_window_days=14)
        metrics_7 = compute_metrics(fills, variant=variant, now=now, window_days=7)
        metrics_14 = compute_metrics(fills, variant=variant, now=now, window_days=14)
        out_rows.append(metrics_7.to_row(as_of=today))
        out_rows.append(metrics_14.to_row(as_of=today))
        per_variant_summary[variant] = {
            "rank_ic_7d": metrics_7.rank_ic,
            "rank_ic_14d": metrics_14.rank_ic,
            "sharpe_7d": metrics_7.sharpe,
            "sharpe_14d": metrics_14.sharpe,
            "hit_rate_7d": metrics_7.hit_rate,
            "hit_rate_14d": metrics_14.hit_rate,
            "n_fills_14d": metrics_14.n_fills,
        }

    append_rows_idempotent(parquet_path, out_rows)

    # Early-stop gate (only meaningful once we have ~2 weeks of history)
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
        "variants": per_variant_summary,
        "early_stop_tripped": tripped,
        "early_stop_reason": reason,
        "demote_recommended": demote_written,
    }


# ------------------------------------------------------------------- CLI


@app.command("run")
def cli_run(
    parquet: Path = typer.Option(
        DEFAULT_OUT_PARQUET, "--parquet", help="Output parquet path for soak metrics."
    ),
    decisions: Path = typer.Option(
        DEFAULT_DECISIONS_JSONL,
        "--decisions",
        help="JSONL path for RECOMMENDED_DEMOTE decisions.",
    ),
    no_webhook: bool = typer.Option(
        False, "--no-webhook", help="Skip webhook dispatch even on early-stop trip."
    ),
) -> None:
    """Run one daily soak-monitor tick."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    summary = run(
        parquet_path=parquet,
        decisions_path=decisions,
        fire_webhook=not no_webhook,
    )
    typer.echo(json.dumps(summary, indent=2, sort_keys=True))


@app.command("status")
def cli_status(
    parquet: Path = typer.Option(DEFAULT_OUT_PARQUET, "--parquet"),
) -> None:
    """Print the latest soak rows (one per variant × window)."""
    import pandas as pd

    if not parquet.exists():
        typer.echo(f"No soak data at {parquet}")
        raise typer.Exit(0)
    df = pd.read_parquet(parquet)
    if df.empty:
        typer.echo("Soak parquet is empty")
        raise typer.Exit(0)
    latest = df.sort_values("as_of").groupby(["variant", "window_days"]).tail(1)
    typer.echo(latest.to_string(index=False))


if __name__ == "__main__":  # pragma: no cover
    app()
