#!/usr/bin/env python3
"""Write the v4 falsifier's frozen manifest (§7 step 3, correction (8)), which the one scoring
batch binds to before it decodes any TEST row.

Every value is computed from files, never typed: the dataset build commit (given), the frozen
export directory, the TEST and TRAIN′ files' sha256, β from the fit's output, the git blob shas of
the scoring files AS EXPORTED (the scorer, stats and members), and the export's uv.lock sha256.
FALSIFIER_FROZEN.txt records this manifest's own sha256.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

BOUND = (
    "scripts/weather_v4_score.py",
    "src/sibyl/research/weather_v4/stats.py",
    "src/sibyl/research/weather_v4/members.py",
)


def git_blob_sha(path: Path) -> str:
    data = path.read_bytes()
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def build(commit: str, frozen: Path, test: Path, train: Path, fit: Path) -> dict:
    frozen = frozen.resolve()
    beta = json.loads(fit.read_text())["beta"]
    return {
        "dataset_build_commit": commit,
        "frozen_dir": str(frozen),
        "test_sha256": sha256(test),
        "train_sha256": sha256(train),
        "fit_sha256": sha256(fit),
        "beta": [float(beta[0]), float(beta[1])],
        "blob_sha": {rel: git_blob_sha(frozen / rel) for rel in BOUND},
        "uv_lock_sha256": sha256(frozen / "uv.lock"),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("--commit", required=True)
    ap.add_argument("--frozen", required=True, type=Path)
    ap.add_argument("--test", required=True, type=Path)
    ap.add_argument("--train", required=True, type=Path)
    ap.add_argument("--fit", required=True, type=Path)
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args(argv)
    if args.out.exists():
        print(f"refusing: {args.out} exists", file=sys.stderr)
        return 1
    manifest = build(args.commit, args.frozen, args.test, args.train, args.fit)
    with open(args.out, "x") as fh:
        fh.write(json.dumps(manifest, indent=1, sort_keys=True) + "\n")
    print(sha256(args.out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
