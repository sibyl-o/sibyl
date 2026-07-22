"""Retire the v17 crypto DL cohort — registry untag + tournament deactivation.

Phase B of the crypto-v18 plan (docs/superpowers/specs/2026-07-... crypto v18
design): v18 (analytic Student-t density) supersedes the 5-member v17 DL
cohort (``crypto_{tft,mamba,itransformer,kan,wavenet}_v17``). This script:

1. Strips the ``"dl_expert"`` tag from each v17 entry's registry record, so
   ``sibyl.learning.adr005_gate.count_dl_experts()`` (the DirichletStacker /
   deep-hedger NN / PPO RL gate, ADR-005 §5) drops accordingly.
2. Deactivates each as a tournament challenger (fail-soft — a challenger that
   was never registered in tournament state raises ``KeyError``, which is
   caught and logged rather than aborting the registry untag, the
   load-bearing side of this operation).

Defaults to a DRY RUN (``dry_run=True`` / no ``--apply``) — prints what WOULD
change without writing. Does NOT touch systemd units; those are gmk-operator
actions printed at the end of ``main()``.
"""

from __future__ import annotations

import argparse
import dataclasses
import logging
import sys
from typing import Any

from sibyl.models.registry import ModelRegistry
from sibyl.research.tournament import CryptoTournament

logger = logging.getLogger(__name__)

V17_MODEL_IDS: tuple[str, ...] = (
    "crypto_tft_v17",
    "crypto_mamba_v17",
    "crypto_itransformer_v17",
    "crypto_kan_v17",
    "crypto_wavenet_v17",
)

_GMK_OPERATOR_COMMANDS = (
    "systemctl --user disable --now sibyl-paper-crypto-v17-cohort.service "
    "sibyl-v17-signal-watch.timer",
    "sudo systemctl disable --now sibyl-retrain-dl-experts.timer",
)


def retire_v17(*, registry: Any, tournament: Any, dry_run: bool = True) -> dict[str, Any]:
    """Untag + deactivate the 5 v17 cohort members.

    ``registry`` / ``tournament`` are injected (duck-typed to
    ``ModelRegistry`` / ``Tournament``) so this is testable against fakes.
    Idempotent: once an entry's ``"dl_expert"`` tag is stripped, re-running
    skips it entirely (nothing left to untag or deactivate for that id).
    """
    untagged: list[str] = []
    deactivated: list[str] = []
    not_found: list[str] = []

    for model_id in V17_MODEL_IDS:
        entry = next((e for e in registry.list_all() if e.model_id == model_id), None)
        if entry is None:
            not_found.append(model_id)
            continue
        if "dl_expert" not in (entry.tags or []):
            continue  # already untagged — idempotent no-op

        untagged.append(model_id)
        if not dry_run:
            new_tags = [t for t in entry.tags if t != "dl_expert"]
            registry.register(dataclasses.replace(entry, tags=new_tags))
            try:
                tournament.deactivate_challenger(model_id)
                deactivated.append(model_id)
            except KeyError as exc:
                # The challenger was never registered in tournament state — the
                # ONLY failure mode CryptoTournament.deactivate_challenger raises
                # (it looks the name up in state.challengers and raises KeyError
                # if absent; see research/tournament.py). Narrowed from a bare
                # `except Exception` in panel review: a broad catch here would
                # also swallow a real bug (bad tournament interface, backend
                # exception) as a silent warning while still reporting success
                # via the registry untag. The registry untag above (the side
                # count_dl_experts reads) already happened; don't let this
                # expected, narrow failure mask that success or abort the
                # remaining ids.
                logger.warning("retire_v17: %s not in tournament state: %s", model_id, exc)

    return {
        "untagged": untagged,
        "deactivated": deactivated,
        "dry_run": dry_run,
        "not_found": not_found,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Retire the v17 crypto DL cohort (registry + tournament)"
    )
    ap.add_argument(
        "--apply",
        action="store_true",
        help=(
            "Actually untag + deactivate. Without this flag, dry-run only "
            "(report what WOULD change)."
        ),
    )
    ap.add_argument("--registry-path", default="models/registry.json")
    args = ap.parse_args(argv)

    registry = ModelRegistry(path=args.registry_path)
    tournament = CryptoTournament()
    dry_run = not args.apply

    report = retire_v17(registry=registry, tournament=tournament, dry_run=dry_run)

    label = "DRY RUN — would untag" if dry_run else "untagged"
    print(f"{label}: {report['untagged']}")
    print(f"deactivated: {report['deactivated']}")
    if report["not_found"]:
        print(f"not found in registry: {report['not_found']}")

    if not dry_run:
        print("\nOperator action required on gmk — disable the v17 cohort units:")
        for cmd in _GMK_OPERATOR_COMMANDS:
            print(f"  {cmd}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
