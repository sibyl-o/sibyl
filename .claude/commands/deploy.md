Deploy Sibyl to NucBox (sibyl@192.168.1.5).

Usage: /deploy

Syncs the current codebase from Mac to NucBox via GitHub, installs dependencies, and restarts services.

## Steps

### 1. Ensure local is clean and pushed

```bash
git status --short
git log --oneline origin/main..HEAD
```

If there are unpushed commits, push them:
```bash
git push origin main
```

If there are uncommitted changes, warn the user and ask whether to commit first.

### 2. Pull on NucBox

```bash
ssh sibyl@192.168.1.5 'cd /home/sibyl/sibyl && git stash && git pull origin main'
```

The `git stash` preserves runtime data changes (parquet files, etc.) that shouldn't block the pull.

### 3. Install dependencies

```bash
ssh sibyl@192.168.1.5 'cd /home/sibyl/sibyl && export PATH="$HOME/.local/bin:$PATH" && uv sync --extra prod'
```

Use `--extra prod` — the single source of truth for the production
extras bundle (defined in `pyproject.toml` and referenced verbatim by
`/etc/sibyl/deploy.conf`'s `EXTRAS=(--extra prod)` array, which the
post-receive git hook reads).

**Why not `--extra dashboard`** (which earlier versions of this skill
used): `uv sync` is **subtractive** — packages outside the listed
extras get **removed**. Syncing dashboard-only strips `mcp` (the MCP
SDK used by `sibyl-mcp` for the openclaw bridge + the 8 AM ET
`sibyl-daily-digest` telegram), `psycopg2-binary` (used by
`sibyl/db.py` even from the dashboard process), and ~30 others.
Discovered the hard way on 2026-05-15 when this skill silently broke
the openclaw-healthcheck + daily-digest services.

`prod` already bundles `dashboard` (the bundle is
`sibyl[claude,nfl,mlb,fomc-nlp,dashboard,crypto-ml,deep,ibkr,public,db,duckdb,rl,serving,rag,prefect,ops,openclaw]`),
so this gives a strict superset of what the old command did.

### 4. Restart services

```bash
ssh sibyl@192.168.1.5 'systemctl --user restart sibyl-dashboard'
```

Only restart the dashboard by default. Paper traders auto-recover on their own poll cycles.
If the deploy includes changes to trading logic, execution, or risk — also restart the paper traders:

```bash
ssh sibyl@192.168.1.5 'systemctl --user restart sibyl-paper-crypto sibyl-paper-economics sibyl-paper-weather sibyl-paper-mlb sibyl-paper-nhl sibyl-paper-copy-trader'
```

### 5. Verify

```bash
# Check commits match
ssh sibyl@192.168.1.5 'cd /home/sibyl/sibyl && git log --oneline -3'
git log --oneline -3

# Check services
ssh sibyl@192.168.1.5 'systemctl --user list-units "sibyl-*" --no-pager'

# Check dashboard health
ssh sibyl@192.168.1.5 'curl -sf http://localhost:8271/ | head -5 && echo "Dashboard OK" || echo "Dashboard FAILED"'
```

## Report

After deployment, report:
- Commits deployed (list of new commits pulled)
- Services status (all running / any failed)
- Dashboard health (responding / down)
- Any warnings (stashed changes, failed restarts)
