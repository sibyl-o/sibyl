#!/usr/bin/env python3
"""THE ONE scoring batch on TEST (FALSIFIER_PREREG rev 3 §7 step 4). IRREVERSIBLE: it unseals TEST.

BOUND BEFORE ANY TEST ROW IS DECODED (corrections (8) and (8b)). It refuses unless:
- ``--confirm-manifest`` is the manifest file's sha256 (the one FALSIFIER_FROZEN.txt records),
  and the manifest is parsed from exactly those bytes;
- the manifest carries exactly the frozen keyset, and its β is FROZEN's (0.10, −0.05);
- bytecode is fresh: ``PYTHONPYCACHEPREFIX`` points outside the frozen export at a directory with
  no .pyc older than this run, so no stale or forged cached bytecode can run;
- the TEST file's sha256 is the manifest's, and ``--confirm-unseal`` repeats it;
- this script, ``stats`` and ``members`` are the manifest's git blobs, loaded from the export;
- the export's ``uv.lock`` sha256 is the manifest's;
- ``--out`` can be created exclusively (it is reserved before scoring and never overwritten).
Then, before anything labelled: a label-blind pre-flight that every kept row has an M1 forecast.

It emits, for M1 and M2: the event gains' μ̂, SE and bootstrap-t LB (§4: circular 3-date blocks,
B = 10,000, PCG64 seeded by the TEST file's sha256), the cost check (§5, integer centicents),
each member's verdict (with §6's sample floor on the member's OWN sample) and reason, the
decision with the primary's sample floor and a reason built from the members', the source-era
report (correction (4)), and ``decision_reading``: the decision plus correction (4)'s qualifier
when every GO-BUILD member's era-T μ̂ misses Δ_min or it has no era-T sample. M2 excludes and
counts events with no surviving mass at β (correction (8)); M1 keeps them.
"""

from __future__ import annotations

import time

_START = time.time()  # before the sibyl imports: their cached bytecode must be newer than this

import argparse  # noqa: E402
import hashlib  # noqa: E402
import json  # noqa: E402
import sys  # noqa: E402
from pathlib import Path  # noqa: E402

from sibyl.research.weather_v4 import members as mb  # noqa: E402
from sibyl.research.weather_v4 import stats as st  # noqa: E402

FROZEN_BETA = (0.10, -0.05)  # FALSIFIER_FROZEN.txt, step3_refrozen (8)
MANIFEST_KEYS = frozenset(
    {
        "beta",
        "blob_sha",
        "dataset_build_commit",
        "fit_sha256",
        "frozen_dir",
        "test_sha256",
        "train_sha256",
        "uv_lock_sha256",
    }  # fmt: skip
)
STALE_S = 60.0
QUALIFIER = "not established for the current source"
BOUND_FILES = {
    "scripts/weather_v4_score.py": lambda: Path(__file__),
    "src/sibyl/research/weather_v4/stats.py": lambda: Path(st.__file__),
    "src/sibyl/research/weather_v4/members.py": lambda: Path(mb.__file__),
}


def git_blob_sha(path: Path) -> str:
    data = path.read_bytes()
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def check_manifest(raw: bytes, confirm: str) -> tuple[dict | None, str | None]:
    """(the manifest parsed from exactly these bytes, None) or (None, the reason to refuse)."""
    if hashlib.sha256(raw).hexdigest() != confirm:
        return None, "--confirm-manifest is not the manifest's sha256"
    manifest = json.loads(raw)
    if set(manifest) != MANIFEST_KEYS:
        return None, "the manifest's keys are not the frozen keyset"
    if (float(manifest["beta"][0]), float(manifest["beta"][1])) != FROZEN_BETA:
        return None, "the manifest's beta is not FROZEN's (0.10, -0.05)"
    return manifest, None


def check_bytecode(frozen: Path) -> str | None:
    """None if this run's bytecode is fresh, else the reason to refuse."""
    prefix = sys.pycache_prefix
    if not prefix:
        return "run with PYTHONPYCACHEPREFIX set to a fresh empty directory"
    p = Path(prefix).resolve()
    if p == frozen or frozen in p.parents:
        return "the bytecode prefix is inside the frozen export"
    if any(f.stat().st_mtime < _START - STALE_S for f in p.rglob("*.pyc")):
        return "the bytecode prefix holds .pyc files older than this run (not fresh)"
    return None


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


def preflight(rows: list[dict]) -> str | None:
    """Label-blind: every kept row must have an M1 forecast (the build excluded floor_kills_all)."""
    bad = [r["event"] for r in rows if r["excluded"] is None and st.m1(r) is None]
    return f"{len(bad)} kept rows have no M1 forecast" if bad else None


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
    verdicts, readings, reasons = {}, {}, {}
    for member in ("M1", "M2"):
        g = st.gains(labelled, member, beta)
        boot = st.bootstrap_lb(g, seed, reps)
        cost = st.cost_check(labelled, member, beta)
        verdict = st.member_verdict(boot, cost)
        eras = {}
        for era in ("N", "T"):
            sub = [r for r in labelled if st.era_of(r["day"]) == era]
            eras[era] = st.bootstrap_lb(st.gains(sub, member, beta), seed, reps) if sub else None
        # Correction (4), with (8b): a GO-BUILD with no era-T sample is not established either.
        qualified = verdict == "GO-BUILD" and (eras["T"] is None or eras["T"]["mu"] < st.DELTA_MIN)
        verdicts[member] = verdict
        readings[member] = f"{verdict}, {QUALIFIER}" if qualified else verdict
        reasons[member] = st.member_reason(boot, cost)
        out["members"][member] = {
            "events": g.n,
            "excluded_zero_mass": g.excluded,
            "bootstrap": boot,
            "cost_check": cost,
            "verdict": verdict,
            "reading": readings[member],
            "reason": reasons[member],
            "eras": eras,
        }
    out["decision"] = st.decision(verdicts, out["dates"], out["events"])
    if out["decision"].startswith("NO-GO (insufficient"):
        out["decision_reason"] = (
            f"insufficient sample ({out['dates']} dates, {out['events']} events)"
        )
    elif out["decision"] == "GO-BUILD":
        out["decision_reason"] = None
    else:  # NO-GO or GO-MEASURE: each member's own reason
        out["decision_reason"] = "; ".join(f"{m}: {reasons[m]}" for m in ("M1", "M2"))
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
    ap.add_argument("--confirm-manifest", required=True, help="the manifest's sha256 (FROZEN)")
    ap.add_argument("--confirm-unseal", required=True, help="the TEST file's sha256")
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args(argv)

    def refuse(why: str) -> int:
        print(f"refusing: {why}", file=sys.stderr)
        return 1

    if args.out.exists():
        return refuse(f"{args.out} exists (a scoring output is never overwritten)")
    manifest, why = check_manifest(args.manifest.read_bytes(), args.confirm_manifest)
    if manifest is None:
        return refuse(why or "the manifest")
    frozen = Path(manifest["frozen_dir"]).resolve()
    why = check_bytecode(frozen)
    if why:
        return refuse(why)
    raw = args.test.read_bytes()
    why = check_binding(manifest, raw, args.confirm_unseal)
    if why:
        return refuse(why)
    # Bound. Only now are TEST rows decoded.
    rows = [json.loads(x) for x in raw.decode().splitlines() if x.strip()]
    why = preflight(rows)
    if why:
        return refuse(why)
    try:
        fh = open(args.out, "x")  # reserve the output exclusively before scoring
    except FileExistsError:
        return refuse(f"{args.out} appeared (a scoring output is never overwritten)")
    beta = (float(manifest["beta"][0]), float(manifest["beta"][1]))
    with fh:
        result = score(rows, beta, st.seed_from_sha256(manifest["test_sha256"]))
        result["test_sha256"] = manifest["test_sha256"]
        result["manifest_sha256"] = args.confirm_manifest
        fh.write(json.dumps(result, indent=1))
    print(result["decision_reading"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
