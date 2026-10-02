#!/usr/bin/env python3
"""THE ONE scoring batch on TEST (FALSIFIER_PREREG rev 3 §7 step 4). IRREVERSIBLE: it unseals TEST.

It refuses to run unless ``--confirm-unseal`` is the TEST file's own sha256, so it can only
run on purpose and on the frozen file. It emits, for M1 and M2 (β from FALSIFIER_FROZEN.txt):
the event gains' μ̂, SE and bootstrap-t LB (§4: circular 3-date blocks, B = 10,000, PCG64
seeded by the TEST file's sha256), the cost check (§5), each member's verdict, the decision
with the sample floor (§6), and the source-era report (correction (4)): μ̂ and LB over era N
(target day ≤ 2026-08-13) and era T (≥ 2026-08-14), with the rule that a member reaching
GO-BUILD whose era-T μ̂ < Δ_min reads "GO-BUILD, not established for the current source".
An event without exactly one "yes" leg is excluded as label_not_unique and counted.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

from sibyl.research.weather_v4 import stats as st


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
    verdicts = {}
    for member in ("M1", "M2"):
        boot = st.bootstrap_lb(st.gains(labelled, member, beta), seed, reps)
        cost = st.cost_check(labelled, member, beta)
        verdict = st.member_verdict(boot, cost)
        eras = {}
        for era in ("N", "T"):
            sub = [r for r in labelled if st.era_of(r["day"]) == era]
            eras[era] = st.bootstrap_lb(st.gains(sub, member, beta), seed, reps) if sub else None
        if verdict == "GO-BUILD" and eras["T"] is not None and eras["T"]["mu"] < st.DELTA_MIN:
            verdict = "GO-BUILD, not established for the current source"
        verdicts[member] = verdict
        out["members"][member] = {
            "bootstrap": boot,
            "cost_check": cost,
            "verdict": verdict,
            "eras": eras,
        }
    out["decision"] = st.decision(
        {m: v.split(",")[0] for m, v in verdicts.items()}, out["dates"], out["events"]
    )
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("--test", required=True, type=Path)
    ap.add_argument("--beta", required=True, nargs=2, type=float)
    ap.add_argument("--confirm-unseal", required=True, help="the TEST file's sha256")
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args(argv)
    raw = args.test.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if args.confirm_unseal != digest:
        print("refusing: --confirm-unseal is not the TEST file's sha256", file=sys.stderr)
        return 1
    rows = [json.loads(x) for x in raw.decode().splitlines() if x.strip()]
    result = score(rows, (args.beta[0], args.beta[1]), st.seed_from_sha256(digest))
    result["test_sha256"] = digest
    args.out.write_text(json.dumps(result, indent=1))
    print(result["decision"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
