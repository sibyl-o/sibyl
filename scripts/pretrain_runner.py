#!/usr/bin/env python3
"""Per-domain unsupervised pretraining dispatcher (Stage P1-3 stub).

Single CLI that takes ``--domain`` and ``--window-days`` and is meant
to invoke each domain's MAE / contrastive / autoencoder pretrainer on
recent unlabeled data, writing fresh encoder weights for the next
weekly retrain to consume.

**Stage P1-3 ships the scheduling infrastructure only.** Per the plan's
anti-recommendation, real pretrainer integration per domain is
deferred to Stage 3e:

> Don't build pretrainer modules for nfl/mlb/nhl/weather/economics in
> this stage. The user explicitly asked to defer those — pretrain_runner.py
> logs "TODO: stage 3e" and exits 0 for now. Sweeping in 5 untested
> encoders in one commit isn't the goal.

The deliverable here is the schedule + the dispatcher contract:

* Every supported domain returns exit 0 (so systemd timers don't go
  into failure-loop with `RestartSec` retries)
* Each invocation prints one JSON summary line for cron log
  aggregation: ``{"domain": ..., "status": "stub", "stage": "P1-3", ...}``
* ``--dry-run`` prints the planned subprocess command for crypto/
  equities (the two domains with existing pretrainer code paths) so an
  operator can copy-paste it for manual runs.
* Unknown domains exit non-zero — clarifies misconfiguration vs the
  intentional no-op for known-but-unimplemented domains.

Stage 3e will replace the per-domain stub bodies with the actual
subprocess calls (crypto + equities first; sports/weather/economics
once their pretrainer modules ship).

Usage::

    python scripts/pretrain_runner.py --domain crypto --window-days 30
    python scripts/pretrain_runner.py --domain nfl --window-days 7
    python scripts/pretrain_runner.py --domain crypto --dry-run
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from typing import Any

logger = logging.getLogger("pretrain_runner")


# Supported domains mirror the tournament_registry. Order matters only
# for the help text; runtime behavior is set-based.
SUPPORTED_DOMAINS: frozenset[str] = frozenset(
    {"equities", "crypto", "nfl", "mlb", "nhl", "weather", "economics"}
)

# Domains with existing pretrainer modules (per CLAUDE.md):
#   * crypto: MaskedAutoencoderPretrainer in domains/crypto/pretrainer.py
#     + --use-pretrain flag on the trainer
#   * equities: ConditionalAutoencoder in domains/equities + shared
#     learning/masked_autoencoder.py — but no integrated --pretrain-only
#     flow yet
# Stage 3e will wire these in.
_HAS_PRETRAINER_MODULE: frozenset[str] = frozenset({"crypto", "equities"})


def planned_command(domain: str, window_days: int) -> list[str]:
    """Return the subprocess command Stage 3e WILL run for a domain.

    Used by --dry-run to surface the eventual command to operators.
    For domains without a pretrainer module, returns a no-op echo.
    """
    if domain == "crypto":
        return [
            "uv",
            "run",
            "sibyl",
            "train",
            "crypto",
            "--use-pretrain",
            "--pretrain-only",  # Stage 3e: add this flag to crypto trainer
            "--window-days",
            str(window_days),
        ]
    if domain == "equities":
        return [
            "uv",
            "run",
            "sibyl",
            "train",
            "equities",
            "--use-pretrain",  # Stage 3e: add --use-pretrain to equities
            "--pretrain-only",
            "--window-days",
            str(window_days),
        ]
    # Sports / weather / economics — pretrainers don't exist yet
    return ["echo", f"no pretrainer for {domain}"]


def dispatch(domain: str, window_days: int, *, dry_run: bool) -> dict[str, Any]:
    """Stub dispatcher. Returns a JSON-serializable summary dict.

    Never raises — always produces a structured result so the systemd
    journal gets one parseable line per invocation.
    """
    if domain not in SUPPORTED_DOMAINS:
        return {
            "domain": domain,
            "status": "unknown_domain",
            "stage": "P1-3",
            "message": f"domain {domain!r} not in {sorted(SUPPORTED_DOMAINS)}",
        }

    if dry_run:
        cmd = planned_command(domain, window_days)
        return {
            "domain": domain,
            "status": "dry_run",
            "stage": "P1-3",
            "planned_command": cmd,
            "window_days": window_days,
            "has_pretrainer_module": domain in _HAS_PRETRAINER_MODULE,
        }

    if domain in _HAS_PRETRAINER_MODULE:
        # Stage 3e: replace this branch with the real subprocess call.
        # For now we surface "scheduled-but-not-yet-wired" so operators
        # can see the timer fired.
        logger.info(
            "[pretrain-runner] domain=%s window_days=%d -- TODO stage 3e: "
            "wire MaskedAutoencoderPretrainer",
            domain,
            window_days,
        )
        return {
            "domain": domain,
            "status": "stub_module_available",
            "stage": "P1-3",
            "window_days": window_days,
            "next_step": "stage 3e: invoke MaskedAutoencoderPretrainer",
        }

    # Sports / weather / economics — no pretrainer module
    logger.info(
        "[pretrain-runner] domain=%s window_days=%d -- TODO stage 3e: "
        "pretrainer module does not yet exist",
        domain,
        window_days,
    )
    return {
        "domain": domain,
        "status": "stub_module_missing",
        "stage": "P1-3",
        "window_days": window_days,
        "next_step": f"stage 3e: build {domain} pretrainer module first",
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--domain",
        required=True,
        help=f"Domain to pretrain (supported: {sorted(SUPPORTED_DOMAINS)}).",
    )
    parser.add_argument(
        "--window-days",
        type=int,
        default=30,
        help="Recent-data window for pretraining (default: 30).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the planned subprocess command without invoking it.",
    )
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(message)s")

    summary = dispatch(args.domain, args.window_days, dry_run=args.dry_run)
    # Always emit one JSON line for cron log aggregation, even on
    # unknown_domain — operators can grep for status:unknown_domain to
    # spot misconfigurations.
    print(json.dumps(summary))

    # Exit 0 for all known-domain cases (so systemd timers don't
    # trigger Restart= loops on intentional stubs). Exit 1 for unknown
    # domain — that's a real misconfiguration.
    if summary["status"] == "unknown_domain":
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
