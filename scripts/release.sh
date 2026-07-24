#!/usr/bin/env bash
# Automated release pipeline for Sibyl.
#
# Usage:
#   scripts/release.sh vX.Y.Z
#
# What it does (idempotent — safe to re-run if any step fails):
#   1. Validates the version arg matches semver vX.Y.Z[-prerelease]
#   2. Verifies working tree clean + on `main` + up to date with origin
#   3. Verifies CHANGELOG.md has an `[Unreleased]` section with content
#   4. Bumps pyproject.toml `version = ...` (strips any `-dev` suffix)
#   5. Promotes the [Unreleased] section to [X.Y.Z] — YYYY-MM-DD
#   6. Adds a fresh empty [Unreleased] section at the top
#   7. Commits the two files with a release-style message
#   8. Creates a signed annotated tag (requires Yubikey for commit.gpgsign)
#   9. Pushes main + tag to origin
#   10. Creates the GitHub release with notes extracted from CHANGELOG
#
# After this script: open a follow-up PR bumping pyproject to the next
# `-dev` version (e.g. v0.4.0 → 0.5.0-dev). The script doesn't do that
# because the choice of "next" is policy, not mechanical.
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
if git ls-remote --tags origin | grep -q "refs/tags/${TAG}$"; then
    echo "error: tag '$TAG' already exists on origin; cannot re-release the same version" >&2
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

# ── 4. bump pyproject.toml version ──────────────────────────────────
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
git add pyproject.toml CHANGELOG.md
git commit -m "chore(release): $TAG" >/dev/null
echo "info: committed release bump"

# ── 7. sign tag (uses commit.gpgsign config — Yubikey will prompt) ──
git tag -s "$TAG" -m "$TAG"
echo "info: signed tag $TAG (verify with: git tag -v $TAG)"

# ── 8. push main + tag to origin ────────────────────────────────────
git push origin main
git push origin "$TAG"
echo "info: pushed main + $TAG to origin"

# ── 9. create GitHub release from CHANGELOG slice ───────────────────
# Extract the just-released section content (without the heading).
RELEASE_NOTES="$(mktemp)"
trap 'rm -f "$RELEASE_NOTES"' EXIT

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
     - Edit pyproject.toml
     - Open PR labeled 'chore(release): bump to next -dev'

EOF
