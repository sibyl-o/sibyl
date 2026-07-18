"""Compare JSON and PG model registries, surface drift.

The model registry has two backends (`models/registry.json` and the
`model_registry` PostgreSQL table) selected at runtime via
``SIBYL_REGISTRY_BACKEND``. Initial backfill is one-shot via
``scripts/migrate_json_to_pg.py``; no continuous sync runs after that.

When operators promote/demote/deprecate models on gmk through the PG
backend, the JSON file goes stale. The 2026-05-15 pipeline audit found
``economics_bayesian_v3`` marked ``deprecated`` in JSON while
``sibyl-paper-economics.service`` was actively running — the audit
couldn't tell whether PG had v3 as ``production`` (JSON stale) or
whether the trader was running model-less on the rule-based fallback.

This module produces the diff. Callers decide severity from the diff's
shape (the auditing check and the operator-facing script use different
thresholds).
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# Statuses where a mismatch matters for live routing. If either side
# disagrees on `production`/`shadow_production`, the trader could be
# running off a stale model — that's the BLOCK_DEPLOY case.
# Trader-serving statuses (a JSON/PG drift on any of these can misroute a
# trader). Includes paper_active (WS1) — a drift on the paper-active tier
# affects which model the PAPER surface serves.
LIVE_STATUSES: frozenset[str] = frozenset({"production", "shadow_production", "paper_active"})


@dataclass(frozen=True)
class ModelDrift:
    """One model whose JSON and PG status disagree."""

    model_id: str
    domain: str
    json_status: str | None  # None == not in JSON
    pg_status: str | None  # None == not in PG

    @property
    def involves_live(self) -> bool:
        """True if either side claims production/shadow_production."""
        return (self.json_status in LIVE_STATUSES) or (self.pg_status in LIVE_STATUSES)

    @property
    def kind(self) -> str:
        if self.json_status is None:
            return "only_in_pg"
        if self.pg_status is None:
            return "only_in_json"
        return "status_mismatch"


@dataclass
class RegistryDiff:
    """Result of comparing the JSON registry with the PG registry.

    ``pg_available=False`` means the PG backend couldn't be queried
    (off-host, no driver, no env vars). The diff is then a one-sided
    JSON-only dump — callers should treat as INFO, not WARN.
    """

    pg_available: bool
    json_count: int = 0
    pg_count: int = 0
    drifts: list[ModelDrift] = field(default_factory=list)
    pg_error: str = ""

    def filter(self, *, domain: str | None = None) -> RegistryDiff:
        if domain is None:
            return self
        return RegistryDiff(
            pg_available=self.pg_available,
            json_count=self.json_count,
            pg_count=self.pg_count,
            drifts=[d for d in self.drifts if d.domain == domain],
            pg_error=self.pg_error,
        )

    def live_drifts(self) -> list[ModelDrift]:
        return [d for d in self.drifts if d.involves_live]

    def has_block_deploy(self) -> bool:
        return bool(self.live_drifts())

    def has_any_drift(self) -> bool:
        return bool(self.drifts)


def _load_json_registry(path: Path) -> dict[str, dict[str, Any]]:
    """Load models/registry.json into a {model_id: entry} dict.

    Returns an empty dict if the file is missing — callers decide
    whether that's an error.
    """
    if not path.is_file():
        return {}
    raw = json.loads(path.read_text())
    if not isinstance(raw, dict):
        msg = f"{path} top-level is not a dict (got {type(raw).__name__})"
        raise ValueError(msg)
    return raw


def _load_pg_registry(db: Any) -> dict[str, dict[str, Any]]:
    """Fetch (model_id, domain, status) from PG `model_registry`.

    Uses a minimal projection; we don't need full ModelEntry hydration
    for the diff. ``db`` is a ``SibylDatabase`` or compatible
    duck-typed object exposing ``fetch_all_dicts``.
    """
    rows = db.fetch_all_dicts("SELECT model_id, domain, status FROM model_registry")
    return {r["model_id"]: r for r in rows}


def compare_backends(
    *,
    json_path: Path | str = "models/registry.json",
    db: Any | None = None,
) -> RegistryDiff:
    """Compare JSON and PG model registries.

    Args:
        json_path: Path to ``models/registry.json``.
        db: Optional ``SibylDatabase`` instance. If ``None``, this
            function attempts ``sibyl.db.get_db()``; if that fails (no
            psycopg2, no DB host, etc.), the diff returns
            ``pg_available=False`` with a one-sided summary.
    """
    json_path = Path(json_path)
    json_entries = _load_json_registry(json_path)

    if db is None:
        # Defer the import so the JSON-only path never requires psycopg2.
        try:
            from sibyl.db import get_db  # type: ignore

            db = get_db()
        except Exception as exc:  # noqa: BLE001 — any failure is degraded mode
            return RegistryDiff(
                pg_available=False,
                json_count=len(json_entries),
                pg_count=0,
                pg_error=f"{type(exc).__name__}: {exc}"[:200],
            )

    try:
        pg_entries = _load_pg_registry(db)
    except Exception as exc:  # noqa: BLE001
        return RegistryDiff(
            pg_available=False,
            json_count=len(json_entries),
            pg_count=0,
            pg_error=f"{type(exc).__name__}: {exc}"[:200],
        )

    drifts: list[ModelDrift] = []
    all_ids = set(json_entries) | set(pg_entries)
    for mid in sorted(all_ids):
        j = json_entries.get(mid)
        p = pg_entries.get(mid)
        j_status = j.get("status") if j else None
        p_status = p.get("status") if p else None
        if j_status == p_status:
            continue
        domain = (j or {}).get("domain") or (p or {}).get("domain") or ""
        drifts.append(
            ModelDrift(
                model_id=mid,
                domain=domain,
                json_status=j_status,
                pg_status=p_status,
            )
        )

    return RegistryDiff(
        pg_available=True,
        json_count=len(json_entries),
        pg_count=len(pg_entries),
        drifts=drifts,
    )


def active_backend() -> str:
    """Return the currently-selected registry backend (env-driven).

    Lifts the same default the registry uses so callers can tell
    operators which backend production actually reads. Pure helper —
    no I/O.
    """
    return os.getenv("SIBYL_REGISTRY_BACKEND", "json")
