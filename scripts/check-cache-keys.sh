#!/usr/bin/env bash
# Lint .github/workflows/*.yml for the actions/cache prefix-match bug class.
#
# Bug pattern (we hit it 4 times in May 2026 — PRs #74, #88, #118, #120):
#
#     restore-keys: |
#       foo-${{ runner.os }}-${{ runner.name }}-
#
# On a self-hosted pool with runners named `gmk-nucbox`, `gmk-nucbox-2`,
# `gmk-nucbox-3`, ..., that restore-keys prefix `foo-Linux-gmk-nucbox-`
# matches the longer key `foo-Linux-gmk-nucbox-2-...` from a different
# runner. The cross-runner restore drops absolute-path artifacts (venv
# shebangs, opam Makefile.config) that break the next step.
#
# The fix shape (established convention as of PR #118): put a `--`
# separator between `runner.name` and the next variable, so the prefix
# `foo-Linux-gmk-nucbox--` can only ever match `foo-Linux-gmk-nucbox--*`
# keys, never `foo-Linux-gmk-nucbox-N-*`.
#
# This script enforces the convention. False-negatives are acceptable
# (we'd rather catch real bugs than chase every theoretical match);
# false-positives are not (we don't want to block legitimate keys).
#
# Two acceptable forms after `runner.name-`:
#   (a) `--` — explicit double-hyphen separator (preferred)
#   (b) a literal suffix that cannot start with a digit (e.g. `-dev-`,
#       `-{hash}-`, `-domains-`) — safe because the first byte after
#       `runner.name-` differs from any numeric runner suffix
#
# We flag any restore-keys line containing `${{ runner.name }}-` where
# the next char is NOT `-` (the `--` form) AND NOT an alphabetic char
# (safe-suffix form). That catches the real bug shape:
# `${{ runner.name }}-${{ hashFiles(...) }}` only on the SECOND-TIER
# fallback `${{ runner.name }}-` (the bug class that bit PR #120's
# mypy cache).
#
# Exit 0 if no violations found; non-zero on first violation with a
# clear error pointing at the file + line + suggested fix.

set -uo pipefail

WORKFLOW_DIR="${1:-.github/workflows}"

if [ ! -d "$WORKFLOW_DIR" ]; then
    echo "check-cache-keys: $WORKFLOW_DIR does not exist" >&2
    exit 2
fi

violations=0

while IFS= read -r -d '' workflow; do
    # Find every line in a restore-keys block that ends with `runner.name }}-`
    # (the unsafe shape). The acceptable shape is `runner.name }}--`.
    # Use grep -n for line numbers; -E for ERE; the trailing `-$` (or `- *$`
    # tolerating trailing whitespace) anchors on the unsafe form.
    while IFS= read -r match; do
        line_num="${match%%:*}"
        line_body="${match#*:}"
        # Skip if it's actually the safe `--` form
        if [[ "$line_body" =~ runner\.name\ \}\}-- ]]; then
            continue
        fi
        # Real violation
        echo "$workflow:$line_num: prefix-match bug — restore-keys ends with \`runner.name }}-\`" >&2
        echo "    line: ${line_body# }" >&2
        echo "    fix:  add a second hyphen so the key is \`runner.name }}--<rest>\`" >&2
        echo "    why:  https://github.com/sibyl-o/sibyl/pull/118 (cache prefix-match bug class)" >&2
        violations=$((violations + 1))
    done < <(grep -nE 'runner\.name \}\}-[[:space:]]*$' "$workflow" || true)
done < <(find "$WORKFLOW_DIR" -maxdepth 2 -name '*.yml' -print0)

if [ "$violations" -gt 0 ]; then
    echo "" >&2
    echo "check-cache-keys: $violations cache-key prefix-match violation(s) found." >&2
    echo "Background: docs/postmortems/ + PR #88, #118, #120 history." >&2
    exit 1
fi

echo "check-cache-keys: $WORKFLOW_DIR clean ✓"
exit 0
