#!/usr/bin/env python3
"""Run (or resume) one DRY hunt cycle over one packet (PILOT PR3, PLAN §3).

Usage::

    scripts/hunt/run_cycle.py --packets data/hunt/packets/2026-W43/weather \\
        --run-dir reports/hunt/2026-W43-c1 --backend live \\
        --generator-model <pinned> --adjudicator-model <pinned> \\
        [--graveyard-root reports/hunt] [--graveyard-extra other/graveyard.jsonl] \\
        [--state-brief brief.txt] [--reasoning-effort high]

Pipeline (``sibyl.research.hunt_cycle.run_cycle``): packet -> generator -> spec
validation (V1-V9) -> each spec's kill query in the TRAIN sandbox -> red team (one
``panel_consult``; the shim's raw stdout written and hashed BEFORE any parse; fewer than
5 of 7 parseable legs is PANEL_QUORUM_FAILED: an outage, nothing survives, and the specs
are retryable) -> adjudication (the harness runs each objection's SQL; a bare LLM labels
the quoted result) -> ``report.md``, ``survivors.jsonl`` (one row per dry survivor: the
spec, its packet and the card fields freeze reads) and ``graveyard.jsonl`` in the run dir.
Every earlier run dir's ``graveyard.jsonl`` under ``--graveyard-root`` (default: this
checkout's ``reports/hunt``) is loaded with the seed, so a dead idea is not regenerated;
``--graveyard-extra`` adds files from elsewhere. One cycle at a time per run dir (an flock on
``run.lock``). Every generator, panel and adjudicator call writes an intent record first.
Re-running into the same run dir resumes: a stage whose reply is on disk is reused, and a
stage with an intent but no reply (killed mid-call; it may have been paid) is refused, so
no call is ever made twice from one run dir (only a panel attempt the shim refused before
spending, exit 2 or 3, is retried).

Backends:
  fake      a generator that returns no specs: a smoke run of the wiring, no model call.
  recorded  replies from ``--fixtures`` keyed by the sha256 of each request; a request
            with no fixture is refused (FIXTURE_MISS).
  live      ``claude --print`` (bare, strict budget, fresh empty cwd) for the generator
            and adjudicator; ``tools/mcp-expert-panel/panel_cli.py`` (its own uv project,
            all 7 legs or nothing; its env is an allowlist: PATH/HOME/locale + the six
            provider key names, never ANTHROPIC_API_KEY or a trading secret) for the red
            team. Needs both ``--*-model`` pins. Runs on the Mac (the panel's OpenAI leg
            needs the codex CLI). The live generator/adjudicator path (cliauth #2620 is
            on main) was never run in PR3; each claude call runs with
            SIBYL_CLAUDE_CLI_TIMEOUT=900.

DRY is the only mode (``--dry`` is accepted and is the default): no alpha is spent and
nothing is written to ``research_verdicts``. No venue (Kalshi) call is made and no SQL
runs anywhere but the packet's local read-only SQLite sandbox.

Exit codes: 0 report written; 2 refused (not a packet dir, packet integrity, run-dir
locked by another cycle, run-dir integrity or resume mismatch, tampered raw panel output,
fewer than 7 legs or legs that are not the panel's 7 labels, fixture miss, or a call
started but never recorded: GENERATOR_ATTEMPT_INCOMPLETE, PANEL_ATTEMPT_INCOMPLETE,
ADJUDICATOR_ATTEMPT_INCOMPLETE; use a new run dir); 1 a backend failure (panel shim: its
raw stdout and stderr are already in ``redteam/shim/``, and a resume refuses with
PANEL_ALREADY_CALLED; claude CLI).
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from sibyl.research import hunt_cycle as hc
from sibyl.research.hunt_packets import PacketIntegrityError


def _backends(args: argparse.Namespace) -> tuple[hc.HuntLLM, hc.RedTeam]:
    if args.backend == "fake":
        return hc.FakeHuntLLM(generate='{"specs": []}'), hc.FakeRedTeam({})
    if args.backend == "recorded":
        return hc.RecordedHuntLLM(args.fixtures), hc.RecordedRedTeam(args.fixtures)
    return hc.LiveHuntLLM(), hc.LivePanelRedTeam()


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    ap.add_argument("--packets", required=True, type=Path, help="packets/<week>/<domain>/ dir")
    ap.add_argument("--run-dir", required=True, type=Path, help="this cycle's run directory")
    ap.add_argument("--backend", required=True, choices=("fake", "recorded", "live"))
    ap.add_argument("--dry", action="store_true", default=True, help="the only mode (default)")
    ap.add_argument("--fixtures", type=Path, default=None, help="recorded replies (recorded)")
    ap.add_argument("--generator-model", default=None, help="pinned model id (live: required)")
    ap.add_argument("--adjudicator-model", default=None, help="pinned model id (live: required)")
    ap.add_argument(
        "--graveyard-extra",
        action="append",
        type=Path,
        default=[],
        help="a graveyard.jsonl from an earlier run outside the root (repeatable)",
    )
    ap.add_argument(
        "--graveyard-root",
        type=Path,
        default=None,
        help="earlier run dirs live here; each one's graveyard.jsonl is loaded "
        "(default: reports/hunt in this checkout, read if it exists)",
    )
    ap.add_argument("--state-brief", type=Path, default=None, help="`sibyl doctor state --brief`")
    ap.add_argument("--reasoning-effort", default="high", help="panel effort (default high)")
    args = ap.parse_args(argv)
    if args.backend == "recorded" and args.fixtures is None:
        ap.error("--backend recorded needs --fixtures")
    if args.backend == "live" and not (args.generator_model and args.adjudicator_model):
        ap.error("--backend live needs --generator-model and --adjudicator-model (pinned)")
    if args.graveyard_root is not None and not args.graveyard_root.is_dir():
        ap.error(f"--graveyard-root {args.graveyard_root} is not a directory")
    llm, redteam = _backends(args)
    state_brief = args.state_brief.read_text(encoding="utf-8") if args.state_brief else ""
    try:
        result = hc.run_cycle(
            args.packets,
            args.run_dir,
            llm=llm,
            redteam=redteam,
            generator_model=args.generator_model or args.backend,
            adjudicator_model=args.adjudicator_model or args.backend,
            graveyard_extra=args.graveyard_extra,
            graveyard_root=args.graveyard_root or hc.DEFAULT_GRAVEYARD_ROOT,
            state_brief=state_brief,
            reasoning_effort=args.reasoning_effort,
            dry=args.dry,
        )
    except hc.CycleError as exc:
        print(f"REFUSED {exc}", file=sys.stderr)
        return 2
    except PacketIntegrityError as exc:
        print(f"REFUSED PACKET_INTEGRITY: {exc}", file=sys.stderr)
        return 2
    except hc.FixtureMiss as exc:
        print(f"REFUSED FIXTURE_MISS: {exc}", file=sys.stderr)
        return 2
    except hc.PanelError as exc:
        print(f"ERROR PANEL: {exc}", file=sys.stderr)
        return 1
    s = result.summary
    print(f"report: {result.report_path}")
    print(f"graveyard: {result.graveyard_path}")
    print(f"survivors: {result.survivors_path}")
    print(
        f"generated {s['generated']}; refused {s['refused']}; killed by kill query "
        f"{s['killed_by_query']}; adjudication "
        f"{hc.summary_line(s['confirmed'], s['refuted'], s['other'], s['n'])}; "
        f"survivors {len(s['survivors'])} of {s['generated']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
