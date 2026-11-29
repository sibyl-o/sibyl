"""Deprecate registry rows that are not models (2026-11-28). Never deletes.

Two classes, each with its evidence printed per row:

* TEST FIXTURES in the production registry: ``ancient_fail``, ``recent_fail`` and
  ``crypto_fail_old``, the ids ``tests/unit/scripts/test_cleanup_models.py`` registers.
  On gmk all three are crypto rows with status ``failed`` and ``models/<id>`` paths
  (registry read 2026-11-28).
* A ``/tmp`` path that no longer exists: the autopilot wrote its candidates under the
  tempdir (``retrain_loop.run_once``), and gmk's ``/tmp`` is a tmpfs a reboot wipes. On gmk
  17 of 1173 rows pointed under ``/tmp`` and none of the 17 paths existed (2026-11-28). A
  ``/tmp`` path that still exists is reported and left: it is not junk yet.

A row already ``deprecated`` is counted and left. A row that is ``production``,
``shadow_production`` or ``paper_active`` is never moved here: it serves or is under
trial, so it is printed as HELD for an operator.

DRY RUN by default. ``--apply`` moves each row with ``ModelRegistry.transition``
(conditional on the status and version read, one transaction per row on PG, with the
reason in ``model_registry_transitions``) to ``deprecated``. ``--apply`` refuses the json
backend: the registry of record on gmk is PG (ADR-011). Run it from the repo root, so a
relative path is read where the books read it.

    set -a; . /etc/sibyl/env; set +a
    .venv/bin/python scripts/deprecate_registry_junk.py            # dry run
    .venv/bin/python scripts/deprecate_registry_junk.py --apply
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sibyl.models.registry import ModelRegistry

FIXTURE_IDS: tuple[str, ...] = ("ancient_fail", "recent_fail", "crypto_fail_old")
FIXTURE_SOURCE = "tests/unit/scripts/test_cleanup_models.py"
HELD_STATUSES = frozenset({"production", "shadow_production", "paper_active"})
WRITTEN_BY = "scripts/deprecate_registry_junk.py"


@dataclass(frozen=True)
class Junk:
    model_id: str
    domain: str
    status: str
    version: int
    path: str
    kind: str  # "fixture" | "tmp_path"
    path_exists: bool

    @property
    def reason(self) -> str:
        if self.kind == "fixture":
            return f"test fixture row ({FIXTURE_SOURCE}) in the production registry"
        return f"path {self.path} is under /tmp and no longer exists (tmpfs, wiped on reboot)"

    @property
    def action(self) -> str:
        if self.status == "deprecated":
            return "already deprecated"
        if self.status in HELD_STATUSES:
            return f"HELD ({self.status}: an operator decides)"
        if self.kind == "tmp_path" and self.path_exists:
            return "left (the /tmp path still exists)"
        return "deprecate"

    def line(self) -> str:
        return (
            f"{self.model_id}: {self.action} | {self.kind} | domain={self.domain} "
            f"status={self.status} v{self.version} | path={self.path} "
            f"(exists={self.path_exists})"
        )


def _exists(path: str) -> bool:
    try:
        Path(path).stat()
    except FileNotFoundError:
        return False
    except OSError:
        return True  # cannot tell: never junk on a guess
    return True


def find_junk(registry: Any) -> tuple[list[Junk], int]:
    """The junk rows, and N, every row."""
    rows = registry.list_all()
    out: list[Junk] = []
    for e in rows:
        if e.model_id in FIXTURE_IDS:
            kind = "fixture"
        elif str(e.path).startswith("/tmp/"):
            kind = "tmp_path"
        else:
            continue
        out.append(
            Junk(
                model_id=e.model_id,
                domain=e.domain,
                status=e.status,
                version=int(e.version),
                path=str(e.path),
                kind=kind,
                path_exists=bool(e.path) and _exists(str(e.path)),
            )
        )
    return out, len(rows)


def apply(registry: Any, junk: list[Junk]) -> tuple[list[str], list[str]]:
    moved: list[str] = []
    refused: list[str] = []
    for j in junk:
        if j.action != "deprecate":
            continue
        ok = registry.transition(
            j.model_id,
            version=j.version,
            expected=j.status,
            to="deprecated",
            by=WRITTEN_BY,
            reason=j.reason,
        )
        (moved if ok else refused).append(j.model_id)
    return moved, refused


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--apply", action="store_true", help="write (default: dry run)")
    args = ap.parse_args(argv)

    registry = ModelRegistry()
    junk, n = find_junk(registry)
    print(f"registry backend: {registry._backend}")
    for kind in ("fixture", "tmp_path"):
        rows = [j for j in junk if j.kind == kind]
        todo = sum(j.action == "deprecate" for j in rows)
        print(f"{kind}: {len(rows)} of {n} rows; {todo} to deprecate")
        for j in rows:
            print("  " + j.line())
    if not args.apply:
        print("DRY RUN: nothing written. Re-run with --apply to deprecate the rows above.")
        return 0
    if registry._backend != "pg":
        print(f"refusing --apply on the {registry._backend} backend: the registry of record is PG")
        return 2
    moved, refused = apply(registry, junk)
    print(f"deprecated {len(moved)} of {sum(j.action == 'deprecate' for j in junk)} rows")
    for model_id in refused:
        print(f"  not moved (status or version changed since read): {model_id}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
