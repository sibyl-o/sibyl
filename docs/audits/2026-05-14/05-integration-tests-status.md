# W5 — Integration-Test Backbone Status (PR #69)

**Date**: 2026-05-14
**Workstream**: 5 of 8 (dashboard re-audit)
**Anchor commit**: `840e7656` (PR #69, merged 2026-05-13)
**Subsequent commits touching SUTs/tests**: `bcdc3f76` (PR #71), `f9e5ff19` (PR #73), `e74e11d3` (PR #78), `77124a12` (PR #80), `5b023c67` (PR #82), `4979c70f`

---

## 1. Summary

PR #69 landed 6 integration test files covering the failure modes from the 2026-05-13 multi-domain outage postmortem. **All 6 files still exist at their original paths** and collect **223 test cases** in total. Today's local run (devdb01 reachable, no IBKR/SIBYL_DASHBOARD_TOKEN env):

| Outcome | Count |
|---|---|
| **PASS** | 39 |
| **FAIL** | 14 |
| **ERROR** (setup) | 11 |
| **XFAIL** | 1 |
| **XPASS** | 0 |
| **SKIP** | 158 |
| **TOTAL** | **223** |

**Headline verdicts**:

1. **Action item P1 §7 (`KillSwitch → sibyl_events`) LANDED in PR #71** — but as a direct code rewrite, not as an xfail→xpass transition. The test `test_trip_writes_audit_row` was migrated from `@pytest.mark.xfail` → real assertions (spy-based). **0 xpass to promote, but the postmortem action did land**.
2. **1 XFAIL row remains** — `test_trip_writes_halt_file` is still pinned with `reason="P1 action item 7 — halt file is only written by some paths"`. This is the halt-file persistence half of the §7 action — the event-bus + audit-trail halves landed, the `.halted` sentinel file half did not.
3. **2 REGRESSIONS / test-vs-code drift bugs** introduced between PR #69 and HEAD: `test_ibkr_probe_states.py` is 100% broken (11/11 setup errors) due to constructor-kwarg drift (`green_at_consecutive_successes` vs `warning_threshold`); `test_settlement_stream_health.py` is 100% broken (2/2) due to a NOT-NULL constraint on `sibyl_events.event_type` that the test fixture INSERTs don't populate.
4. **1 non-trivial test-env gap**: `test_endpoint_smoke.py` (12 fails) — the test fixture sets `SIBYL_API_KEY` but the dashboard requires `SIBYL_DASHBOARD_TOKEN` (per the auth refactor in `ops_dashboard.py:1855`). Real bug in test setup, not in the SUT, but the test is currently providing **zero signal** in CI.

The integration backbone is therefore **partially load-bearing**: heartbeat coverage (30/30) and ops env-file (1 pass + 155 skip, awaiting deploy fixtures) work as designed; kill-switch recovery is excellent (8/8 active + 1 documented gap); the other three test files need fixes ranging from one-line (kwargs rename) to fixture wiring (token + schema).

---

## 2. Per-File Table

| File | Tests | PASS | XFAIL | XPASS | FAIL | ERROR | SKIP | Takeaway |
|---|---|---|---|---|---|---|---|---|
| `tests/integration/dashboard/test_endpoint_smoke.py` | 12 | 0 | 0 | 0 | **12** | 0 | 0 | Auth env-var renamed; fixture sets wrong key |
| `tests/integration/data/test_heartbeat_writer_coverage.py` | 30 | **30** | 0 | 0 | 0 | 0 | 0 | All `_DATA_SOURCES` have writers; clean |
| `tests/integration/risk/test_kill_switch_recovery.py` | 12 | **8** | **1** | 0 | 0 | 0 | 3 | Action P1 §7 (audit + bus) LANDED via rewrite; halt-file half outstanding |
| `tests/integration/broker/test_ibkr_probe_states.py` | 11 | 0 | 0 | 0 | 0 | **11** | 0 | API drift: `green_at_consecutive_successes` kwarg no longer exists |
| `tests/integration/settlement/test_settlement_stream_health.py` | 2 | 0 | 0 | 0 | **2** | 0 | 0 | Schema drift: `sibyl_events.event_type` NOT NULL; fixture omits it |
| `tests/integration/ops/test_env_file_readable.py` | 156 | **1** | 0 | 0 | 0 | 0 | 155 | Designed-to-skip on dev; only firing on gmk where env files exist |
| **TOTAL** | **223** | **39** | **1** | **0** | **14** | **11** | **158** | |

---

## 3. XPASS Detail

**No XPASS rows in the current snapshot.** The intuitive expectation was that action items 6/7 from the postmortem (kill-switch persistence) would surface as xfail→xpass on this run. They did not, because PR #71 (`bcdc3f76`) shipped the code change **and** rewrote the test in the same commit:

| Test | Original status | Current status | Code change | Commit |
|---|---|---|---|---|
| `test_trip_writes_audit_row` | `@pytest.mark.xfail(reason="P1 action item 7 — KillSwitch._trigger() does not write to sibyl_events yet")` raising `NotImplementedError` | **PASS** (real spy assertions on `audit_trail.log_kill_switch` + `event_bus.publish_kill_switch` calls) | `KillSwitch.__init__` now accepts `event_bus=`, `audit_trail=`, `domain=`; `_trigger()` calls both stores. Setters added for late-binding (`set_event_bus`, `set_audit_trail`). Failure-isolation: persistence exceptions don't propagate (RuntimeError swallowed; `_triggered=True` still holds). | `bcdc3f76` (PR #71) |
| `test_trip_persistence_failures_dont_propagate` | **did not exist** before PR #71 | **PASS** | NEW test added alongside the wiring. | `bcdc3f76` (PR #71) |
| `test_late_bound_persistence_via_setters` | **did not exist** before PR #71 | **PASS** | NEW test for `set_event_bus` / `set_audit_trail`. | `bcdc3f76` (PR #71) |

**Methodological note**: PR #71's approach is correct (rewrite test alongside code) but defeats the xfail-as-progress-ledger pattern PR #69 set up. Future action-item-landing PRs should preserve the xfail marker **until** the verifying assertions are added, then strip the marker in the same commit — that produces a visible xfail→xpass diff in CI logs. The audit recommendation in §7 below.

---

## 4. XFAIL Detail (Still Open)

Exactly one xfail row remains:

| Test | File:Line | Reason | What would close the gap | Severity |
|---|---|---|---|---|
| `test_trip_writes_halt_file` | `tests/integration/risk/test_kill_switch_recovery.py:212` | `"P1 action item 7 — halt file is only written by some paths"` | The `_trigger()` path needs to call `strategy_kill_switch.halt_file()` (or equivalent) to write `data/kill_switches/{strategy}.halted` with `reason`, `halted_at`, `cleared_at=null`. The body literally raises `NotImplementedError("waiting on the trip path to call strategy_kill_switch.halt_file()")`. This is the **read-side companion** to PR #71's write-side fix — and matches the **live-anchor headline finding from the audit plan**: trip events ARE persisted to `sibyl_events`, but the halts panel still shows `halted_at=null` because no halt file exists. | **P0** — this is the canonical 2026-05-13 outage failure mode still latent |

The fact that the `.halted` file half is still unimplemented is the same finding W2 surfaces from a different angle (the dashboard read path). W2's fix proposal (option (a): join the latest `trip` event in the halts query) would resolve the panel symptom but NOT close this xfail row, because the test asserts file presence specifically. Cross-reference W2 — both teams need to agree on whether `.halted` files or PG event joins are the canonical source of truth.

---

## 5. Regressions

Two test files have **REGRESSED to all-broken** since PR #69 landed. In both cases the test is at fault, not the SUT — the SUT moved and the test wasn't updated.

### 5.1 `test_ibkr_probe_states.py` — 100% setup error (11/11)

**Failure mode**: every parametrized variant ERRORs at fixture setup with:
```
TypeError: IbkrConnectivityMonitor.__init__() got an unexpected keyword argument
'green_at_consecutive_successes'
```

**Diagnosis**: The test (`tests/integration/broker/test_ibkr_probe_states.py:44-51`) passes kwargs that no longer exist:

```python
return IbkrConnectivityMonitor(
    host="127.0.0.1",
    port=4002,
    state_path=probe_state_path,
    green_at_consecutive_successes=1,        # ← removed
    yellow_at_consecutive_failures=3,        # ← removed
    red_at_consecutive_failures=10,          # ← removed
)
```

The current signature (`src/sibyl/monitoring/ibkr_connectivity.py:123-136`) uses `warning_threshold` (default 3) and `critical_threshold` (default 10). The semantic mapping is one-to-one:

| Old (test) | New (code) |
|---|---|
| `green_at_consecutive_successes=1` | (no kwarg — class is green at 0 failures by construction) |
| `yellow_at_consecutive_failures=3` | `warning_threshold=3` |
| `red_at_consecutive_failures=10` | `critical_threshold=10` |

**Fix**: 1-line rename + remove the green kwarg. The current test parameter values (3, 10) already match the new defaults, so the rename is mechanical.

**Suspect commit**: this is the original PR #69 signature; the IBKR class signature evolved separately. `git log --oneline src/sibyl/monitoring/ibkr_connectivity.py` shows no commit between PR #69 (2026-05-13) and today that renamed the kwargs, which suggests the test was authored against an in-flight version of the class that landed differently. Either way, **landed broken on day one**.

**Severity**: **P1** — the test pins down behavior the postmortem cares about (stage-label preservation in `last_error` so operators can distinguish tcp/handshake/accounts failures), and right now it provides zero signal.

### 5.2 `test_settlement_stream_health.py` — 100% NOT NULL violation (2/2)

**Failure mode**:
```
psycopg2.errors.NotNullViolation: null value in column "event_type" of relation
"sibyl_events" violates not-null constraint
```

**Diagnosis**: The test fixture INSERTs (`tests/integration/settlement/test_settlement_stream_health.py:80-96`, `114-119`) only set `(channel, domain, payload, created_at)`. The schema (`migrations/versions/003_registries_and_state.py:274`) requires `event_type VARCHAR(60) NOT NULL`. There's no production sibyl_events row without an event_type, so this is a test fixture bug.

**Fix**: append `event_type='settlement.test'` (or similar synthetic type) to each INSERT. The `_STALL_QUERY` (lines 58-71) doesn't filter on event_type, so any non-null value works.

**Severity**: **P2** — the SQL stall detector itself is exercised by `deploy/claude-routines/21-settlement-stream-health.sh` against production; this test was meant as a regression detector for the query logic. Fixing the fixture takes one line per INSERT.

### 5.3 `test_endpoint_smoke.py` — 12 fails (auth fixture gap)

**Failure mode**: every endpoint returns `503 Service Unavailable` with `{"detail":"Dashboard auth not configured. Set SIBYL_DASHBOARD_TOKEN."}`.

**Diagnosis**: The test fixture (`tests/integration/dashboard/test_endpoint_smoke.py:71`) sets `SIBYL_API_KEY` — but `ops_dashboard.py:1855` reads `SIBYL_DASHBOARD_TOKEN`. The dashboard auth was refactored to a new env-var name (likely between the PR #69 fixture authoring and merge). With the token unset, the dashboard correctly fails closed at 503 (which is the postmortem hardening — see `ops_dashboard.py:1879-1900`), and the test interprets that as a route-side bug.

This is **not a SUT bug** — the fail-closed behavior is correct and protects production. It IS an integration-test fixture bug that needs fixing before the smoke test can detect real regressions.

**Fix**: set both `SIBYL_DASHBOARD_TOKEN` and `SIBYL_API_KEY` in the fixture (or whichever the auth middleware reads first); also update `auth_headers` to include `Authorization: Bearer <SIBYL_DASHBOARD_TOKEN>`.

**Severity**: **P1** — until this is fixed, the dashboard smoke test (the test designed to catch the 2026-05-13 "panel silently 5xxs" class of bug) provides **zero coverage**.

---

## 6. Coverage Gaps — Postmortem Action Items Without Tests

Cross-referencing the 14 postmortem action items (P0×4 + P1×4 + P2×4 + late-add ×2) against the test backbone:

| ID | Action | Has integration test? | Owner |
|---|---|---|---|
| **P0-1** | Restore `/etc/sibyl/env` to `0640 root:sibyl` | ✅ `test_env_file_readable.py` (asserts group-read + sibyl group) | ops |
| **P0-2** | Reinstall `claude` CLI on gmk | ❌ no test (binary smoke is action 11, P2, still open) | ops |
| **P0-3** | `Restart=always` for ibgateway.service | ❌ no test (would need a systemd unit-file linter) | ops |
| **P0-4** | Operator-clear the 4 stuck halts | ❌ no test (this is a one-shot operator action) | ops |
| **P1-5** | Backup env split into runtime + backup copies | ❌ no test (would extend `test_env_file_readable.py` to assert backup copy exists at 0600) | ops |
| **P1-6** | Investigate kill-switch re-trip-on-restart loop | ⚠️ partial — `test_dashboard_surfaces_paper_state_halts` exercises the read side; no test reproduces the writeback-overwrite cycle | trading-systems |
| **P1-7** | Persist kill-switch trigger reason on every trip | ✅ LANDED via PR #71 — `test_trip_writes_audit_row` + `test_late_bound_persistence_via_setters` + `test_trip_persistence_failures_dont_propagate` all PASS | trading-systems |
| **P1-7b** | Halt-file persistence half of action 7 | ❌ XFAIL — `test_trip_writes_halt_file` still raising `NotImplementedError` | trading-systems |
| **P1-8** | `ibgateway-daily-restart.timer` (proactive restart at 11:45 PM) | ❌ no test | ops |
| **P2-9** | IBKR connectivity probe → auto-restart on red(tcp) | ⚠️ blocked — `test_ibkr_probe_states.py` is 100% errored, can't extend to cover this | monitoring |
| **P2-10** | `sibyl-env-readable.service` at boot | ✅ `test_env_file_readable.py` itself is the equivalent — CI runs the check pre-merge | ops |
| **P2-11** | `claude` binary smoke-test at boot | ❌ no test | ops |
| **P2-12** | Postmortem-from-snapshot tooling (`outage_snapshot.sh`) | ❌ no test (it's tooling, not a system behavior) | monitoring |
| **P1-13** | Zombie process detector (new, added in PR #69 follow-up) | ❌ no test for `scripts/zombie_check.sh`; the script exists but isn't exercised by any test | ops |
| **P1-14** | Block paper-trader startup outside `/home/sibyl/sibyl/` (new) | ❌ no test | ops |

**Coverage**: 4/14 actions fully covered by integration tests (P0-1, P1-7, P2-10, and P1-7 partially); 2/14 partially covered; 8/14 with no test. The gaps cluster around ops/binary/timer items (where tests are awkward) and the few action items that **need** a test (P1-6 the re-trip loop, P1-13 zombie detector) are unaddressed.

---

## 7. Recommendations

### Immediate (fix before next CI green-bar claim)

1. **Fix `test_ibkr_probe_states.py` kwargs** — rename `green_at_consecutive_successes`/`yellow_at_consecutive_failures`/`red_at_consecutive_failures` to the actual class kwargs (`warning_threshold`, `critical_threshold`), drop the redundant green kwarg. ~5 lines. Owner: monitoring.

2. **Fix `test_settlement_stream_health.py` fixture** — add `event_type='settlement.test'` to each INSERT. ~3 lines. Owner: learning.

3. **Fix `test_endpoint_smoke.py` auth fixture** — set `SIBYL_DASHBOARD_TOKEN` instead of (or in addition to) `SIBYL_API_KEY`; verify the Bearer-header pattern matches what `ops_dashboard.py` actually reads. ~10 lines. Owner: monitoring.

### Short-term (this audit's follow-up)

4. **Close the `test_trip_writes_halt_file` xfail** — wire `_trigger()` to write `data/kill_switches/{strategy}.halted` with `reason`/`halted_at`/`cleared_at=null`. This is the P0 fix W2 is also calling for, from the read-side angle. When it lands, **strip the xfail marker in the same commit** (don't rewrite the test body and lose the diff).

5. **Add an integration test for the kill-switch re-trip-on-restart loop (action P1-6)** — the deepest bug from the postmortem and currently the only P1 action with zero test coverage. Test shape: build a KillSwitch with `_triggered=True`, save state, restore from disk, assert `current_day` advances on `new_trading_day()`. This is the inverse of the "no-op when triggered" bug.

### Process

6. **Don't auto-rewrite xfail rows when an action item lands.** Strip the marker, keep the body, then EXTEND with the new assertions in a follow-up commit if needed. The xfail→xpass transition is load-bearing CI signal and the PR #71 pattern erased it.

7. **Update CLAUDE.md test counts** — current stats block claims 18,967 unit tests + 391 integration. This audit collected 223 from the 6 PR-#69 files alone. Re-run `pytest --collect-only` and update if drifted.

---

## 8. Appendix — Exact commands used

```bash
# Per-file run, no xdist (xdist interleaves outputs):
uv run pytest tests/integration/<file> -o "addopts=" -p no:xdist -v

# Aggregate:
uv run pytest tests/integration/dashboard/test_endpoint_smoke.py \
              tests/integration/data/test_heartbeat_writer_coverage.py \
              tests/integration/risk/test_kill_switch_recovery.py \
              tests/integration/broker/test_ibkr_probe_states.py \
              tests/integration/settlement/test_settlement_stream_health.py \
              tests/integration/ops/test_env_file_readable.py \
              -o "addopts=" -p no:xdist --tb=no -q
# Result: 14 failed, 39 passed, 158 skipped, 1 xfailed, 11 errors in 0.84s
```

**Local env**: macOS dev machine, no IBKR gateway, no `/etc/sibyl/env` (155/156 ops tests legitimately skip), devdb01 PG container reachable at `localhost:5433`, `SIBYL_DASHBOARD_TOKEN` unset.
