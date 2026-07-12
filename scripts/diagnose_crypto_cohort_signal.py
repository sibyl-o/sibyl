"""Phase-0 crypto v17 signal-viability diagnostic (no training).

Reads the settlement logs the shadow cohort already produces and answers:
is there any per-member skill to preserve, or is the 0.987 correlation a
symptom of near-constant / anti-calibrated predictors on a weak target?

Verdict logic (member-level Brier-skill CIs use a Bonferroni family-wise alpha
= 0.05 / n_members, so a single lucky member cannot fire POSSIBLE_SIGNAL — the
5-member multiple-comparison trap):
  NO_SIGNAL                 — no member's adjusted Brier-skill CI clears 0, OR
                              every member is near-constant (a degenerate cohort
                              has no signal to preserve regardless of a lucky CI).
  BROKEN_CALIBRATION        — a member's adjusted CI upper bound < 0, OR a member
                              is polarity-inverted (a label-sign/calibration bug,
                              not just no signal).
  POSSIBLE_SIGNAL           — a member's adjusted CI lower bound > 0, none broken.
  MIXED_SIGNAL_REVIEW_BROKEN— both hold: one member has skill AND another is
                              broken/inverted. The broken member must be removed
                              before decorrelation (decorrelation can't fix it).

Usage:
  uv run python scripts/diagnose_crypto_cohort_signal.py \
      --outcomes data/validator_outcomes.jsonl \
      --out data/research/crypto_v17_signal_diagnosis
"""

from __future__ import annotations

import argparse
import json
import math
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
            # bool is an int subclass — reject legacy True/False rows (ADR-021
            # #24) that would otherwise coerce to 1.0/0.0 and corrupt Brier.
            # Also require a finite probability in [0, 1].
            if isinstance(prob, bool) or not isinstance(prob, (int, float)):
                continue
            if not math.isfinite(float(prob)) or not (0.0 <= float(prob) <= 1.0):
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
    rows: list[dict[str, Any]], *, block: int, n_boot: int, seed: int, alpha: float = 0.05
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
        pp, yy, block=block, n_boot=n_boot, seed=seed, stat=sv.brier_skill, alpha=alpha
    )
    # rank-IC is CALIBRATION-FREE: it detects signal that Brier-skill misses
    # when a model ranks well but is on the wrong probability scale.
    ric = sv.rank_ic(pp, yy)
    ric_lo, ric_hi = sv.block_bootstrap_ci(
        pp, yy, block=block, n_boot=n_boot, seed=seed, stat=sv.rank_ic, alpha=alpha
    )
    flip = sv.flip_test(pp, yy)
    reliability = sv.reliability_curve(pp, yy)
    return {
        "n": len(paired),
        "distribution": dist.__dict__,
        "brier": sv.brier(pp, yy),
        "brier_skill": skill,
        "ci": [lo, hi],
        "rank_ic": ric,
        "rank_ic_ci": [ric_lo, ric_hi],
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
    any_rank_signal = False
    all_constant = True
    # Bonferroni: the member-level CI that gates the verdict is computed at a
    # family-wise alpha so a single lucky member out of N cannot fire
    # POSSIBLE_SIGNAL (the 5-member multiple-comparison trap). Per-horizon
    # slices are DIAGNOSTIC only (they never touch any_positive/any_broken), so
    # they keep the nominal 0.05 for display.
    member_alpha = 0.05 / max(1, len(members))
    n_other = 0
    n_total = 0
    for m in members:
        mrows = [r for r in outcomes if r["model_id"] == m]
        rep = _member_report(mrows, block=block, n_boot=n_boot, seed=seed, alpha=member_alpha)
        per_member[m] = rep
        if not rep["distribution"]["near_constant"]:
            all_constant = False
        if not rep.get("insufficient"):
            lo, hi = rep["ci"]
            if lo is not None and not math.isnan(lo) and lo > 0:
                any_positive = True
            if hi is not None and not math.isnan(hi) and hi < 0:
                any_broken = True
            ric_lo = rep["rank_ic_ci"][0]
            if ric_lo is not None and not math.isnan(ric_lo) and ric_lo > 0:
                any_rank_signal = True
        # per-horizon slice (diagnostic; nominal 0.05)
        by_h: dict[str, list[dict[str, Any]]] = {}
        for r in mrows:
            h = horizon_of(r["contract_id"])
            by_h.setdefault(h, []).append(r)
            n_total += 1
            if h == "other":
                n_other += 1
        per_member_horizon[m] = {
            h: _member_report(hr, block=block, n_boot=n_boot, seed=seed) for h, hr in by_h.items()
        }
    any_polarity_inverted = any(
        per_member[m].get("flip", {}).get("polarity_inverted") is True for m in members
    )
    # A polarity-inverted member is broken regardless of its CI.
    broken = any_broken or any_polarity_inverted
    if all_constant:
        # A cohort where every member is near-constant has no signal to
        # preserve; a lucky CI on a degenerate predictor is spurious.
        verdict = "NO_SIGNAL"
    elif any_positive and broken:
        verdict = "MIXED_SIGNAL_REVIEW_BROKEN"
    elif any_positive:
        verdict = "POSSIBLE_SIGNAL"
    elif any_rank_signal:
        # Negative/insignificant Brier-skill BUT a positive rank-IC CI: the
        # cohort ranks contracts with real signal but on the wrong probability
        # scale. The fix is RECALIBRATION, not decorrelation and not target
        # reformulation. This is the measured crypto v17 case (2026-07-12).
        verdict = "RECALIBRATABLE_SIGNAL"
    elif broken:
        verdict = "BROKEN_CALIBRATION"
    else:
        verdict = "NO_SIGNAL"
    # horizon coverage: fraction of rows the substring heuristic could NOT
    # bucket. If high, the per-horizon slice is unreliable (contract_id format
    # doesn't match) — the caller warns and the top-level verdict is unaffected.
    horizon_coverage = 1.0 - (n_other / n_total) if n_total else 1.0
    return {
        "verdict": verdict,
        "all_members_near_constant": all_constant,
        "any_polarity_inverted": any_polarity_inverted,
        "any_rank_signal": any_rank_signal,
        "member_ci_alpha": member_alpha,
        "horizon_coverage": horizon_coverage,
        "members": per_member,
        "members_by_horizon": per_member_horizon,
        "n_members": len(members),
    }


def _render_md(result: dict[str, Any]) -> str:
    lines = [
        "# Crypto v17 signal-viability diagnosis",
        "",
        f"**Verdict: `{result['verdict']}`**  ",
        f"all members near-constant: `{result['all_members_near_constant']}`  ",
        f"**any polarity inverted:** `{result.get('any_polarity_inverted')}`  ",
        f"**any rank signal (calibration-free):** `{result.get('any_rank_signal')}`  ",
        f"member-CI alpha (Bonferroni): `{result.get('member_ci_alpha')}`  ",
        f"horizon coverage (non-'other'): `{result.get('horizon_coverage')}`",
        "",
        "| member | n | pred std | Brier-skill | adj CI"
        " | rank-IC | rank-IC adj CI | polarity inverted |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for m, rep in result["members"].items():
        d = rep["distribution"]
        skill = rep.get("brier_skill")
        ci = rep.get("ci", [None, None])
        ric = rep.get("rank_ic")
        ric_ci = rep.get("rank_ic_ci", [None, None])
        polarity = rep.get("flip", {}).get("polarity_inverted")
        pol_str = "-" if polarity is None else str(polarity)
        lines.append(
            f"| {m} | {rep['n']} | {d['std']:.4f} | "
            f"{skill if skill is None else f'{skill:+.4f}'} | [{ci[0]}, {ci[1]}] | "
            f"{ric if ric is None else f'{ric:+.4f}'} | [{ric_ci[0]}, {ric_ci[1]}] | {pol_str} |"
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
    coverage = result.get("horizon_coverage", 1.0)
    if isinstance(coverage, (int, float)) and coverage < 0.5:
        print(
            f"WARNING: horizon coverage {coverage:.0%} — the contract_id substring "
            "heuristic bucketed most rows to 'other'; the per-horizon slice is "
            "UNRELIABLE (verify the real contract_id format). Top-level verdict is "
            "unaffected (horizons do not gate it)."
        )
    print(f"verdict={result['verdict']} -> {out.with_suffix('.md')}")


if __name__ == "__main__":
    main()
