"""Cross-domain liveness / dormant-book watchdog runner.

Queries per-domain settlement-event counts (``sibyl_events`` channel='settlement')
over a recent vs prior window and alarms when a domain that was active goes SILENT —
the dormant-book failure that hid for three weeks on festina. Pure detection logic +
tests live in ``sibyl.monitoring.liveness_watchdog``.

ALWAYS exits 0 (a monitor must not wedge its own timer); the signal is the webhook +
ERROR log, not the exit code. Run via ``sibyl-liveness-watchdog.timer`` (daily).
"""

from __future__ import annotations

import argparse
import json
import logging

from sibyl.monitoring.liveness_watchdog import assess_liveness, gather_activity

logger = logging.getLogger(__name__)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Cross-domain liveness / dormant-book watchdog")
    ap.add_argument("--recent-hours", type=float, default=72.0)
    ap.add_argument("--prior-hours", type=float, default=72.0)
    ap.add_argument("--min-prior", type=int, default=5)
    ap.add_argument("--alert", action="store_true", help="Fire a webhook when a domain is dormant.")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    try:
        from sibyl.db import SibylDatabase

        db = SibylDatabase.from_env()
        activity = gather_activity(
            db, recent_hours=args.recent_hours, prior_hours=args.prior_hours
        )
    except Exception as exc:  # noqa: BLE001 — a monitor must never wedge its own timer
        logger.warning("liveness watchdog: data gather failed (%s)", exc)
        return 0

    verdict = assess_liveness(activity, min_prior=args.min_prior)
    print(
        json.dumps(
            {
                "summary": verdict.summary_line(),
                "dormant": list(verdict.dormant_domains),
                "domains": [
                    {"domain": d.domain, "recent": d.recent, "prior": d.prior, "dormant": d.dormant}
                    for d in verdict.domains
                ],
                "recent_hours": args.recent_hours,
                "prior_hours": args.prior_hours,
                "min_prior": args.min_prior,
            },
            indent=2,
        )
    )

    if verdict.is_dormant:
        logger.error("DORMANT BOOK detected — %s", verdict.summary_line())
        if args.alert:
            try:
                from sibyl.monitoring.webhooks import EVENT_SYSTEM, WebhookNotifier

                WebhookNotifier.from_env().notify_sync(
                    EVENT_SYSTEM,
                    f"Dormant book: {list(verdict.dormant_domains)} produced 0 settlements in "
                    f"{args.recent_hours:.0f}h after being active in the prior window.",
                    details={
                        "dormant": list(verdict.dormant_domains),
                        "summary": verdict.summary_line(),
                    },
                    severity="warning",
                )
            except Exception as exc:  # noqa: BLE001 — never let the alert path wedge the monitor
                logger.warning("liveness watchdog: webhook notify failed (%s)", exc)
    else:
        logger.info("liveness OK — %s", verdict.summary_line())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
