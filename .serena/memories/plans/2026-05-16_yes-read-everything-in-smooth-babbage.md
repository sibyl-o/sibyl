# PR #99 Pipeline Audit — Full Digest + Post-Audit Refinement

## Context

User asked me to read PR #99 (`docs(audit): 2026-05-15 complete pipeline audit`) in full, then refine the digest against recent PR/commit progress and against the in-flight items from a parallel ultraplan session. PR #99 itself **merged at 2026-05-15 14:20 UTC** as commit `4d1bcd2e`. Since then, several follow-up PRs have landed that close audit findings, two new PRs are open (#110 from the parallel session, #111 gitleaks), and four items are in flight via the parallel session.

This plan file is the synthesis deliverable, updated for current state. The audit itself made no code changes — its output is the PR triage in §11 and the 30-item Phase B punch list in §12.

---

## STATE: Where we are vs the audit

### Audit anchor → now (4-hour delta)

The audit anchored at commit `c0f8ebf` (2026-05-15 10:53 UTC). As of fetch (≈17:30 UTC):

```
77bacad2 chore(ci): pin GitHub Actions to SHAs (#109)
c2fb9391 chore(deps): close 5 HIGH dependabot advisories (#108)
03951744 feat(risk): wire PositionLimits + CVaRGate trips to sibyl_events (R-RISK-1) (#107)
922dc69e feat(ibkr): probe RED transition auto-restarts ibgateway (PM #9) (#106)
038cc39b fix(dashboard): KillMode=mixed + ExecStopPost frees port 8271 on stop (#105)
4d1bcd2e docs(audit): 2026-05-15 complete pipeline audit (ground-truth) (#99)   ← this audit
dc31d07b chore: bump vulnerable dependency floors (#104)
6a9fdaa7 deploy(ops): PM #13 zombie timer + PM #14 paper-trader pwd guards (#83)
8481b865 feat(dashboard): five-state freshness classification (R-P2-5) (#100)
5d60dcc4 ops: boot-time hardening (PM #10/#11/#12) (#95)
639a9767 feat(dashboard): Failed Units panel on Live page (R-P2-3) (#97)
915e7fec feat(monitoring): IBKR probe per-stage diagnostic logging (R-P1-4) (#86)
8264b629 docs(todos): session 2026-05-14/15 closeout — 9-PR dashboard cascade (#103)
7929dd4c fix(test): rewrite test_ibkr_probe_states for current monitor API (#102)
daa29342 chore(audit): cleanup bundle — integration test rot + doc drift (#101)
9963aaef docs(sync): /sync 9-layer audit (#96)
901740ab docs(audit): 2026-05-14 dashboard re-examination (#87)
478687f3 fix(ocaml): add maintainer + authors to opam metadata (#98)
882f7035 fix(test): alpha_decay_watcher fixtures clock-relative (#94)
```

### Audit §11 PR triage → execution status

| PR | Audit recommendation | Actual outcome |
|---|---|---|
| #94 | MERGE FIRST | ✅ Merged 10:58 UTC |
| #88 | MERGE (OCaml pin) | ❌ **CLOSED 2026-05-15 12:15 — not merged**. Likely superseded by ocaml-opam-maintainer fix (#98) which addressed the same CI issue differently |
| #87 | MERGE (dashboard audit doc) | ✅ Merged 11:10 UTC |
| #86 | MERGE (IBKR stage logging) | ✅ Merged 12:17 UTC |
| #83 | MERGE (PM #13/#14) | ✅ Merged 12:56 UTC |
| #95 | MERGE (boot-time hardening) | ✅ Merged 12:36 UTC |
| #47 | **CLOSE** | ✅ Closed 14:20 UTC |
| #99 | (this audit) | ✅ Merged 14:20 UTC |

**Audit Phase A is fully executed.** Every PR named in §11 has landed at its recommended disposition.

### New work landed between audit-write and audit-merge (NOT in the audit)

These five PRs were authored after the audit anchor but cover surface adjacent to audit findings:

| PR | Subject | Closes |
|---|---|---|
| #100 | five-state freshness classification (R-P2-5) | extends `.last_check` work from §02 D2/D4 (PRs #82/#84) |
| #97 | Failed Units panel on Live page (R-P2-3) | adds dashboard observability beyond §08 inventory |
| #101 | cleanup bundle — integration test rot + doc drift | **partially closes audit T2** (registry stat drift) — needs follow-up `sync_stats.py` |
| #102 | rewrite test_ibkr_probe_states for current monitor API | infrastructure (not in audit) |
| #103 | session 2026-05-14/15 closeout — 9-PR dashboard cascade | docs |
| #104 | dependabot HIGH bumps | security (not in audit scope) |
| #105 | dashboard KillMode=mixed + ExecStopPost | service hardening |
| **#106** | **PM #9: ibgateway probe RED transition auto-restart** | new postmortem track (not in audit) |
| **#107** | **R-RISK-1: PositionLimits + CVaRGate → sibyl_events** | **partially closes audit W3** (anomaly publisher coverage) — drift / regime publishers still open |
| #108 | dependabot HIGH bumps round 2 | security |
| #109 | pin GitHub Actions to SHAs | security hardening |

### Currently open PRs (2)

#### PR #110 — `claude/retry-plan-y732Z` (the OTHER ultraplan session)
- **Title.** Register equities_v8_levers as experimental stub; document gate rejection
- **Scope.** Closes Issue #49 (cloud-side validator looking for `models/equities_v8_levers_2026-05-02/metadata.json` that was never committed; `RETRAIN_INCOMPLETE` auto-issue spam)
- **Files.** `models/registry.json` (+32) · `models/equities_v8_levers_2026-05-02/metadata.json` (+23 new) · `MEMORY.md` (+11)
- **Substance.** Metadata-only stub for the 2026-05-02 rejected v8 lever stack. Registry status = `experimental`, gate verdict = `auto_reject` (IC ratio 0.787 < 0.95). No model binary — per ADR policy of not preserving rejected experiment weights.
- **Verdict against audit.** Closes a registry-side gap. Doesn't address audit's BLOCK_DEPLOY T1 (economics_bayesian_v3 deprecated-but-running) — that's a separate model-registry issue.

#### PR #111 — `chore/gitleaks-secret-scan`
- **Title.** gitleaks pre-commit + CI gate
- **Scope.** Two-layer defense (pre-commit gitleaks + CI `secret-scan` job). `.gitleaks.toml` allowlists 4 known-safe categories (test fixtures · uv.lock SHAs · sanitized audit snapshots · postmortem snapshots).
- **Files.** `.github/workflows/ci.yml` (+23) · `.gitleaks.toml` (+50 new) · `.pre-commit-config.yaml` (+10)
- **Verdict against audit.** Not in audit scope (security hardening). Replaces today's repo-security-audit item #5 (GHAS-gated push-protection was incorrectly claimed free for private repos).

---

## In-flight via parallel session (per user)

Four items the user mentioned that are NOT yet in PRs but are being worked on in another session:

| ID | Title | Mapping to audit |
|---|---|---|
| **PM#6** | KillSwitch re-trip-on-restart loop investigation + fix | **NOT in audit** — new postmortem track. Likely related to ResearchQueue/SettlementBus replay on cold-start interacting with PR #71's KillSwitch persistence (`risk/kill_switch.py:600`). |
| **R-P2-4** | Handler Error Rate widget per section | **NOT directly in audit** — extends §08 dashboard observability. Sits next to R-P2-3 (Failed Units panel, #97) and R-P2-5 (5-state freshness, #100) in the dashboard observability cascade. |
| **R-P1-2** | correlation_id field on Python↔OCaml IPC messages | **Direct audit hit.** §08 prior-audit closure table noted: *"R-P1-2 correlation_id missing on Python↔OCaml IPC — Status unclear; check `ipc/message.py` + `ocaml/lib/ipc/message.ml`."* This item closes that gap. |
| **OPS IPC schema v1↔v2** | sync positions message between Python ↔ OCaml | **Adjacent to FE1** — the audit's #15 OCaml IPC writer task. OCaml is gaining IPC message contracts. The vol_term / vrp / stress_headroom artifact-writer (audit FE1, Phase B #15) is a different IPC channel (file-based, not socket); the positions-message sync is the long-running daemon side. |

### What these in-flight items mean for the audit's open findings

**Closes/contributes to:**
- §08 R-P1-2 (correlation_id) — directly
- §05/§08 R-RISK-1 follow-up (the part #107 didn't include: drift + alpha_decay + regime publishers wired to PgEventBus) — adjacent
- §08 DB4 (audit-trail coverage — 3 of 9 event types actively written) — adjacent (handler error rate is a new instrumentation channel)

**Does NOT close (still outstanding):**
- Audit T1 (economics_bayesian_v3 BLOCK_DEPLOY) — PR #110 addresses a *different* registry gap
- Audit W1 (per-domain tournaments missing for 6 of 7 domains) — Phase B item #26, untouched
- Audit FE1 (OCaml IPC artifact writers for vol_term/vrp/stress_headroom) — Phase B item #15, untouched
- Audit FE2 (futures paper service) — Phase B item #16, untouched

---

## REFINED Audit findings — resolution table

### BLOCK_DEPLOY (2 findings)

| # | Finding | Status |
|---|---|---|
| T1 / D1 | Economics paper trader runs but all 3 `economics_bayesian_v{1,2,3}` are deprecated in JSON registry | **OPEN.** PR #110 fixed a related v8 levers registry gap but did NOT touch economics. Needs `psql sibyl -c "SELECT model_id, status FROM model_registry WHERE domain='economics'"` to confirm whether PG has v3 as production. Phase B item #11 (`scripts/check_registry_consistency.py`) is still the right unblocker. |
| W1 / D3 | Per-domain tournament runners missing for 6 of 7 domains | **OPEN.** Phase B item #2 (liveness check) and #26 (the actual runners) untouched. ADR-005 autonomous loop is still equities-only. |

### WARN findings (11) — status

| # | Finding | Status |
|---|---|---|
| #3 (top-10) | Halt-panel split-brain remediation shipped | **VERIFY-ON-PROD** — PRs #89/#92/#93 already merged at audit anchor; PRs #105/#106 add adjacent hardening. `curl /api/portal/halts/active` on gmk recommended. |
| #4 (top-10) / DB4 | `audit_trail.py` 9 event types vs CLAUDE.md saying 3 | **PARTIALLY CLOSED** by PR #101 (doc drift cleanup) — verify CLAUDE.md updated, otherwise still WARN. |
| #5 (top-10) / F1 | No CLI for per-domain feature count | **OPEN.** Phase B item #23 (`sibyl equities feature-count --model <id>`). |
| #6 (top-10) / C3 | Settlement → /ws/live bridge partial | **OPEN.** Phase B item #14. Chat actions reach /ws/live; fill events don't. |
| #7 (top-10) / D5 | Crypto tournament has 1 baseline; 5 v17 challengers open | **OPEN.** Per-challenger inference still open thread. |
| #8 (top-10) | 5 of 7 open PRs stacked on stale base SHAs | **CLOSED.** All open PRs from the audit window are now merged or closed. |
| FE1 | OCaml IPC writers for vol_term/vrp/stress_headroom missing | **OPEN.** Phase B item #15. The in-flight "OPS IPC schema v1↔v2" item is a DIFFERENT IPC channel (positions socket, not file-backed artifacts) — does not close FE1. |
| FE2 | Futures runtime not wired | **OPEN.** Phase B item #16. ADR-003 Phase 1 unblocker. |
| DB1 | C2 (Grafana proxy auth) + C3 (settlement → /ws/live) | **OPEN.** Phase B items #14, #24. |
| DB2 | Settings page XSS via StatCard | **OPEN.** Phase B item #20. |
| DB6 | No `scripts/check_panes_against_routes.py` | **OPEN.** Phase B item #18. |
| W3 | Drift / alpha_decay / regime publishers NOT wired through PgEventBus | **PARTIALLY CLOSED** by PR #107 (PositionLimits + CVaRGate via `publish_risk_breach()`). Drift / alpha_decay / regime still need their own publisher methods. |
| T2 | Registry stat drift (93 vs 98) | **PARTIALLY CLOSED** by PR #101 cleanup bundle (doc drift). Still want Phase B item #12 (`scripts/sync_stats.py` + Stop hook). |
| D2 | Weather has no dedicated ingest timer + not in `.last_check` sweep | **OPEN.** Phase B item #21. |
| CR1 | Routine 14 + 13 overlap; Tuesday LLM-routine spike may exceed cap | **OPEN.** Phase B item #9 (LLM budget check) untouched. |
| OC1 | TRADE kind has no obvious production caller | **OPEN.** Phase B item #19. |

### Notable non-audit WARN-equivalents that landed

- **PM #9** (#106): probe RED transition auto-restarts ibgateway — closes a post-2026-05-13 outage hardening track
- **R-P2-5** (#100): five-state freshness — extends D4 work
- **R-P2-3** (#97): Failed Units panel — new dashboard observability

---

## REFINED Phase B (30 items) — re-ordered against current state

### Phase B items with new resolution status

| # | Title | Size | Status update |
|---|---|---|---|
| 1 | OCaml-Festina source artifact existence | S | **OPEN** — still leverage on FE1 |
| 2 | Per-domain tournament liveness | M | **OPEN** — paves way for #26 |
| 3 | Per-domain ingestion-to-model wiring | M | **OPEN** |
| 4 | Anomaly publisher coverage | S | **PARTIALLY ADDRESSED** by PR #107 substrate; still need drift/regime/alpha_decay publisher methods using `publish_risk_breach`'s pattern |
| 5 | ChatActions table & LISTEN/NOTIFY trigger | S | **OPEN** |
| 6 | Claude routine ROI freshness | S | **OPEN** |
| 7 | Routine 20 slot | XS | **OPEN** |
| 8 | Festina source weight ramp | S | **OPEN** — blocked on FE1 anyway |
| 9 | Routine budget vs Anthropic cap | S | **OPEN** |
| 10 | Sports dedup direct-caller guard | S | **OPEN** |
| 11 | JSON↔PG registry consistency script | S | **STILL TOP PRIORITY** — verifies T1 economics finding |
| 12 | `scripts/sync_stats.py` | S | **OPEN** — #101 fixed one-shot drift, automation still needed |
| 13 | Per-domain `paper_soak_progress` panel | M | **OPEN** |
| 14 | Settlement → /ws/live bridge for fill events | S | **OPEN** — C3 still partial |
| 15 | OCaml IPC writers for vol_term/vrp/stress_headroom | L | **OPEN** — biggest single lever; in-flight "OPS IPC schema v1↔v2" is adjacent but different channel |
| 16 | Futures paper service wired | M | **OPEN** — ADR-003 Phase 1 unblocker |
| 17 | Atomic halt write | XS | **OPEN** |
| 18 | Pane manifest ↔ FastAPI route drift check | S | **OPEN** |
| 19 | TRADE kind audit | XS | **OPEN** |
| 20 | StatCard XSS fix | S | **OPEN** |
| 21 | Weather in `.last_check` sweep | S | **OPEN** — could be folded into a freshness-coverage-uplift PR |
| 22 | `feature_schema.json` per model | M | **OPEN** |
| 23 | `sibyl equities feature-count --model <id>` CLI | XS | **OPEN** |
| 24 | Grafana proxy FastAPI auth | S | **OPEN** — C2 still open |
| 25 | `@app.on_event` → `lifespan` migration | S | **OPEN** |
| 26 | Per-domain tournament runners | (strategic) | **OPEN** — biggest open piece |
| 27 | Routine consolidation review | (strategic) | **OPEN** |
| 28 | Cross-machine pairing (Mac side) | (operator) | **OPEN** |
| 29 | gmk worktree cleanup | (operator) | **OPEN** |
| 30 | PG-backed dedup state for AnomalyToTicketSubscriber | (strategic) | **OPEN** |

### Recommended ordering hint — refined

Given what's already landed and what's in flight via the parallel session:

1. **#11** (registry consistency) — STILL top priority. Verifies T1 economics finding. The other session is touching the registry via #110 — coordinate to avoid clobber.
2. **#4** finish (drift/regime/alpha_decay publishers) — PR #107 built the substrate; complete the surface.
3. **#1** (Festina source artifact check) — closes longest-running stub
4. **#2 + #26** (per-domain tournament liveness + runners — crypto first) — biggest BLOCK_DEPLOY
5. **#15** (OCaml IPC writers) — coordinate with the in-flight "OPS IPC schema v1↔v2" work since both touch OCaml IPC contract surface
6. **#16** (futures paper service) — unlocks ADR-003 Phase 1
7. **R-P1-2** (in-flight, parallel session) — closes 2026-05-13 audit unresolved item
8. **R-P2-4** (in-flight, parallel session) — extends dashboard observability cascade
9. **PM#6** (in-flight, parallel session) — postmortem track, not audit
10. **#12** (sync_stats.py) — automate what #101 did manually
11. Remaining checks (#5/#6/#7/#9/#10) batched in Phase-B-checks PR
12. Code fixes (#14/#17/#18/#19/#20/#22-#25) one PR each, low-risk
13. Strategic items (#27-#30) as their own multi-week tracks

### Severity rollup — refined

- **BLOCK_DEPLOY**: 2 (both open: T1 economics, W1/D3 per-domain tournaments)
- **WARN** (originally 11): 1 closed (#8 stale base SHAs), 3 partially closed (#4 audit-trail doc drift via #101, T2 stat drift via #101, W3 risk publishers via #107) — **7 still open**
- **INFO**: 18 — mostly unchanged; reference-only

### Open items map by surface

```
REGISTRY (model+stats drift)
  - T1 economics deprecated-but-running   ← Phase B #11
  - T2 stat drift                          ← Phase B #12 (auto via Stop hook)

FLYWHEEL
  - W1 per-domain tournaments (6/7)        ← Phase B #2 + #26
  - W2 anomaly dedup state                  ← Phase B #30
  - W3 missing publishers                   ← Phase B #4 (substrate done via #107)
  - D5 crypto v17 challengers              ← out-of-Phase-B; ADR-005 thread

FESTINA
  - FE1 OCaml IPC artifact writers         ← Phase B #15
  - FE2 futures service                     ← Phase B #16
  - FE3 equities_v7_source.py verify       ← spot-check on gmk

DASHBOARD / OBSERVABILITY
  - C2 Grafana proxy auth                   ← Phase B #24
  - C3 settlement → /ws/live partial        ← Phase B #14
  - DB2 StatCard XSS                        ← Phase B #20
  - DB6 pane↔route drift                    ← Phase B #18
  - D2 weather in freshness sweep           ← Phase B #21
  - DB4 audit-trail event-type coverage    ← spot-check gmk JSONL

FEATURE INVENTORY
  - F1 feature-count CLI                    ← Phase B #23
  - F2/F3 feature_schema.json per model    ← Phase B #22

CHATOPS
  - OC1 TRADE kind audit                   ← Phase B #19

OPERATIONS / OPS-TICKETS
  - CR1 routine budget                      ← Phase B #9
  - CR2 routine 20 retired/reserved        ← Phase B #7
  - gmk worktree cleanup                    ← Phase B #29 (operator)
  - Mac OpenClaw pairing                    ← Phase B #28 (operator)
```

---

## Critical file references (carried forward, unchanged)

### Production verification
- `models/registry.json` — 98 entries
- `deploy/systemd-user/sibyl-paper-economics.service`
- `monitoring/decision_support.py:191-252` — halt-panel post-fix
- `risk/kill_switch.py:600` — `_persist_trip` (PR #71)
- `learning/pg_event_bus.py:publish_risk_breach` — **new from PR #107**

### Festina
- `trading/festina/__init__.py:74-87` — DEFAULT_WEIGHTS
- `trading/festina/sources/_file_backed.py:14-50`
- `trading/festina/runner.py:run_pipeline`
- `trading/festina/allocator.py:ConvictionAllocator`
- `trading/festina/autofit.py:autofit_weights`
- `cli/score_ocaml_festina_cli.py:22` — "OCaml-side IPC writers do not exist yet"
- `ocaml/lib/trading/live_surface.ml` — missing `write_to_ipc`

### Flywheel
- `learning/settlement_bus.py:140`
- `learning/pg_event_bus.py:143`
- `learning/anomaly_router.py:28-50` — thresholds
- `learning/anomaly_to_ticket.py:69`
- `research/queue.py:97` · `research/tournament.py:224, 432-434, 438`

### Risk (new surface from #107)
- `risk/position_limits.py:_publish_breach` — Layer 1/2/3/4/4b/5 trips → sibyl_events
- `risk/tail_risk.py:_publish_breach` — CVaR extreme-tail-risk + GPD infinite-mean trips
- Tests: `tests/unit/learning/test_pg_event_bus.py` (+51) · `tests/unit/risk/test_position_limits.py` (+90)

### Dashboard / chat_ops
- `monitoring/ops_dashboard.py:1658, 1722, 2447, 1765, 2519`
- `monitoring/portal_routes.py:149-216`
- `monitoring/audit_trail.py:133-337`
- `chat_ops/actions.py:42` — VALID_KINDS
- `chat_ops/notify_listener.py:CHANNEL`
- `migrations/versions/009_chat_actions.py` + `010_chat_actions_notify.py`

### Per-domain
- `domains/equities/extractor.py:791`
- `domains/equities/ingestion.py:62`
- `domains/crypto/features/extractor.py:484`
- `domains/economics/features.py:142`
- `autopilot/retrain_loop.py:38-50` — `_TRAIN_COMMANDS` fallback dict
- `cli/factory.py:create_domain_plugin()`

### CI / hygiene (new)
- `.gitleaks.toml` (PR #111 — pending)
- `.github/workflows/ci.yml` `secret-scan` job (PR #111 — pending)
- `.pre-commit-config.yaml` gitleaks hook (PR #111 — pending)
- Issue #49 — RETRAIN_INCOMPLETE auto-validator spam (PR #110 — pending)

---

## Verification

This is a research/digest task — no code modifications. Verification:

1. **Audit branch fetched**: `git branch --list claude/pipeline-audit-Ih2OL` exists locally
2. **Audit merged**: `git log origin/main --oneline | grep '#99'` → `4d1bcd2e docs(audit): 2026-05-15 complete pipeline audit (#99)`
3. **All 14 audit docs read in full** (README + 00-12)
4. **All PRs since audit anchor verified**: 11 follow-ups (#100-#109) merged, 1 closed without merge (#88), 2 open (#110, #111)
5. **In-flight session items mapped** to audit findings (PM#6, R-P2-4, R-P1-2, OPS IPC schema)

Navigation commands:
```bash
git --no-pager log origin/main --oneline -50
gh pr list --state all --limit 20
gh pr view 110          # other ultraplan session — v8 levers registry
gh pr view 111          # gitleaks
gh pr view 107          # R-RISK-1 (substrate for Phase B #4)
git --no-pager show 4d1bcd2e:docs/audits/2026-05-15-pipeline/<doc>.md
```

---

---

# ACTIVE PLAN — three threads

The audit digest above is **frozen reference**. The actionable plan is the three sections below.

## §A — Phase B #11 (registry consistency) — IMPLEMENTED, ready to ship

Implemented on `docs/v7-validation-status` branch (current). Need to commit + push + open PR.

### Files added (uncommitted)

| Path | Purpose | LOC |
|---|---|---|
| `src/sibyl/models/registry_diff.py` | `compare_backends() -> RegistryDiff` shared logic. `LIVE_STATUSES = {production, shadow_production}` is the BLOCK_DEPLOY boundary | 195 |
| `scripts/check_registry_consistency.py` | Operator CLI — Rich table + `--json` + `--domain` + `--severity-floor`. Graceful PG-unavailable degradation. | 140 |
| `tests/unit/models/test_registry_diff.py` | 13 unit tests covering full sync · status mismatch (live + non-live) · only-in-JSON · only-in-PG · domain filter · malformed JSON · PG-down | — |
| `tests/unit/scripts/test_check_registry_consistency.py` | 5 CLI tests (argparse, exit codes, JSON mode). Forces PG unavailable via `DB_HOST=nonexistent.invalid.test` so test outcome is deterministic regardless of local Docker PG | — |

### Files extended

| Path | Change |
|---|---|
| `src/sibyl/auditing/checks/models.py` | New `check_registry_json_pg_consistency()` registered at surface `models/registry_json_pg_consistency`. Routine 15 (`sibyl audit pipeline`) picks it up automatically. |
| `tests/auditing/test_checks.py` | `TestRegistryJsonPgConsistency` — 5 tests (PG-unavailable → INFO-OK; in-sync → INFO-OK; live drift → BLOCK_DEPLOY; non-live drift → WARN; actual truncation) |

### Verification (already passed locally)

```bash
uv run pytest tests/auditing/ tests/unit/models/ tests/unit/scripts/test_check_registry_consistency.py -q
# 186 passed

uv run ruff check src/sibyl/models/registry_diff.py src/sibyl/auditing/checks/models.py \
                  scripts/check_registry_consistency.py tests/unit/models/test_registry_diff.py \
                  tests/unit/scripts/test_check_registry_consistency.py tests/auditing/test_checks.py
# All checks passed

uv run ruff format --check  # (same files)
# 6 files already formatted

DB_HOST=nonexistent.invalid SIBYL_TEST_MODE=1 uv run python scripts/check_registry_consistency.py
# Model Registry Consistency · backend=json · json=98 pg=0
# PG backend unavailable: ... (expected off-host)
```

### Commit/push/PR steps

1. **Branch**: stay on `docs/v7-validation-status` (current) OR cut a fresh `feat/registry-json-pg-check` from main — fresh branch is cleaner since the current branch has unrelated `registry.py` modification + plan notes
   - Decision: cut fresh `feat/registry-json-pg-check` from `origin/main` (avoid bundling with unrelated v7-validation-status drift)
2. **Cherry-pick** the 6 files into the new branch:
   - `src/sibyl/models/registry_diff.py` (new)
   - `src/sibyl/auditing/checks/models.py` (modified)
   - `scripts/check_registry_consistency.py` (new)
   - `tests/unit/models/test_registry_diff.py` (new)
   - `tests/unit/scripts/test_check_registry_consistency.py` (new)
   - `tests/auditing/test_checks.py` (modified)
3. **Commit message** (simple, project style per CLAUDE.md — no Co-Authored-By):
   ```
   feat(audit): registry JSON↔PG consistency check (Phase B #11, audit T1)

   Closes the longest-running BLOCK_DEPLOY in the 2026-05-15 pipeline
   audit: `economics_bayesian_v3` deprecated in JSON while
   paper-economics is running, signalling PG likely has it as production
   and the JSON is stale.

   - `sibyl.models.registry_diff` — shared comparison logic
   - `scripts/check_registry_consistency.py` — operator CLI
   - `auditing/checks/models.py` — new check picks this up via Routine 15
   - 23 new tests, 186/186 pass locally
   ```
4. **Push + open PR** via `gh pr create` with body cross-referencing audit §12 Phase B #11 and T1
5. **Expected CI**: 23 new tests + existing audit suite. The auditing check returns INFO-OK on Mac/CI (PG unavailable), so no false-positive failure.

### Risks

- **None significant.** Pure-additive — no behavior change to existing checks, no migration. Worst case: someone runs the script with bad creds, sees the graceful-degradation message, files a confused issue. Mitigated by the `--help` text explaining "PG unavailable is expected off-host."

---

## §B — Mac↔gmk friction reduction proposal

Driven by the user's observation: today's smoke-test friction (Mac Docker PG password mismatch breaking the registry diff) is a symptom of broader dev↔prod parity drift. Below is a tiered proposal.

### What already exists (lean into, don't re-build)

| Tool | Path | Role |
|---|---|---|
| `docker-compose.yml` | repo root | PG + sibyl service + backup/restore profiles. Init scripts mount NFL/MLB/NHL/system schemas. |
| `.env.example` | repo root | Canonical env-var template (5433 dev port pre-set) |
| `deploy/deploy.conf.example` | deploy/ | SoT marker for prod extras. `scripts/check-deploy-extras.sh` enforces drift detection |
| `scripts/db-sync.sh` | export/import full PG dump + data/ + models/ as portable tarball |
| `scripts/sync_from_gmk.sh` | one-way gmk→Mac rsync for festina ledger, artifacts, claude-routine logs, paper-state sidecars |
| `scripts/gmk_remote_dev_setup.sh` | remote dev bootstrap |
| `scripts/sync_configs.sh` + `sync_user_units.sh` | config + systemd-unit drift sync |
| `SIBYL_TEST_MODE=1` | `sibyl/db.py:_load_dotenv` bypasses `.env` injection into `os.environ` |

The foundations are good; the gaps are mostly **discovery + entrypoint**.

### Tier 1 — Quick wins (no architectural change, ≤1d total)

**Goal: a Mac dev should be able to type `just dev-up` and have a working environment in <60s.**

| # | Item | Size | Where | Why |
|---|---|---|---|---|
| B1 | Add `justfile` (or `Makefile.dev`) with targets: `dev-up` · `dev-seed` · `dev-sync-prod` · `dev-status` · `dev-down` · `dev-clean` | XS | repo root | Single entrypoint. Eliminates the "where are the docs" problem |
| B2 | `scripts/sibyl-dev-bootstrap.sh` — idempotent first-run: `docker compose up -d db` → wait healthy → `alembic upgrade head` → seed minimal fixtures → run `check_registry_consistency.py --json` to confirm clean state | S | scripts/ | Today's smoke-test failure happens because step 3 (PG creds) was never reconciled. This makes that mandatory. |
| B3 | `docs/DEV_SETUP.md` — single-page onboarding: clone → `cp .env.example .env` → edit DB_PASSWORD → `just dev-up`. Cross-link from CLAUDE.md "Local Development Services" section | XS | docs/ | Discovery |
| B4 | Standardize on **`DB_PASSWORD=sibyl_dev`** as the dev-only default in `.env.example` and `docker-compose.yml` (currently `changeme` — friction trigger) | XS | docker-compose.yml + .env.example | My smoke test broke today because of exactly this. `changeme` is "secure by friction"; `sibyl_dev` is "secure by convention" — same threat model, less friction |

### Tier 2 — Parity audits (≤2d total)

**Goal: drift between Mac and gmk surfaces is visible, not silent.**

| # | Item | Size | Where | Why |
|---|---|---|---|---|
| B5 | `scripts/check_env_parity.py` — diff `.env.example` (Mac SoT) against `deploy/etc/sibyl/env.example` (gmk SoT) and against `os.getenv()` call sites in `src/`. Flags: env vars referenced in code but missing from both templates · env vars in one template but not the other | S | scripts/ + auditing check | Catches "fetcher silently NaN'd because new env var" class (audit §03 PR `ee5187de` was exactly this for crypto context keys) |
| B6 | `scripts/check_systemd_unit_parity.py` — every `.service` in `deploy/systemd*/` must (a) reference scripts that exist in repo, (b) reference env vars present in `.env.example`, (c) pass `systemd-analyze verify` on Mac (containerized if needed) | M | scripts/ + CI | Mac can't run systemd, but can validate unit files statically. Catches the kind of bug that took down ibgateway 2026-05-13 |
| B7 | `sibyl dev sync-models` CLI — rsync gmk's `models/registry.json` + select binaries down to Mac and reconcile vs local. Wraps `sync_from_gmk.sh` with `check_registry_consistency.py` as the post-step | S | cli/dev_cli.py (new) | Closes Audit T1 surface |
| B8 | Add `.last_dev_sync` sidecar — `sync_from_gmk.sh` writes timestamp; `just dev-status` warns if >24h stale | XS | scripts/ | Mirrors the `.last_check` pattern PR #82/#84 introduced for data freshness |

### Tier 3 — Architectural alignment (≤1w each, separate planning)

**Goal: Mac dev runs the same code paths against the same data shapes as gmk prod.**

| # | Item | Size | Notes |
|---|---|---|---|
| B9 | **PG is canonical, JSON is exported view** — flip the registry's SoT direction. Today JSON is hand-edited and PG gets re-imported via `migrate_json_to_pg.py`. Reverse: PG is authoritative (writers `INSERT INTO model_registry` then a Stop hook re-exports JSON). Eliminates audit T1's class entirely. | M | Touches `models/registry.py`, all trainer entry points, Stop hook. Coordinate with parallel session's PR #110. |
| B10 | `SIBYL_OFFLINE_MODE=1` env var — when set, all external-API fetchers (Polygon/FMP/Finnhub/UW/CoinMetrics/CryptoQuant) return stub data from `tests/fixtures/external_apis/<source>.json` instead of HTTP. Enables paper traders to run on Mac without keys. | M | New: `tests/fixtures/external_apis/` + per-fetcher offline branch. ~12 fetchers × 1h each. Could ride on existing `SIBYL_TEST_MODE` plumbing. |
| B11 | Documented Tailscale + read-only PG role + `--data-source=gmk` CLI flag — Mac can run any read-only sibyl command against gmk's live PG without ssh-tunneling. | L | Needs Tailscale ACL + `gmk_readonly` PG role + `sibyl.db` connection-string override |
| B12 | Devcontainer (`.devcontainer/devcontainer.json`) — VS Code / Cursor / Claude Code open the repo and get the full stack (PG + Python 3.13 + OCaml + R + ib_async stubs) pre-built | L | Codifies setup; big-ticket but high one-time payoff |

### Recommended sequencing

**Ship Tier 1 in one PR** (B1-B4, all XS-S). Friction drops dramatically with ~½ day of work. Tier 2 spreads over a week (one item per PR). Tier 3 items get their own planning rounds.

The single biggest immediate win is **B4 (rename `changeme` → `sibyl_dev`)** + **B2 (`sibyl-dev-bootstrap.sh`)** — both XS, together they prevent the failure mode I hit today.

---

## §C — Next Phase B item: #4 finish (drift / alpha_decay / regime publishers)

PR #107 (R-RISK-1) built the substrate (`publish_risk_breach` on PgEventBus). Audit W3 finding: drift / alpha_decay / regime detectors still don't publish to the bus. Routes already exist on the receive side (`anomaly_router.py:_HANDLERS` registers `drift_route`, `alpha_decay_route`, `regime_change_route`).

### What's in place (don't rebuild)

- `pg_event_bus.py:206-247` — `publish_risk_breach(*, gate, layer, reason, contract_id, value, threshold, domain, trace_id)` — exact pattern to mirror
- `pg_event_bus.py:_persist_event(channel, event_type, domain, payload)` — best-effort PG write with swallowed exceptions (so degraded PG can't break decision hot path)
- `anomaly_router.py:105` — `drift_route(payload)` reads `psi`, `feature_name`, expects PSI threshold check
- `anomaly_router.py:150` — `alpha_decay_route(payload)` reads `ic_baseline`, `ic_current`, `model_id`
- `anomaly_router.py:177` — `regime_change_route(payload)` reads `regime_old`, `regime_new`, `confidence`
- `anomaly_router.py:36-46` — thresholds: `DRIFT_PSI_THRESHOLD=0.3`, `ALPHA_DECAY_IC_DELTA_THRESHOLD=0.05`, `REGIME_CHANGE_CONFIDENCE_THRESHOLD=0.7`
- Tests pattern: `tests/unit/learning/test_pg_event_bus.py` (PR #107 added the `publish_risk_breach` shape tests; mirror those)

### What to add

Three new PgEventBus methods, each ≤25 lines, following the `publish_risk_breach` shape:

| Method | Channel | Event type | Payload |
|---|---|---|---|
| `publish_drift_breach(*, model_id, feature, psi, threshold, domain, trace_id)` | `drift` | `psi_breach` | `{model_id, feature, psi, threshold}` + optional `trace_id` |
| `publish_alpha_decay(*, model_id, ic_baseline, ic_current, ic_delta, domain, trace_id)` | `alpha_decay` | `ic_drop` | `{model_id, ic_baseline, ic_current, ic_delta}` + optional `trace_id` |
| `publish_regime_change(*, regime_old, regime_new, confidence, source_model, domain, trace_id)` | `regime_change` | `transition` | `{regime_old, regime_new, confidence, source_model}` + optional `trace_id` |

Then wire each into the corresponding detector:

| Detector | File (suspected — verify in implementation) | Hook point |
|---|---|---|
| Drift monitor | `src/sibyl/monitoring/drift_monitors.py` (PSI/ADWIN/SHAP) | Where threshold-exceeded today triggers logging, add `event_bus.publish_drift_breach(...)` mirroring how `risk_manager.py:_publish_flash_crash_anomaly` works |
| Alpha decay watcher | `scripts/alpha_decay_watcher.py` or `src/sibyl/learning/alpha_decay.py` | When watcher detects IC-baseline gap > threshold |
| Regime detector | `src/sibyl/learning/regime_detector.py` / `domains/shared/regime_*.py` | On regime transition with confidence > threshold |

### Tests (mirror PR #107)

For each publisher:
- `test_publish_*_writes_to_sibyl_events` — full payload incl. trace_id
- `test_publish_*_minimal_payload` — optional fields omitted when not provided
- `test_*_failure_does_not_crash_publish` — `RuntimeError` from `_persist_event` is swallowed

For each detector wiring:
- `test_no_event_bus_no_publish` — backwards-compat None-guard (matches PR #107 pattern)
- `test_threshold_breach_publishes` — gate + value + threshold land correctly
- `test_below_threshold_does_not_publish` — only breaches fire

### Out of scope for this PR (separate Phase B items)

- The receive side (`anomaly_to_ticket.py`) — already routes via `_HANDLERS`. Wiring detector publishers means tickets start flowing without further work on the subscriber side.
- Wiring `event_bus=` injection at LiveTrader / supervisor construction sites — PR #107's body explicitly defers this; it's a separate "ensure detectors have a bus" PR.

### Recommended ordering

1. **Add 3 publisher methods** + 6-9 PgEventBus tests (S, ≤2h)
2. **Wire drift monitor** + tests (S, ≤2h)
3. **Wire alpha_decay watcher** + tests (S, ≤2h)
4. **Wire regime detector** + tests (S, ≤2h)

Total ≤1d. Could be one PR (recommended — keeps the closure cohesive) or four small PRs (safer per-step CI).

### Verification

```bash
# Per-publisher
uv run pytest tests/unit/learning/test_pg_event_bus.py -k 'drift or alpha_decay or regime' -v

# Per-detector
uv run pytest tests/unit/monitoring/test_drift_monitors.py -v
uv run pytest tests/unit/scripts/test_alpha_decay_watcher.py -v

# Manual smoke: force a PSI breach in a unit test, verify the event lands
psql sibyl -c "SELECT * FROM sibyl_events WHERE channel='drift' ORDER BY id DESC LIMIT 5"
```

---

## Cross-thread coordination

- **§A and parallel session**: PR #110 touches `models/registry.json` (adds an experimental entry). My §A PR touches `src/sibyl/models/registry_diff.py` (new file) + `src/sibyl/auditing/checks/models.py` (additive). **No conflict.** Ordering doesn't matter.
- **§B Tier 1 (justfile) and §A**: No overlap.
- **§C and parallel session**: R-P1-2 (correlation_id Python↔OCaml IPC) is *unrelated* — that's IPC contract evolution. §C is PG event bus surface. Independent.
- **§C and §B9**: §B9 is multi-week strategic, doesn't block §C.

## Execution log (this session)

1. ✅ **PR #115 MERGED** — §A registry consistency check (Phase B #11, audit T1)
2. ✅ **PR #119 MERGED** — §C-pivot `sibyl model feature-count` CLI (Phase B #23, audit F1). §C's original target (W3 publishers) was already wired in code before the audit was written.
3. ❌ **PR #117 closed** — §B Mac dev onboarding (original): had `DB_PASSWORD=sibyl_dev` rename that GitGuardian flagged across 6 sites; even after revert in a follow-up commit, GG scans all PR commits so the secret stayed in history.
4. ✅ **PR #122 MERGED** — §B Mac dev onboarding (re-cut): same content as #117 minus the `sibyl_dev` rename, fresh branch off main so no `sibyl_dev` ever existed in commit history. Bootstrap-side enforcement (refuse to proceed on literal `changeme` placeholder) handles the friction the rename was supposed to fix.

Lessons logged for future PRs:
- GitGuardian scans the full PR commit range, not just HEAD — secrets in any commit fail the check even after revert
- The harness-controlled branch flips during `gh pr create` require `git update-ref` to recover when the local branch pointer gets rewound
- Audit findings can be stale by the time they're written; verify with grep/find before building "missing" features

---

# §D — Five Phase B follow-ups (post-merge)

## Context

After §A + §B + §C merged, the user asked to plan all five next-priority items from the refined Phase B punch list:
- **#1** OCaml-Festina source artifact existence check (S)
- **#2** Per-domain tournament liveness check (M)
- **#17** Atomic halt write (XS, audit C4)
- **#19** TRADE kind audit (XS, audit OC1)
- **#21** Weather in `.last_check` sweep (S, audit D2)

**Surprise from exploration: 3 of the 5 are already closed in code.** Just like §C's W3, the audit was a snapshot that subsequent PRs invalidated:

| # | Audit said | Reality |
|---|---|---|
| #17 | Mirror `clear_halt`'s atomic pattern in `risk/strategy_kill_switch.py:144` | **Already done** at `monitoring/strategy_kill_switch.py:152-155` — `tmp.replace(target)` with explicit comment citing audit 2026-05-02 W2/W3/W4 §3.2 |
| #19 | TRADE kind has no obvious production caller — deprecate or document | **Active producer** at `execution/trade_approval.py:74-125` (`TradeApprovalGate` for live order approval); also has tests at `tests/unit/execution/test_trade_approval.py` and `tests/unit/chat_ops/test_actions.py`. Audit was wrong. |
| #2 (partial) | Per-domain tournament runners missing for 6 of 7 domains | **All 7 already registered** in `research/tournament_registry.py:_FACTORIES` (EquityTournament, CryptoTournament, NFLTournament, MLBTournament, NHLTournament, WeatherTournament, EconomicsTournament). The LIVENESS CHECK is what's missing — "are these actually running?" |

So the 5 items reduce to:
- **Verify-and-document** (XS): #17, #19 — confirm closure, update audit doc, add a test or docstring locking it in
- **New auditing checks** (S each, follow PR #115 pattern under `auditing/checks/`): #1 (Festina artifact existence), #2 (tournament liveness — runners exist; check if leaderboards are being updated)
- **Real surface work** (S): #21 weather sidecar + dashboard entry

## PR shape (3 PRs, decided)

### PR-D1 — verify + document #17 and #19 (XS)

Lock in the closure of two audit findings that prior work already addressed. Cheap insurance against regression + clean up the audit punch list so future operators don't keep tripping on stale items.

**Files**:
- `src/sibyl/chat_ops/actions.py` (line 42 area) — add a docstring above `VALID_KINDS` documenting that `TRADE` is consumed by `TradeApprovalGate` (`src/sibyl/execution/trade_approval.py`) for live-order approval, with a pointer to the relevant tests.
- `tests/unit/monitoring/test_strategy_kill_switch_atomic.py` (new) — one test asserting `halt_file()` writes via `.tmp` then renames atomically (mock the path to a tmp dir, write, verify the target file appears via rename, no torn-state intermediary).
- `tests/unit/chat_ops/test_trade_kind_active.py` (new) — one assertion that `chat_ops.actions.VALID_KINDS` contains `"TRADE"` AND that `TradeApprovalGate` references it (import-and-grep test).
- `docs/audits/2026-05-15-pipeline/12-followups.md` — strikethrough #17 and #19, note PR-D1 + the closing commits.

**Verification**: `uv run pytest tests/unit/monitoring/test_strategy_kill_switch_atomic.py tests/unit/chat_ops/test_trade_kind_active.py` — both new tests pass. ruff check + format clean.

**Risk**: None. Two new tests + one docstring edit + audit-doc strikethrough.

### PR-D2 — two new auditing checks (#1 + #2)

Extend the auditing harness with two **WARN-severity** checks that surface gaps the pipeline-audit routine (Routine 15) can detect on every nightly run. Both follow the PR #115 pattern (register at a `<surface>/<check_id>` decorated function returning `Finding`).

**Files**:
- `src/sibyl/auditing/checks/festina.py` (new) — `check_festina_source_artifact_freshness()` registered at surface `festina/source_artifacts`. For each source in `trading/festina/__init__.py:DEFAULT_WEIGHTS`:
  - Resolve the artifact path:
    - OCaml-fed (`vol_term`, `vrp`, `stress_headroom`): `${IPC_BASE_DIR:-/tmp/sibyl-dx}/<source>.json`
    - Bucket-A (`accumulation`, `dark_pool`, `analyst`, `options_flow`, `fundamentals`, `insider`, `equities_v7`): `data/festina/<source>.json`
  - Read the `as_of` field from JSON (per `_file_backed.py:105`).
  - Compute age; threshold = 7 days for weekly-Festina sources, 24 hours for nightly UW sources.
  - Emit ONE Finding per source: `warn` if missing/stale, `info` otherwise. Detail field carries: source name, expected path, actual age, threshold, weight in `DEFAULT_WEIGHTS`.

- `src/sibyl/auditing/checks/flywheel.py` (new) — `check_per_domain_tournament_liveness()` registered at surface `flywheel/tournament_liveness`. For each domain in `tournament_registry.SUPPORTED_DOMAINS`:
  - Confirm `tournament_registry.get_tournament(domain)` returns a Tournament instance (it should, per `_FACTORIES`).
  - Read the leaderboard JSON at `default_state_path(domain)` (i.e. `data/research/tournament_state_{domain}.json`).
  - Check `last_updated` timestamp; flag if >14d stale.
  - Emit one Finding per domain: `warn` if stale/missing, `info` if fresh.

- `tests/unit/auditing/test_festina_source_check.py` (new) — fixtures with mocked artifact paths covering: missing OCaml file (warn), fresh Bucket-A file (info), stale UW file >24h (warn), malformed JSON (warn), source not in `DEFAULT_WEIGHTS` (skipped).

- `tests/unit/auditing/test_flywheel_tournament_check.py` (new) — fixtures covering: domain registered + leaderboard fresh (info), domain registered + leaderboard >14d stale (warn), domain registered + no leaderboard file (warn), unregistered domain (warn).

**Verification**: tests pass; both checks register via `auditing/checks/__init__.py` import side-effect; `uv run sibyl audit pipeline --json` includes both new surface entries off-host with degraded-mode INFO results.

**Risk**: Pure-additive auditing checks. The existing harness catches per-check exceptions and surfaces them as warn findings (`framework.py:131-149`), so a buggy new check can't crash the audit run.

### PR-D3 — weather in `.last_check` sweep (#21)

Extend the `.last_check` freshness pattern (PRs #82/#84) to the weather domain so the dashboard freshness panel surfaces stale weather ingest the same way it surfaces stale equities sources.

**Files**:
- `src/sibyl/monitoring/freshness_sidecar.py` (new) — extract `_write_last_check_sidecar` from `equities/ingestion.py:122-165` into a shared module: `write_last_check_sidecar(dir_path, source, ...)` plus a `read_last_check_sidecar(dir_path) -> dict | None` reader.
- `src/sibyl/domains/equities/ingestion.py` — replace the inline writer with `from sibyl.monitoring.freshness_sidecar import write_last_check_sidecar`. Keep the existing call signatures verbatim so equities callers don't change.
- `src/sibyl/domains/weather/market_scanner.py` — at the end of `scan()`, after Kalshi contract discovery completes, call `write_last_check_sidecar(Path("data/weather"), source="kalshi_scanner", universe_size=N, tickers_with_signals=M)`.
- `src/sibyl/domains/weather/forecastex_scanner.py` — same treatment, source = `"forecastex_scanner"`.
- `src/sibyl/monitoring/ops_dashboard.py` — extend `_DATA_SOURCES` (lines 81-250+) with weather entries pointing to `data/weather/.last_check`.
- `configs/dashboard_panes.yml` — add `freshness.weather` pane with `max_age_s: 86400` (1d threshold matches the on-completion-fetch cadence).
- Tests:
  - `tests/unit/monitoring/test_freshness_sidecar.py` (new) — exercises the extracted writer + reader against tmp paths.
  - `tests/unit/domains/weather/test_market_scanner_sidecar.py` (new) — verifies `scan()` writes the sidecar after a successful pass.
  - Update `tests/unit/domains/equities/test_ingestion.py` if existing tests reference the moved helper.

**Verification**: tests pass; dashboard freshness panel shows weather entries when sample sidecars exist; `configs/dashboard_panes.yml` validates against the existing `audit pipeline` pane-vs-route checker.

**Risk**: Refactor of `_write_last_check_sidecar` from equities into a shared module — preserve the existing call signature so equities callers don't change. The two new weather scanner call sites are additive.

## Verification across all 3 PRs

```bash
# Per-PR
uv run pytest tests/unit/monitoring/test_strategy_kill_switch_atomic.py tests/unit/chat_ops/test_trade_kind_active.py -q  # PR-D1
uv run pytest tests/unit/auditing/test_festina_source_check.py tests/unit/auditing/test_flywheel_tournament_check.py -q  # PR-D2
uv run pytest tests/unit/monitoring/test_freshness_sidecar.py tests/unit/domains/weather/test_market_scanner_sidecar.py -q  # PR-D3

# Aggregate (after all 3 merge)
uv run sibyl audit pipeline --json | jq '.findings[] | select(.surface | startswith("festina") or startswith("flywheel"))'
```

## Cross-thread coordination

- PR-D1, PR-D2, PR-D3 are fully orthogonal — open them in parallel.
- PR-D1 + PR-D2 both touch `auditing/checks/` (well, PR-D1 doesn't actually) but different files; no conflict.
- PR-D3 refactors `equities/ingestion.py` to use a shared helper — coordinate with any open equities ingest PRs in the parallel session.
- The audit doc strikethrough in PR-D1 (`docs/audits/2026-05-15-pipeline/12-followups.md`) is informational only; no behavior depends on it.

## Sequencing

Recommend opening all 3 in this order (smallest first):
1. **PR-D1** (XS, two regression tests + docstring + audit-doc edit) — ships first, surfaces the verification-only pattern.
2. **PR-D3** (S, single new module + 2 scanner edits + 1 dashboard config + tests) — pure additive, no auditing-framework changes.
3. **PR-D2** (M, two new auditing checks + tests) — slightly higher conceptual surface; benefits from PR-D1 being merged first because PR-D1 demonstrates the "confirm closure" pattern PR-D2 verifies for #1/#2.

Total: 3 PRs, ~½d combined work given the surprise that 3 of 5 items needed only verification.
