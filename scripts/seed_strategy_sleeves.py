#!/usr/bin/env python3
"""Seed the Phase-4 dormant-strategy sleeves — fail-closed pre-registration.

For each ACTIVE manifest row (configs/strategy_manifest.toml):
  * OCaml rows: assert configs/paper_alpaca_<name>.toml exists (REFUSE loudly
    otherwise), register the seed trial in PG strategy_trials (global n_trials,
    idempotent), then ``systemctl --user enable --now sibyl-strat@<name>``.
  * Python rows: register the seed trial only (their runner is the existing
    paper service / the sibyl-strat-returns oneshot, not a template instance).

Idempotent: re-running re-enables already-enabled units (a no-op) and the seed
trial insert is ON CONFLICT DO NOTHING. FAIL-LOUD: a bad manifest, a missing
config, a DB error, or a failing systemctl exits non-zero — this is operator
tooling, never fail-soft. ``--dry-run`` prints the plan and writes NOTHING.

Usage:
    uv run python scripts/seed_strategy_sleeves.py --dry-run
    uv run python scripts/seed_strategy_sleeves.py
    uv run python scripts/seed_strategy_sleeves.py --only dispersion
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from sibyl.trading.sleeves.manifest import (
    DEFAULT_MANIFEST_PATH,
    ManifestRow,
    get_active,
    load_manifest,
)

OCAML_CONFIG_TEMPLATE = "configs/paper_alpaca_{name}.toml"
UNIT_TEMPLATE = "sibyl-strat@{name}.service"


@dataclass(frozen=True)
class SeedAction:
    strategy: str
    domain: str
    unit: str | None
    config_path: str | None


def plan_seed(
    rows: list[ManifestRow],
    *,
    config_exists: Callable[[str], bool],
) -> list[SeedAction]:
    """Pure planner: active manifest rows -> seed actions. Fail-CLOSED."""
    actions: list[SeedAction] = []
    for row in get_active(rows):
        if row.runner == "ocaml":
            cfg = OCAML_CONFIG_TEMPLATE.format(name=row.name)
            if not config_exists(cfg):
                raise SystemExit(
                    f"seed REFUSED: active manifest row {row.name!r} has no config at {cfg}"
                )
            actions.append(
                SeedAction(row.name, row.domain, UNIT_TEMPLATE.format(name=row.name), cfg)
            )
        else:
            actions.append(SeedAction(row.name, row.domain, None, None))
    return actions


def _enable_unit(unit: str) -> None:
    subprocess.run(["systemctl", "--user", "enable", "--now", unit], check=True)


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--manifest", default=str(DEFAULT_MANIFEST_PATH))
    p.add_argument("--only", default=None, help="seed a single strategy by manifest name")
    p.add_argument("--dry-run", action="store_true", help="print the plan; write nothing")
    args = p.parse_args()

    rows = load_manifest(Path(args.manifest))  # ManifestError -> loud non-zero exit
    actions = plan_seed(rows, config_exists=lambda c: Path(c).exists())
    if args.only is not None:
        actions = [a for a in actions if a.strategy == args.only]
        if not actions:
            raise SystemExit(
                f"seed REFUSED: {args.only!r} is not an ACTIVE manifest row "
                f"(pre-registration is mandatory)"
            )

    if args.dry_run:
        for a in actions:
            unit = a.unit or "(python runner — trial registration only)"
            print(f"DRY-RUN would seed {a.strategy:<20} domain={a.domain:<8} {unit}")
        print(f"DRY-RUN {len(actions)} strategies; no trials registered, no units enabled")
        return 0

    from sibyl.db import get_db
    from sibyl.research.strategy_trials import current_n_trials, register_seed_trial

    db = get_db()  # from_env-configured shared pool — NOT bare SibylDatabase()
    for a in actions:
        inserted = register_seed_trial(db, strategy=a.strategy, domain=a.domain)
        print(f"trial {'REGISTERED' if inserted else 'already registered'}: {a.strategy}")
        if a.unit is not None:
            _enable_unit(a.unit)
            print(f"unit enabled: {a.unit}")
    print(f"global n_trials = {current_n_trials(db)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
