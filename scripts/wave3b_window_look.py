#!/usr/bin/env python3
"""The Wave-3b WINDOW-PAIRED look: member vs benchmark_putwrite_v2.

Composes the pure primitives in ``sibyl.monitoring.window_pairs`` — see that
module's docstring for why the confirmatory unit is the expiry-to-expiry
realization window and not the trading day (7-leg panel, 2026-08-19,
unanimous: daily pairing against a step series overstates effective n by up
to ~21x; daily pairs are DESCRIPTIVE ONLY and carry no decision authority).

Usage:
    python scripts/wave3b_window_look.py \
        --member data/research/options_sleeve_returns/<arm>.jsonl \
        --benchmark data/research/options_sleeve_returns/benchmark_putwrite_v2.jsonl \
        --k-floor <K from amendment #2> \
        --out data/research/wave3b/look_<date>.json

``--k-floor`` is REQUIRED and has no default: K is a pre-registration decision
(panel range 6-12, frozen by §9 amendment #2), and this script must not carry
an opinion the protocol owns.

Exit codes: 0 = look produced (evaluable or not — the artifact says which);
2 = refused (missing/empty inputs). A refusal is not a verdict.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from dataclasses import asdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from sibyl.monitoring.window_pairs import evaluate_window_gate, pair_windows  # noqa: E402

logger = logging.getLogger("wave3b_window_look")


def _load_rows(path: Path) -> list[dict]:
    rows = []
    for line in path.read_text().splitlines():
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    return rows


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    p = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    p.add_argument("--member", type=Path, required=True)
    p.add_argument("--benchmark", type=Path, required=True)
    p.add_argument("--k-floor", type=int, required=True)
    p.add_argument("--out", type=Path, required=True)
    args = p.parse_args(argv)

    for name, path in (("member", args.member), ("benchmark", args.benchmark)):
        if not path.exists():
            logger.error("%s series missing: %s — REFUSED, not a verdict", name, path)
            return 2

    member_rows = _load_rows(args.member)
    benchmark_rows = _load_rows(args.benchmark)
    if not member_rows or not benchmark_rows:
        logger.error(
            "empty series (member=%d benchmark=%d rows) — REFUSED",
            len(member_rows),
            len(benchmark_rows),
        )
        return 2

    n_edges = sum(1 for r in benchmark_rows if r.get("realization") is True)
    if n_edges < 2:
        # A benchmark with <2 stamped realizations is a MALFORMED confirmatory
        # series (the producer stamps edges over its full history), not a young
        # campaign — writing a clean "0 windows < floor" artifact would record
        # producer breakage as a legitimate empty sample (panel round 3).
        logger.error(
            "benchmark has %d realization edges (<2) — REFUSED, producer contract", n_edges
        )
        return 2

    pairing = pair_windows(member_rows, benchmark_rows)
    verdict = evaluate_window_gate(pairing, k_floor=args.k_floor)

    artifact = {
        "member": str(args.member),
        "benchmark": str(args.benchmark),
        "unit": "benchmark-realization window (expiry-to-expiry), NOT trading days",
        "inference": "exact one-sided sign-flip randomization over window deltas",
        "verdict": asdict(verdict),
        "windows": [
            {
                "start": w.start.isoformat(),
                "end": w.end.isoformat(),
                "member_return": w.member_return,
                "benchmark_return": w.benchmark_return,
                "delta": w.delta,
            }
            for w in pairing.windows
        ],
        "excluded_windows": pairing.excluded_windows,
        "exclusion_reasons": pairing.exclusion_reasons,
        "daily_pairs_status": "descriptive only — no decision authority (amendment #2)",
        "windows_status": (
            "BINDING inputs to the verdict above"
            if verdict.evaluable
            else "NON-BINDING below the K floor — do not quote (panel round 3: quote-mining guard)"
        ),
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(artifact, indent=2) + "\n")
    logger.info(
        "look written -> %s: %s",
        args.out,
        verdict.reason
        if not verdict.evaluable
        else f"n={verdict.n_windows} p={verdict.p_value:.4f} mean_delta={verdict.mean_delta:+.5f}",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
