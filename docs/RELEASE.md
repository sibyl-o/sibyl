# Sibyl Release Process

Sibyl is a private, closed-source trading system. Releases are git tags +
GitHub releases on `sibyl-o/sibyl`, not PyPI packages. Versioning tracks
**operational stability** (production-grade autonomous operation guarantees),
not public API contracts.

## Cadence

- **Patch** (`x.y.Z`) — bug fixes, no behavior change for operators. Cut as needed.
- **Minor** (`x.Y.0`) — new features, new domains, new exchanges, new risk layers. Cut when a coherent scope of work is stable.
- **Major** (`X.0.0`) — **an operational-trust contract is crossed.** v1.0.0 (2026-06-15) was the GA milestone (per `docs/adr/006-v1.0-ga-readiness.md`); that meaning is now spent. Post-1.0, a major marks a step up the **trust ladder**: **v2.0.0 = model-trust** (the learned DL/RL brain becomes the trusted live decision-maker; capital still ADR-005 gated — `docs/adr/019-v2-ga-readiness.md`); **v3.0.0 = capital-trust** (real money at scale, gated on demonstrated shadow PnL). Forward plan: `docs/ROADMAP.md`.

- **The v1.1 line is the exception** (operator decision, 2026-09-26: "Weather = 1.1.1; amend
  RELEASE.md". Mechanics: `docs/adr/026-v1.1-readiness.md`, Amendment 2026-09-26, which is
  Accepted 2026-09-27).
  - v1.1 is released **per anchored domain**, and its patch number names a *domain
    release*, not a bug-fix release.
  - **v1.1.1 = weather.** Each later domain ships as the next v1.1.x, once an amendment of
    ADR-026 binds it.
  - **No v1.1.0 is cut.** The 2026-09-17 amendment left no domain-free v1.1 to release.
  - After v1.1.1, `pyproject.toml` goes to `1.1.2-dev`.

Between releases, `pyproject.toml` has a `-dev` suffix (e.g. `0.4.0-dev`) so
the in-tree version is never mistaken for the latest tagged release.

## Release process

### 1. Pre-release: stabilize HEAD

- All P0 audit items from `docs/audits/<latest>/00-summary.md` closed.
- CI green on `main`: `gh run list --workflow ci.yml --limit 5` shows all `completed/success`.
- Dependabot HIGH alerts at 0: `gh api repos/sibyl-o/sibyl/dependabot/alerts --jq '[.[] | select(.state == "open" and .security_advisory.severity == "high")] | length'`.
- gmk production runs latest `main` without P0/P1 incidents for the soak window.

### 2. Bump version

Edit `pyproject.toml`:

```
version = "x.y.z-dev"  →  version = "x.y.z"
```

Then relock, OFFLINE: `uv lock --offline`. uv.lock records the project's own version, and CI's required
`config-validate` runs `uv lock --check`, so a bump without the relock turns main red.
The relock must change ONLY sibyl's own `version` line in uv.lock; anything else means
main's lock was not current, which is fixed in a reviewed PR first. So does a relock
that needs the network.

### 3. Finalize CHANGELOG

Move the `[Unreleased]` section to a new `[x.y.z] — YYYY-MM-DD` section.
Categorize entries by Added / Changed / Deprecated / Removed / Fixed /
Security / Hardening / Infrastructure / Models. For minor + major releases,
include a "By the numbers" table generated from:

```bash
git log v<previous>..HEAD --shortstat | \
  awk '/files? changed/ {f+=$1; i+=$4; d+=$6} END {print f, i, d}'
```

### 4. Commit, tag, push

```bash
git add pyproject.toml uv.lock CHANGELOG.md
git commit -m "chore(release): vX.Y.Z"
git tag -s vX.Y.Z -m "vX.Y.Z"   # -s requires Yubikey signing
git push --atomic origin main vX.Y.Z   # main and the tag together, or neither
```

### 5. Publish GitHub release

```bash
# Extract the just-released section from CHANGELOG.md
gh release create vX.Y.Z \
  --title "vX.Y.Z" \
  --notes-file <(awk '/^## \[X\.Y\.Z\]/,/^## \[/{if (!/^## \[/ || $0 ~ /^## \[X\.Y\.Z\]/) print}' CHANGELOG.md)
```

Or use `scripts/release.sh vX.Y.Z`, which does steps 2–5, the relock and its guard
included. Until its release commit succeeds, any exit (a refusal, an error, Ctrl-C,
SIGTERM, a failed commit such as a signing timeout) unstages and restores pyproject.toml,
uv.lock and CHANGELOG.md. If a restore fails, the script says so, keeps the backups and
prints the commands that restore them.

**If the tag or the push fails after the release commit**, the commit is LOCAL only: the
push is atomic, so origin is untouched. Undo it with `git reset --hard origin/main`, plus
`git tag -d vX.Y.Z` if the tag was made (release.sh prints the exact line), then fix the
cause and re-run.

**Schedule the cut and its deploy outside the merge quiet windows** (12:30–17:00Z daily;
Sun 20:00 – Mon 04:30 EDT). The release commit changes uv.lock, so gmk's post-merge
hook DEFERS every daemon restart (`venv_lock_mismatch`, `scripts/restart_stale_daemons.sh`)
until a manual `scripts/deploy-local.sh`.

### 6. Post-release: bump pyproject to next `-dev`

Open a follow-up PR:

```
version = "X.Y.Z"  →  version = "X.Y.(Z+1)-dev"
```

and relock (`uv lock --offline`) in the same PR, for the same reason as step 2.

So the in-tree version always points to "what's next, not what shipped."

## Hotfix process

For a P0 production bug on the latest release:

1. Branch from the tag: `git checkout -b hotfix/X.Y.(Z+1) vX.Y.Z`
2. Apply fix, commit, push
3. Open PR against `main`
4. After merge, repeat steps 2-5 above with `vX.Y.(Z+1)`
5. Cherry-pick back to any other supported release branches

## Soak windows

For major releases (`X.0.0`):

- Cut the pre-major release (e.g. v0.4.0) and run it on gmk for **30+ days**
  without P0/P1 incidents.
- Track incidents in `docs/postmortems/` — any postmortem resets the soak counter.
- Document the soak conclusion in the major release's CHANGELOG entry.

## References

- Versioning plan: `~/.claude/plans/vast-sniffing-hickey.md` (0.3 → 0.4 → 1.0)
- 1.0 GA criteria: `docs/adr/006-v1.0-ga-readiness.md` (forthcoming in Phase D)
- Audit ledger: `docs/audits/`
- Postmortem ledger: `docs/postmortems/`
