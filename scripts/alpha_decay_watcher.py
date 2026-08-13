#!/usr/bin/env python3
"""Alpha-decay watcher — daily IC degradation detection per domain.

Reads ``data/validator_outcomes.jsonl`` (populated by
``ValidatorOutcomeRecorder``), computes rolling 30-day rank IC per
domain (Spearman correlation between ``signal_predicted_prob`` and
``actual_outcome_yes``), compares to the prior 60-day baseline IC, and
publishes an ``alpha_decay`` anomaly event through the
``AnomalyToTicketSubscriber`` when the IC drop exceeds the router's
threshold (``-0.05``).

The validator outcomes ledger doesn't carry a model_id, so the publish
synthesizes one as ``f"{domain}_validator"``. That keeps the
anomaly_router's "model non-empty" check satisfied and lets the
research_queue dedupe by the ``alpha_decay:{domain}:{model}:{utc_date}``
key.

Designed for daily systemd-timer execution (see
``deploy/systemd/sibyl-alpha-decay-watcher.{service,timer}``). First-week
deployment should pass ``--dry-run`` so the operator can eyeball the IC
deltas before tickets start hitting the queue. Subscriber dedup (24h)
+ rate cap (50/day) protect against ticket floods, but the watcher's
own ``--min-observations`` per side keeps it from chasing tiny windows.

Usage::

    python scripts/alpha_decay_watcher.py --domain all
    python scripts/alpha_decay_watcher.py --domain crypto --dry-run
    python scripts/alpha_decay_watcher.py --window-days 30 --baseline-days 60
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

logger = logging.getLogger("alpha_decay_watcher")

# Mirror anomaly_router.ALPHA_DECAY_IC_DELTA_THRESHOLD. Duplicated rather
# than imported because we use it pre-dispatch (don't burn a subscriber
# slot on an event the router would drop).
DEFAULT_IC_DELTA_THRESHOLD = 0.05

DEFAULT_OUTCOMES_PATH = "data/validator_outcomes.jsonl"
DEFAULT_WINDOW_DAYS = 30
DEFAULT_BASELINE_DAYS = 60
DEFAULT_MIN_OBSERVATIONS = 30


def _rank_correlation(xs: list[float], ys: list[float]) -> float | None:
    """Spearman rank correlation. Returns None on degenerate inputs.

    Pure-Python (no scipy) — mirrors ``trading.festina._stats.rank_correlation``
    so this script stays in the standard layer without bumping deps.
    """
    if len(xs) != len(ys):
        return None
    n = len(xs)
    if n < 2:
        return None
    x_ranks = _ranks(xs)
    y_ranks = _ranks(ys)
    mx = sum(x_ranks) / n
    my = sum(y_ranks) / n
    num = sum((xr - mx) * (yr - my) for xr, yr in zip(x_ranks, y_ranks))
    denom_x = sum((xr - mx) ** 2 for xr in x_ranks)
    denom_y = sum((yr - my) ** 2 for yr in y_ranks)
    if denom_x <= 0 or denom_y <= 0:
        return None
    return float(num / (denom_x * denom_y) ** 0.5)


def _ranks(values: list[float]) -> list[float]:
    """Average-rank ties (standard Spearman handling)."""
    indexed = sorted(enumerate(values), key=lambda p: p[1])
    ranks = [0.0] * len(values)
    i = 0
    while i < len(indexed):
        j = i
        while j + 1 < len(indexed) and indexed[j + 1][1] == indexed[i][1]:
            j += 1
        avg_rank = (i + j) / 2 + 1
        for k in range(i, j + 1):
            ranks[indexed[k][0]] = avg_rank
        i = j + 1
    return ranks


def load_outcomes(path: Path, *, settled_since: datetime | None = None) -> list[dict[str, Any]]:
    """Rows from validator_outcomes.jsonl. Empty list on missing file.

    Delegates to the ledger's ARCHIVE-AWARE loader (jsonl-rotation): the live
    file keeps a ~45-day tail, and this watcher's window is 30d-recent vs
    60d-baseline = 90 days — wider than the tail, so it must span the gzip
    archive segments or the baseline would silently thin out. ``settled_since``
    bounds the read to the window that :func:`split_by_domain_window` will
    keep anyway (older rows were always dropped as noise).
    """
    from sibyl.trading.validator_outcome_ledger import load_outcomes as _load_outcomes

    rows: list[dict[str, Any]] = _load_outcomes(path, settled_since=settled_since)
    return rows


def split_by_domain_window(
    rows: list[dict[str, Any]],
    *,
    now: datetime,
    window_days: int,
    baseline_days: int,
) -> dict[str, dict[str, list[dict[str, Any]]]]:
    """Bucket rows into {domain: {"recent": [...], "baseline": [...]}}.

    ``recent`` = settled within ``window_days`` of ``now``.
    ``baseline`` = settled in the ``baseline_days`` immediately preceding
    the recent window.
    """
    recent_cutoff = now - timedelta(days=window_days)
    baseline_cutoff = recent_cutoff - timedelta(days=baseline_days)
    out: dict[str, dict[str, list[dict[str, Any]]]] = defaultdict(
        lambda: {"recent": [], "baseline": []}
    )
    for row in rows:
        domain = row.get("domain") or ""
        if not domain:
            continue
        settled_at_raw = row.get("settled_at") or ""
        try:
            settled_at = datetime.fromisoformat(settled_at_raw)
            if settled_at.tzinfo is None:
                settled_at = settled_at.replace(tzinfo=UTC)
        except ValueError:
            continue
        if settled_at >= recent_cutoff:
            out[domain]["recent"].append(row)
        elif settled_at >= baseline_cutoff:
            out[domain]["baseline"].append(row)
        # rows older than baseline_cutoff are dropped — they're noise
    return out


def compute_ic(rows: list[dict[str, Any]]) -> tuple[float | None, int]:
    """Return (Spearman rank IC, n_observations) for predicted-vs-actual.

    Predicted: ``signal_predicted_prob`` (float in [0,1]).
    Actual: ``actual_outcome_yes`` coerced to {0.0, 1.0}.
    Skip rows missing either field.
    """
    xs: list[float] = []
    ys: list[float] = []
    for row in rows:
        prob = row.get("signal_predicted_prob")
        outcome = row.get("actual_outcome_yes")
        if not isinstance(prob, int | float) or outcome is None:
            continue
        try:
            xs.append(float(prob))
            ys.append(1.0 if bool(outcome) else 0.0)
        except (TypeError, ValueError):
            continue
    return _rank_correlation(xs, ys), len(xs)


def evaluate_domain(
    domain: str,
    buckets: dict[str, list[dict[str, Any]]],
    *,
    min_observations: int,
    ic_delta_threshold: float,
) -> dict[str, Any]:
    """Compute current vs baseline IC for one domain. Returns a verdict dict."""
    recent_ic, recent_n = compute_ic(buckets["recent"])
    baseline_ic, baseline_n = compute_ic(buckets["baseline"])

    verdict: dict[str, Any] = {
        "domain": domain,
        "recent_ic": recent_ic,
        "recent_n": recent_n,
        "baseline_ic": baseline_ic,
        "baseline_n": baseline_n,
        "ic_delta": None,
        "decay_detected": False,
        "skip_reason": None,
    }

    if recent_n < min_observations:
        verdict["skip_reason"] = f"recent_n={recent_n} < {min_observations}"
        return verdict
    if baseline_n < min_observations:
        verdict["skip_reason"] = f"baseline_n={baseline_n} < {min_observations}"
        return verdict
    if recent_ic is None or baseline_ic is None:
        verdict["skip_reason"] = "degenerate IC (insufficient variance)"
        return verdict

    ic_delta = recent_ic - baseline_ic
    verdict["ic_delta"] = ic_delta
    # router fires when ic_delta < -threshold; we report decay_detected
    # if recent IC dropped by more than the configured threshold.
    verdict["decay_detected"] = ic_delta < -ic_delta_threshold
    return verdict


def _ensure_anomaly_subscriber() -> None:
    """Attach an ``AnomalyToTicketSubscriber`` if this process has none.

    ``alpha_decay_watcher`` runs as a standalone daily oneshot service (see
    ``deploy/systemd/sibyl-alpha-decay-watcher.{service,timer}``) that does NOT
    go through the LiveTrader factory (``cli/factory.py``), so without this the
    publisher's ``get_subscriber()`` is ``None`` and every ``alpha_decay`` event
    silently no-ops — the ADR-002 "v7 rank-IC < 0.08 for 2 quarters" revisit
    signal would emit ZERO tickets, silently. Mirrors the self-wire in
    ``scripts/regime_refresh.py`` and the factory's attach. Fail-soft: a missing
    DB just leaves the subscriber unattached (publish degrades to a no-op, as
    before).
    """
    try:
        from sibyl.learning.anomaly_to_ticket import (
            AnomalyToTicketSubscriber,
            get_subscriber,
            set_subscriber,
        )

        if get_subscriber() is None:
            from sibyl.research.queue import ResearchQueue

            set_subscriber(AnomalyToTicketSubscriber(queue=ResearchQueue()))
    except Exception:  # noqa: BLE001 — missing DB leaves the publisher a no-op
        logger.debug("anomaly subscriber attach skipped", exc_info=True)


def publish_decay(verdict: dict[str, Any]) -> int | None:
    """Forward a decay verdict to AnomalyToTicketSubscriber. Best-effort."""
    try:
        from sibyl.learning.anomaly_to_ticket import get_subscriber
    except Exception:  # noqa: BLE001 — defensive import; missing module is a no-op
        return None
    subscriber = get_subscriber()
    if subscriber is None:
        return None
    domain = verdict["domain"]
    payload = {
        "domain": domain,
        "model": f"{domain}_validator",  # synthetic — schema has no model_id
        "ic_delta": float(verdict["ic_delta"]),
        "current_ic": float(verdict["recent_ic"]),
        "baseline_ic": float(verdict["baseline_ic"]),
        "n_observations": int(verdict["recent_n"]),
        "origin": "alpha_decay_watcher",
    }
    ticket_id: int | None
    try:
        ticket_id = subscriber.handle("alpha_decay", payload)
    except Exception:  # noqa: BLE001 — never break the cron caller
        logger.debug("alpha_decay publish failed for %s", domain, exc_info=True)
        ticket_id = None

    # W3 (2026-05-18): mirror to PgEventBus so cross-process replayers
    # and the sibyl_events audit trail see alpha decay, not just the
    # in-process subscriber. Best-effort — None bus is the silent
    # default in unit tests and dashboard-only deployments.
    try:
        from sibyl.learning.pg_event_bus import get_pg_event_bus

        bus = get_pg_event_bus()
        if bus is not None:
            bus.publish_anomaly(
                anomaly_type="alpha_decay",
                payload=payload,
                domain=domain,
            )
    except Exception:  # noqa: BLE001
        logger.debug("pg event bus alpha_decay publish failed", exc_info=True)

    return ticket_id


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--domain",
        default="all",
        help="Filter to a single domain (e.g. crypto), or 'all' (default).",
    )
    parser.add_argument(
        "--outcomes-path",
        default=DEFAULT_OUTCOMES_PATH,
        help=f"Validator outcomes JSONL (default: {DEFAULT_OUTCOMES_PATH}).",
    )
    parser.add_argument(
        "--window-days",
        type=int,
        default=DEFAULT_WINDOW_DAYS,
        help=f"Recent IC window in days (default: {DEFAULT_WINDOW_DAYS}).",
    )
    parser.add_argument(
        "--baseline-days",
        type=int,
        default=DEFAULT_BASELINE_DAYS,
        help=f"Baseline IC window in days (default: {DEFAULT_BASELINE_DAYS}).",
    )
    parser.add_argument(
        "--min-observations",
        type=int,
        default=DEFAULT_MIN_OBSERVATIONS,
        help=f"Min observations per side (default: {DEFAULT_MIN_OBSERVATIONS}).",
    )
    parser.add_argument(
        "--ic-delta-threshold",
        type=float,
        default=DEFAULT_IC_DELTA_THRESHOLD,
        help=(
            f"Negative IC delta that counts as decay (default: "
            f"{DEFAULT_IC_DELTA_THRESHOLD}; matches anomaly_router)."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print verdicts but do not publish anomalies.",
    )
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(message)s")

    now = datetime.now(UTC)
    # The read is bounded to exactly the rows the window split below can use:
    # recent (window_days) + baseline (baseline_days) behind it.
    baseline_horizon = now - timedelta(days=args.window_days + args.baseline_days)
    rows = load_outcomes(Path(args.outcomes_path), settled_since=baseline_horizon)
    if not rows:
        print(f"[alpha-decay] no rows in {args.outcomes_path}; nothing to do")
        return 0

    buckets_by_domain = split_by_domain_window(
        rows,
        now=now,
        window_days=args.window_days,
        baseline_days=args.baseline_days,
    )

    if args.domain != "all":
        buckets_by_domain = {d: b for d, b in buckets_by_domain.items() if d == args.domain}
        if not buckets_by_domain:
            print(f"[alpha-decay] no rows for domain={args.domain}")
            return 0

    # Self-wire the anomaly subscriber before publishing — this standalone
    # oneshot never goes through the LiveTrader factory, so without it every
    # publish_decay() dead-ends at get_subscriber() is None (zero tickets,
    # silently). Skipped in dry-run (we don't publish, so don't open a DB).
    if not args.dry_run:
        _ensure_anomaly_subscriber()

    summaries: list[dict[str, Any]] = []
    n_published = 0
    for domain in sorted(buckets_by_domain):
        verdict = evaluate_domain(
            domain,
            buckets_by_domain[domain],
            min_observations=args.min_observations,
            ic_delta_threshold=args.ic_delta_threshold,
        )
        summaries.append(verdict)

        if verdict.get("skip_reason"):
            print(
                f"[alpha-decay] {domain}: SKIP ({verdict['skip_reason']})",
            )
            continue

        recent_ic = verdict["recent_ic"]
        baseline_ic = verdict["baseline_ic"]
        ic_delta = verdict["ic_delta"]
        line = (
            f"[alpha-decay] {domain}: recent={recent_ic:+.4f} "
            f"baseline={baseline_ic:+.4f} delta={ic_delta:+.4f} "
            f"(n_recent={verdict['recent_n']}, n_baseline={verdict['baseline_n']})"
        )
        if verdict["decay_detected"]:
            line += " DECAY"
        print(line)

        if verdict["decay_detected"] and not args.dry_run:
            ticket_id = publish_decay(verdict)
            if ticket_id is not None:
                print(f"[alpha-decay] {domain}: published ticket_id={ticket_id}")
                n_published += 1

    # Final JSON summary line for cron / log aggregation
    print(
        json.dumps(
            {
                "checked_at": now.isoformat(),
                "domains_checked": len(summaries),
                "decay_detected": sum(1 for v in summaries if v["decay_detected"]),
                "published": n_published,
                "dry_run": args.dry_run,
            }
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
