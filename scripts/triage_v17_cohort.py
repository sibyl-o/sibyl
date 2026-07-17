"""Read-only Phase-1 viability triage for the v17 crypto DL cohort.
See docs/superpowers/specs/2026-07-17-v17-cohort-triage-design.md. Classifies each
model by whether it discriminates strike (clean vs interleaved construction, in-dist
vs serving-OOD). Writes ONE research JSON; never touches a model or the serving path."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class CohortMember:
    model_id: str
    architecture: str


def enumerate_cohort(config_path: str | Path) -> list[CohortMember]:
    data = tomllib.loads(Path(config_path).read_text())
    return [CohortMember(m["model_id"], m["architecture"]) for m in data.get("member", [])]
