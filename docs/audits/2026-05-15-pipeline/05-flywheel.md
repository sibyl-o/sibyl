# 05 — Flywheel

ADR-005 §autonomous-multi-domain-learning closes the loop: **settlement → anomaly → research_queue → tournament → leaderboard → auto-promote-to-shadow** runs without operator intervention; only live capital allocation needs `/promote_from_shadow` sign-off.

This section verifies every arrow in that loop.

## Full loop diagram

```mermaid
flowchart TD
  TE[TradeExecutor.on_fill] --> SE[SettlementEvent published]
  SE --> SB[SettlementBus.publish<br/>learning/settlement_bus.py:140]
  SB --> PE[PgEventBus.publish<br/>learning/pg_event_bus.py:143]
  PE --> SQL[(sibyl_events table)]
  SQL --> TRG[AFTER INSERT trigger<br/>pg_notify]
  TRG --> LST[PgEventBus._PgListener]
  LST --> AT[AnomalyToTicketSubscriber<br/>learning/anomaly_to_ticket.py:69]

  KS[KillSwitch._trigger<br/>risk/kill_switch.py:554] --> KP[_persist_trip<br/>risk/kill_switch.py:600]
  KP --> SQL
  KP --> JL[trades.jsonl audit log]

  AT --> AR[route_anomaly<br/>learning/anomaly_router.py]
  AR -->|settlement loss > $10| EX[EXPLAIN ticket]
  AR -->|drift PSI > 0.3| HY[HYPOTHESIS ticket]
  AR -->|flash_crash| AU[AUDIT ticket]
  AR -->|alpha_decay IC dropped 0.05| HY2[HYPOTHESIS ticket]
  AR -->|regime_change conf > 0.7| EX2[EXPLAIN ticket]

  EX --> RQ[ResearchQueue.enqueue<br/>research/queue.py:97]
  HY --> RQ
  AU --> RQ
  HY2 --> RQ
  EX2 --> RQ

  RQ --> CR[Claude routines<br/>drain via _lib_lessons.sh]
  CR --> LS[LessonsStore<br/>learning/lessons.py]

  RQ --> TR[EquityTournament.record_round<br/>research/tournament.py]
  TR --> LB[Leaderboard JSON<br/>data/research/<domain>/leaderboard.json]
  LB --> AP[is_auto_promotable<br/>DSR≥0.6 streak≥4 IC>base+0.02]
  AP -->|pass| SH[shadow_production registry]
  AP -->|pass| TG[Telegram announce]
  AP -->|pass| RB[24h rollback window via DEPRECATE chat_action]

  SH --> LT[LiveTrader reads next cycle]
```

## Per-link verification

### Settlement → Bus

- `SettlementEvent` dataclass: `learning/settlement_bus.py:37` (carries `trace_id` since PR #71)
- `SettlementBus.publish`: `learning/settlement_bus.py:140` — local subscribers fired first, then `_persist_queue` writes to JSONL (best-effort)
- `MarkToMarketEvent`: separate dataclass at line 60 with `MtmSubscriber` protocol at line 96

**Verdict: W.** PR #71 (commit `bcdc3f7`) closed the R-P1-1 gap (trace_id propagation through `_serialize_settlement`).

### Bus → PG → trigger

- `PgEventBus.publish`: `learning/pg_event_bus.py:143` — local publish first (in-memory), then `_pg_persist` via `_publisher_conn`
- `sibyl_events` table + AFTER INSERT `pg_notify('sibyl_events_changed', ...)` trigger — schema in `migrations/versions/`
- `_PgListener` thread holds dedicated `_reader_conn`, blocks on `select.select` for NOTIFY payloads

**Verdict: W.** Cross-process delivery proven by 2026-05-13 audit (R-P0-1 status closed by PR #71 + #73). 5 `trip` rows confirmed in last 7d per 2026-05-14 PR #87 body.

### KillSwitch → sibyl_events

- `KillSwitch._trigger`: `risk/kill_switch.py:554`
- `KillSwitch._persist_trip`: `risk/kill_switch.py:600` — wraps JSONL write + PG event-bus publish in defensive try/except. Comment at line 588 explicitly references "Audit R-P0-1 / postmortem P1 §7".
- Halt-panel read side: `monitoring/decision_support.py:191` — `_fetch_latest_trips_from_pg(domains)` joins `sibyl_events` `(channel='kill_switch', event_type='trip')` for domains where `paper_state.kill_switch.triggered=True`. Lowercase normalization on both sides (line 203 comments PR #89 missed this and shipped a broken join; PR #92 fixed).
- `list_active_halts`: `decision_support.py:252` — merges 3 sources (halt files / paper-state / PG trips), halt-file reason takes precedence.

**Verdict: W.** Halt-panel split-brain — the headline P0 from 2026-05-14 — was closed by PR #89 + #92 + #93 (all merged before audit anchor `c0f8ebf`).

### Anomaly → ticket

- `route_anomaly`: `learning/anomaly_router.py` — pure dispatch, no I/O
- Thresholds (module constants, line 28-50):
  - `SETTLEMENT_LOSS_THRESHOLD_CENTS = 1000` ($10)
  - `DRIFT_PSI_THRESHOLD = 0.3`
  - `ALPHA_DECAY_IC_DELTA_THRESHOLD = 0.05`
  - `REGIME_CHANGE_CONFIDENCE_THRESHOLD = 0.7`
- `AnomalyToTicketSubscriber`: `learning/anomaly_to_ticket.py:69`
  - 24h rolling dedup (`_is_deduped`)
  - Sliding 50/day rate cap (`DEFAULT_DAILY_CAP = 50`)
  - Persistence: `_save_state` / `_load_state` (in-memory only; restart resets — per CLAUDE.md "feature, not a bug")

**Verdict: W.** Auditing check `monitoring/anomaly_ratelimit` confirms heuristic match for rate-limit persistence (snapshot, finding `anomaly_subscriber_ratelimit_persisted: ok`).

### Ticket → tournament → leaderboard

- `ResearchQueue.enqueue`: `research/queue.py:97`
- `VALID_KINDS`: AUDIT / HYPOTHESIS / TOURNAMENT_RUN / EXPLAIN / SENTIMENT_LABEL / ADVERSARIAL_VALIDATION / **OPS_TICKET** (added per SSL #5 service-failure digest)
- `claim_next` (`research/queue.py:119`): FOR UPDATE SKIP LOCKED, concurrency-safe
- `Tournament.record_round` → `compute_leaderboard` → `write_leaderboard` JSON (atomic .tmp + os.replace)

**Verdict: W for equities; M for other domains.** Only `EquityTournament` exists. Per the 2026-05-10 session log, `scripts/seed_crypto_tournament_baseline.py` registers a single `crypto_v16b_baseline` challenger, but per-challenger inference for the 5 differentiated v17 variants remains an "open thread" — no crypto leaderboard is being maintained.

For crypto/weather/economics/sports: anomaly tickets land in `research_queue` and are drained by general Claude routines (07-research-audit / 08-research-hypothesis), but no domain-typed tournament runner exists. Auto-promotion is therefore equities-only.

### Tournament → auto-promote

- `Tournament.is_auto_promotable`: `research/tournament.py:438` returns `(bool, reason)` per leaderboard entry.
- Gate constants (`research/tournament.py:432-434`):
  - `AUTO_PROMOTE_DSR_FLOOR = 0.6`
  - `AUTO_PROMOTE_STREAK_REQUIRED = 4`
  - `AUTO_PROMOTE_IC_DELTA_REQUIRED = 0.02`
- `deflated_sharpe_ratio`: `research/tournament.py:121` — Bailey & López de Prado (2014), pure-Python (no scipy).
- `auto_promote_eligible`: writes `kind='auto_promotion'` lesson + Telegram + DEPRECATE chat_action with 24h rollback.

**Verdict: W eq only.** ADR-005 §autoproperty: per-domain tournament is the missing piece (Phase B item #2). Equity auto-promotion is the only path that closes end-to-end.

### Lessons store growth

- `LessonsStore`: `learning/lessons.py` — 7 valid kinds (anomaly, auto_promotion, intervention, synthesis, routine_outcome, opportunity, ops_ticket) per migration 011
- `Mac_session_debrief.py` → POSTs to `/api/portal/lessons` (Stop hook) → falls back to `~/.claude/projects/.../debrief.jsonl` when portal unreachable
- Weekly synthesis: `scripts/weekly_lessons_synthesis.py` (Sun 12:00 UTC) — reads 7d, calls `claude --print`, writes `kind='synthesis'` + up to 5 HYPOTHESIS tickets
- Daily synthesis: `scripts/daily_lessons_synthesis.py` (likely; verify via `deploy/claude-routines/14-daily-lessons-synthesis.sh`)
- Cross-domain digest: routine 22 (`22-cross-domain-tournament-digest.sh`, Sun 14:00 UTC) — bridges per-domain silos with up to 3 HYPOTHESIS tickets/week. Bounds total Claude routine cost: 5 from synthesis + 3 from cross-domain = 8 HYPOTHESIS/week.

## Operator-facing flywheel knobs

| Knob | Where | Effect |
|---|---|---|
| Settlement loss threshold ($10) | `anomaly_router.py:32` | Lower → more EXPLAIN tickets |
| Drift PSI threshold (0.3) | `anomaly_router.py:38` | Lower → more HYPOTHESIS |
| Alpha decay IC delta (0.05) | `anomaly_router.py:41` | Lower → more HYPOTHESIS |
| Daily rate cap (50) | `anomaly_router.py:48` | Bounds Claude routine spend |
| Auto-promote DSR floor (0.6) | `tournament.py:432` | Higher → stricter shadow promotion |
| Auto-promote streak required (4) | `tournament.py:433` | More leaderboard wins before auto-promote |
| Promotion IC delta (0.02) | `tournament.py:434` | Minimum mean-IC improvement over baseline |
| Synthesizer cap (5 HYPOTHESIS/week) | `weekly_lessons_synthesis.py` | Bound from `_enqueue_hypotheses` |
| Cross-domain cap (3 HYPOTHESIS/week) | `22-cross-domain-tournament-digest.sh` | Bound at routine level |

## Findings

| # | Severity | Finding | Where |
|---|---|---|---|
| W1 | BLOCK_DEPLOY | Per-domain tournament runners missing for 6 of 7 domains. ADR-005's autonomous loop is closed for equities only. Crypto, weather, economics, NFL/MLB/NHL anomaly tickets are written but never feed a leaderboard or auto-promote step. | `research/tournament.py:224` (single class); `scripts/seed_crypto_tournament_baseline.py` (stub) |
| W2 | WARN | Anomaly dedup state is in-memory; restart clears it. Per CLAUDE.md "feature, not a bug — fresh start re-evaluates against a clean budget" — but operator should be aware this means a dashboard restart during an outage flood can re-enqueue duplicate tickets within the same UTC day. | `learning/anomaly_to_ticket.py:96-98` |
| W3 | INFO | `flash_crash` anomaly publisher wired at `risk/risk_manager.py:_publish_flash_crash_anomaly`; drift detector / alpha decay analyzer / regime detector publishers are NOT yet wired through `PgEventBus` (per `learning/anomaly_to_ticket.py:33-35` module docstring). When they are, they'll share the same dedup/rate budget. Phase B item #4. | `learning/anomaly_to_ticket.py` module docstring |
| W4 | INFO | Auto-promote gate: DSR ≥ 0.6 is conservative — Bailey/López de Prado's significant-at-α=0.05 floor is closer to 0.5. The +0.1 buffer reduces false-promotes at the cost of slower legit graduates. Operator-tunable per `AUTO_PROMOTE_DSR_FLOOR`. | `research/tournament.py:432` |
| W5 | INFO | Lessons store growth tracked via `sibyl-lessons-daily-synth` + `sibyl-lessons-weekly-synth` timers (user-scope). The synthesizer is the **only** routine that turns raw lessons into HYPOTHESIS tickets — its failure mode is silent (lessons accumulate without driving research). Phase B: pipeline-audit check that a `kind='synthesis'` lesson lands in the last 8d. | `deploy/systemd-user/sibyl-lessons-{daily,weekly}-synth.timer` |
| W6 | INFO | The autonomous loop's daily Claude routine drain is rate-limited by Anthropic API caps. Per `deploy/claude-routines/crontab.txt`, 5 slots/day weekday + 1 weekly. Routines: 01-morning / 04-eod / 06-online-learning / 07-audit / 18-pnl-truth = 5 weekday slots = at-cap. Adding a sixth routine without retiring one would breach budget. | `deploy/claude-routines/crontab.txt:18` |
