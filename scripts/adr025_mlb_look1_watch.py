"""Daily ADR-025 look-1 watch — run the market-baseline check until it verdicts.

The operator-signed (2026-07-15) ADR-025 look-1 amendment triggers on DATA, not
a date: the check renders its verdict at the candidate's first >=100 settled
genuine pre-game forecast games with a usable market quote (expected late
Jul-late Aug 2026). This wrapper runs `scripts/check_mlb_live_secondary.py
--baseline market` daily AS A SUBPROCESS with the exact pre-registered
invocation (artifact identical to the operator running it by hand — runbook
docs/runbooks/jul20-checkpoint-2026.md §1), then prints machine-greppable
`ADR025_LOOK1_WATCH:` journal lines (one status line; a second advisory line
on a rendered PASS/FAIL):

  ADR025_LOOK1_WATCH: status=ACCUMULATING|VERDICT verdict=... n=4/100 ...

Observe-only (ADR-021 discipline): the check reads alpha_event_ledger and
never mutates anything; the pre-declared FAIL action (revoke mlb_20260712's
production status) stays OPERATOR-executed. Exit codes: 0 while accruing
(INSUFFICIENT_N — the timer must not crash-loop on honest "not yet") and on
PASS (gate satisfied, promotion stands); 2 on FAIL so the unit goes red and
the operator is paged to execute the revoke; 1 on a real error. The window is
"FIRST n_target games", so re-runs after a rendered verdict are idempotent —
after acting, disable the timer:
  systemctl --user disable --now sibyl-adr025-mlb-look1.timer

Deployed as sibyl-adr025-mlb-look1.{service,timer} (daily 10:20 UTC).
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
DEFAULT_OUT = REPO / "data" / "research" / "adr025_mlb_look1_latest.json"


def summarize(payload: dict, child_rc: int) -> tuple[str, int]:
    """Map the check's JSON artifact + exit code to (journal line, exit code).

    Pure — unit-tested. ACCUMULATING keeps exit 0; a rendered FAIL propagates
    the check's exit 2 (unit red = operator attention); anything malformed is 1.
    """
    verdict = payload.get("verdict")
    if verdict not in ("PASS", "FAIL", "INSUFFICIENT_N"):
        # Preserve the page on a rendered-but-unreadable FAIL: the check's own
        # exit 2 outranks a missing/corrupt artifact.
        if child_rc == 2:
            return (
                "ADR025_LOOK1_WATCH: status=ERROR verdict=unparseable child_rc=2 "
                "(check rendered FAIL but artifact missing/corrupt — run by hand)",
                2,
            )
        return (
            f"ADR025_LOOK1_WATCH: status=ERROR verdict=unparseable child_rc={child_rc}",
            1,
        )
    status = "ACCUMULATING" if verdict == "INSUFFICIENT_N" else "VERDICT"
    delta = payload.get("delta")
    line = (
        f"ADR025_LOOK1_WATCH: status={status} verdict={verdict} "
        f"n={payload.get('n_used')}/{payload.get('n_target')} "
        f"delta={'n/a' if delta is None else f'{delta:+.4f}'} "
        f"brier_model={payload.get('brier_model')} brier_market={payload.get('brier_market')}"
    )
    if verdict == "FAIL":
        line += (
            "\nADR025_LOOK1_WATCH: ACTION REQUIRED — pre-declared fail action: "
            "revoke mlb_20260712 production status (runbook "
            "docs/runbooks/jul20-checkpoint-2026.md §1), then disable this timer"
        )
        return line, 2
    if verdict == "PASS":
        line += (
            "\nADR025_LOOK1_WATCH: gate satisfied — promotion stands; record in the "
            "runbook and disable this timer"
        )
    return line, 0


def main() -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    # Defaults are the SIGNED protocol values — do not change without a new
    # operator-signed amendment (fix-forward discipline).
    ap.add_argument("--n-target", type=int, default=100)
    ap.add_argument("--tolerance", type=float, default=0.01)
    ap.add_argument("--brier-ceiling", type=float, default=0.25)
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    args = ap.parse_args()

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    # Remove the previous artifact BEFORE the child runs: a child that dies
    # early must yield status=ERROR, never a silently re-reported stale verdict.
    out.unlink(missing_ok=True)
    cmd = [
        sys.executable,
        str(REPO / "scripts" / "check_mlb_live_secondary.py"),
        "--baseline",
        "market",
        "--n-target",
        str(args.n_target),
        "--tolerance",
        str(args.tolerance),
        "--brier-ceiling",
        str(args.brier_ceiling),
        "--json",
        str(out),
    ]
    print(f"adr025-look1: running {' '.join(cmd[1:])}", flush=True)
    child = subprocess.run(cmd, cwd=REPO, check=False)

    try:
        payload = json.loads(out.read_text())
    except (OSError, json.JSONDecodeError):
        payload = {}
    line, rc = summarize(payload, child.returncode)
    print(line, flush=True)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
