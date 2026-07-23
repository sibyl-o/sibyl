"""Registry-tier wiring guard (flywheel actuation close, 2026-07-23).

Twice now, a promotable registry status has been added with a promotion EDGE
but no CONSUMER on any serving surface — a label the flywheel writes and
nothing reads:

* ``shadow_production`` pre-WS1: ``get_production()`` excluded it and nothing
  else called its accessor → auto-promotion changed nothing (the ADR-021
  "earns $0 by construction" seam).
* ``paper_active`` post-WS1: the ``shadow_production → paper_active`` canary
  edge shipped (retrain_loop Edge A), but every paper config resolved
  ``@production`` → ``get_production()`` and the tier's only reader was the
  promotion state machine itself — the same dead seam, one tier down.

This guard makes that failure class a CI red: every promotable tier's accessor
must have at least one call site OUTSIDE the promotion/observability machinery
(a serving surface — factory, execution, trading, domains). It would have
caught both incidents.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

SRC = Path(__file__).resolve().parents[3] / "src" / "sibyl"
CONFIGS = Path(__file__).resolve().parents[3] / "configs"

# Modules that WRITE, audit, or observe tier labels. A call site here does not
# prove the tier is served — the whole failure class is "the promotion
# machinery talks to itself."
_PROMOTION_MACHINERY = (
    "models/",  # the registry itself (+ registry_diff)
    "autopilot/",  # promotion edges, canary state machine, gates
    "auditing/",  # observability checks
    "monitoring/",  # observability (paper_soak, measurement_health)
    "supervisor/",  # retrain oversight
)

# Pure operator-inspection CLIs: printing a tier is not serving it.
_INSPECTION_ONLY = ("cli/models_cli.py", "cli/autopilot_cli.py")

# Tier accessor → why a serving reader must exist. get_live_production is
# DELIBERATELY absent: ADR-021 left it dark so future live wiring is forced
# through the live_validated stamp + operator sign-off — do NOT "fix" that by
# adding a reader, and do NOT add it to this map.
_TIER_ACCESSORS = {
    "get_production": "production is served by @production-following paper books",
    "get_shadow_production": "shadow_production is scored by the ShadowForecaster seam",
    "get_paper_active": (
        "paper_active is served by @paper_active-following paper books "
        "(the WS1 actuation wire — its absence was the second dead seam)"
    ),
}


def _serving_callers(accessor: str) -> list[str]:
    out: list[str] = []
    for p in SRC.rglob("*.py"):
        rel = p.relative_to(SRC).as_posix()
        if rel.startswith(_PROMOTION_MACHINERY) or rel in _INSPECTION_ONLY:
            continue
        if f".{accessor}(" in p.read_text(encoding="utf-8"):
            out.append(rel)
    return sorted(out)


def test_every_promotable_tier_has_a_serving_reader() -> None:
    missing = {
        accessor: why for accessor, why in _TIER_ACCESSORS.items() if not _serving_callers(accessor)
    }
    assert not missing, (
        "Promotable registry tier(s) with NO reader outside the promotion "
        "machinery — a label the flywheel writes and nothing serves (the "
        f"shadow_production/paper_active dead-seam class): {missing}"
    )


def test_paper_active_wire_reaches_the_factory() -> None:
    """The specific WS1-close wire: the factory (the paper serving surface)
    must be among paper_active's readers — not just 'somewhere outside the
    machinery'."""
    callers = _serving_callers("get_paper_active")
    assert any("factory" in c for c in callers), (
        f"get_paper_active readers {callers} do not include the factory — "
        "the @paper_active sentinel resolution has been unwired"
    )


def test_paper_crypto_follows_the_paper_ladder() -> None:
    """Config-level regression: paper_crypto.toml stays on @paper_active (the
    actuation flip). If this is ever reverted to a pin, the crypto ladder's
    middle rung goes dead again — do that only with an ADR."""
    data = tomllib.loads((CONFIGS / "paper_crypto.toml").read_text())
    assert data["domains"]["crypto"]["model_dir"] == "@paper_active"


def test_live_crypto_stays_pinned() -> None:
    """Safety twin: the live book must NOT follow any registry sentinel
    (defense-in-depth alongside TestLiveConfigsRegistryIndependence)."""
    data = tomllib.loads((CONFIGS / "live_crypto.toml").read_text())
    md = data["domains"]["crypto"]["model_dir"]
    assert md.startswith("models/"), f"live_crypto model_dir must be a pin, got {md!r}"
