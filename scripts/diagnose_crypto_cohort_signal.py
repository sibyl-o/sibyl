"""Phase-0 crypto v17 signal-viability diagnostic (no training).

Reads the settlement logs the shadow cohort already produces and answers:
is there any per-member skill to preserve, or is the 0.987 correlation a
symptom of near-constant / anti-calibrated predictors on a weak target?

Verdict logic:
  NO_SIGNAL          — no member's Brier-skill CI clears 0, or all members
                       are near-constant.
  BROKEN_CALIBRATION — at least one member has a Brier WORSE than the
                       constant base-rate benchmark by a CI-significant
                       margin (negative skill, CI upper bound < 0): points
                       at a label-sign / calibration bug, not just no signal.
  POSSIBLE_SIGNAL    — at least one member's Brier-skill CI lower bound > 0.

Usage:
  uv run python scripts/diagnose_crypto_cohort_signal.py \
      --outcomes data/validator_outcomes.jsonl \
      --out data/research/crypto_v17_signal_diagnosis
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from sibyl.domains.crypto.diagnostics import signal_viability as sv
from sibyl.domains.crypto.stacker_gate import COHORT_MEMBERS


def load_outcomes(path: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    p = Path(path)
    if not p.exists():
        return rows
    members = set(COHORT_MEMBERS)
    with p.open() as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            if r.get("domain") != "crypto":
                continue
            if r.get("model_id") not in members:
                continue
            prob = r.get("signal_predicted_prob")
            if not isinstance(prob, (int, float)):
                continue
            rows.append(r)
    return rows


def horizon_of(contract_id: str) -> str:
    """Bucket a contract by its expiry tenor.

    Crypto cohort contract_ids encode the settlement date; the settler
    (scripts/settle_crypto_cohort_outcomes.py) already parses it. Here we
    only need the coarse tenor for slicing; unknown -> "other". Kept
    deliberately simple + defensive so a parse miss never crashes the
    diagnostic (it degrades to the "other" bucket).
    """
    cid = contract_id.upper()
    if "-1D" in cid or "1DAY" in cid:
        return "1d"
    if "-7D" in cid or "7DAY" in cid or "-1W" in cid:
        return "7d"
    if "-30D" in cid or "30DAY" in cid or "-1M" in cid:
        return "30d"
    return "other"


def _member_report(
    rows: list[dict[str, Any]], *, block: int, n_boot: int, seed: int
) -> dict[str, Any]:
    probs = [float(r["signal_predicted_prob"]) for r in rows]
    # align: only rows with a settled outcome contribute to skill
    paired = [
        (float(r["signal_predicted_prob"]), int(r["actual_outcome_yes"]))
        for r in rows
        if r.get("actual_outcome_yes") is not None
    ]
    dist = sv.prediction_distribution(probs)
    if len(paired) < block:
        return {
            "n": len(paired),
            "distribution": dist.__dict__,
            "brier_skill": None,
            "ci": [None, None],
            "insufficient": True,
        }
    pp = [a for a, _ in paired]
    yy = [b for _, b in paired]
    skill = sv.brier_skill(pp, yy)
    lo, hi = sv.block_bootstrap_ci(
        pp, yy, block=block, n_boot=n_boot, seed=seed, stat=sv.brier_skill
    )
    flip = sv.flip_test(pp, yy)
    reliability = sv.reliability_curve(pp, yy)
    return {
        "n": len(paired),
        "distribution": dist.__dict__,
        "brier": sv.brier(pp, yy),
        "brier_skill": skill,
        "ci": [lo, hi],
        "flip": flip,
        "reliability": reliability,
        "insufficient": False,
    }


def diagnose(
    outcomes: list[dict[str, Any]],
    *,
    members: list[str],
    block: int,
    n_boot: int,
    seed: int,
) -> dict[str, Any]:
    per_member: dict[str, Any] = {}
    per_member_horizon: dict[str, Any] = {}
    any_positive = False
    any_broken = False
    all_constant = True
    for m in members:
        mrows = [r for r in outcomes if r["model_id"] == m]
        rep = _member_report(mrows, block=block, n_boot=n_boot, seed=seed)
        per_member[m] = rep
        if not rep["distribution"]["near_constant"]:
            all_constant = False
        if not rep.get("insufficient"):
            lo, hi = rep["ci"]
            if lo is not None and lo > 0:
                any_positive = True
            if hi is not None and hi < 0:
                any_broken = True
        # per-horizon slice
        by_h: dict[str, list[dict[str, Any]]] = {}
        for r in mrows:
            by_h.setdefault(horizon_of(r["contract_id"]), []).append(r)
        per_member_horizon[m] = {
            h: _member_report(hr, block=block, n_boot=n_boot, seed=seed) for h, hr in by_h.items()
        }
    if any_positive:
        verdict = "POSSIBLE_SIGNAL"
    elif any_broken:
        verdict = "BROKEN_CALIBRATION"
    else:
        verdict = "NO_SIGNAL"
    any_polarity_inverted = any(
        per_member[m].get("flip", {}).get("polarity_inverted") is True for m in members
    )
    return {
        "verdict": verdict,
        "all_members_near_constant": all_constant,
        "any_polarity_inverted": any_polarity_inverted,
        "members": per_member,
        "members_by_horizon": per_member_horizon,
        "n_members": len(members),
    }


def _render_md(result: dict[str, Any]) -> str:
    lines = [
        "# Crypto v17 signal-viability diagnosis",
        "",
        f"**Verdict: `{result['verdict']}`**  ",
        f"all members near-constant: `{result['all_members_near_constant']}`",
        f"**any polarity inverted:** `{result.get('any_polarity_inverted')}`",
        "",
        "| member | n | pred std | dead-zone frac | near-const"
        " | Brier-skill | 95% CI | polarity inverted |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for m, rep in result["members"].items():
        d = rep["distribution"]
        skill = rep.get("brier_skill")
        ci = rep.get("ci", [None, None])
        polarity = rep.get("flip", {}).get("polarity_inverted")
        pol_str = "-" if polarity is None else str(polarity)
        lines.append(
            f"| {m} | {rep['n']} | {d['std']:.4f} | {d['frac_in_dead_zone']:.2f} | "
            f"{d['near_constant']} | {skill if skill is None else f'{skill:+.4f}'} | "
            f"[{ci[0]}, {ci[1]}] | {pol_str} |"
        )
    return "\n".join(lines) + "\n"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--outcomes", default="data/validator_outcomes.jsonl")
    ap.add_argument("--out", default="data/research/crypto_v17_signal_diagnosis")
    ap.add_argument("--block", type=int, default=10)
    ap.add_argument("--n-boot", type=int, default=2000)
    ap.add_argument("--seed", type=int, default=17)
    args = ap.parse_args()

    rows = load_outcomes(args.outcomes)
    result = diagnose(
        rows,
        members=list(COHORT_MEMBERS),
        block=args.block,
        n_boot=args.n_boot,
        seed=args.seed,
    )
    # echo the existing cohort correlation next to our distribution stats
    try:
        from sibyl.research.tournament import cohort_prediction_correlation

        result["cohort_correlation"] = cohort_prediction_correlation(
            list(COHORT_MEMBERS), outcomes_path=args.outcomes, min_overlap=30
        )
    except Exception as exc:  # noqa: BLE001 — diagnostic must never crash on the echo
        result["cohort_correlation"] = {"error": str(exc)}

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.with_suffix(".json").write_text(json.dumps(result, indent=2, default=str))
    out.with_suffix(".md").write_text(_render_md(result))
    print(f"verdict={result['verdict']} -> {out.with_suffix('.md')}")


if __name__ == "__main__":
    main()
