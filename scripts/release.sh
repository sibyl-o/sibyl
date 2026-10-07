#!/usr/bin/env bash
# Automated release pipeline for Sibyl.
#
# Usage:
#   scripts/release.sh vX.Y.Z
#
# What it does (until the release commit, any failure leaves the tree as it found it;
# a failed tag or push after it prints the one-line undo):
#   1. Validates the version arg matches semver vX.Y.Z[-prerelease]
#   2. Verifies working tree clean + on `main` + up to date with origin
#   3. Verifies CHANGELOG.md has an `[Unreleased]` section with content
#   4. Bumps pyproject.toml `version = ...` (strips any `-dev` suffix), then relocks
#      uv.lock (`uv lock --offline`): the lock carries the project's own version, and
#      CI's required `config-validate` runs `uv lock --check`, so a release commit
#      without the relock turns main red. The relock may change ONLY sibyl's own version
#      line; anything else means origin/main's lock was not current, and the script stops.
#      Until step 7's commit SUCCEEDS, any exit (a refusal, an error, Ctrl-C, SIGTERM, a
#      failed commit) unstages and restores pyproject.toml, uv.lock and CHANGELOG.md. A
#      restore that fails says so, keeps the backups and prints how to restore by hand.
#      After the commit, a failed tag or push leaves the commit LOCAL only (the push is
#      atomic) and prints the one-line undo.
#   5. Promotes the [Unreleased] section to [X.Y.Z] — YYYY-MM-DD
#   6. Adds a fresh empty [Unreleased] section at the top
#   7. Commits the three files (pyproject.toml, uv.lock, CHANGELOG.md) with a
#      release-style message
#   8. Creates a signed annotated tag (requires Yubikey for commit.gpgsign)
#   9. Pushes main + tag to origin in ONE atomic push
#   10. Creates the GitHub release with notes extracted from CHANGELOG
#
# After this script: open a follow-up PR bumping pyproject to the next
# `-dev` version (e.g. v0.4.0 → 0.5.0-dev), relocked (`uv lock --offline`) in the same PR.
# The script doesn't do that because the choice of "next" is policy, not
# mechanical.
#
# A uv.lock change makes gmk's post-merge hook DEFER every daemon restart
# (`venv_lock_mismatch`, scripts/restart_stale_daemons.sh) until a manual
# scripts/deploy-local.sh, so schedule the cut and its deploy outside the merge
# quiet windows (12:30–17:00Z daily; Sun 20:00 – Mon 04:30 EDT).
#
# See docs/RELEASE.md for the full release process.

set -euo pipefail

if [[ $# -ne 1 ]]; then
    echo "Usage: $0 vX.Y.Z" >&2
    exit 64
fi

TAG="$1"

# ── 1. validate version arg ──────────────────────────────────────────
if ! [[ "$TAG" =~ ^v[0-9]+\.[0-9]+\.[0-9]+(-[A-Za-z0-9.]+)?$ ]]; then
    echo "error: '$TAG' is not a valid semver tag (expected vX.Y.Z or vX.Y.Z-prerelease)" >&2
    exit 1
fi
VERSION="${TAG#v}"  # strip leading 'v'

# ── 2. working-tree + branch + remote checks ─────────────────────────
REPO_ROOT="$(git rev-parse --show-toplevel)"
cd "$REPO_ROOT"

if ! git diff-index --quiet HEAD --; then
    echo "error: working tree has uncommitted changes; commit or stash first" >&2
    exit 1
fi

BRANCH="$(git rev-parse --abbrev-ref HEAD)"
if [[ "$BRANCH" != "main" ]]; then
    echo "error: must be on 'main' (currently on '$BRANCH')" >&2
    echo "       checkout main and re-run, or override with: git checkout main && $0 $TAG" >&2
    exit 1
fi

git fetch --quiet origin main
LOCAL="$(git rev-parse HEAD)"
REMOTE="$(git rev-parse origin/main)"
if [[ "$LOCAL" != "$REMOTE" ]]; then
    echo "error: local main ($LOCAL) is out of sync with origin/main ($REMOTE)" >&2
    echo "       run: git pull --ff-only origin main" >&2
    exit 1
fi

if git rev-parse "$TAG" >/dev/null 2>&1; then
    echo "error: tag '$TAG' already exists locally; delete with: git tag -d $TAG" >&2
    exit 1
fi
# Drained, never `| grep -q` (#2492): grep -q exits at its first match, the producer
# then takes SIGPIPE (141), and under pipefail the pipeline reads FALSE on a large input.
# origin's tag list outgrows the buffer as releases accrue.
if git ls-remote --tags origin | grep "refs/tags/${TAG}$" >/dev/null; then
    echo "error: tag '$TAG' already exists on origin; cannot re-release the same version" >&2
    exit 1
fi

# The relock (step 4) needs uv. Checked BEFORE any file is touched.
if ! command -v uv >/dev/null 2>&1; then
    echo "error: uv not found; the release relocks uv.lock (step 4)" >&2
    exit 1
fi
if [[ ! -f uv.lock ]]; then
    echo "error: uv.lock not found" >&2
    exit 1
fi

# ── 3. CHANGELOG.md must have an [Unreleased] section with content ──
if [[ ! -f CHANGELOG.md ]]; then
    echo "error: CHANGELOG.md not found" >&2
    exit 1
fi

# Extract just the [Unreleased] section body (between '## [Unreleased]'
# and the next '## ['). Strip the heading line; check there's substance.
UNRELEASED_BODY="$(awk '
    /^## \[Unreleased\]/ { in_section = 1; next }
    /^## \[/ && in_section { in_section = 0 }
    in_section { print }
' CHANGELOG.md)"

if [[ -z "$(echo "$UNRELEASED_BODY" | tr -d '[:space:]-')" ]]; then
    echo "error: CHANGELOG.md [Unreleased] section is empty" >&2
    echo "       fill it in before running this script" >&2
    exit 1
fi

# ── 4. bump pyproject.toml version, then relock uv.lock ─────────────
# ONE ROLLBACK for every premature exit (release tooling rounds 1-3). The three files the
# release edits are backed up, and the rollback is ARMED, before the first edit. It is
# DISARMED at the transaction boundary: right after `git commit` SUCCEEDS. Until then, ANY
# exit (a handled refusal, an unhandled `set -e` failure, SIGINT, SIGTERM, a commit that
# fails, e.g. on a signing timeout) unstages the three files and copies the backups back
# in the EXIT trap. The tree is left as the preflight found it: nothing staged, committed,
# tagged or pushed. Each step is attempted on its own. If any fails, the backups are KEPT
# and printed, and nothing claims the tree is restored. INT and TERM exit with their own
# failing status (130, 143). After the boundary, a failed tag or push leaves the release
# commit LOCAL only (the push is atomic, so origin is untouched); the trap prints the
# one-line undo.
PYPROJECT_BACKUP="$(mktemp)"
LOCK_BACKUP="$(mktemp)"
CHANGELOG_BACKUP="$(mktemp)"
RELEASE_NOTES="$(mktemp)"
ROLLBACK_ARMED=0
COMMITTED=0
TAGGED=0
PUSHED=0
rollback() {
    local failed=""
    # The index first: before the commit, HEAD is still the commit the preflight checked.
    git restore --staged -- pyproject.toml uv.lock CHANGELOG.md || failed="$failed the index"
    cp "$PYPROJECT_BACKUP" pyproject.toml || failed="$failed pyproject.toml"
    cp "$LOCK_BACKUP" uv.lock || failed="$failed uv.lock"
    cp "$CHANGELOG_BACKUP" CHANGELOG.md || failed="$failed CHANGELOG.md"
    if [[ -n "$failed" ]]; then
        echo "error: the RESTORE FAILED for:$failed" >&2
        echo "       nothing was committed; the backups are KEPT. Restore by hand:" >&2
        echo "         git restore --staged -- pyproject.toml uv.lock CHANGELOG.md" >&2
        echo "         cp '$PYPROJECT_BACKUP' pyproject.toml" >&2
        echo "         cp '$LOCK_BACKUP' uv.lock" >&2
        echo "         cp '$CHANGELOG_BACKUP' CHANGELOG.md" >&2
        return 1
    fi
    echo "       pyproject.toml, uv.lock and CHANGELOG.md are restored and unstaged; nothing was committed" >&2
    return 0
}
on_exit() {
    local status=$?
    trap - EXIT
    if [[ "$ROLLBACK_ARMED" == 1 ]]; then
        ROLLBACK_ARMED=0
        if ! rollback; then
            rm -f "$RELEASE_NOTES"
            exit $((status == 0 ? 1 : status))
        fi
    elif [[ "$status" != 0 && "$COMMITTED" == 1 && "$PUSHED" == 0 ]]; then
        local undo="git reset --hard origin/main"
        if [[ "$TAGGED" == 1 ]]; then
            undo="$undo && git tag -d $TAG"
        fi
        echo "error: the release commit is LOCAL only; origin is untouched (the push is atomic). To undo it:" >&2
        echo "       $undo" >&2
    fi
    rm -f "$PYPROJECT_BACKUP" "$LOCK_BACKUP" "$CHANGELOG_BACKUP" "$RELEASE_NOTES"
    exit "$status"
}
trap on_exit EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
cp pyproject.toml "$PYPROJECT_BACKUP"
cp uv.lock "$LOCK_BACKUP"
cp CHANGELOG.md "$CHANGELOG_BACKUP"
ROLLBACK_ARMED=1
# A refusal reports and exits non-zero; the EXIT trap does the restore.
restore_and_stop() {
    echo "error: $1" >&2
    exit 1
}

CURRENT_PYPROJECT_VERSION="$(awk -F'"' '/^version = / { print $2; exit }' pyproject.toml)"
if [[ "$CURRENT_PYPROJECT_VERSION" == "$VERSION" ]]; then
    echo "info: pyproject.toml already at $VERSION; skipping bump"
else
    # Replace only the first 'version = "..."' line under [project] (top of file)
    # to avoid touching version pins in dependency strings.
    python3 -c "
import re, pathlib
p = pathlib.Path('pyproject.toml')
text = p.read_text()
new = re.sub(r'^version = \"[^\"]+\"', f'version = \"$VERSION\"', text, count=1, flags=re.MULTILINE)
if new == text:
    raise SystemExit('failed to update pyproject.toml version line')
p.write_text(new)
"
    echo "info: bumped pyproject.toml: $CURRENT_PYPROJECT_VERSION → $VERSION"
fi

# Relock: uv.lock records the project's own version, so a bump without a relock fails
# CI's required `uv lock --check` (config-validate) on main. v1.0.0's release commit
# (8e85acce1) left the lock at 0.4.1.dev0 until #995 relocked it.
# - OFFLINE: a relock of a current lock needs only the project's own version, so one
#   that needs the network to resolve means origin/main's lock is not current. Stop.
# - The relock may change only sibyl's own `version` line, compared BYTE for byte (a
#   line-ending rewrite is a change too). Any other change means origin/main's lock was
#   not current, which is fixed in a reviewed PR, never folded into a release commit.
if ! uv lock --offline --quiet; then
    restore_and_stop "\`uv lock --offline\` failed: a lock that needs the network (or cannot resolve) is not current on origin/main; relock it in a reviewed PR first"
fi
if ! python3 - "$LOCK_BACKUP" <<'PY'
import pathlib, re, sys
entry = re.compile(rb'(\[\[package\]\]\r?\nname = "sibyl"\r?\nversion = )"[^"]*"')
before = pathlib.Path(sys.argv[1]).read_bytes()
after = pathlib.Path("uv.lock").read_bytes()
if len(entry.findall(before)) != 1 or len(entry.findall(after)) != 1:
    raise SystemExit("error: uv.lock does not hold exactly one sibyl package entry")
if entry.sub(rb'\1"*"', before) != entry.sub(rb'\1"*"', after):
    raise SystemExit(
        "error: `uv lock` changed more than sibyl's own version; origin/main's uv.lock "
        "is not current. Relock it in a reviewed PR first"
    )
PY
then
    restore_and_stop "the relock was refused (above)"
fi
echo "info: relocked uv.lock (sibyl's own version only)"

# ── 5. promote [Unreleased] to [X.Y.Z] — YYYY-MM-DD ─────────────────
TODAY="$(date -u +%Y-%m-%d)"
python3 -c "
import pathlib, re
p = pathlib.Path('CHANGELOG.md')
text = p.read_text()
# Add fresh [Unreleased] section + rename existing [Unreleased] to [$VERSION] — $TODAY
new_section = '## [Unreleased]\n\n_No changes yet._\n\n---\n\n## [$VERSION] — $TODAY'
new = text.replace('## [Unreleased]', new_section, 1)
if new == text:
    raise SystemExit('failed to promote [Unreleased] section in CHANGELOG.md')
p.write_text(new)
"
echo "info: CHANGELOG.md [Unreleased] → [$VERSION] — $TODAY"

# ── 6. commit the version + changelog bump ──────────────────────────
# The transaction boundary is the commit SUCCEEDING (round 3): a commit that fails (a
# signing timeout, a hook) is rolled back like any other early exit. After it, a failed
# tag or push prints the one-line undo instead (step 4).
git add pyproject.toml uv.lock CHANGELOG.md
git commit -m "chore(release): $TAG" >/dev/null
ROLLBACK_ARMED=0
COMMITTED=1
echo "info: committed release bump"

# ── 7. sign tag (uses commit.gpgsign config — Yubikey will prompt) ──
git tag -s "$TAG" -m "$TAG"
TAGGED=1
echo "info: signed tag $TAG (verify with: git tag -v $TAG)"

# ── 8. push main + tag to origin, ATOMICALLY ────────────────────────
# One push: main and the tag land together or neither does (release tooling round 1).
git push --atomic origin main "$TAG"
PUSHED=1
echo "info: pushed main + $TAG to origin (atomic)"

# ── 9. create GitHub release from CHANGELOG slice ───────────────────
# Extract the just-released section content (without the heading).

python3 -c "
import pathlib, re
text = pathlib.Path('CHANGELOG.md').read_text()
# Match content from '## [\$VERSION]' (after the heading line) up to the next '## ['
m = re.search(r'^## \[' + re.escape('$VERSION') + r'\][^\n]*\n(.*?)(?=^## \[|\Z)', text, re.MULTILINE | re.DOTALL)
if not m:
    raise SystemExit('failed to extract release section from CHANGELOG.md')
pathlib.Path('$RELEASE_NOTES').write_text(m.group(1).rstrip() + '\n')
"

gh release create "$TAG" --title "$TAG" --notes-file "$RELEASE_NOTES" >/dev/null
echo "info: GitHub release created: https://github.com/sibyl-o/sibyl/releases/tag/$TAG"

cat <<EOF

Release $TAG complete.

Next steps:
  1. Verify: gh release view $TAG
  2. Bump pyproject to next -dev version (e.g. ${VERSION%.*}.$((${VERSION##*.}+1))-dev):
     - Edit pyproject.toml, then relock: uv lock --offline
     - Open PR labeled 'chore(release): bump to next -dev'

EOF
