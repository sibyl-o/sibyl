# Session Handoff — 2026-05-13 → 2026-05-15 (Mac sprint)

Three-day sprint covering the 2026-05-13 multi-domain outage RCA + recovery, the dashboard freshness chain, and a structural fix for parallel Claude Code sessions.

## What landed on origin/main

| PR | Title | Outcome |
|---|---|---|
| #69 | `postmortem: 2026-05-13 multi-domain outage + integration test backbone` | Full RCA + 6 integration tests + recovery script + zombie detector. Action items P0/P1/P2 listed. |
| #80 | `fix(dashboard): per-ticker canary AAPL.parquet → newest-sibling mtime` | Dashboard `_data_freshness` reader now uses `max(mtime in dir)` instead of AAPL specifically when canary path matches `*/AAPL.parquet`. Fixes the "rate-limit truncates ticker list, panel goes red despite ingest working" pattern. |
| #82 | `feat(freshness): .last_check sidecar decouples ingest-verification from data freshness` | New helper `_write_last_check_sidecar(dir, source=..., ...)` writes JSON sidecar at end of event-driven ingest cycles. Dashboard reader takes `max(canary_mtime, sidecar_mtime)`. First adoption: `_ingest_uw_analysts`. |
| #84 | `feat(freshness): extend .last_check sidecar to 11 sparse equities sources` | 10 direct sidecars + `_ingest_generic_uw_ticker` helper covers 8 more UW lanes. Source-grep test fails CI if any new sparse method skips. |
| #91 | `feat(workflow): worktree-based parallel Claude Code sessions with branch-claim guard` | New scripts (`new-claude-session.sh`, `end-claude-session.sh`, `install-session-hook.sh`, `_session-guard.sh`) + `.gitignore` entry + CLAUDE.md section + `docs/parallel-sessions.md`. Pre-commit hook refuses commits whose branch/cwd doesn't match the worktree's `.claude-session.json` owner. |

Plus a parallel branch (`claude/2026-05-14-pm13-zombie-check-timer`) shipped PM-13 (zombie_check.sh wired as boot+hourly timer) and PM-14 (paper-trader unit ExecStartPre guards) via separate commits.

## 2026-05-13 outage (the trigger)

Single unattended-upgrades kernel reboot on 2026-05-11 04:02 EDT exposed 3+ pre-existing latent fragilities in cascade:
1. PR #65 tightened `/etc/sibyl/env` to `0600 root:sibyl` — systemd user manager runs as uid=sibyl; 0600=owner-only-read killed 26 user units + 2 system units with `EnvironmentFile: Permission denied`.
2. `claude` CLI + node binary missing from gmk; ~10 wrapper-dependent services (digest/synth/anomaly/lessons) cascade-failed.
3. `ibgateway.service` had `Restart=on-failure` but IB Gateway exits cleanly status=0 once per day per IB protocol → gateway stayed dead for 9.5h with 572 consecutive probe failures.
4. **The actual crypto-flicker root cause**: a zombie trader process (PID 2647) from a defunct `/opt/sibyl/current/` install survived the reboot, escaped systemctl's cgroup, kept writing stale `kill_switch.triggered=true` to `paper_crypto_state.json`. Plus 3 root-owned tournament zombies. `pgrep -af` revealed them; `kill -9` fixed.

Full RCA in `docs/postmortems/2026-05-13-multi-domain-outage.md`.

## Architectural artifacts added

### Freshness decoupling

The dashboard's `_DATA_SOURCES` panel now answers **"did the ingest run at all"** rather than **"is this specific ticker refreshed"**. Two layered fixes:

- **PR #80** (newest-sibling): `mtime = max(s.stat().st_mtime for s in p.parent.glob("*.parquet"))` when path looks like `*/AAPL.parquet`. Catches rate-limit truncation that skips alphabetically-early tickers.
- **PR #82/#84** (`.last_check` sidecar): every event-driven sparse ingest cycle writes `<dir>/.last_check` with `{checked_at, source, universe_size, tickers_with_signals}`. Dashboard takes `max(canary_mtime, sidecar_mtime)`. Decouples "last data change" from "last verification" — relevant for sources where individual tickers go quiet for days (analyst ratings, SEC filings, insider txns, FMP forward calendars).

### Parallel-sessions guard

The session repeatedly hit a bug: two Claude Code sessions sharing `/Users/dro/rice/sibyl/` collided on branch state, with `git commit` from session B landing on session A's branch with session A's staged files. PR #91 ships the fix:

- `scripts/new-claude-session.sh <tag>` → creates `../sibyl-<tag>/` worktree on `claude/<tag>-YYYY-MM-DD`, writes `.claude-session.json`, registers in `~/.claude/plans/active-sessions.json`, installs pre-commit guard
- `scripts/end-claude-session.sh <tag>` → pushes unpushed commits, removes worktree, deregisters
- `scripts/_session-guard.sh` → pre-commit body checking branch/cwd/dual-claim with verbose abort messages

Worktrees without `.claude-session.json` are unaffected (legacy main checkout, subagent worktrees).

## What's NOT yet done (open follow-ups)

| Item | Status |
|---|---|
| Action item 6 from postmortem (paper-trader re-trip loop after `daily_reset_killswitch`) | Open. Real bug — script writes `triggered=false`, trader re-trips within seconds. Needs investigation of `update_equity` calls during restart. |
| Action item 7 (KillSwitch._trigger() persists to `sibyl_events`) | Partially landed in PR audit closeout; verify all 6 placeholder audit-event types are wired. |
| F1 IBKR ledger paper verification | Still open from 2026-05-10 followups. Curl `/api/portal/positions/ledger?account=paper:ibkr` on gmk. |
| Sidecar adoption for crypto/onchain + crypto/fear_greed | Out of scope (single-file top-level, not per-asset). Not needed but documented. |
| `claude /login` interactive on gmk | `~/.claude/.credentials.json` expired; lessons-daily-synth falls back to Ollama which times out on 33k-char prompts. Operator action only. |

## State of the world at handoff

- 0 active halts on dashboard, IBKR green w/100+ consecutive successes
- 0 stale heartbeats (sidecar wrote for uw_analysts at 2026-05-14T21:44Z)
- Test suite: 19,287 unit + 613 integration (19,900 total)
- 98 models in registry (6 prod / 1 shadow / 4 candidate / 37 experimental / 50 deprecated)
- 290 deploy units (215 system-scope + 75 user-scope)
