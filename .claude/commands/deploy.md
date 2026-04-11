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
ssh sibyl@192.168.1.5 'cd /home/sibyl/sibyl && export PATH="$HOME/.local/bin:$PATH" && uv sync --extra dashboard'
```

The `--extra dashboard` ensures uvicorn/fastapi are installed for the ops dashboard.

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
