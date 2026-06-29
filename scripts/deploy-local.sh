#!/usr/bin/env bash
# Local deploy (the REAL gmk deploy path): smoke-test, migrate, sync env,
# restart paper-trading services.
#
# Usage:
#   ./scripts/deploy-local.sh            # crypto + dashboard (default)
#   ./scripts/deploy-local.sh --full     # + cascade-restart ALL sibyl-* user
#                                          units so they don't run stale code
#                                          (DEP-6 version-skew fix)
# Env:
#   SIBYL_DEPLOY_REQUIRE_CI=1  — fail if HEAD's CI/Test aren't green
#                                (default: advisory warn only)
#   SIBYL_DEPLOY_SKIP_MIGRATE=1 — skip the alembic upgrade step
#   SIBYL_DEPLOY_SKIP_OCAML=1   — skip the OCaml `dune build` step
#
# Concurrency: holds a non-blocking flock on /tmp/sibyl-deploy-local.lock
# so two parallel sessions can't race through "smoke → migrate → restart".
set -euo pipefail

FULL_MODE=0
for arg in "$@"; do
    case "$arg" in
        --full) FULL_MODE=1 ;;
        *) echo "unknown arg: $arg" >&2; exit 64 ;;
    esac
done

# ── Concurrency guard ─────────────────────────────────────────────────
LOCK_FILE="${SIBYL_DEPLOY_LOCK:-/tmp/sibyl-deploy-local.lock}"
exec 200>"$LOCK_FILE"
if ! flock -n 200; then
    other_pid=$(cat "${LOCK_FILE}.pid" 2>/dev/null || echo "?")
    echo "FAIL: another deploy-local.sh is in progress (pid=$other_pid, lock=$LOCK_FILE)" >&2
    echo "      re-run after it exits, or remove the lock file if stale." >&2
    exit 75  # EX_TEMPFAIL — operator can re-run
fi
echo "$$" > "${LOCK_FILE}.pid"
trap 'rm -f "${LOCK_FILE}.pid"' EXIT

log() { echo "==> $*"; }
fail() { echo "FAIL: $*" >&2; exit 1; }

cd /home/sibyl/sibyl

# Step 0: CI-green advisory (DEP-3 — the live path had NO CI gate at all).
# Advisory by default so an operator can still hotfix-deploy; set
# SIBYL_DEPLOY_REQUIRE_CI=1 to make it blocking.
HEAD_SHA="$(git rev-parse HEAD 2>/dev/null || echo "")"
if [ -n "$HEAD_SHA" ] && [ -x scripts/ci_green_check.sh ]; then
    log "Checking CI status for HEAD ($HEAD_SHA)..."
    if bash scripts/ci_green_check.sh "$HEAD_SHA"; then
        log "CI green for HEAD."
    else
        rc=$?
        if [ "$rc" = "1" ]; then
            if [ "${SIBYL_DEPLOY_REQUIRE_CI:-}" = "1" ]; then
                fail "A gating workflow is RED for HEAD. Refusing (SIBYL_DEPLOY_REQUIRE_CI=1)."
            fi
            log "WARNING: a gating workflow is RED for HEAD — deploying anyway (advisory)."
        else
            log "WARNING: CI status unverified for HEAD (rc=$rc) — deploying anyway (advisory)."
        fi
    fi
fi

# Step 1: Smoke tests (paths are existence-checked by scripts/check_smoke_paths.sh)
log "Running smoke tests..."
uv run pytest tests/unit/markets/ tests/unit/config/ -q -p no:randomly || fail "Smoke tests failed"

# Step 2: Sync environment.
# MUST be `--extra prod` (the deploy.conf source-of-truth set), NOT just
# `dashboard`: a bare `--extra dashboard` is declarative and STRIPS every prod
# extra (torch/xgboost/sqlalchemy/alembic/db/deep/crypto-ml/...), which then
# (a) breaks Step 2.5 `alembic upgrade` — alembic lives in the db extra — and
# (b) crash-loops the paper daemons restarted in Step 3 (they import torch et al).
# `prod` is a superset of `dashboard` (pyproject prod bundles dashboard). `dev`
# adds pytest for Step 1's smoke test + alembic-via-`uv run`. Recovered from a
# live break of exactly this on gmk, 2026-06-11.
log "Syncing Python environment (prod + dev)..."
uv sync --extra prod --extra dev

# Step 2.3: Rebuild the OCaml engine — BEFORE migrations/restarts, on purpose.
# OCaml source ships in the same git pulls as Python, but deploy-local.sh only
# ever synced Python deps (`uv sync`) + migrations — the OCaml binary was NEVER
# rebuilt here. So a pull that advanced OCaml left the installed binary stale:
# `sibyl-dx-kernel.service` crash-looped `unknown subcommand serve` because it
# was running a 2026-05-27 build that predated the `serve` subcommand. Rebuild
# in-place so the dx-kernel / IPC consumers run code that matches the checkout.
# Ordering: build FIRST so a `dune build` failure (fail() → exit) leaves the
# system COMPLETELY untouched — no migration applied, no service restarted —
# rather than a still-running service executing old code against a freshly
# migrated schema. The later restart still picks up this fresh binary.
# Gating: a present OCaml project with NO opam on PATH FAILS loudly — such a host
# would otherwise silently ship a stale binary (the exact bug). Only a genuinely
# absent project log-and-skips. SIBYL_DEPLOY_SKIP_OCAML=1 is the deliberate
# escape hatch (mirrors SKIP_MIGRATE). `opam exec --` runs dune inside opam's
# switch without the `eval "$(opam env)"` pitfall (a failed opam env evaluates to
# `eval ""` → rc 0, silently leaving dune un-environmented).
if [ "${SIBYL_DEPLOY_SKIP_OCAML:-}" = "1" ]; then
    log "Skipping OCaml rebuild (SIBYL_DEPLOY_SKIP_OCAML=1)."
elif [ -f ocaml/dune-project ]; then
    command -v opam >/dev/null 2>&1 || fail "OCaml project present but opam not found on PATH; set SIBYL_DEPLOY_SKIP_OCAML=1 to skip intentionally"
    log "Rebuilding OCaml engine (dune build)..."
    (cd ocaml && opam exec -- dune build) || fail "OCaml dune build failed — fix it before restarting (dx-kernel would run a stale binary)"
else
    log "OCaml project absent — skipping OCaml rebuild."
fi

# Step 2.5: Apply DB migrations (GAP-1 / DEP-5 — new code must not meet old
# schema). `heads` (plural) for the branched migration tree, matching CI.
# alembic.ini lives at migrations/alembic.ini (script_location=.), resolved
# against cwd — so run from migrations/.
if [ "${SIBYL_DEPLOY_SKIP_MIGRATE:-}" = "1" ]; then
    log "Skipping migrations (SIBYL_DEPLOY_SKIP_MIGRATE=1)."
else
    log "Applying DB migrations (alembic upgrade heads)..."
    (cd migrations && uv run --project .. alembic upgrade heads) || fail "alembic upgrade failed — fix the schema before restarting services"
fi

# Step 2.6: Re-assert skip-worktree on the runtime-mutated tournament-state
# seeds (committed seeds the flywheel rewrites in place). The bit is per-clone
# and not committed, so a re-clone / disaster-recovery box loses it and the
# checkout would go perpetually-dirty, blocking the next `git pull`. Idempotent;
# cheap; see scripts/git_skip_worktree_seeds.sh + the .gitignore rationale.
log "Ensuring skip-worktree on runtime-mutated seeds..."
./scripts/git_skip_worktree_seeds.sh || log "  (skip-worktree helper non-fatal warning — continuing)"

# Watchdog suppression: log this deploy's timestamp so
# scripts/sibyl_alert_process_watchdog.sh can subtract expected bounces
# from its flap count within a ±120s window. Real post-deploy flap
# beyond that window still alerts.
mkdir -p data/deploy
date +%s >> data/deploy/restart-events.log

# Step 3: Restart active paper trading services
SERVICES=(sibyl-paper-crypto)

for svc in "${SERVICES[@]}"; do
    if systemctl is-enabled "$svc.service" &>/dev/null; then
        log "Restarting $svc..."
        sudo systemctl restart "$svc.service"
        sleep 2
        if systemctl is-active "$svc.service" &>/dev/null; then
            log "$svc: active"
        else
            log "$svc: WARNING — not active after restart"
            journalctl -u "$svc" --no-pager -n 10
        fi
    else
        log "$svc: not enabled, skipping"
    fi
done

# Step 3b: --full cascade (DEP-6) — restart every enabled sibyl-* user unit
# so a code change reaches all of them, not just crypto. Mirrors the glob
# set in deploy/rollback.sh --full.
if [ "$FULL_MODE" = "1" ]; then
    log "--full: cascade-restarting sibyl-* user units..."
    FULL_GLOBS=("sibyl-paper-*.service" "sibyl-dx-*.service" "sibyl-festina-*.service" \
                "sibyl-copy-trader.service" "sibyl-equities-*.service")
    units=()
    for glob in "${FULL_GLOBS[@]}"; do
        # Restart only ACTIVE units (was ``--all``). The cascade refreshes the code of
        # RUNNING daemons; it must NOT resurrect an intentionally-stopped/dormant unit.
        # Under ``--all`` a deprecated static unit caught by the glob (e.g.
        # sibyl-dx-live, ADR-002) got STARTED by the cascade and then crash-looped
        # (its ReadWritePaths sandbox dir does not exist → 226/NAMESPACE) — which also
        # injected a ``●`` status glyph into the list.
        #
        # The awk additionally extracts the unit-NAME column glyph-agnostically:
        # ``systemctl list-units`` prefixes a ``●`` on a failed unit's line even with
        # --no-legend, shifting the name out of $1, so a bare ``awk '{print $1}'`` would
        # capture the glyph and try to restart a bogus "●.service" (defense-in-depth for
        # a unit that is active-but-failed at enumeration time).
        while IFS= read -r u; do [ -n "$u" ] && units+=("$u"); done \
            < <(systemctl --user list-units --no-legend --state=active "$glob" 2>/dev/null \
                | awk '{for (i = 1; i <= NF; i++) if ($i ~ /\.(service|timer|socket|target)$/) {print $i; break}}')
    done
    # Dedupe.
    mapfile -t units < <(printf '%s\n' "${units[@]}" | sort -u)
    if [ "${#units[@]}" -gt 0 ]; then
        log "Restarting ${#units[@]} user unit(s): ${units[*]}"
        systemctl --user restart "${units[@]}" || log "WARNING: one or more user units failed to restart"
        sleep 3
        for u in "${units[@]}"; do
            systemctl --user is-active "$u" &>/dev/null || log "  $u: NOT active after restart"
        done
    else
        log "  (no matching enabled sibyl-* user units)"
    fi
fi

# Step 4: Restart dashboard (user service)
log "Restarting dashboard..."
systemctl --user restart sibyl-dashboard.service
sleep 2
if systemctl --user is-active sibyl-dashboard.service &>/dev/null; then
    log "Dashboard: active"
else
    log "Dashboard: WARNING — not active after restart"
fi

# Step 5: Functional healthcheck (GAP-8) — process-up != trading-correctly.
# Advisory: surface problems without failing the deploy (services are
# already restarted). Set SIBYL_DEPLOY_HEALTH_STRICT=1 to make it blocking.
log "Running post-deploy healthcheck..."
health_rc=0
# 5a: dashboard HTTP health endpoint (just restarted above).
if command -v curl >/dev/null 2>&1; then
    sleep 3
    if curl -fsS --max-time 5 http://127.0.0.1:8271/health >/dev/null 2>&1; then
        log "  dashboard /health: OK"
    else
        log "  dashboard /health: WARNING — not responding 200"
        health_rc=1
    fi
fi
# 5b: paper-trading functional health (data freshness, expert health, etc.).
if [ -f scripts/paper_health_check.py ]; then
    if uv run python scripts/paper_health_check.py --quiet; then
        log "  paper health: OK"
    else
        log "  paper health: WARNING — see output above"
        health_rc=1
    fi
fi
if [ "$health_rc" -ne 0 ] && [ "${SIBYL_DEPLOY_HEALTH_STRICT:-}" = "1" ]; then
    fail "Post-deploy healthcheck failed (SIBYL_DEPLOY_HEALTH_STRICT=1)."
fi

log "Deploy complete."
