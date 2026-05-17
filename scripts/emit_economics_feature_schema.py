#!/usr/bin/env python3
"""Emit ``feature_schema.json`` for the economics domain (Phase B #22, audit F3).

Economics is the only domain without a Python trainer — its production model is
a Bayesian posterior trained via R/Stan, with the Python side delegating to
``EconomicsBayesianExpert``. There's no ``trainer.fit()`` call site to attach
the schema-write to, so this script writes it as a separate operator action.

The schema is sourced from :py:meth:`EconomicsFeatureExtractor._empty_features`
— the canonical list of feature names the extractor emits on every prediction.
``nullable=True`` matches the extractor's "every key present, NaN when missing"
contract.

Run once per economics model directory whenever the canonical feature list
changes (rare — typically only when a new FRED series joins the extractor).

Usage
-----
::

    uv run python scripts/emit_economics_feature_schema.py \\
        --model-dir models/economics_bayesian_v3

    # Or all economics models in the registry:
    uv run python scripts/emit_economics_feature_schema.py --all

Exit codes
----------
0  — schema written (or already up-to-date when ``--check`` is passed)
1  — model_dir does not exist, or ``--check`` finds drift
2  — unexpected error
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))


def _build_schema(model_dir: Path) -> dict:
    """Construct the FeatureSchema dict for the economics extractor."""
    from sibyl.domains.economics.features import EconomicsFeatureExtractor
    from sibyl.models.feature_schema import FeatureSchema, FeatureSpec

    extractor = EconomicsFeatureExtractor()
    # Internal helper returns ``{name: NaN}`` — the canonical feature list.
    empty = extractor._empty_features()  # noqa: SLF001 - documented contract
    schema = FeatureSchema(
        model_id=model_dir.name,
        model_version="bayesian-v3",
        features=[FeatureSpec(name=n, dtype="float", nullable=True) for n in empty],
    )
    return schema.to_dict()


def _registered_economics_dirs() -> list[Path]:
    """Find every economics model_dir from the registry, fall back to glob."""
    registry_path = REPO_ROOT / "models" / "registry.json"
    if not registry_path.is_file():
        return sorted((REPO_ROOT / "models").glob("economics_*"))
    try:
        reg = json.loads(registry_path.read_text())
    except json.JSONDecodeError:
        return sorted((REPO_ROOT / "models").glob("economics_*"))
    dirs: list[Path] = []
    for _model_id, entry in reg.items():
        if not isinstance(entry, dict):
            continue
        if entry.get("domain") != "economics":
            continue
        path = entry.get("path")
        if not path:
            continue
        candidate = Path(path)
        if candidate.is_dir():
            dirs.append(candidate)
    return dirs


def _write_or_check(model_dir: Path, *, check: bool) -> int:
    from sibyl.models.feature_schema import SCHEMA_NAME

    if not model_dir.is_dir():
        print(f"ERROR: model_dir not found: {model_dir}", file=sys.stderr)
        return 1

    desired = _build_schema(model_dir)
    target = model_dir / SCHEMA_NAME

    if check:
        if not target.is_file():
            print(f"DRIFT: {target} missing")
            return 1
        actual = json.loads(target.read_text())
        # Compare ignoring written_at (timestamp drift is fine).
        a = {k: v for k, v in actual.items() if k != "written_at"}
        d = {k: v for k, v in desired.items() if k != "written_at"}
        if a != d:
            print(f"DRIFT: {target} differs from canonical extractor schema")
            return 1
        print(f"OK: {target}")
        return 0

    target.write_text(json.dumps(desired, indent=2))
    print(f"wrote {target} ({len(desired['features'])} features)")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    grp = p.add_mutually_exclusive_group(required=True)
    grp.add_argument("--model-dir", type=Path, help="Single economics model directory.")
    grp.add_argument(
        "--all",
        action="store_true",
        help="Emit schema for every economics model registered in models/registry.json.",
    )
    p.add_argument(
        "--check",
        action="store_true",
        help="Don't write — just verify the on-disk schema matches the extractor.",
    )
    args = p.parse_args(argv)

    targets: list[Path] = []
    if args.model_dir:
        targets = [args.model_dir]
    else:
        targets = _registered_economics_dirs()
        if not targets:
            print("no economics models found in registry", file=sys.stderr)
            return 1

    rc = 0
    for d in targets:
        rc |= _write_or_check(d, check=args.check)
    return rc


if __name__ == "__main__":
    sys.exit(main())
