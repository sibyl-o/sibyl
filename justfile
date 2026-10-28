# Sibyl dev-side just recipes.
#
# Goal: one-command onboarding + day-to-day Mac dev. Production runs on gmk
# via systemd; these targets are for the development half of the loop.
# See docs/DEV_SETUP.md for the full first-time setup walkthrough.
#
# Usage:
#   just                  # list recipes
#   just dev-up           # spin up PG + apply migrations
#   just dev-status       # show what's running
#   just test             # unit test suite
#   just dev-sync-prod    # rsync state from gmk
#   just dev-down         # stop containers (preserve volume)
#   just dev-clean        # nuke containers AND volume (destructive)

set shell := ["bash", "-uc"]
set dotenv-load := false

# Default: list recipes
default:
    @just --list

# First-time + idempotent: bring up PG, wait healthy, apply migrations.
dev-up:
    @./scripts/sibyl-dev-bootstrap.sh

# Show what dev services are running.
dev-status:
    @echo "── docker-compose state ──"
    @docker compose ps 2>/dev/null || echo "  (docker not running)"
    @echo
    @echo "── registry consistency ──"
    @SIBYL_TEST_MODE=1 uv run python scripts/check_registry_consistency.py --json 2>/dev/null \
        | jq -r '"  active backend: \(.active_backend)\n  pg available:   \(.pg_available)\n  json count:     \(.json_count)\n  pg count:       \(.pg_count)\n  drift count:    \(.drift_count)"' \
        || echo "  (check_registry_consistency.py not available)"
    @echo
    @echo "── stale origin/ refs ──"
    @git fetch --prune origin 2>&1 | grep -E '^ - \[' || echo "  none"
    @echo
    @echo "── last gmk sync ──"
    @if [ -f .gmk-sync/.last_dev_sync ]; then \
        echo "  $(cat .gmk-sync/.last_dev_sync)"; \
    else \
        echo "  never (run: just dev-sync-prod)"; \
    fi

# Pull canonical state from gmk (one-way, read-only): festina ledger, claude
# routine logs, paper-state sidecars, model artifacts. Stops at .gmk-sync/.
dev-sync-prod:
    @./scripts/sync_from_gmk.sh
    @date -u +"%Y-%m-%dT%H:%M:%SZ" > .gmk-sync/.last_dev_sync
    @echo "  ✓ .gmk-sync/.last_dev_sync updated"

# Stop dev services without nuking the PG volume.
dev-down:
    docker compose down

# DESTRUCTIVE: stop services AND delete the PG volume. Re-running dev-up
# will recreate the schema from scratch.
dev-clean:
    docker compose down -v

# Unit-test default (excludes integration).
test:
    uv run pytest tests/ -q

# Full test suite (unit + integration). Requires PG up.
test-all:
    uv run pytest tests/ -o "addopts=" -q

# Lint + format gate. Mirrors CI.
check:
    uv run ruff check src/ tests/
    uv run ruff format --check src/ tests/

# Auto-apply formatting + safe lint fixes.
fix:
    uv run ruff format src/ tests/
    uv run ruff check --fix src/ tests/

# Regenerate the local docs bundle: docs/llms.txt (curated index) +
# docs/llms-full.txt (full inlined text), following the llms.txt convention.
# Local-only export of Sibyl's curated docs for LLM/RAG use — nothing leaves
# the machine. Descriptions come from docs/llms_index.json (else auto-extracted
# from each file). Pass --exclude-sensitive for a shareable subset.
llms:
    uv run python scripts/build_llms_txt.py

# Repo hygiene sweep (DRY-RUN): show merged worktrees, dead branches, leaked
# subagent worktrees, and doc-stat drift that the sweep would clean. The
# "stays pristine" automation — wire scripts/com.sibyl.hygiene.plist to run
# `hygiene-apply` weekly. Safe: delegates to live-session-aware GC tools.
hygiene:
    @./scripts/hygiene-sweep.sh

# Repo hygiene sweep (APPLY): actually prune. See `just hygiene` first.
hygiene-apply:
    @./scripts/hygiene-sweep.sh --apply

# Show whether CLAUDE.md + README.md Stats lines drift from the live repo
# (file/LOC/unit/migration counts). Exit 1 on drift or a missing stat anchor.
stats:
    uv run python scripts/sync_stats.py --check

# Regenerate the CLAUDE.md + README.md Stats lines from the live repo. The
# canonical fix for stat drift — one deterministic command instead of hand
# edits (see "Documentation Sync" in CLAUDE.md). Run on /sync + the weekly
# hygiene sweep.
stats-fix:
    uv run python scripts/sync_stats.py --apply

# Show whether docs/MODULE_MAP.md (the GENERATED module map — a derived view
# over src/sibyl/ + deploy/systemd*/, never an authority) drifts from the
# tree. Exit 1 on drift. Runs in `just pre-push` + CI test.yml `lint`.
module-map:
    uv run python scripts/gen_module_map.py --check

# Regenerate docs/MODULE_MAP.md. Run on /sync + whenever a package under
# src/sibyl/ is added/removed or a unit's ExecStart changes.
module-map-fix:
    uv run python scripts/gen_module_map.py --apply

# Rebuild the auto-memory signature index (<memory dir>/.signatures.json)
# offline. The PreToolUse write-gate builds it lazily under a 6 s budget and
# skips its signature rule when that budget is exceeded — run this after a
# bulk memory edit so the gate never has to. `--report-duplicates --near 0.5`
# on the same script is the human pass over the 21-name lesson family.
memory-index:
    uv run python scripts/memory_signature_index.py --rebuild

# Show whether r_strategies/README.md's theme-grouped sleeve tables drift
# from roster.toml (the single source of truth for edge/specialist-package
# text). Exit 1 on drift.
rstrat-roster:
    uv run python scripts/sync_rstrat_roster.py --check

# Regenerate r_strategies/README.md's sleeve roster tables from roster.toml.
# Edit roster.toml's edge/pkg fields, then run this — never hand-edit the
# generated block. Run on /sync + whenever roster.toml changes.
rstrat-roster-fix:
    uv run python scripts/sync_rstrat_roster.py --apply

# Step 5 of the 2026-09-09 dev-process proposal. Per ISO week: active
# transcripts + session starts / operator_prompt_gap_minutes (a lower-bound
# interaction proxy: consecutive prompt gaps, each capped at 30 min) /
# compactions / [UNVERIFIED] tags + messages / citation-lint fires /
# action-hook blocks (allowlisted on `outcome: blocked`) + override rate / gmk
# fact probes beside oracle calls / panel calls + in/out KB per merged PR (n/a
# when a result's bytes are unresolved) / memory first-seen, excluding the seed
# cohort / agents spawned.
# Reads the Claude project-state dir (transcripts, hook logs, memory/); writes
# only its own sidecars next to the output; `n/a` = input absent, never 0. No
# daemon, no timer — the operator runs it. Extra flags pass through, e.g.
# `just telemetry --since 2026-09-01 --no-gh`.
# Weekly context-telemetry table for the last 4 ISO weeks (markdown, stdout).
telemetry *ARGS:
    uv run python scripts/context_telemetry.py {{ARGS}}

# Idempotent per (week, tz, subagents, computed_through): a re-run on the same
# day replaces (latest wins), a later day adds a new observation of the same
# week, a different --tz / --no-subagents never overwrites the other.
# Same table + append rows to ~/.claude/projects/<slug>/context_telemetry.jsonl.
telemetry-append *ARGS:
    uv run python scripts/context_telemetry.py --append {{ARGS}}

# Local mirror of CI gates — run before `git push` to catch reds in ~2 min
# instead of waiting ~25 min for ci.yml + test.yml. Composes `check` (ruff)
# with mypy/pytest scoped to the branch's diff vs origin/main, plus the
# SAME gates CI enforces (DRY-8 / GAP-4 parity, audit 2026-05-29). The
# canonical gate inventory lives in docs/CI_GATES.md.
#
# First leg re-runs the pre-commit session guard against the current cwd —
# last-chance check that the branch/cwd/dual-claim still hold before pushing.
pre-push: check
    ./scripts/_session-guard.sh
    ./scripts/mypy_changed.sh
    ./scripts/pytest_changed.sh
    # --- config + drift gates (test.yml lint + config-validate jobs) ---
    # Lock consistency: a pyproject dep edit without `uv lock` leaves uv.lock
    # stale; --frozen deploys then silently keep the old version. Fail loud.
    uv lock --check
    uv run sibyl config validate --strict
    uv run python scripts/check_portal_api_drift.py --from-import sibyl.monitoring.ops_dashboard --strict-added
    uv run python scripts/check_observability_pairs.py
    uv run python scripts/check_risk_pct_units.py
    uv run python scripts/check_civil_day_basis.py
    # NFL: games.spread_close is nflverse (positive = home favored). Rejects the
    # shipped spellings of the sportsbook cover rule in NFL code, which graded v2's
    # 2025 regular season 73.9% ATS (correctly 48.3%) until 2026-10-25.
    uv run python scripts/check_spread_sign_convention.py
    # #2117: the deploy-side twin. It shipped in #2129 and was never wired into
    # this recipe or CI, while deploy/README.md said it was — so 42 untokenized
    # timers sat behind a gate nobody ran.
    uv run python scripts/check_timer_timezones.py
    uv run python scripts/check_day_basis_declared.py --quiet
    # ADR-029 second clock: the ci.yml `tz-utc` job's file selection is
    # grep-derived, so the way it rots is by SHRINKING. This predicate is
    # sub-second. The leg's pytest run is deliberately NOT mirrored here — on an
    # Eastern workstation (gmk, and the operator's Mac) a local run reproduces
    # the `test` shards' clock, not `tz-utc`'s, so mirroring it would cost
    # minutes and prove nothing. To reproduce the leg by hand on such a host,
    # in bash (the array form, NOT `pytest $(...)` — unquoted substitution on an
    # empty selection runs `testpaths` instead and reports green, which is the
    # fail-open the job itself was rewritten to remove; stop if it prints 0):
    #   mapfile -t t < <(uv run python scripts/select_tz_sensitive_tests.py)
    #   echo "${#t[@]} files"
    #   TZ=UTC uv run pytest "${t[@]}" -q -n 2 -p no:randomly
    # A workstation in UTC already reproduces `tz-utc` with a bare run and is
    # missing the Eastern clock instead; one in a third zone reproduces neither,
    # and both are worth running by hand there.
    uv run python scripts/select_tz_sensitive_tests.py --check
    uv run python scripts/check_prereg_collisions.py
    uv run python scripts/check_test_api_drift.py
    uv run python scripts/check_innerhtml_escapes.py
    uv run python scripts/check_panes_against_routes.py
    uv run python scripts/check_portal_pages_drift.py
    uv run python scripts/check_migration_safety.py --no-heads
    uv run python scripts/audit_wiring.py --check
    uv run python scripts/producer_census.py --check
    uv run python scripts/audit_docs_coverage.py --check
    uv run python scripts/gen_module_map.py --check
    # --- workflow + deploy gates (ci.yml workflow-lint job) ---
    bash scripts/check-cache-keys.sh .github/workflows
    bash scripts/check-action-pins.sh .github/workflows
    bash scripts/test-session-guards.sh   # session-guard regression (26 cases)
    bash scripts/check_smoke_paths.sh
    bash scripts/check_legacy_plans_dir.sh   # legacy Serena plans/ must stay archived (PR #2168)
    # --- OCaml build+test (GAP-4): only when dune is installed locally ---
    @if command -v dune >/dev/null 2>&1; then \
        echo "── ocaml dune build+test ──"; \
        (cd ocaml && eval "$(opam env 2>/dev/null)" && dune build && dune test); \
    else \
        echo "── ocaml: dune not installed, skipping (CI test.yml still gates it) ──"; \
    fi

# Report tested-but-unwired modules — the "built it, forgot to wire it" backlog.
# `--check` (the CI ratchet: fail on NEW unacknowledged dark modules) runs in `just pre-push`.
#   just audit-wiring                 # full categorized report
#   just audit-wiring --check         # gate
#   just audit-wiring --update-baseline
audit-wiring *ARGS:
    uv run python scripts/audit_wiring.py {{ARGS}}

# Report modules a subsystem's docs never mention anywhere (README/CLAUDE.md,
# docs/KEY_CLASSES.md, .claude/rules/*.md) — the "grew for 6 PRs, nobody noticed
# the README stopped mentioning new files" backlog. Mention-anywhere, not a
# table-row requirement (see the script docstring for why). `--check` (the CI
# ratchet: fail on a NEW unacknowledged undocumented module) runs in `just pre-push`.
#   just audit-docs                            # full report
#   just audit-docs --check                    # gate
#   just audit-docs --update-baseline          # shrink-only: prune covered/gone entries
#   just audit-docs --update-baseline --admit-new  # also admit new entries, printed loudly
audit-docs *ARGS:
    uv run python scripts/audit_docs_coverage.py {{ARGS}}

# Audit the equity price cache for split-adjustment SCALE SEAMS — a same-day
# close discontinuity at a dyadic ratio (1/4, 1/2, 3/2, …) left behind when a
# split's re-adjustment covered only the bounded ingest lookback window. The
# seam sits between two PRESENT rows, so the R halt-gap guard never sees it and
# every rstrat panel books a fabricated -75%/+199% day.
# Exits 1 on a finding and fires the `price_cache_seam` webhook -> Slack + a
# deduped GitHub incident. Repair: docs/runbooks/price_cache_seam_repair.md.
# Scheduled weekly by sibyl-price-cache-seam-audit.timer (Sun 02:00 UTC).
#   just audit-price-cache                 # audit + alert on a finding
#   just audit-price-cache --no-alert      # local run, no webhook
audit-price-cache *ARGS:
    uv run python scripts/price_cache_seam_watch.py {{ARGS}}

# Sweep ~/.claude/plans/active-sessions.json of dead worktree entries. Dry-run
# by default — append --apply to mutate, --prune-stale-branches to also drop
# the matching local claude/* branches (origin copies preserved).
session-gc *ARGS:
    ./scripts/gc-claude-sessions.sh {{ARGS}}

# Examples:
#   just safe-merge          # gate + squash-merge current branch's PR
#   just safe-merge 678      # gate + squash-merge PR #678
#   just safe-merge 678 --force        # override the gate
# Merge a PR only if its required checks are green (integration=advisory). See docs/runbooks/safe-merge.md.
safe-merge *ARGS:
    ./scripts/safe-merge.sh {{ARGS}}

# ADR-006 v1.0 GA readiness scorecard (12 C-criteria). Examples:
#   just release-check                 # full run (ssh's to gmk for C4/C12)
#   just release-check --no-remote     # local-only; gmk-side gates → SKIP
#   just release-check --at-cut        # strict C1; run on cut day
#   just release-check --full          # C11 runs the local integration suite
release-check *ARGS:
    ./scripts/verify_release_criteria.sh {{ARGS}}

# ADR-026 v1.1 readiness scorecard, per release (v1.1.1 = weather, Amendment
# 2026-09-26): R1–R4 per domain + ANCHOR on the release's domain, then the nine
# M-criteria as consequences (VOID while that domain is unanchored). Same flags as
# release-check, plus --release X.Y.Z (default: the newest); expected RED until
# weather anchors (R3/R4 have no instrument yet). Examples:
#   just release-check-v11             # full run (ssh's to gmk read-only for R1/R2, M1–M3, M5)
#   just release-check-v11 --no-remote # local-only; gmk-side gates → SKIP
release-check-v11 *ARGS:
    ./scripts/verify_release_criteria.sh --v11 {{ARGS}}
