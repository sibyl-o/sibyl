#!/usr/bin/env python3
"""Per-domain unsupervised pretraining dispatcher.

Single CLI that takes ``--domain`` and ``--window-days`` and invokes
each domain's MAE / contrastive / autoencoder pretrainer on recent
unlabeled data, writing fresh encoder weights for the next retrain
to consume.

**Stage 3e (current):**
* ``--domain crypto`` — invokes ``sibyl train crypto --use-pretrain``
  via subprocess. The crypto trainer's existing ``use_pretrain`` flag
  (cli/__init__.py:507) routes through ``train_dl_experts(use_pretrain=
  True, ...)`` which runs ``MaskedAutoencoderPretrainer`` on the OHLCV
  history before fitting the DL experts. Encoder weights persist to
  ``models/<output>/pretrained_encoder.pt``.
* ``--domain equities`` — still stubbed. CLAUDE.md notes equities has
  ``MaskedAutoencoderNetwork`` + ``ConditionalAutoencoder`` modules
  but no integrated ``--use-pretrain`` flow on the equities trainer.
  Stage 3f will wire it.
* ``--domain nfl|mlb|nhl|weather|economics`` — stubbed. These domains
  don't yet have pretrainer modules; building them is its own work.

Dispatcher contract:

* Every supported domain returns exit 0 (so systemd timers don't go
  into failure-loop with ``RestartSec`` retries on intentional stubs)
* Each invocation prints one JSON summary line for cron log
  aggregation
* ``--dry-run`` prints the planned subprocess command without
  invoking it, so operators can copy-paste for manual runs
* Unknown domains exit non-zero — clarifies misconfiguration vs the
  intentional no-op for known-but-unimplemented domains

Crypto runs are heavy (full DL-expert retrain triggered as a side
effect of the ``--use-pretrain`` flag) — the systemd timer's
``TimeoutStartSec`` is bumped to 7200s. If operators find the daily
cost too high, they can disable the timer or move the schedule to
weekly.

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


def _crypto_pretrain_output_dir(window_days: int) -> str:
    """Per-day output directory so successive runs don't overwrite the
    previous encoder. The retrain pipeline picks the freshest one."""
    from datetime import UTC, datetime

    today = datetime.now(UTC).strftime("%Y%m%d")
    return f"models/pretrain_crypto_{today}_w{window_days}d"


def planned_command(domain: str, window_days: int) -> list[str]:
    """Return the subprocess command for a domain.

    Used by ``--dry-run`` to surface the eventual command to operators
    + by ``dispatch`` to actually invoke it for domains with real
    integrations. For domains without a pretrainer module, returns a
    no-op echo.
    """
    if domain == "crypto":
        return [
            "uv",
            "run",
            "sibyl",
            "train",
            "crypto",
            "--use-pretrain",
            "--output",
            _crypto_pretrain_output_dir(window_days),
        ]
    if domain == "equities":
        # Stage 3f: equities trainer doesn't have --use-pretrain yet.
        # Surface the planned form so operators see the eventual shape.
        return [
            "uv",
            "run",
            "sibyl",
            "train",
            "equities",
            "--use-pretrain",  # Stage 3f: add --use-pretrain to equities trainer
            "--window-days",
            str(window_days),
        ]
    # Sports / weather / economics — pretrainers don't exist yet
    return ["echo", f"no pretrainer for {domain}"]


def _run_subprocess(cmd: list[str], timeout_s: int) -> dict[str, Any]:
    """Wrap subprocess.run for crypto's real call. Tests monkeypatch this.

    Returns a small status dict instead of raising on non-zero exit so
    the dispatcher can surface failure cleanly to the systemd journal.
    """
    import subprocess

    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {"returncode": -1, "stdout_tail": "", "stderr_tail": "timeout"}
    except OSError as exc:
        return {"returncode": -1, "stdout_tail": "", "stderr_tail": f"OSError: {exc}"}
    return {
        "returncode": result.returncode,
        # Last 500 chars only — full stdout/stderr go to the systemd
        # journal via inheritance; this is just for the JSON summary
        "stdout_tail": (result.stdout or "")[-500:],
        "stderr_tail": (result.stderr or "")[-500:],
    }


def dispatch(domain: str, window_days: int, *, dry_run: bool) -> dict[str, Any]:
    """Per-domain dispatcher. Returns a JSON-serializable summary dict.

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

    # Stage 3e: real crypto integration
    if domain == "crypto":
        cmd = planned_command(domain, window_days)
        logger.info(
            "[pretrain-runner] domain=crypto window_days=%d -- invoking %s",
            window_days,
            " ".join(cmd),
        )
        # Crypto pretrain piggybacks on full crypto train. Daily run is
        # heavy; bump systemd TimeoutStartSec to 7200s. We mirror it
        # here at 7000s so the subprocess errors out cleanly before
        # systemd kills it.
        run_summary = _run_subprocess(cmd, timeout_s=7000)
        status = "ok" if run_summary["returncode"] == 0 else "subprocess_failed"
        return {
            "domain": "crypto",
            "status": status,
            "stage": "3e",
            "window_days": window_days,
            "command": cmd,
            "returncode": run_summary["returncode"],
            "stderr_tail": run_summary.get("stderr_tail", ""),
        }

    # Equities: pretrainer module exists but no integrated CLI flow yet
    if domain == "equities":
        logger.info(
            "[pretrain-runner] domain=equities window_days=%d -- TODO stage 3f: "
            "wire equities trainer --use-pretrain flag",
            window_days,
        )
        return {
            "domain": "equities",
            "status": "stub_module_available",
            "stage": "P1-3",
            "window_days": window_days,
            "next_step": "stage 3f: add --use-pretrain to equities trainer",
        }

    # Sports / weather / economics — no pretrainer module
    logger.info(
        "[pretrain-runner] domain=%s window_days=%d -- TODO stage 3f: "
        "pretrainer module does not yet exist",
        domain,
        window_days,
    )
    return {
        "domain": domain,
        "status": "stub_module_missing",
        "stage": "P1-3",
        "window_days": window_days,
        "next_step": f"stage 3f: build {domain} pretrainer module first",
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
