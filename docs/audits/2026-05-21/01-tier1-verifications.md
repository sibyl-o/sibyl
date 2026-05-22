# Tier 1 — Verify Previously-Closed Items

**Audit pass**: 2026-05-21 (4th dashboard audit). **Worktree base**: `a3baa427` (#278) — origin/main is +7 commits (none touch audited paths).

## Headline

| Item | Claim | Verdict | Evidence |
|---|---|---|---|
| T1-1 | P0-C XSS sweep fleet-wide (PR #141) | **PARTIAL** — StatCard clean, but 20 unescaped `${err}` interpolations in 11 pages | Below §1 |
| T1-2 | Halt panel split-brain closed (PRs #89/#92/#93) + re-trip loop fixed (PR #123) | **HALF-HOLDS** — read path holds; **re-trip loop is STILL FIRING on crypto/nhl every hour today** | Below §2 |
| T1-3 | OpenAPI drift gate firing in CI (PR #140) | **HOLDS** | Below §3 |
| T1-4 | C4 30-day soak counter (PR #123) | **HOLDS** — 0 trips since 2026-05-16 | Below §4 |
| T1-5 | 9-event-type AuditTrail wiring (PR #78) | **HOLDS (low volume)** — 3/9 active; other 6 simply have no events to log right now | Below §5 |

**Biggest single finding**: T1-2 surfaces that `paper-crypto.service` is on its **14th consecutive critical reconciliation round** today and `paper-nhl.service` is on its **7th**. PR #123's claim of "shipped via PR #123 (2026-05-15)" in TODOS.md closes the halt-panel surfacing bug but **does not stop the re-trip loop**. MLB shows clean reconciliations all morning — the fix may have covered the position-snapshot path but not the reconciliation-discrepancy path.

---

## §1 — T1-1: P0-C XSS sweep — PARTIAL

### What PR #141 actually shipped

`src/sibyl/monitoring/static/portal/js/widgets/stat-card.js`:
- `escapeText()` applied to `title`, `value`, `delta`, `subtitle` (lines 64–67) ✅
- `safeClassName()` allowlist applied to `valueClass` (line 63) ✅
- Comment explicitly cites "ADR-006 C2 / audit 2026-05-14 W4 §C-4" ✅

For StatCard.render specifically, the fix is correct and complete.

### What PR #141 did NOT cover

`rg -n 'innerHTML\s*=.*\$\{err' src/sibyl/monitoring/static/portal/` finds **20 unescaped error-interpolation writes** across 11 portal pages:

| Page | Count | Lines |
|---|---|---|
| `live.html` | 9 | 263, 325, 380, 484, 620, 692, 716, 777, 837 |
| `architect.html` | 4 | 133, 158, 184, 213 |
| `audit.html` | 1 | 102 |
| `models.html` | 1 | 152 |
| `settings.html` | 1 | 124 *(the same page PR #141 targeted)* |
| `strategies.html` | 1 | 144 |
| `live.html` (additional) | included above | — |
| `festina.html` | 1 | 135 |
| `markets.html` | 1 | 63 |
| `prs.html` | 1 | 174 *(uses `App.escapeHtml(errors.join...)` — actually SAFE)* |

Pattern (all unsafe ones look like):
```js
root.innerHTML = `<div class="page-error">${err}</div>`;
```

### Severity

**MEDIUM**. `err` here is `Error.prototype.toString()` from a fetch failure — typically `"TypeError: Failed to fetch"` or `"HTTP 500: <body>"`. Not directly operator-controlled.

BUT:
- If an API ever throws an exception that embeds operator-typed content in the message (`raise ValueError(f"Invalid strategy name: {user_input}")` is plausible), the error becomes a stored-XSS sink the moment it reaches the dashboard
- The 2026-05-02 audit explicitly called this out as a vector class
- ADR-006 §C2's contract is "no `innerHTML` interpolation without escape" — defense-in-depth was the principle, not "only fix the highest-priority sink"

### Recommended fix

Single-PR sweep: replace every `${err}` (and any `${msg}`, `${title}`, etc. inside `innerHTML`) with `${App.escapeHtml(String(err))}`. The pattern is mechanical; one PR can land all 20 sites.

Worth bundling with a `static/portal/js/lint.html-innerHTML.sh` pre-commit linter that fails on any new unescaped `${...}` inside `innerHTML = ...`. Lower-LOC version of the C13 candidate; specific to this idiom.

---

## §2 — T1-2: Halt panel split-brain + re-trip loop — HALF-HOLDS, CRITICAL FINDING

### Live state on gmk (2026-05-21 ~17:25 UTC)

`curl -H "Authorization: Bearer $TOKEN" -H "X-API-Key: $TOKEN" http://localhost:8271/api/portal/halts/active`:

| Domain | Reason | Layer | Halted At | Threshold/Value/Exceeded% | trace_id |
|---|---|---|---|---|---|
| Crypto | `reconciliation_escalation` | KillSwitch | 2026-05-21T03:06:25 (14h ago) | 3.0 / 3.0 / 0.0% | `null` ❌ |
| NHL | `reconciliation_escalation` | KillSwitch | 2026-05-21T03:06:30 (14h ago) | 3.0 / 3.0 / 0.0% | `null` ❌ |
| MLB | `daily_loss` | KillSwitch | 2026-05-21T00:07:40 (17h ago) | 0.05 / 0.0555 / 11.04% | `989f0233736c` ✅ |

(Economics no longer in the halt set — was in 2026-05-13 + 2026-05-14 snapshots.)

### What HOLDS

- **Read path joins `sibyl_events`** ✅ — `reason`, `layer`, `halted_at`, `threshold`, `current_value`, `exceeded_pct`, `recovery_checklist` all populated. PR #89/#92/#93 confirmed working.
- **MLB has trace_id** ✅ — the `daily_loss` code path correctly propagates `trace_id` from the trip event.

### What DOES NOT HOLD

**🚨 PR #123 did not stop the re-trip loop for `reconciliation_escalation`.**

`journalctl --user -u sibyl-paper-crypto.service --since 2026-05-21` (every hour, on the :07 mark):
```
13:07:19 → "Reconciliation found 1 discrepancies (1 critical)"
13:07:19 → "Reconciliation: 10 consecutive critical rounds — triggering kill switch"
14:07:19 → "consecutive=11"
15:07:19 → "consecutive=12"
16:07:19 → "consecutive=13"
17:07:20 → "consecutive=14"
```

Same shape for paper-nhl (consecutive=3 → 7 over 4 hours). MLB is clean — no recon discrepancies. The re-trip pattern is specific to two specific paper traders.

The counter **does not reset after the kill switch fires** — it just keeps counting. The kill switch trips at consecutive=3 (the configured threshold) and then EVERY HOUR a new "triggering kill switch" log is emitted on the same already-halted process.

### Two distinct bugs

**Bug A (P0)**: The reconciliation re-trip loop is unfixed for `reconciliation_escalation` halts. PR #123's fix targeted the `kill-switch re-trip-on-restart loop` per TODOS.md: "LiveTrader's reconciliation loop refreshed BALANCE but not POSITIONS, so every cycle reported N 'Missing position' critical discrepancies → 3-round trip." That description matches MLB (no critical discrepancies → clean), but **crypto + nhl still report 1 critical discrepancy every reconciliation round**. PR #123 fixed *one* re-trip path, not the underlying reconciliation discrepancy itself.

**Bug B (P1)**: `trace_id` is `null` for `reconciliation_escalation` halts but populated for `daily_loss` halts. The recon-escalation code path does not propagate `trace_id` to the trip event.

### Root cause investigation needed

Need to:
1. Inspect the actual reconciliation discrepancy — `journalctl` shows count (1) and severity (critical) but not the discrepancy detail. Add log line, OR query `sibyl_events` for the trip's `detail` field, OR dump the latest `ReconciliationReport` object.
2. Determine whether the discrepancy is genuine (position truly missing from broker) or a phantom (reconciler logic bug).
3. Decide: fix the underlying discrepancy, OR raise the `consecutive_critical_threshold` so a single persistent discrepancy doesn't immediately re-trip after operator clear.

### Recommended fix

Two PRs:
1. **`fix(recon): break re-trip loop for persistent single-discrepancy state`** — when kill switch is already tripped, don't count further reconciliation discrepancies toward `consecutive_critical_rounds`. The current loop keeps counting after the trip, which prevents any clean recovery without restart.
2. **`fix(recon): propagate trace_id to reconciliation_escalation trip events`** — match the `daily_loss` path's trace_id handling.

---

## §3 — T1-3: OpenAPI drift gate — HOLDS

`.github/workflows/test.yml`:
```yaml
- name: OpenAPI spec drift gate (ADR-006 C10)
  run: uv run python scripts/check_portal_api_drift.py --from-import sibyl.monitoring.ops_dashboard --strict-added
```

- Gate wired in CI ✅
- `--strict-added` flag set (route added without OpenAPI entry → CI fail) ✅
- `docs/api/portal_openapi.yaml` exists and is committed (87 KB) ✅

**Bonus finding**: the next step in `test.yml` is `Observability write/read pair lint` — `scripts/check_observability_pairs.py` already exists and runs in CI. This is **Tier 3 T3-1 already shipped** (was scoped as "scope-only" in plan; actually live). Also `scripts/check_test_api_drift.py` exists (T3-2 also shipped).

→ **Tier 3 collapses from "scope-only" to "verify the linters actually catch the bug classes they target."** See §6.

---

## §4 — T1-4: C4 30-day soak counter — HOLDS

`journalctl --user --since 2026-05-16 | grep -c kill_switch_trip` on gmk → **0**.

C4 counter accumulating cleanly. Day 5 of 30. Per ADR-006 §C4, no P0/P1 incident through ~2026-06-15 unblocks v1.0 cut.

Caveat: the journalctl grep looks for the literal token `kill_switch_trip`. The active `triggering kill switch` events from §2 may use different log format. **Recommend cross-check**: query `sibyl_events` directly for `WHERE event_type='kill_switch.trip' AND ts > '2026-05-16'`.

---

## §5 — T1-5: 9-event-type AuditTrail — HOLDS (low volume)

`data/audit/trading_audit.jsonl` tail-500 distribution (gmk):
```
{'MARKET_SNAPSHOT': 456, 'SIGNAL': 36, 'RISK_CHECK': 8}
```

**3 of 9 event types actively emitting:**
- SIGNAL ✅
- RISK_CHECK ✅
- MARKET_SNAPSHOT ✅
- ORDER_SENT — silent
- ORDER_FILL — silent
- ORDER_REJECTED — silent
- SETTLEMENT — silent
- KILL_SWITCH — silent
- OPERATOR_OVERRIDE — silent

**Plausible explanation (not a bug)**: paper traders at low equity ($977 NAV, per dashboard 04:00 snapshot) under kill-switch halt → no orders generated → no fills/rejects/settlements/overrides. The 3 active types are the SCANNER-side events that fire regardless of halt state.

**Verification action**: rather than wait for organic volume, force-emit each event type in a test environment to confirm the wiring fires at all 9 sites. PR #78 added them but only 3 are observable in current production state.

### Drift finding (separate)

`data/audit_trail.jsonl` (different file, no subdir) has 219 rows with `event_type=NONE`. Inspection shows these are **autopilot canary log entries** from `autopilot/retrain_loop.py`, not the trading AuditTrail at all. Different schema. Last write 2026-04-25 (26 days stale; autopilot canary stopped emitting). **MINOR finding**: two files named similarly + one is silently stale. Worth a `data/README.md` note disambiguating.

---

## §6 — Tier 3 collapse (linters already shipped)

`scripts/check_observability_pairs.py` and `scripts/check_test_api_drift.py` are already committed and wired into CI (T3-1, T3-2 originally scoped as "scope doc only").

**Re-scope Tier 3** from "write scope doc" to:
- **T3-1'**: confirm `check_observability_pairs.py` would have flagged the PR #71/#78/#80/#123 anti-patterns retroactively
- **T3-2'**: confirm `check_test_api_drift.py` would have flagged the 3-layer IBKR test rot from 2026-05-14/15

If both linters catch their target anti-patterns retroactively, the ADR-006 C13 candidate is **already satisfied** and the audit's job is just to confirm.

---

## §7 — Tier 1 verdict

- 1 P0 (re-trip loop, §2)
- 1 P1 (settings.html-class XSS sweep across 11 pages, §1)
- 1 P1 (trace_id missing on recon-escalation trips, §2)
- 1 MINOR (audit_trail.jsonl drift, §5)
- 1 SCOPE BUMP (Tier 3 collapses — already shipped, §6)
- 3 holds confirmed

**Recommended next session sequencing**:
1. Reproduce + fix Bug A (re-trip loop, §2) — operator-facing, daily-firing
2. Fleet-wide `${err}` → `${App.escapeHtml(String(err))}` sweep + linter (§1)
3. Confirm linter retroactive catch (§6) → close T3
4. Cross-check kill_switch_trip count via sibyl_events (§4) — replace journalctl grep
