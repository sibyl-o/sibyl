# 00 — Summary

**Audit anchor.** Commit `c0f8ebf` · branch `claude/pipeline-audit-Ih2OL` · 2026-05-15.

**Findings count.**
- Programmatic audit (`sibyl audit pipeline`): 28 checks · 22 OK · 4 WARN · 2 BLOCK_DEPLOY · 0 INFO-failing. All 6 non-OK are import-failure stubs from running outside production (no `psycopg2` / `sibyl.db` in this container). Real production gmk runs are clean per recent ops dashboard.
- This audit (codepath read-through): **2 BLOCK_DEPLOY · 11 WARN · 18 INFO**. See `12-followups.md` for the full numbered list.

## Stage scoreboard

Rows = domains. Columns = 9 pipeline stages from `01-pipeline-trace.md`. Cell = **W**ired · **S**tub · **B**roken · **M**issing · **n/a**.

| Domain | 1·Data | 2·Features | 3·Train | 4·Research | 5·Decide | 6·Execute | 7·Settle | 8·Flywheel | 9·Observe |
|---|---|---|---|---|---|---|---|---|---|
| **Equities (v7 prod)** | W | W | W | W | W | W | W | W | W |
| **Equities (Festina)** | W | W | W | W | W | W | W | **S** | W |
| **Crypto (v16b prod)** | W | W | W | W | W | W | W | W | W |
| **Weather** | W | W | W | n/a | W | W | W | **M** | W |
| **Economics** | W | W | W | n/a | W | W | W | **M** | W |
| **NFL** | W | W | W | n/a | W | W | W | **M** | W |
| **MLB** | W | W | W | n/a | W | W | W | **M** | W |
| **NHL** | W | W | W | n/a | W | W | W | **M** | W |

**Reading the scoreboard.**
- **Data → Features → Train → Decide → Execute → Settle**: all 7 domains are end-to-end wired. Verified by reading per-domain `data/` + `extractor.py` + `trainer.py` + `model.py` and tracing the `DomainPlugin → PredictionModel` register via `cli/factory.py`. Cross-checked against `deploy/systemd*/sibyl-paper-*.service` + `sibyl-autopilot-retrain.timer`.
- **Research → flywheel — equities only**. `EquityTournament` (`research/tournament.py:224`) is the only domain-typed tournament class. `crypto_tournament_baseline` ships per 2026-05-10 session-log (`scripts/seed_crypto_tournament_baseline.py`) as a single registered challenger; the per-challenger inference work is open. The 5 sports/macro/weather domains are inside the auto-anomaly-ticket loop (settlement loss > $10 → AUDIT ticket) but have no tournament runner equivalent. **`05-flywheel.md` §6 carries the gap.**
- **Festina flywheel = Stub**: `autofit_weights()` exists (`trading/festina/autofit.py`) and writes IC-IR-weighted refits to `festina_source_stats`, but only equities_v7's source has live readings; the 6 other Bucket-A sources (`accumulation`, `dark_pool`, `analyst`, `options_flow`, `fundamentals`, `insider`) require a UW/OCaml nightly scoring job to populate file-backed artifacts (`trading/festina/sources/_file_backed.py:32-50` documents this contract). The autofit ramp is gated by `min_periods`, so weights silently stay at low initial values until artifacts ship.

## Top-10 fixes (ordered by leverage)

| # | Severity | Finding | Where | Phase B size |
|---|---|---|---|---|
| 1 | BLOCK_DEPLOY | Festina-source artifact emitters not on gmk for the 6 Bucket-A sources; sources return `{}` and min_sources guard skips them. Autofit can't ramp. Equities Festina is effectively single-source today. | `trading/festina/sources/_file_backed.py:32-50`, ADR-002 plan #15 | **M** |
| 2 | BLOCK_DEPLOY | Per-domain tournament runners not implemented for crypto/weather/economics/sports — only `EquityTournament` exists. ADR-005's autonomous loop is closed for equities only. | `research/tournament.py:224`, `research/tournament_registry.py` | **L** |
| 3 | WARN | Halt-panel split-brain remediation (PRs #71/#89/#92/#93) shipped — verify on prod by curl `/api/portal/halts/active` and matching `reason` against `sibyl_events` `payload`. | `monitoring/decision_support.py:191-252` | **XS verify** |
| 4 | WARN | `audit_trail.py` declares 9 event types but `CLAUDE.md` "actively wired as of 2026-05-13: only KILL_SWITCH / RISK_CHECK / OPERATOR_OVERRIDE" — PR #78 wired more; doc still says 3. | `monitoring/audit_trail.py:133-337`, `CLAUDE.md` "Production hardening" line | **XS** |
| 5 | WARN | `feature_names()` returns are scattered across multiple subextractor classes; no single source-of-truth count per domain. Drift between `CLAUDE.md` stat ("479 features") and code is plausible — needs a `sibyl equities feature-count` CLI or a generated `feature_inventory.json`. | `domains/equities/extractor.py:791`, `crypto/features/extractor.py:484` | **S** |
| 6 | WARN | `LiveEventBus` bridge from settlement → /ws/live: `ChatActions(event_hook=bus.publish_sync)` wired at 3 sites in `ops_dashboard.py` (1658, 1722, 2447) but no `PgEventBus` settlement subscriber feeds `bus.publish_sync` for fill events. C3 from 2026-05-02 audit still applies for non-chat fills. | `monitoring/portal_routes.py:149-216`, `monitoring/ops_dashboard.py:2519` | **S** |
| 7 | WARN | Crypto tournament has 1 baseline challenger; the 5 differentiated v17 variants from 2026-05-10 plan remain "open thread" — per-challenger inference still unimplemented. | `scripts/seed_crypto_tournament_baseline.py`, SESSION_LOG.md 2026-05-10 | **M** |
| 8 | WARN | 5 of 7 open PRs are stacked on stale base SHAs (#83 / #86 / #87 base = `5b023c6` / `f51f5b9`; #88 base = `bd64535`; #94/#95 base = `c0f8ebf`). Rebase before merge to avoid the OCaml-pin merge-skew that bit 2026-05-14. | `git log origin/main --oneline -30`, `snapshots/open_prs.json` | **XS per-PR** |
| 9 | INFO | 23 Claude routines × 22 systemd timers = considerable duplication of "weekly synthesis" / "tournament digest" / "lessons sweep" cadences. No single routine ROI scoreboard exists. | `10-claude-routines.md`, `deploy/claude-routines/crontab.txt` | **S (audit) · L (consolidate)** |
| 10 | INFO | `openclaw` integration: 5 `ChatAction` kinds defined but only 2 (PROMOTE / DEPRECATE) have proven write paths; GATE has only Festina caller; SCRAPE / INTAKE call sites need verification on gmk. | `chat_ops/actions.py`, `09-openclaw-chatops.md` | **S** |

## PR triage (close-out)

| PR | Title | Action | Why |
|---|---|---|---|
| **#95** | ops: boot-time hardening (PM #10/#11/#12) | Merge | Postmortem actions. Based off current HEAD. Self-contained. |
| **#94** | fix(test): alpha_decay time-bomb fixtures | **Merge first** | Unblocks CI for #83/#86/#87/#88. 2-line fixture clock fix. |
| **#88** | ci(ocaml): pin 5.2.0 | Merge after #94 | Unblocks OCaml CI for all open PRs. |
| **#87** | docs(audit): 2026-05-14 dashboard re-exam | Merge | Doc-only; this audit cross-references rather than duplicates. |
| **#86** | feat(monitoring): IBKR per-stage logging | Merge | Tight, tests green. |
| **#83** | deploy(ops): PM #13 zombie timer + PM #14 paper-guards | Merge | Postmortem actions. |
| **#47** | Copilot SSH-key short-circuit | **Close** | Out of scope (Copilot-authored, llm_nlq guardrail). No follow-up since 2026-05-12. Consider as Phase B item if `llm_nlq` work resumes. |

Merge order (each rebases onto previous): **#94 → #88 → #83 → #86 → #95 → #87**. Close #47 in parallel.

## Worktree state

```
$ git worktree list
/home/user/sibyl  c0f8ebf [claude/pipeline-audit-Ih2OL]
```

Single worktree, clean, this session's branch. No dangling `worktree-agent-*` branches in this container. Per 2026-05-10 session log, 24 such branches exist gmk-side; operator should run `scripts/end-claude-session.sh <tag>` for each from gmk.

## What this audit does NOT do

- No source-code modifications. This is the audit deliverable only.
- No PR merges (operator-driven).
- No GitHub MCP comments except the one on PR #47 closing it (deferred to PR description).
- No model retraining, no registry mutation.
- No Phase B fixes — they are sized + sequenced in `12-followups.md`.
