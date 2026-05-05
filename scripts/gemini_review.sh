#!/usr/bin/env bash
# Usage:
#   git diff main | scripts/gemini_review.sh --kind code-diff
#   sibyl rank --json | scripts/gemini_review.sh --kind trade-cohort
#   cat postmortem.md | scripts/gemini_review.sh --kind postmortem [--model gemini-2.5-pro]
#
# Reads content on stdin, invokes `gemini -p "<kind-specific prompt>"`,
# prints the response. Exit nonzero only if gemini itself fails.

set -euo pipefail
KIND=""
MODEL=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --kind) KIND="$2"; shift 2 ;;
    --model) MODEL="$2"; shift 2 ;;
    -h|--help)
      grep '^# ' "$0" | sed 's/^# //'
      exit 0
      ;;
    *) echo "unknown arg: $1" >&2; exit 2 ;;
  esac
done

case "$KIND" in
  code-diff)
    PROMPT="Review the following diff for the Sibyl prediction-market trading repo. Focus on: correctness, hidden state mutations, money/risk handling (prices in cents, never floats), test coverage gaps. Be terse and concrete. Skip style nits."
    ;;
  trade-cohort)
    PROMPT="You are a quant reviewing a Sibyl Festina/Equities trade cohort. Stress-test the conviction composite, sector concentration, anti-bias guardrails, and any single-name dominance. Name the assumption that would invalidate each thesis."
    ;;
  postmortem)
    PROMPT="Review this Sibyl postmortem. Extract: root cause vs proximate trigger, what the existing risk layers should have caught, what genuinely new failure mode is exposed. Be willing to disagree with the author's framing."
    ;;
  "")
    echo "missing required --kind <code-diff|trade-cohort|postmortem>" >&2
    exit 2
    ;;
  *)
    echo "--kind must be one of: code-diff, trade-cohort, postmortem" >&2
    exit 2
    ;;
esac

ARGS=(-p "$PROMPT")
[[ -n "$MODEL" ]] && ARGS+=(--model "$MODEL")
exec gemini "${ARGS[@]}"
