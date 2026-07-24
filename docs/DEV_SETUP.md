# Mac Dev Setup

One-page first-time onboarding for a fresh Sibyl clone on a Mac. Production
runs on `gmk` via systemd; this page covers the development half of the loop.

## Prerequisites

- macOS 14+ on Apple Silicon
- [`uv`](https://github.com/astral-sh/uv) — Python toolchain (`brew install uv`)
- [`just`](https://github.com/casey/just) — recipe runner (`brew install just`)
- Docker Desktop OR Colima — for the dev PostgreSQL container
- `git`, `gh` (GitHub CLI), `psql` for ad-hoc queries
- Optional: `R` for NFL/MLB ingestion scripts (only if working on those domains)

## First-time setup (≤2 minutes)

```bash
git clone git@github.com:sibyl-o/sibyl.git
cd sibyl
cp .env.example .env       # then edit DB_PASSWORD to any value before running bootstrap
uv sync                    # install Python deps
just dev-up                # spin up PG + alembic migrations + self-check
```

That's it. The bootstrap script (`scripts/sibyl-dev-bootstrap.sh`):

1. Verifies `.env` exists
2. Checks `docker compose` is available
3. Starts the `db` service (idempotent — skips if already running)
4. Waits up to 60s for PG to become healthy
5. Runs `alembic upgrade head` (no-op when at head)
6. Runs `scripts/check_registry_consistency.py` as a smoke test

If any step fails, the script exits non-zero with the specific diagnosis.

## Daily-use recipes

| Command | What it does |
|---|---|
| `just` | List all recipes |
| `just dev-up` | Bring up PG + apply migrations (idempotent) |
| `just dev-status` | Show what's running + last gmk sync time |
| `just test` | Unit tests (`pytest tests/ -q`) |
| `just test-all` | Unit + integration tests (requires PG up) |
| `just check` | `ruff check` + `ruff format --check` (mirror CI) |
| `just fix` | Auto-apply formatting + safe lint fixes |
| `just dev-sync-prod` | Rsync state from gmk → `.gmk-sync/` |
| `just dev-down` | Stop containers (preserve PG volume) |
| `just dev-clean` | **DESTRUCTIVE** — stop containers + delete PG volume |

## Environment variables

Canonical template: `.env.example`. Copy to `.env` and edit `DB_PASSWORD` to
anything before running `just dev-up` — `changeme` is intentionally a
"you must override this" placeholder. The dev PG container binds to
`localhost:5433` with no external exposure; any value works. Production
(gmk) uses `/etc/sibyl/env` with real secrets, untouched by this flow.

`SIBYL_TEST_MODE=1` (in `sibyl.db._load_dotenv`) bypasses `.env` injection
into `os.environ` during tests, so default-config test fixtures don't get
contaminated by a real `DB_HOST` value.

## How dev differs from prod

| Surface | Mac dev | gmk prod |
|---|---|---|
| Database | Docker PG on `localhost:5433` (`docker compose`) | Bare-metal PG, real secrets in `/etc/sibyl/env` |
| Services | Run ad-hoc via `uv run sibyl ...` | systemd units (203 system + 7 user scope) |
| Model registry | `models/registry.json` (JSON) | `models/registry.json` + `model_registry` PG table |
| Paper traders | Manual `sibyl run --paper ...` | `sibyl-paper-*.service` (always-on) |
| External APIs | Set keys in `.env` if needed | Set in `/etc/sibyl/env` |
| Dashboard | `uvicorn ... --port 8271` | `sibyl-dashboard.service` (user-scope) |
| Cloudflare Tunnel | n/a | `sibyl.oldham.io` → loopback `:8271` |

## Pulling state from gmk

`just dev-sync-prod` runs `scripts/sync_from_gmk.sh`, which rsyncs (one-way,
read-only):

- Festina order ledger + artifact files (v7 / insider / dark-pool / options-flow scores)
- Claude routine logs
- Paper trader state JSON files
- Model artifacts trained on gmk

Output lands in `.gmk-sync/` (gitignored). A `.last_dev_sync` sidecar
records the timestamp; `just dev-status` warns if stale.

**Not synced** (one-way the other direction or stay-put):

- Source code: flows Mac → gmk via `git push` + `git pull`, never the other way
- PostgreSQL data: stays on gmk; query via `sibyl db` or the dashboard
- systemd unit files: flow Mac → gmk via `scripts/sync_user_units.sh` during deploy

## Registry consistency check

The model registry has two backends (JSON + PG). When operators update PG
on gmk via `sibyl model promote/deprecate`, the JSON file goes stale.

```bash
# Mac (no PG access) — INFO-OK, exit 0
uv run python scripts/check_registry_consistency.py

# gmk (real PG)
ssh gmk
cd /home/sibyl/sibyl
uv run python scripts/check_registry_consistency.py
# or machine-readable:
uv run python scripts/check_registry_consistency.py --json | jq '.drifts[]'
```

The auditing check `models/registry_json_pg_consistency` (in
`src/sibyl/auditing/checks/models.py`) is the cron-driven version — it
fires via Routine 15 (`sibyl audit pipeline`) nightly on gmk.

## Troubleshooting

### `docker compose up -d db` hangs

Docker Desktop or Colima isn't running. Start the daemon and re-run.

### `alembic upgrade` fails on first run

The `db` service may not have finished initializing despite the
healthcheck. Wait 5-10s and rerun `just dev-up` — it's idempotent.

### `password authentication failed for user "sibyl"`

Your `.env` has a `DB_PASSWORD` that doesn't match the PG volume's
initial password (set on first `docker compose up -d db`). Either:

- Edit `.env` to set `DB_PASSWORD` back to whatever the PG volume was
  initialized with, or
- `just dev-clean && just dev-up` (destructive — wipes the dev PG volume
  and re-initializes with the current `.env`'s `DB_PASSWORD`)

### `just` not found

`brew install just`. The justfile relies on bash + standard Unix tools
present on macOS.

## Claude Code branch-guard hook (optional but recommended)

Sibyl has 4+ documented incidents of Claude Code commits silently landing on `main` instead of the intended feature branch when multiple sessions share the same checkout (see auto-memory `feedback_branch_switch_hook_collision.md`). The hook at `scripts/sibyl-branch-guard.sh` converts that silent failure into a hard refusal.

**Install** (one time, per workstation):

```bash
# Copy the hook into your Claude Code hooks directory
mkdir -p ~/.claude/hooks
cp scripts/sibyl-branch-guard.sh ~/.claude/hooks/
chmod +x ~/.claude/hooks/sibyl-branch-guard.sh
```

Then register it as a `PreToolUse:Bash` hook in `~/.claude/settings.json`. Inside the `"hooks.PreToolUse"` array, append:

```json
{
  "matcher": "Bash",
  "hooks": [
    {
      "type": "command",
      "command": "/Users/<you>/.claude/hooks/sibyl-branch-guard.sh",
      "timeout": 5
    }
  ]
}
```

**Verify**: from the sibyl repo on `main`, ask Claude to `git commit --allow-empty -m test`. The hook should refuse with actionable guidance. Use `SIBYL_BRANCH_GUARD_DISABLE=1 git commit ...` as the escape hatch when you genuinely intend to commit to `main`.

**Repo path override**: the hook checks if cwd is under `$SIBYL_REPO_PATH` (default `$HOME/rice/sibyl`). If you keep your checkout elsewhere, export `SIBYL_REPO_PATH=/path/to/your/sibyl` in your shell rc.

**Skip cases handled silently** (won't get in your way):
- Commands that aren't `git commit` (`git commit-tree` etc. don't match)
- cwd outside `/Users/<you>/rice/sibyl/`
- `jq` or `gh` not on PATH (degrades to warn-only)
- Detached HEAD or non-git working tree

## Pointers

- Architecture overview: `CLAUDE.md` "Architecture" + "Module Map" sections
- Production deploy: `deploy/README.md` + `MEMORY.md` (saga of the gmk deploy)
- Audit punch list: `docs/audits/2026-05-15-pipeline/12-followups.md`
- ADRs: `docs/adr/`
