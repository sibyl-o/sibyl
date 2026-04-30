#!/usr/bin/env python3
"""Per-domain unsupervised pretraining dispatcher.

Single CLI that takes ``--domain`` and ``--window-days`` and invokes
each domain's MAE / contrastive / autoencoder pretrainer on recent
unlabeled data, writing fresh encoder weights for the next retrain
to consume.

**Real integrations (Stages 3f + 3g):**

* ``--domain crypto`` — invokes ``sibyl train crypto --pretrain-only``
  via subprocess. The crypto trainer's ``pretrain_only`` flag short-
  circuits before XGBoost/stacker/DL experts so the daily encoder
  refresh is fast (~5-15min on a single GPU, 30-60min CPU). Encoder
  weights persist to ``models/<output>/pretrained_encoder.pt`` and
  are consumed by the next labeled retrain (Sun autopilot).
* ``--domain equities`` — invokes ``sibyl train equities --pretrain-only``
  via subprocess. The equities trainer routes to
  ``EquityMAEPretrainer`` (``domains/equities/pretrainer.py``) which
  reshapes (ticker, date) features into per-ticker sliding windows
  and trains ``MaskedAutoencoderNetwork``. Encoder saves to
  ``models/<output>/equities_pretrained_encoder.pt``.

**Stage 3h documented stubs (NFL/MLB/NHL/Weather/Economics):**

These domains intentionally remain stubs. The schedule infrastructure
ships so the timers are visible in ``systemctl list-timers`` and the
operator briefing reflects the full domain coverage, but a real
self-supervised pretrainer for each of these would either be
ML-architecturally awkward or marginal-value:

* **NFL / MLB / NHL** — game outcomes are *point events* (one
  prediction per game). No natural sequence structure for a
  reconstruction-based MAE. A meaningful self-supervised objective
  here would be skip-gram-style team or player embeddings, or a
  matchup-graph contrastive encoder — both are different ML projects
  than the MAE flavor used by crypto + equities. Out of scope until
  the underlying models actually start consuming such embeddings.
* **Weather** — ``weather_v2`` already does GFS bias correction
  (per-city / per-season learned offsets). A sequence-MAE on GFS
  ensemble outputs is plausible but adds little when the production
  model's win is calibration on top of an already-strong physics
  prior. Defer until/unless ``weather_v2`` IC stalls.
* **Economics** — sparse macro events (FOMC / CPI / NFP).
  ``economics_v3`` is a Bayesian regime-switching model with R/Stan
  posteriors; the natural pretraining target would be FRED time
  series, but the production model already conditions on those at
  inference time. Self-supervised pretraining would mostly recover
  what the model already encodes via priors.

Dispatcher contract:

* Every supported domain returns exit 0 (so systemd timers don't go
  into failure-loop with ``RestartSec`` retries on intentional stubs)
* Each invocation prints one JSON summary line for cron log
  aggregation; status is one of: ``ok``, ``subprocess_failed``,
  ``stub_module_available``, ``stub_module_missing``, ``dry_run``,
  ``unknown_domain``.
* ``--dry-run`` prints the planned subprocess command without
  invoking it, so operators can copy-paste for manual runs
* Unknown domains exit non-zero — clarifies misconfiguration vs the
  intentional no-op for known-but-unimplemented domains

Usage::

    python scripts/pretrain_runner.py --domain crypto --window-days 30
    python scripts/pretrain_runner.py --domain nfl --window-days 7
    python scripts/pretrain_runner.py --domain equities --dry-run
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
            "--pretrain-only",  # Stage 3f: short-circuit MAE-only run
            "--output",
            _crypto_pretrain_output_dir(window_days),
        ]
    if domain == "equities":
        # Stage 3g: equities --pretrain-only invokes the new
        # EquityMAEPretrainer (domains/equities/pretrainer.py). Output
        # dir is dated so successive runs don't overwrite the encoder
        # the next labeled retrain will consume.
        from datetime import UTC, datetime

        today = datetime.now(UTC).strftime("%Y%m%d")
        return [
            "uv",
            "run",
            "sibyl",
            "train",
            "equities",
            "--pretrain-only",
            "--output",
            f"models/pretrain_equities_{today}_w{window_days}d",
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

    # Stage 3f: focused crypto MAE-only via --pretrain-only flag
    if domain == "crypto":
        cmd = planned_command(domain, window_days)
        logger.info(
            "[pretrain-runner] domain=crypto window_days=%d -- invoking %s",
            window_days,
            " ".join(cmd),
        )
        # MAE-only run is fast (5-15min GPU). 1hr cap is safety margin.
        run_summary = _run_subprocess(cmd, timeout_s=3500)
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

    # Stage 3g: real equity MAE pretrainer via --pretrain-only flag.
    # Loads (ticker, date) feature matrix, reshapes per-ticker history
    # into sliding windows, runs MaskedAutoencoderNetwork via the new
    # EquityMAEPretrainer module. Encoder weights save to
    # models/<output>/equities_pretrained_encoder.pt.
    if domain == "equities":
        cmd = planned_command(domain, window_days)
        logger.info(
            "[pretrain-runner] domain=equities window_days=%d -- invoking %s",
            window_days,
            " ".join(cmd),
        )
        # Equity MAE on ~500 tickers × window_days × n_features is a
        # bigger workload than crypto's; same 1hr safety cap.
        run_summary = _run_subprocess(cmd, timeout_s=3500)
        status = "ok" if run_summary["returncode"] == 0 else "subprocess_failed"
        return {
            "domain": "equities",
            "status": status,
            "stage": "3g",
            "window_days": window_days,
            "command": cmd,
            "returncode": run_summary["returncode"],
            "stderr_tail": run_summary.get("stderr_tail", ""),
        }

    # NFL / MLB / NHL / Weather / Economics — pretrainer intentionally
    # stubbed (see module docstring rationale). Surface the same
    # JSON shape so the timer journal is greppable.
    _RATIONALE: dict[str, str] = {
        "nfl": "point-event predictions (per-game); no sequence structure for MAE",
        "mlb": "point-event predictions (per-game); no sequence structure for MAE",
        "nhl": "point-event predictions (per-game); no sequence structure for MAE",
        "weather": "weather_v2 already does GFS bias correction; MAE marginal until v2 IC stalls",
        "economics": "economics_v3 already conditions on FRED priors; MAE redundant",
    }
    rationale = _RATIONALE.get(domain, "no pretrainer module")
    logger.info(
        "[pretrain-runner] domain=%s window_days=%d -- intentional stub: %s",
        domain,
        window_days,
        rationale,
    )
    return {
        "domain": domain,
        "status": "stub_module_missing",
        "stage": "3h",
        "window_days": window_days,
        "rationale": rationale,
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
