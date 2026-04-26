"""Per-intervention outcome ledger — labelled training data for SSL.

Every supervisor intervention eventually transitions out of ``pending`` via
:meth:`InterventionTracker.evaluate_pending`. When that happens we append a
flat JSONL row to ``data/intervention_outcomes.jsonl`` capturing the full
context: pre-metrics at decision time, post-metrics after the per-trigger
evaluation horizon, the classified outcome, and the quantitative deltas.

That JSONL is the input substrate for:

* the daily SupervisorAnalyst digest (Claude reasons over "which interventions
  helped vs hurt this week"),
* the per-trigger Beta posterior used to gate future emergency thresholds
  (auto-tighten if recent emergency_drawdown actions consistently 'worsened'),
* offline RLAIF pipelines that label (state, action, reward) tuples for the
  validator/strategy-debate prompt set.

The ledger is append-only and idempotent at the (intervention timestamp +
domain + trigger) tuple — re-evaluation never duplicates rows. The file is
the source of truth; the in-memory ``Intervention.outcome`` field is a cache.
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from sibyl.supervisor.state import Intervention

logger = logging.getLogger(__name__)

DEFAULT_LEDGER_PATH = "data/intervention_outcomes.jsonl"

# Per-trigger evaluation horizons (hours). Emergency interventions act on a
# fast loop — we expect to see drawdown response within a day. Calibration
# drift unfolds over multiple settlement cycles. Refit takes a full week
# before its effect reaches steady state.
EVALUATION_HORIZONS_HOURS: dict[str, float] = {
    "emergency_drawdown": 24.0,
    "calibration_drift": 72.0,
    "refit_accuracy": 168.0,
    "low_accuracy": 168.0,
    "consecutive_losses": 24.0,
}
DEFAULT_EVALUATION_HORIZON_HOURS = 168.0


def horizon_hours_for(trigger: str) -> float:
    """Return the wait-before-eval horizon for a given trigger type."""
    return EVALUATION_HORIZONS_HOURS.get(trigger, DEFAULT_EVALUATION_HORIZON_HOURS)


def append_outcome(
    intervention: Intervention,
    *,
    ledger_path: str | Path = DEFAULT_LEDGER_PATH,
) -> None:
    """Append a labelled outcome row for ``intervention`` to the ledger.

    Idempotent at the natural key (timestamp, domain, trigger) — call sites
    don't have to track which interventions have already been written.
    Ledger schema (one JSON object per line):

    .. code-block::

        {
          "timestamp":             ISO-8601 UTC of the original action,
          "evaluated_at":          ISO-8601 UTC when this row was emitted,
          "domain":                "crypto" | "nhl" | ...,
          "trigger":               "emergency_drawdown" | "refit_accuracy" | ...,
          "action":                "pause" | "scale_kelly" | ...,
          "outcome":               "improved" | "worsened" | "neutral",
          "horizon_hours":         24.0 | 72.0 | ...,
          "pre_metrics":           {...},
          "post_metrics":          {...},
          "deltas": {
              "drawdown_pct":      post - pre,
              "equity_cents":      post - pre,
              "win_rate":          post - pre,
              "trade_count":       post - pre
          },
          "details":               original intervention details dict
        }
    """
    if intervention.outcome == "pending":
        logger.debug("Skipping pending intervention for ledger append")
        return

    path = Path(ledger_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    natural_key = (intervention.timestamp, intervention.domain, intervention.trigger)
    if _key_exists(path, natural_key):
        return

    pre = intervention.pre_metrics or {}
    post = intervention.post_metrics or {}
    deltas = {
        k: float(post.get(k, 0)) - float(pre.get(k, 0))
        for k in ("drawdown_pct", "equity_cents", "win_rate", "trade_count")
    }
    row = {
        "timestamp": intervention.timestamp,
        "evaluated_at": datetime.now(UTC).isoformat(),
        "domain": intervention.domain,
        "trigger": intervention.trigger,
        "action": intervention.action,
        "outcome": intervention.outcome,
        "horizon_hours": horizon_hours_for(intervention.trigger),
        "pre_metrics": pre,
        "post_metrics": post,
        "deltas": deltas,
        "details": dict(intervention.details or {}),
    }
    with path.open("a") as fh:
        fh.write(json.dumps(row, default=str) + "\n")


def _key_exists(path: Path, key: tuple[str, str, str]) -> bool:
    """Cheap-but-correct dedup: scan the file for the natural key.

    Volume is bounded — with N domains × O(daily) interventions × 6h emergency
    dedup window, the ledger grows at ~tens of rows per day. Linear scan is
    fine for the 10⁴-row regime; switch to an index when we hit 10⁵.
    """
    if not path.exists():
        return False
    target = json.dumps({"timestamp": key[0], "domain": key[1], "trigger": key[2]})[1:-1]
    try:
        with path.open() as fh:
            for line in fh:
                if (
                    f'"timestamp": "{key[0]}"' in line
                    and f'"domain": "{key[1]}"' in line
                    and f'"trigger": "{key[2]}"' in line
                ):
                    return True
    except OSError as exc:  # pragma: no cover — defensive
        logger.warning("Failed to scan ledger for dedup: %s", exc)
    _ = target  # silence unused-var linters; kept for grep-readability above
    return False


def load_ledger(path: str | Path = DEFAULT_LEDGER_PATH) -> list[dict[str, Any]]:
    """Load all outcome rows from the ledger; returns [] if missing/empty."""
    p = Path(path)
    if not p.exists():
        return []
    rows: list[dict[str, Any]] = []
    with p.open() as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError as exc:
                logger.warning("Skipping malformed ledger row: %s", exc)
    return rows


def summarize(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Aggregate ledger rows by (domain, trigger) → success/loss stats.

    Returns a dict keyed by ``"<domain>:<trigger>"`` with:

    .. code-block::

        {
          "n":                int — total evaluated interventions,
          "improved":         int,
          "worsened":         int,
          "neutral":          int,
          "improve_rate":     float in [0, 1],
          "mean_dd_delta":    float — average post-pre drawdown_pct,
          "mean_equity_delta_cents": float
        }

    Useful as a one-shot input to the daily Claude digest or a dashboard tile.
    """
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        key = f"{row.get('domain', '?')}:{row.get('trigger', '?')}"
        bucket = out.setdefault(
            key,
            {
                "n": 0,
                "improved": 0,
                "worsened": 0,
                "neutral": 0,
                "_dd_delta_sum": 0.0,
                "_eq_delta_sum": 0.0,
            },
        )
        bucket["n"] += 1
        outcome = row.get("outcome", "neutral")
        if outcome in ("improved", "worsened", "neutral"):
            bucket[outcome] += 1
        deltas = row.get("deltas") or {}
        bucket["_dd_delta_sum"] += float(deltas.get("drawdown_pct", 0))
        bucket["_eq_delta_sum"] += float(deltas.get("equity_cents", 0))
    for bucket in out.values():
        n = max(1, bucket["n"])
        bucket["improve_rate"] = bucket["improved"] / n
        bucket["mean_dd_delta"] = bucket.pop("_dd_delta_sum") / n
        bucket["mean_equity_delta_cents"] = bucket.pop("_eq_delta_sum") / n
    return out


def intervention_to_jsonl_row(intervention: Intervention) -> dict[str, Any]:
    """Render an Intervention to the same row shape as the ledger.

    Useful for tests and for one-off Claude digests that don't want to read
    the on-disk ledger.
    """
    return {
        **asdict(intervention),
        "horizon_hours": horizon_hours_for(intervention.trigger),
    }
