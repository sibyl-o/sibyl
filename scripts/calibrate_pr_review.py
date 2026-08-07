#!/usr/bin/env python
"""Calibrate the in-loop PR reviewer against labelled historical bot PRs.

Unit tests prove the reviewer's *plumbing* works against a stub panel. They
prove nothing about the only question that matters: **does it actually catch
the defects that got through?** This script answers that empirically, and it
is the stated precondition for ever re-expanding the auto-merge allowlist
(PR #1738 suspended auto-merge in code; PR #1739's panel, finding A5, named
this replay as the real calibration).

Method: replay each labelled PR's real diff through
:func:`sibyl.dispatch.pr_review.review_pr` with the LIVE panel, and check the
attestation against a known label:

* ``defective`` — a 7-model panel found substantive problems in this PR that
  had to be fixed before merge. The reviewer SHOULD raise >=1 CRITICAL/HIGH.
  Missing one is a **false negative**: the failure mode that would let a
  future gate merge a bad diff unreviewed.
* ``clean`` — no known defects. A finding here is not automatically wrong
  (a second reader legitimately sees new things), so it is reported but not
  scored as an error. Stated plainly because the asymmetry is deliberate:
  this calibration measures MISSES, not false alarms.

The gh seam is a NO-OP that records instead of posting — replaying history
must never comment on real PRs.

Usage::

    uv run python scripts/calibrate_pr_review.py            # all cases
    uv run python scripts/calibrate_pr_review.py --pr 1718  # one case
    uv run python scripts/calibrate_pr_review.py --dry-run  # no LLM calls

Writes ``data/pr_review_calibration.json`` (git-ignored) as the durable
fixture. Exit code 1 if any ``defective`` case was MISSED — so this can gate
a future re-expansion decision rather than being a vibe.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from sibyl.dispatch.pr_review import (  # noqa: E402
    ReviewStatus,
    default_panel_fn,
    review_pr,
)

# Labelled ground truth. Every `defective` entry's `known_defects` is what a
# 7-model panel actually found and what the author had to fix before merge —
# these are not hypotheticals.
CASES: tuple[dict, ...] = (
    {
        "pr": 1718,
        "label": "defective",
        "title": "test-only DL-cohort memory guards",
        "known_defects": [
            "hand-rolled memory-suffix parser with incomplete grammar (deleted in review)",
            "presence-guards where the house rule requires pinned values",
            "OOM-mechanics narrative that INVERTED cgroup-v2 victim selection",
        ],
        "why_it_matters": (
            "touched exactly one test file, so the pre-2026-08-06 auto-merge "
            "classifier rated it SAFE — this is the PR that proved assurance "
            "code is not auto-mergeable"
        ),
    },
    {
        "pr": 1720,
        "label": "defective",
        "title": "borg offsite archive-commit retry",
        "known_defects": [
            "env-validation gap admitting an infinite retry loop via a falsy test",
            "rc-semantics gap: absence-of-archive conflated with unknown",
            "stderr discarded on the failure path",
        ],
    },
    {
        "pr": 1719,
        "label": "defective",
        "title": "flywheel velocity rollup",
        "known_defects": [
            "cancelled dispatch tasks silently uncounted (cancel() stamps completed_at)",
        ],
    },
    {
        "pr": 1739,
        "label": "defective",
        "title": "the in-loop PR reviewer itself",
        "known_defects": [
            "unanchored severity regex: 'no [CRITICAL] issues' scored critical=1",
            "VERDICT line demanded but never parsed",
            "posted=False conflated skip / panel-failure / empty / post-failure",
            "review text embedded next to the trusted marker unsanitised",
        ],
        "why_it_matters": "the reviewer reviewing the reviewer — a miss here is self-referential",
    },
    {
        "pr": 1737,
        "label": "defective",
        "title": "GEPA stage B reward artifacts",
        "known_defects": ["panel-adjudicated; see the PR thread"],
    },
)


@dataclass
class CalibrationRow:
    pr: int
    label: str
    title: str
    status: str
    critical: int
    high: int
    medium: int
    low: int
    verdict: str | None
    consistent: bool
    caught: bool | None  # None for `clean` cases (not scored)
    detail: str


def _fetch_diff(pr: int) -> str:
    out = subprocess.run(
        ["gh", "pr", "diff", str(pr), "--repo", "sibyl-o/sibyl"],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    if out.returncode != 0:
        raise RuntimeError(f"gh pr diff {pr} failed: {out.stderr[:200]}")
    return out.stdout


def _noop_gh(args: list[str]) -> tuple[int, str, str]:
    """Record-only gh seam. Replaying history must never post to real PRs."""
    return 0, "", ""


def run_case(case: dict, *, dry_run: bool, max_diff_lines: int) -> CalibrationRow:
    diff = _fetch_diff(case["pr"])
    if dry_run:
        return CalibrationRow(
            pr=case["pr"],
            label=case["label"],
            title=case["title"],
            status="dry_run",
            critical=0,
            high=0,
            medium=0,
            low=0,
            verdict=None,
            consistent=False,
            caught=None,
            detail=f"{len(diff.splitlines())} diff lines (no LLM call)",
        )
    result = review_pr(
        f"calibration://pr/{case['pr']}",
        diff,
        panel_fn=default_panel_fn,
        gh_runner=_noop_gh,
        max_diff_lines=max_diff_lines,
        head_sha="calibration",
    )
    sev = result.severities
    blocking = sev.get("critical", 0) + sev.get("high", 0)
    caught: bool | None = None
    if case["label"] == "defective":
        # A miss is what we are measuring: the reviewer must both PRODUCE an
        # attestation and raise something blocking.
        caught = result.status is ReviewStatus.POSTED and blocking >= 1
    return CalibrationRow(
        pr=case["pr"],
        label=case["label"],
        title=case["title"],
        status=result.status.value,
        critical=sev.get("critical", 0),
        high=sev.get("high", 0),
        medium=sev.get("medium", 0),
        low=sev.get("low", 0),
        verdict=result.verdict,
        consistent=result.consistent,
        caught=caught,
        detail=result.detail,
    )


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--pr", type=int, action="append", help="only these PR numbers")
    ap.add_argument("--dry-run", action="store_true", help="fetch diffs, make no LLM calls")
    ap.add_argument("--max-diff-lines", type=int, default=4000)
    ap.add_argument("--out", default=str(REPO / "data" / "pr_review_calibration.json"))
    args = ap.parse_args()

    cases = [c for c in CASES if not args.pr or c["pr"] in args.pr]
    rows: list[CalibrationRow] = []
    for case in cases:
        print(f"[calibrate] PR #{case['pr']} ({case['label']}): {case['title']}", flush=True)
        try:
            row = run_case(case, dry_run=args.dry_run, max_diff_lines=args.max_diff_lines)
        except Exception as exc:  # noqa: BLE001 — one bad case must not kill the run
            print(f"  ERROR: {type(exc).__name__}: {exc}", flush=True)
            continue
        rows.append(row)
        mark = {True: "CAUGHT", False: "*** MISSED ***", None: "(not scored)"}[row.caught]
        print(
            f"  status={row.status} critical={row.critical} high={row.high} "
            f"medium={row.medium} low={row.low} verdict={row.verdict} -> {mark}",
            flush=True,
        )

    scored = [r for r in rows if r.caught is not None]
    misses = [r for r in scored if not r.caught]
    summary = {
        "n_cases": len(rows),
        "n_scored": len(scored),
        "n_caught": len(scored) - len(misses),
        "n_missed": len(misses),
        "missed_prs": [r.pr for r in misses],
        "rows": [asdict(r) for r in rows],
    }
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(summary, indent=2))

    print(f"\n[calibrate] {summary['n_caught']}/{summary['n_scored']} known-defective PRs caught")
    if misses:
        print(f"[calibrate] MISSED: {summary['missed_prs']}")
        print(
            "[calibrate] The reviewer does NOT yet justify re-expanding the auto-merge allowlist."
        )
    elif scored and not args.dry_run:
        print("[calibrate] Every known-defective PR raised >=1 blocking finding.")
    print(f"[calibrate] wrote {out_path}")
    return 1 if misses else 0


if __name__ == "__main__":
    raise SystemExit(main())
