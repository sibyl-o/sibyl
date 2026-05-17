#!/usr/bin/env bash
# Run mypy on Python files changed since the merge-base with origin/main.
#
# Mirrors what ci.yml runs on the full tree but scoped to the diff — keeps
# pre-push under a few seconds instead of the multi-minute full-tree pass.
# Falls back to staged files when the branch has no diff vs main yet.
#
# Usage:
#   scripts/mypy_changed.sh
#   BASE_REF=origin/main scripts/mypy_changed.sh   # override base ref
set -euo pipefail

base_ref="${BASE_REF:-origin/main}"

if ! git rev-parse --verify "$base_ref" >/dev/null 2>&1; then
    # Fresh clone or detached state — fall back to HEAD~1
    base_ref="HEAD~1"
fi

# Three-dot diff: changes on HEAD since the merge-base with base_ref.
mapfile -t changed < <(
    git diff --name-only --diff-filter=ACMR "${base_ref}...HEAD" -- 'src/sibyl/**/*.py'
    git diff --name-only --diff-filter=ACMR --cached -- 'src/sibyl/**/*.py'
    git diff --name-only --diff-filter=ACMR -- 'src/sibyl/**/*.py'
)

# Dedupe + drop deleted files (mypy chokes on missing paths)
mapfile -t files < <(
    printf '%s\n' "${changed[@]}" \
        | awk 'NF' \
        | sort -u \
        | while read -r f; do [[ -f "$f" ]] && echo "$f"; done
)

if [[ ${#files[@]} -eq 0 ]]; then
    echo "  mypy_changed: no src/sibyl/**/*.py diff vs $base_ref — skipping"
    exit 0
fi

echo "  mypy_changed: ${#files[@]} file(s) vs $base_ref"
exec uv run mypy "${files[@]}" --ignore-missing-imports
