#!/usr/bin/env python
"""A7 pre-launch artifact generator (§5 step 4) — runs the certified
sweep (P-A7-6a) and the prelaunch bundle (P-A7-6b: envelope equality,
§2.9 decision MC, slot budget, extension independence, η freeze) against
the pinned run-3 geometry and writes both artifacts as JSON for the
freeze record.

Exit contract: 0 = artifacts written AND every launch gate is green
(sweep verdict "satisfiable" with an empty launch_blocked_by; bundle ok);
2 = artifacts written but a gate is NOT green — the freeze record must
not be completed and α_pass / the leg set is re-adjudicated per the
amendment; 1 = structural error. The freeze script consumes the JSON,
never this process's stdout.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from dataclasses import asdict
from pathlib import Path


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out-dir", default="data/research/rsi_run4_a7/prelaunch")
    ap.add_argument("--geometry", default="data/research/rsi_run3/rsi_geometry.npz")
    ap.add_argument("--base-seed", type=int, default=20260828)
    ap.add_argument("--n-mc", type=int, default=20_000)
    ap.add_argument(
        "--workers",
        type=int,
        default=max(1, (os.cpu_count() or 2) - 2),
        help="parallel sweep workers (per-point evals are independent and "
        "deterministic; the artifact is identical for any worker count)",
    )
    args = ap.parse_args()

    from sibyl.research.rsi_experiment.a7_prelaunch import prelaunch_bundle
    from sibyl.research.rsi_experiment.a7_sweep import run_certified_sweep

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from rsi_build_geometry import load_geometry  # the run-3 loader, verbatim

    geometry = Path(args.geometry)
    if not geometry.exists():
        print(f"geometry artifact missing: {geometry}", file=sys.stderr)
        return 1
    batch, geom = load_geometry(str(geometry))

    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)

    print(f"running the certified sweep (grid × block worlds, {args.workers} workers) …")
    sweep = run_certified_sweep(geom, batch, base_seed=args.base_seed, n_workers=args.workers)
    sweep_doc = asdict(sweep)
    sweep_doc["provenance"] = {
        "script_sha256": _file_sha256(Path(__file__)),
        "geometry_sha256": _file_sha256(geometry),
        "base_seed": args.base_seed,
    }
    (out / "sweep_artifact.json").write_text(json.dumps(sweep_doc, indent=2) + "\n")
    print(
        f"sweep verdict: {sweep.verdict}"
        + (f" (blocked by {sweep.launch_blocked_by})" if sweep.launch_blocked_by else "")
    )

    print(f"running the prelaunch bundle (decision MC n={args.n_mc}) …")
    bundle = prelaunch_bundle(
        mc_seed=args.base_seed, independence_seed=args.base_seed + 1, n_mc=args.n_mc
    )
    bundle["provenance"] = {
        "script_sha256": _file_sha256(Path(__file__)),
        "base_seed": args.base_seed,
        "n_mc": args.n_mc,
    }
    (out / "prelaunch_bundle.json").write_text(json.dumps(bundle, indent=2) + "\n")
    print(f"bundle ok: {bundle['ok']}")

    gates_green = (
        sweep.verdict == "satisfiable" and not sweep.launch_blocked_by and bool(bundle["ok"])
    )
    if not gates_green:
        print(
            "PRE-LAUNCH GATES NOT GREEN — the freeze record must not be "
            "completed; re-adjudicate per the amendment (sweep verdict "
            f"{sweep.verdict!r}, blocked {sweep.launch_blocked_by}, "
            f"bundle ok {bundle['ok']})",
            file=sys.stderr,
        )
        return 2
    print("pre-launch gates GREEN — artifacts ready for the freeze record")
    return 0


if __name__ == "__main__":
    sys.exit(main())
