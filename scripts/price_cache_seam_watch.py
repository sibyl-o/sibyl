#!/usr/bin/env python3
# scripts/price_cache_seam_watch.py
"""Scheduled consumer for the price-cache scale-seam auditor.

``scripts/audit_price_cache_adjustment.py`` is a correct four-leg split-vs-crash
discriminator that, until 2026-08-01, was wired to NOTHING — no systemd timer in
either scope, no CI job, no ``just`` target. It ran only when an operator
remembered. The fault it detects is created by a corporate action (a split whose
re-adjustment covered only the bounded ingest lookback window, leaving the older
prefix at the pre-split scale), so it RECURS at every split: on 2026-08-01,
BKNG / KLAC / DD / CRWD were each carrying a fabricated one-day return
(-96%, -89.8%, -75.2%, +198.8%) that every rstrat sleeve panel booked as real.

This wrapper is the *consumption* half. Scheduling the bare auditor would have
moved the failure from "runs nowhere" to "runs into the journal" — the same
class of failure (a detector firing into a channel nobody reads). So:

1. run the detector UNCHANGED (imported by path; this module adds no detection
   logic of its own, so the tested four-leg signature stays the single source
   of truth);
2. persist a machine-readable verdict to ``data/price_cache_seam_audit.json``
   (atomic tmp+rename), so the finding survives log rotation and can be read
   without re-running the scan;
3. on a finding, fire ``price_cache_seam`` (severity ``warning``) through
   ``WebhookNotifier.from_env()``. That reaches a human two ways: the Slack ops
   channel via severity routing, and — because ``from_env()`` auto-attaches the
   process-singleton incident ingress — ``IncidentIngress`` → ``IncidentStore``
   → a **deduped GitHub issue** that stays open until the seam is repaired.
   Recurrences of an unrepaired seam coalesce on the signature (P1c.1), so a
   weekly re-detection does not re-spam;
4. exit 1 on a finding. The systemd unit declares ``SuccessExitStatus=0 1`` so
   a real detection is not indistinguishable from a crash (mirrors
   ``scripts/positions_reconcile.py``).

Alerting is best-effort; the FINDING is not. A dead Slack/PG must never make a
seam look like a clean cache, so a notifier failure is logged and the exit code
still reports the seam.

Repair procedure: ``docs/runbooks/price_cache_seam_repair.md``.

    python scripts/price_cache_seam_watch.py                     # data/equities/prices
    python scripts/price_cache_seam_watch.py --data-dir some/dir --no-alert
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import logging
import sys
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("price_cache_seam_watch")

DEFAULT_DATA_DIR = "data/equities/prices"
DEFAULT_ARTIFACT = "data/price_cache_seam_audit.json"
RUNBOOK = "docs/runbooks/price_cache_seam_repair.md"

_AUDITOR_PATH = Path(__file__).resolve().parent / "audit_price_cache_adjustment.py"


def _load_auditor() -> Any:
    """Import the detector by path — ``scripts/`` is not an importable package."""
    if "audit_price_cache_adjustment" in sys.modules:
        return sys.modules["audit_price_cache_adjustment"]
    spec = importlib.util.spec_from_file_location("audit_price_cache_adjustment", _AUDITOR_PATH)
    if spec is None or spec.loader is None:  # pragma: no cover - packaging accident
        raise ImportError(f"cannot load auditor from {_AUDITOR_PATH}")
    mod = importlib.util.module_from_spec(spec)
    # frozen dataclasses look up sys.modules during decoration — register first.
    sys.modules["audit_price_cache_adjustment"] = mod
    spec.loader.exec_module(mod)
    return mod


def build_record(results: dict[str, Any], *, data_dir: str) -> dict[str, Any]:
    """Pure: the JSON artifact for a set of per-ticker audit results."""
    flagged = {
        ticker: [asdict(hit) for hit in res.signatures]
        for ticker, res in results.items()
        if res.signatures
    }
    return {
        "generated_at": datetime.now(UTC).isoformat(),
        "data_dir": data_dir,
        "n_tickers_audited": len(results),
        "n_flagged": len(flagged),
        "flagged": flagged,
        "runbook": RUNBOOK,
    }


def _write_artifact(path: Path, record: dict[str, Any]) -> None:
    """Atomic tmp+rename write. Best-effort — a full disk must not lose the alert."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.parent / (path.name + ".tmp")
        tmp.write_text(json.dumps(record, indent=2))
        tmp.replace(path)
    except Exception:  # noqa: BLE001 - artifact is secondary to the webhook
        logger.warning("seam-watch: artifact write failed: %s", path, exc_info=True)


def _alert(record: dict[str, Any]) -> bool:
    """Fire the incident-bearing webhook. Returns True iff dispatch was attempted.

    ``price_cache_seam`` is registered in ``webhooks.ALL_EVENT_TYPES`` (an
    unregistered type is refused by ``notify()`` and delivered NOWHERE) and on
    ``incident_policy.INCIDENT_EVENT_TYPES`` (so it opens a tracked, closeable
    incident instead of being logged as an unrecognized source every week).
    """
    tickers = sorted(record["flagged"])
    try:
        from sibyl.monitoring.webhooks import WebhookNotifier

        WebhookNotifier.from_env().notify_sync(
            "price_cache_seam",
            f"price-cache seam audit: {len(tickers)} ticker(s) show a split signature "
            f"({', '.join(tickers)}) — either an un-back-adjusted split or a corruption "
            f"seam; every rstrat panel is booking a fabricated return for these names. "
            f"Repair: {RUNBOOK}",
            {"tickers": tickers, **record},
            severity="warning",
        )
        return True
    except Exception:  # noqa: BLE001 - alerting is best-effort, the finding is not
        logger.warning("seam-watch: alert dispatch failed", exc_info=True)
        return False


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Scheduled price-cache seam audit + alert")
    ap.add_argument("--data-dir", default=DEFAULT_DATA_DIR)
    ap.add_argument("--artifact", default=DEFAULT_ARTIFACT)
    ap.add_argument(
        "--no-alert",
        action="store_true",
        help="Audit + write the artifact but fire no webhook (local/dry runs).",
    )
    args = ap.parse_args(argv)

    auditor = _load_auditor()
    results = auditor.audit_data_dir(args.data_dir)
    print(auditor.format_report(results))

    record = build_record(results, data_dir=args.data_dir)
    _write_artifact(Path(args.artifact), record)

    if not record["n_flagged"]:
        return 0

    if args.no_alert:
        logger.warning(
            "seam-watch: %d flagged ticker(s), alerting suppressed by --no-alert",
            record["n_flagged"],
        )
    else:
        _alert(record)
    # Exit 42 = FOUND (not crashed). The unit's SuccessExitStatus=0 42 keeps
    # this distinguishable from a genuine failure. It was 1 until 2026-08-26,
    # and the unit blessed 1 — which also blessed Python's default exit status
    # for an uncaught exception, so a crash rendered as a finding.
    return 42


if __name__ == "__main__":
    raise SystemExit(main())
