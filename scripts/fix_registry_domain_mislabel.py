"""Re-file registry rows whose domain disagrees with their own evidence (2026-11-28).

The scanner (``models/registry.py::_scan_nfl_model``) matched a domain PREFIX and
defaulted to ``nfl``; the autopilot names its candidates ``sibyl_autopilot_<domain>_<ts>``,
which start with no domain; and the mlb and nhl trainers wrote no ``domain`` into
metadata.json. On gmk that filed 27 of the 50 ``sibyl_autopilot_*`` rows under nfl (9 mlb,
18 nhl; registry read 2026-11-28). The code is fixed; this script repairs the rows.

A row's evidence, in the order it is trusted:

1. ``metadata.json``'s ``domain`` at the row's path (the trainer's own record), when the
   file is there and names one;
2. the one domain its ``model_id`` names as a token;
3. the one domain a directory of its path is named.

A row is re-filed when that evidence names exactly one domain and it is not the recorded
one. Metadata naming one domain while the id names another is a CONFLICT: printed, never
written. Rows of a domain the evidence cannot speak for (``hedging``, ``rstrat``) are left.
A row in a serving tier (``production``, ``shadow_production``, ``paper_active``) is
HELD: printed, never written. Re-filing it would move a domain's serving row (and a
paper_active one can collide with the one-per-domain index); an operator decides.

DRY RUN by default: prints ``X of N`` and the evidence per row. ``--apply`` re-reads each
row, and writes it back through ``ModelRegistry.register`` with only ``domain`` changed
(every other column, the live-validation stamp included, is the row's own). ``--apply``
refuses the json backend: the registry of record on gmk is PG (ADR-011). Run it from the
repo root: a row's relative path (``models/_archive/<id>``) is read from the cwd.

    set -a; . /etc/sibyl/env; set +a
    .venv/bin/python scripts/fix_registry_domain_mislabel.py            # dry run
    .venv/bin/python scripts/fix_registry_domain_mislabel.py --apply
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sibyl.models.registry import ARTIFACT_DOMAINS, ModelRegistry, infer_artifact_domain

#: Rows that serve or are under trial: reported, never re-filed by this script.
HELD_STATUSES = frozenset({"production", "shadow_production", "paper_active"})


@dataclass(frozen=True)
class Evidence:
    model_id: str
    recorded: str
    status: str
    path: str
    metadata: str  # the domain metadata.json names, or why it names none
    id_token: str | None
    path_dir: str | None

    @property
    def metadata_domain(self) -> str | None:
        return self.metadata if self.metadata in ARTIFACT_DOMAINS else None

    @property
    def conflict(self) -> bool:
        return bool(
            self.metadata_domain and self.id_token and self.metadata_domain != self.id_token
        )

    @property
    def inferred(self) -> str | None:
        if self.conflict:
            return None
        return self.metadata_domain or self.id_token or self.path_dir

    @property
    def mislabeled(self) -> bool:
        return self.inferred is not None and self.inferred != self.recorded

    @property
    def held(self) -> bool:
        return self.mislabeled and self.status in HELD_STATUSES

    def line(self) -> str:
        verdict = (
            f"{self.recorded} -> {self.inferred}"
            if self.mislabeled
            else ("CONFLICT (not written)" if self.conflict else self.recorded)
        )
        if self.held:
            verdict += f" HELD ({self.status}: an operator decides)"
        return (
            f"{self.model_id}: {verdict} | metadata.domain={self.metadata} | "
            f"id token={self.id_token or '-'} | path dir={self.path_dir or '-'} | "
            f"status={self.status} | path={self.path}"
        )


def _metadata_domain(path: str) -> str:
    meta = Path(path) / "metadata.json"
    try:
        raw = json.loads(meta.read_text())
    except FileNotFoundError:
        return "no file"
    except (OSError, ValueError) as exc:
        return f"unreadable ({type(exc).__name__})"
    if not isinstance(raw, dict):
        return "not an object"
    value = raw.get("domain")
    if value is None:
        return "absent"
    return str(value)


def evidence_for(entry: Any) -> Evidence:
    return Evidence(
        model_id=entry.model_id,
        recorded=entry.domain,
        status=entry.status,
        path=entry.path,
        metadata=_metadata_domain(entry.path) if entry.path else "no path",
        id_token=infer_artifact_domain(entry.model_id),
        path_dir=infer_artifact_domain("", entry.path) if entry.path else None,
    )


def scan(registry: Any) -> tuple[list[Evidence], int]:
    """Every row's evidence for the rows the evidence speaks for; and N, every row."""
    rows = registry.list_all()
    out = [
        evidence_for(e) for e in rows if e.domain in ARTIFACT_DOMAINS or e.domain in ("", "unknown")
    ]
    return out, len(rows)


def apply(registry: Any, evidence: list[Evidence]) -> tuple[list[str], list[str]]:
    """Re-file each mislabeled row; a row that changed since it was read is skipped."""
    written: list[str] = []
    skipped: list[str] = []
    for ev in evidence:
        domain = ev.inferred
        if not ev.mislabeled or ev.held or domain is None:
            continue
        current = registry.get(ev.model_id)
        if current is None or current.domain != ev.recorded or current.status != ev.status:
            skipped.append(f"{ev.model_id}: changed since it was read")
            continue
        registry.register(dataclasses.replace(current, domain=domain))
        written.append(ev.model_id)
    return written, skipped


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--apply", action="store_true", help="write (default: dry run)")
    args = ap.parse_args(argv)

    registry = ModelRegistry()
    evidence, n = scan(registry)
    bad = [e for e in evidence if e.mislabeled]
    conflicts = [e for e in evidence if e.conflict]
    autopilot = [e for e in evidence if e.model_id.startswith("sibyl_autopilot_")]
    print(f"registry backend: {registry._backend}")
    print(f"{len(bad)} of {n} rows mislabeled (domain disagrees with the row's evidence)")
    print(
        f"  of the {len(autopilot)} sibyl_autopilot_* rows: "
        f"{sum(e.mislabeled for e in autopilot)} mislabeled"
    )
    held = [e for e in bad if e.held]
    print(f"  of which {len(held)} HELD in a serving tier (never written)")
    print(f"{len(conflicts)} of {n} rows with conflicting evidence (never written)")
    for ev in [*bad, *conflicts]:
        print("  " + ev.line())
    if not args.apply:
        print("DRY RUN: nothing written. Re-run with --apply to re-file the rows above.")
        return 0
    if registry._backend != "pg":
        print(f"refusing --apply on the {registry._backend} backend: the registry of record is PG")
        return 2
    written, skipped = apply(registry, evidence)
    print(f"re-filed {len(written)} of {len(bad) - len(held)} rows ({len(held)} held)")
    for why in skipped:
        print(f"  skipped {why}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
