# 10 — Claude routines

23 routines in `deploy/claude-routines/` × cron schedule × ROI verdict.

The Claude routine budget (per `deploy/claude-routines/README.md`):
- Anthropic subscription cap = 15 routines/day
- Current daily fire: 5 on Tuesdays (heaviest), 1–2 other weekdays
- "Well within the 15/day subscription cap"

Routines that say **SHELL-ONLY, NO LLM COST** in the header don't consume budget — they only burn local CPU.

## Inventory + verdict

| # | Routine | Cadence (UTC) | Cost | Purpose | Verdict |
|---|---|---|---|---|---|
| 01 | `01-morning-health.sh` | Mon-Sat 11:00 (06:00 ET) | Shell-only | Overnight audit, anomaly detection | **KEEP** |
| 02 | `02-pre-festina-check.sh` | Tue 12:30 (08:30 ET) | Shell-only | 30 min before festina-run readiness gate | **KEEP** |
| 03 | `03-post-execute-review.sh` | Tue 15:00 (11:00 ET) | Shell-only | 75 min after festina-execute, slippage analysis | **KEEP** |
| 04 | `04-eod-pnl.sh` | Mon-Fri 20:30 (16:30 ET) | Shell-only | PnL across all paper books, GREEN/YELLOW/RED | **KEEP** |
| 05 | `05-weekly-meta-review.sh` | Sat 14:00 (10:00 ET) | LLM | Deep IC realization + suggestions | **KEEP** |
| 06 | `06-online-learning-eval.sh` | Mon-Fri 21:00 (17:00 ET) | Shell-only | Online-learning evaluator | **KEEP** |
| 07 | `07-research-audit.sh` | Mon-Fri 02:00 | LLM | Drains 1 AUDIT ticket/night | **KEEP** |
| 08 | `08-research-hypothesis.sh` | Tue/Thu 03:00 | LLM | Drains 1 HYPOTHESIS ticket | **KEEP** |
| 09 | `09-research-tournament.sh` | Sat 14:00 | LLM | Weekly walk-forward tournament round | **KEEP** |
| 10 | `10-research-producer.sh` | Weekly | LLM | Drops AUDIT/HYPOTHESIS/TOURNAMENT_RUN tickets | **KEEP** |
| 11 | `11-research-digest.sh` | Daily | LLM | Last-24h summary to Telegram | **KEEP** |
| 12 | `12-chatops-consumer.sh` | Daily | Shell-only | chat_actions expirer | **KEEP** |
| 13 | `13-weekly-lessons-synthesis.sh` | Sun 12:00 | LLM | 5 HYPOTHESIS/week cap, reads 7d lessons | **KEEP** |
| 14 | `14-daily-lessons-synthesis.sh` | Daily 10:30 (06:30 ET) | LLM | Daily synthesis | **VERIFY ROI** — may overlap with 13 |
| 15 | `15-pipeline-audit.sh` | Mon 10:00 (06:00 ET) | Shell-only | This audit's home cadence | **KEEP** |
| 16 | `16-daily-memory-sync.sh` | Daily | Shell-only | Bridge Sibyl lessons store → Claude Code auto-memory | **KEEP** |
| 17 | `17-auto-deprecate-lessons.sh` | Sun 13:00 | LLM | Kill lessons whose cohort is losing money | **KEEP** |
| 18 | `18-pnl-truth-daily.sh` | Mon-Fri 22:00 + weekends 12:00 | Shell-only | Per-domain PnL rollup | **KEEP** |
| 19 | `19-zombie-trader-sweep.sh` | Daily 12:30 | Shell-only | Detect paper traders that open but don't settle | **KEEP** |
| 21 | `21-settlement-stream-health.sh` | Daily | Shell-only | Detect stalled per-domain settlement streams | **KEEP** |
| 22 | `22-cross-domain-tournament-digest.sh` | Sun 14:00 | LLM | Cross-domain HYPOTHESIS bridge, cap 3/week | **KEEP** |
| – | `_lib_lessons.sh` | (library) | n/a | `emit_lesson_*` shell helpers | n/a |
| – | `auto_commit.sh` | manual / hook | n/a | git commit assist | n/a |

**Routine 20 doesn't exist in the inventory** (jumps 19 → 21). Likely retired or reserved for future use. Audit comment in 12-followups.

## LLM-cost routines (consume Anthropic subscription slots)

5 daily-fire LLM routines × 5 weekday slots = at cap. Specifically:
- Weekdays: 05 (Sat only) · 07 (Mon-Fri) · 08 (Tue/Thu) · 11 (daily) · 14 (daily) + 17/22 (Sun) · 09/13 (Sat)
- Worst day = Tuesday: 02 + 03 + 07 + 08 + 11 + 14 = **6 LLM routines** + 04/06 shell-only
- **6 > 5 budget** if all hit on the same day. Verify against actual log dir on gmk.

## Routine ROI evidence

Each routine emits a `routine_outcome` lesson via `_lib_lessons.sh:emit_lesson_routine_outcome`. ROI evidence comes from:
1. `kind='routine_outcome'` rows in PG `lessons` table — per-routine outcome history
2. Telegram alerts fired per routine
3. Tickets enqueued (for routines 7-10 + 13/22)
4. Pipeline-audit findings caught (for routine 15)

`SELECT source, count(*) FROM lessons WHERE kind='routine_outcome' AND created_at > now() - interval '14 days' GROUP BY source ORDER BY count DESC` on gmk would give the per-routine fire-count over the last 2 weeks. Not runnable in this container.

## Cron mechanism

Per `deploy/claude-routines/README.md` "Why cron, not systemd?" — cron handles routine scheduling. `crontab.txt` is the source of truth; install via `crontab /home/sibyl/sibyl/deploy/claude-routines/crontab.txt`.

DST note (from crontab.txt tail): "All times are in UTC for cron compatibility (cron doesn't honor TZ changes well on Debian). The EDT offsets are +4 from CT/-4 from UTC. When EST is in effect (Nov-Mar), shift each line by +1 UTC hour."

## Logs

All routine output: `/home/sibyl/claude-routines/logs/<routine>-<date>.log`. Audit framework's `cron/consumer/chatops_consumer_recent_log` check verifies the log dir is non-empty + most-recent log is fresh (programmatic check ok in container = "log dir not present (off-host)").

## Findings

| # | Severity | Finding | Where |
|---|---|---|---|
| CR1 | WARN | Routine 14 (daily-lessons-synthesis) + Routine 13 (weekly-lessons-synthesis) overlap in purpose. Verify Tuesday's LLM-routine spike doesn't exceed the 15/day cap when 02 + 03 + 07 + 08 + 11 + 14 = 6 LLM routines hit (most are early morning). Phase B: routine-budget audit. | `crontab.txt:18 "5 of 15 daily Claude routine slots on weekdays"` |
| CR2 | INFO | Routine 20 doesn't exist (skip from 19 → 21). Either retired (verify in git log) or reserved. Add a retirement marker in `crontab.txt` if retired. | `deploy/claude-routines/`, `crontab.txt` |
| CR3 | INFO | The pipeline-audit routine (15) is THIS audit's automated cousin — runs `sibyl audit pipeline --no-fail-on-block-deploy`, writes findings to JSON + lessons + Telegram on block_deploy. The audit harness covers ~28 checks; this manual audit covers code-path checks the harness doesn't yet have (Phase B items #11-#20). | `15-pipeline-audit.sh` |
| CR4 | INFO | Routines 07/08/22 each cap at 1/3/5 ticket enqueues per fire. Combined throughput = ~6 HYPOTHESIS + 5 AUDIT tickets/week. ResearchQueue depth observable via dashboard `chatops.lessons` page. | `08-research-hypothesis.sh`, `09-research-tournament.sh`, `22-cross-domain-tournament-digest.sh` |
| CR5 | INFO | Routine 17 (auto-deprecate-lessons) is the cleanup half of the flywheel — kills lessons whose cohort is losing money. Without it the lessons store grows unbounded. Wired Sun 13:00 → 22 at 14:00 (cross-domain digest sees pruned state). | `17-auto-deprecate-lessons.sh`, ordering documented in 22's header |
| CR6 | INFO | Tuesday is the LLM-busiest day by design: 02 (pre-festina) + 03 (post-execute) + 04 (eod) + 06 (online learning) + 07 (audit) + 08 (hypothesis) + 11 (digest) + 14 (daily synth) — but most are shell-only. Tuesday LLM count = 5 (07/08/11/14 + 03 only if it's the LLM variant). At-cap, not over. | `crontab.txt` |
