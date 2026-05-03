#!/usr/bin/env bash
# Install Sibyl's local git hooks (pre-commit + pre-push) into .git/hooks/.
#
# .git/hooks/ isn't tracked by git, so each clone needs the hooks
# installed independently. Run this once on each machine you push from.
#
# Phase L.21 — replaces "manually copy from this dev box".

set -euo pipefail

repo_root=$(git rev-parse --show-toplevel)
hooks_dir="$repo_root/.git/hooks"
src_dir="$repo_root/scripts/git-hooks"

if [[ ! -d "$src_dir" ]]; then
  echo "error: $src_dir not found — checked out the wrong repo?" >&2
  exit 1
fi

mkdir -p "$hooks_dir"

for hook in pre-commit pre-push; do
  src="$src_dir/$hook"
  dst="$hooks_dir/$hook"
  if [[ ! -f "$src" ]]; then
    echo "warn: $src missing — skipping" >&2
    continue
  fi
  if [[ -f "$dst" && ! -L "$dst" ]]; then
    # Existing hook isn't a symlink — back it up before clobbering.
    backup="$dst.backup.$(date +%s)"
    mv "$dst" "$backup"
    echo "backed up existing $hook → $backup"
  fi
  # Symlink so future updates to scripts/git-hooks/ propagate without
  # re-running this installer.
  ln -sfn "$src" "$dst"
  chmod +x "$src"
  echo "installed: $dst → $src"
done

echo
echo "done. test with:"
echo "  echo 'noop' > /tmp/test_hook && git diff --cached --name-only  # see what'd be linted"
echo "  git push --dry-run                                            # see what pre-push would gate"
