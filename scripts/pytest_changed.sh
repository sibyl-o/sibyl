#!/usr/bin/env bash
# Run pytest only for modules touched by the current branch's diff vs origin/main.
#
# Mapping: src/sibyl/<pkg>/<file>.py → tests/unit/<pkg>/   (whole package)
#          src/sibyl/<file>.py        → tests/unit/        (top-level)
# Walks up the tree if the immediate dir doesn't exist as a test dir.
#
# Skips integration tests (-m 'not integration') to keep this fast.
# Exits 0 with a notice if no mapping fires OR the scoped dirs hold only
# integration tests (pytest exit 5, no tests collected) — pre-push stays green.
#
# Usage:
#   scripts/pytest_changed.sh
#   BASE_REF=origin/main scripts/pytest_changed.sh
set -euo pipefail

script_dir=$(cd "$(dirname "$0")" && pwd -P)
repo_root=$(cd "$script_dir/.." && pwd -P)
cd "$repo_root"

base_ref="${BASE_REF:-origin/main}"
if ! git rev-parse --verify "$base_ref" >/dev/null 2>&1; then
    base_ref="HEAD~1"
fi

mapfile -t changed < <(
    git diff --name-only --diff-filter=ACMR "${base_ref}...HEAD" -- 'src/sibyl/**/*.py' 'tests/**/*.py'
    git diff --name-only --diff-filter=ACMR --cached -- 'src/sibyl/**/*.py' 'tests/**/*.py'
    git diff --name-only --diff-filter=ACMR -- 'src/sibyl/**/*.py' 'tests/**/*.py'
)

declare -a test_dirs=()

# Walk a candidate test path up the tree until a directory exists.
resolve_test_dir() {
    local candidate="$1"
    while [[ "$candidate" != "tests" && "$candidate" != "." && "$candidate" != "/" ]]; do
        if [[ -d "$candidate" ]]; then
            echo "$candidate"
            return 0
        fi
        candidate=$(dirname "$candidate")
    done
    [[ -d "tests/unit" ]] && echo "tests/unit"
}

for f in "${changed[@]}"; do
    [[ -z "$f" ]] && continue
    if [[ "$f" == tests/* ]]; then
        # Changed test file → run its enclosing dir
        td=$(dirname "$f")
        test_dirs+=("$td")
        continue
    fi
    if [[ "$f" == src/sibyl/* ]]; then
        # Strip src/sibyl/ prefix; drop trailing /file.py to get pkg path
        rel=${f#src/sibyl/}
        pkg_dir=$(dirname "$rel")
        if [[ "$pkg_dir" == "." ]]; then
            candidate="tests/unit"
        else
            candidate="tests/unit/$pkg_dir"
        fi
        resolved=$(resolve_test_dir "$candidate" || true)
        [[ -n "$resolved" ]] && test_dirs+=("$resolved")
    fi
done

if [[ ${#test_dirs[@]} -eq 0 ]]; then
    echo "  pytest_changed: no matching test dirs for diff vs $base_ref — skipping"
    exit 0
fi

# Dedupe
mapfile -t unique_dirs < <(printf '%s\n' "${test_dirs[@]}" | sort -u)

echo "  pytest_changed: ${#unique_dirs[@]} dir(s) — ${unique_dirs[*]}"

# Two passes, mirroring CI (.github/workflows/nightly.yml): `serial`-marked
# tests run on a single worker (-n 0); everything else runs under the addopts
# -n 4. Serial tests are marked because they MUST NOT share an xdist worker —
# either process-state contamination, or (drawdown_predictor) XGBoost trains
# that starve each other for cores under xdist on a contended box. The old
# single -n 4 pass ran serial tests in parallel anyway, reintroducing exactly
# the flake the marker exists to prevent.
#
# pytest exit code 5 == "no tests collected" — happens when the scoped dirs hold
# nothing matching a marker expression (e.g. no serial tests, or only
# integration tests). Treat it as a no-op pass, matching the "pre-push stays
# green when there's nothing to run" intent documented above.
#
# Worktree fix: xdist workers inherit sys.executable from the pytest binary,
# which points at the MAIN checkout's venv (the worktree venv has no pytest).
# Without PYTHONPATH the workers import sibyl from the main checkout's src/,
# not the worktree's — so tests for branch-only changes fail. Prepending
# $repo_root/src ensures workers load the branch's code. In the main checkout
# this is a no-op (the .pth file already has the same path on sys.path).
export PYTHONPATH="${repo_root}/src${PYTHONPATH:+:${PYTHONPATH}}"
set +e
uv run pytest "${unique_dirs[@]}" -q -m 'not integration and not serial'
par_rc=$?
uv run pytest "${unique_dirs[@]}" -q -m 'not integration and serial' -n 0
ser_rc=$?
[[ $par_rc -eq 5 ]] && par_rc=0
[[ $ser_rc -eq 5 ]] && ser_rc=0
set -e

if [[ $par_rc -ne 0 ]]; then
    exit "$par_rc"
fi
exit "$ser_rc"
