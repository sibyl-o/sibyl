"""Register ``crypto_v18`` (Student-t tail density) in the model registry.

v18 is an ANALYTIC model — a per-asset Student-t tail-density fit produced by
``scripts/fit_crypto_v18_density.py`` (see docs/superpowers/specs/
2026-07-17-... crypto v18 design), not a deep-learning expert. Its
``ModelEntry.tags`` is deliberately ``[]`` (no ``"dl_expert"`` tag) so it never
counts toward ``sibyl.learning.adr005_gate.count_dl_experts()`` — the counter
that gates the DirichletStacker re-enable, deep-hedger NN unfreeze, and PPO RL
execution agent (ADR-005 §5).

Read-only w.r.t. the model artifact itself; this script only writes a registry
entry. Does not touch the live/paper serving path — v18 stays behind the
``SIBYL_CRYPTO_V18_DENSITY`` flag (default off) until Phase C shadow-proves it.
"""

from __future__ import annotations

import argparse
import sys
from datetime import UTC, datetime

from sibyl.models.registry import ModelEntry, ModelRegistry

MODEL_ID = "crypto_v18"
DOMAIN = "crypto"


def register_crypto_v18(
    *,
    registry: ModelRegistry,
    model_dir: str = "models/crypto_v18",
    version: int = 18,
    status: str = "shadow_production",
) -> ModelEntry:
    """Build + register the ``crypto_v18`` registry entry.

    Injectable (``registry`` is a parameter, not constructed here) so tests can
    pass a fake. Idempotent: ``ModelRegistry.register`` upserts by ``model_id``,
    so re-running just re-writes the same entry (registered_at/trained_at
    advance to "now" on each call — that is intentional re-registration
    behavior, matching every other registration script in ``scripts/``).
    """
    now = datetime.now(UTC).isoformat()
    entry = ModelEntry(
        model_id=MODEL_ID,
        domain=DOMAIN,
        version=version,
        path=model_dir,
        status=status,
        trained_at=now,
        registered_at=now,
        n_features=0,  # analytic (loc, c, nu) per asset — not a feature-vector model
        description=(
            "Student-t tail density (per-asset loc/c/nu params, "
            "scripts/fit_crypto_v18_density.py) — analytic, NOT a DL expert."
        ),
        tags=[],  # deliberately NOT "dl_expert" — see module docstring
    )
    registry.register(entry)
    return entry


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Register crypto_v18 (Student-t density) in the registry"
    )
    ap.add_argument("--model-dir", default="models/crypto_v18")
    ap.add_argument("--version", type=int, default=18)
    ap.add_argument("--status", default="shadow_production")
    ap.add_argument("--registry-path", default="models/registry.json")
    args = ap.parse_args(argv)

    registry = ModelRegistry(path=args.registry_path)
    entry = register_crypto_v18(
        registry=registry,
        model_dir=args.model_dir,
        version=args.version,
        status=args.status,
    )
    print(
        f"registered {entry.model_id} "
        f"(domain={entry.domain}, status={entry.status}, path={entry.path})"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
