#!/usr/bin/env bash
# Lint .github/workflows/*.yml + .github/actions/**/*.yml for unpinned
# third-party actions.
#
# Convention (already followed by ~all current `uses:` lines): pin to
# a full SHA + comment with the version tag for readability. Example:
#
#     uses: actions/checkout@34e114876b0b11c390a56381ad16ebd13914f8d5 # v4
#
# Why: a floating tag (`@v4`, `@main`) lets the action's maintainer
# replace the code behind that tag without our consent. SHA-pinning
# means our CI runs the exact code we audited.
#
# The "Local" actions reference uses `./.github/actions/<name>` — these
# don't need SHA pins because they're in-repo.
#
# Exit 0 if every external `uses:` line is SHA-pinned; non-zero on the
# first violation with a clear pointer.

set -uo pipefail

WORKFLOW_DIR="${1:-.github/workflows}"
ACTIONS_DIR=".github/actions"

if [ ! -d "$WORKFLOW_DIR" ]; then
    echo "check-action-pins: $WORKFLOW_DIR does not exist" >&2
    exit 2
fi

violations=0

# Inputs to scan: every YAML under .github/workflows/ + .github/actions/
files=()
while IFS= read -r -d '' f; do files+=("$f"); done < <(find "$WORKFLOW_DIR" -maxdepth 2 -name '*.yml' -print0)
if [ -d "$ACTIONS_DIR" ]; then
    while IFS= read -r -d '' f; do files+=("$f"); done < <(find "$ACTIONS_DIR" -name '*.yml' -print0)
fi

for f in "${files[@]}"; do
    # Match any `uses:` line that doesn't reference a local path.
    while IFS= read -r match; do
        line_num="${match%%:*}"
        line_body="${match#*:}"
        # Strip leading whitespace
        ref="$(echo "$line_body" | sed -E 's/^[[:space:]]*-?[[:space:]]*uses:[[:space:]]*//' | awk '{print $1}')"
        # Local action — skip
        if [[ "$ref" == ./* ]]; then continue; fi
        # Extract the @<rev> portion
        if [[ "$ref" != *@* ]]; then
            echo "$f:$line_num: 'uses:' has no @ref at all — \`$ref\`" >&2
            violations=$((violations + 1))
            continue
        fi
        rev="${ref##*@}"
        # SHA = 40 hex chars
        if [[ ! "$rev" =~ ^[0-9a-f]{40}$ ]]; then
            echo "$f:$line_num: unpinned action — uses \`$ref\` (rev=\`$rev\` is not a 40-char SHA)" >&2
            echo "    fix:  resolve the tag to its SHA, then write \`uses: $((echo "$ref" | sed 's/@.*//'))@<SHA> # $rev\`" >&2
            echo "    why:  unpinned tags let the upstream maintainer replace code without consent" >&2
            violations=$((violations + 1))
        fi
    done < <(grep -nE '^[[:space:]]*-?[[:space:]]*uses:' "$f" || true)
done

if [ "$violations" -gt 0 ]; then
    echo "" >&2
    echo "check-action-pins: $violations unpinned action reference(s) found." >&2
    exit 1
fi

echo "check-action-pins: ${#files[@]} workflow/action file(s) clean ✓"
exit 0
