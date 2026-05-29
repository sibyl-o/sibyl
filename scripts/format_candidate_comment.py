#!/usr/bin/env python3
"""Render the candidate-backtest PR comment body from a verdicts JSON file.

DRY-6 (audit 2026-05-29): extracted from a 37-line heredoc embedded in
.github/workflows/candidate-backtest.yml so it is testable, lintable, and
type-checkable like the rest of the codebase.

Usage:
    python scripts/format_candidate_comment.py [verdicts.json]

Reads the verdicts list (default: /tmp/candidate-verdicts.json) and prints
a Markdown fragment to stdout. Exits 0 always — gating on the verdict is a
separate CI step (GAP-3), not this formatter's job.
"""

from __future__ import annotations

import json
import sys

_EMOJI = {
    "GO": "✅",
    "PARTIAL": "⚠️",
    "NO_GO": "❌",
    "NO_BASELINE": "⏸️",
    "INCOMPATIBLE_FEATURES": "🤷",
    "MISSING_MODEL_ARTIFACT": "📁",
    "BACKTEST_FAILED": "💥",
}


def _fmt_num(x: object) -> str:
    return f"{x:.4f}" if isinstance(x, (int, float)) else str(x)


def render(verdicts: list[dict]) -> str:
    if not verdicts:
        return "No candidate models added/modified."
    lines: list[str] = []
    for v in verdicts:
        emoji = _EMOJI.get(v["verdict"], "❓")
        lines.append(f"### {emoji} `{v['candidate_id']}` — **{v['verdict']}**")
        lines.append("")
        base = v.get("baseline_id") or "_(none)_"
        lines.append(f"- domain: `{v['domain']}`")
        lines.append(f"- baseline: `{base}`")
        if v.get("deltas"):
            lines.append("")
            lines.append("| metric | baseline | candidate | Δ (rel) |")
            lines.append("|---|---:|---:|---:|")
            for k in sorted(v["deltas"]):
                b = v["baseline_metrics"].get(k)
                c = v["candidate_metrics"].get(k)
                d = v["deltas"][k]
                d_str = f"{d:+.2%}" if abs(d) < 10 else f"{d:+.1f}x"
                lines.append(f"| {k} | {_fmt_num(b)} | {_fmt_num(c)} | {d_str} |")
        if v.get("reason"):
            lines.append("")
            lines.append(f"_Reason:_ {v['reason']}")
        lines.append("")
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    path = argv[1] if len(argv) > 1 else "/tmp/candidate-verdicts.json"
    with open(path) as fh:
        verdicts = json.load(fh)
    print(render(verdicts))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
