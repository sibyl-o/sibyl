#!/usr/bin/env python3
"""THE ONE scoring batch on TEST (FALSIFIER_PREREG rev 3 §7 step 4). IRREVERSIBLE: it unseals TEST.

BOUND TO THE FROZEN MANIFEST (correction (8)) before any TEST row is decoded. It refuses unless:
- the TEST file's sha256 equals the manifest's, and ``--confirm-unseal`` repeats it (intent);
- this script, ``stats`` and ``members`` are the manifest's git blobs and are loaded from the
  manifest's frozen export;
- the frozen export's ``uv.lock`` sha256 equals the manifest's;
- ``--out`` does not exist (never overwritten).
β comes from the manifest only.

It emits, for M1 and M2: the event gains' μ̂, SE and bootstrap-t LB (§4: circular 3-date blocks,
B = 10,000, PCG64 seeded by the TEST file's sha256), the cost check (§5, integer centicents),
each member's verdict and §6 reason, the decision with the sample floor and its reason, the
source-era report (correction (4)), and ``decision_reading``: the decision plus correction (4)'s
qualifier when every GO-BUILD member's era-T μ̂ misses Δ_min. M2 excludes and counts events with
no surviving mass at β (correction (8)); M1 keeps them. An event without exactly one "yes" leg
is excluded as label_not_unique and counted. An empty sample is a clean NO-GO.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

from sibyl.research.weather_v4 import members as mb
from sibyl.research.weather_v4 import stats as st

QUALIFIER = "not established for the current source"
BOUND_FILES = {
    "scripts/weather_v4_score.py": lambda: Path(__file__),
    "src/sibyl/research/weather_v4/stats.py": lambda: Path(st.__file__),
    "src/sibyl/research/weather_v4/members.py": lambda: Path(mb.__file__),
}


def git_blob_sha(path: Path) -> str:
    data = path.read_bytes()
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def check_binding(manifest: dict, test_bytes: bytes, confirm: str) -> str | None:
    """None if bound, else the reason to refuse. Reads no TEST row."""
    digest = hashlib.sha256(test_bytes).hexdigest()
    if digest != manifest["test_sha256"]:
        return "the TEST file is not the frozen one"
    if confirm != digest:
        return "--confirm-unseal is not the TEST file's sha256"
    frozen = Path(manifest["frozen_dir"]).resolve()
    if set(manifest["blob_sha"]) != set(BOUND_FILES):
        return "the manifest does not bind exactly the scoring files"
    for rel, locate in BOUND_FILES.items():
        path = locate().resolve()
        if frozen not in path.parents:
            return f"{rel} is not loaded from the frozen export"
        if git_blob_sha(path) != manifest["blob_sha"][rel]:
            return f"{rel} is not the frozen blob"
    lock = frozen / "uv.lock"
    if (
        not lock.exists()
        or hashlib.sha256(lock.read_bytes()).hexdigest() != manifest["uv_lock_sha256"]
    ):
        return "the frozen uv.lock does not match"
    return None


def score(rows: list[dict], beta: tuple[float, float], seed: int, reps: int = st.B_REPS) -> dict:
    kept = [r for r in rows if r["excluded"] is None]
    labelled = [r for r in kept if st.winner(r) is not None]
    out: dict = {
        "beta": list(beta),
        "events_built": len(rows),
        "excluded_by_build": len(rows) - len(kept),
        "label_not_unique": len(kept) - len(labelled),
        "events": len(labelled),
        "dates": len({r["day"] for r in labelled}),
        "members": {},
    }
    verdicts, readings = {}, {}
    for member in ("M1", "M2"):
        g = st.gains(labelled, member, beta)
        boot = st.bootstrap_lb(g, seed, reps)
        cost = st.cost_check(labelled, member, beta)
        verdict = st.member_verdict(boot, cost)
        eras = {}
        for era in ("N", "T"):
            sub = [r for r in labelled if st.era_of(r["day"]) == era]
            eras[era] = st.bootstrap_lb(st.gains(sub, member, beta), seed, reps) if sub else None
        qualified = verdict == "GO-BUILD" and (eras["T"] is None or eras["T"]["mu"] < st.DELTA_MIN)
        verdicts[member] = verdict
        readings[member] = f"{verdict}, {QUALIFIER}" if qualified else verdict
        out["members"][member] = {
            "events": g.n,
            "excluded_zero_mass": g.excluded,
            "bootstrap": boot,
            "cost_check": cost,
            "verdict": verdict,
            "reading": readings[member],
            "reason": st.member_reason(boot, cost),
            "eras": eras,
        }
    out["decision"] = st.decision(verdicts, out["dates"], out["events"])
    if out["decision"].startswith("NO-GO (insufficient"):
        out["decision_reason"] = (
            f"insufficient sample ({out['dates']} dates, {out['events']} events)"
        )
    elif out["decision"] == "NO-GO":
        out["decision_reason"] = "gain criterion unmet (no member has LB > 0)"
    else:
        out["decision_reason"] = None
    builders = [m for m, v in verdicts.items() if v == "GO-BUILD"]
    if out["decision"] == "GO-BUILD" and all(QUALIFIER in readings[m] for m in builders):
        out["decision_reading"] = f"GO-BUILD, {QUALIFIER}"
    else:
        out["decision_reading"] = out["decision"]
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("--test", required=True, type=Path)
    ap.add_argument("--manifest", required=True, type=Path)
    ap.add_argument("--confirm-unseal", required=True, help="the TEST file's sha256")
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args(argv)
    if args.out.exists():
        print(
            f"refusing: {args.out} exists (a scoring output is never overwritten)", file=sys.stderr
        )
        return 1
    manifest = json.loads(args.manifest.read_text())
    raw = args.test.read_bytes()
    refusal = check_binding(manifest, raw, args.confirm_unseal)
    if refusal:
        print(f"refusing: {refusal}", file=sys.stderr)
        return 1
    rows = [json.loads(x) for x in raw.decode().splitlines() if x.strip()]
    beta = (float(manifest["beta"][0]), float(manifest["beta"][1]))
    result = score(rows, beta, st.seed_from_sha256(manifest["test_sha256"]))
    result["test_sha256"] = manifest["test_sha256"]
    result["manifest_sha256"] = hashlib.sha256(args.manifest.read_bytes()).hexdigest()
    with open(args.out, "x") as fh:  # exclusive create: never overwrite
        fh.write(json.dumps(result, indent=1))
    print(result["decision_reading"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
