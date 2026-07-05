# Gate-Wiring: crypto live-confirmation reads the shadow forecaster's ledger — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: superpowers:subagent-driven-development. Steps use checkbox (`- [ ]`) syntax.

**Goal:** Make the MANDATORY crypto live-promotion gate (`live_confirmation`, stage 2) confirm on the Phase-1 shadow forecaster's version-keyed, same-tick RPS pairs — closing the last link so the shadow data actually reaches the promotion decision. Until this lands, Phase-1's ledger rows accrue but are unread by any gate.

**Architecture (6/6 expert-panel consult, 2026-07-05):** REPLACE crypto stage-2 with `crypto_paired_comparison_ledger` (version-keyed, same-tick RPS) — the validator-outcomes source is model_id-only, from a disabled cohort, wrong metric; keep it callable only for the stage-1 entry gate. Preserve out-of-sample discipline via `since=registered_at` filtering BOTH `predicted_at` AND `settled_at`. Honor pre-registration immutability: confirm on the *frozen* `prereg.metric_kind`, never re-look-up; make new crypto pre-regs freeze `rps`; let any in-flight Brier pre-reg go INSUFFICIENT-loud (never mutate a frozen pre-reg). `None` → INSUFFICIENT via a loud wrapper (with query params, so "thin data" is distinguishable from "broken wiring") — `decide_live_confirmation` stays pure.

**Tech Stack:** Python 3.13, pytest, existing scoreboard_pairs / live_confirmation machinery + a small alembic migration (pre-reg metric label for in-flight crypto rows: NONE — we do NOT migrate; see Task 3). No new services.

## Global Constraints

- **Fail-closed, loud.** Every new branch that can't confirm returns INSUFFICIENT (never a pass, never a crash) with an explicit reason string + a WARNING log carrying the query params (challenger/incumbent identities, since, window).
- **Never mutate a frozen pre-registration** (the entire point of pre-registration). In-flight Brier crypto pre-regs become permanently INSUFFICIENT via the ledger source, with a loud reason — the operator cancels stale ones; we do not re-freeze them.
- **OOS bound is `predicted_at` (primary) AND `settled_at` (defensive), both `>= registered_at`.** `predicted_at` prevents pairing the incumbent's pre-registration forecasts (it has rows before AND after registration) against post-registration shadow rows — without it, day-one could show n=200 stale incumbent forecasts and pass on pre-trial evidence.
- **Sign convention:** the ledger matcher already computes `delta = incumbent_rps − challenger_rps` (positive = challenger better, RPS lower-is-better); `decide_live_confirmation` reads `ci_low > margin` as challenger-advantage. These already agree — a test LOCKS it; no re-orientation.
- **`decide_live_confirmation` stays pure** (a `PairedComparison` → verdict function). No `None`-tolerance added there.
- Verify with `env -u VIRTUAL_ENV uv run --no-sync` (venv already synced in this worktree); if imports resolve to a different worktree path, STOP (venv-leak).
- **Before merge:** `just pre-push` green → PR → `mcp__expert-panel__panel_review` on the diff → address CONFIRMED findings (reject false positives with file:line) → `just safe-merge`.
- Build in THIS worktree (`/Users/dro/rice/sibyl/.claude/worktrees/shadow-forecaster`, branch `claude/gate-wiring-2026-07-04`, already off origin/main + synced). Commit with `git -C <this-worktree>`.

**Verified interfaces (grounded 2026-07-05 — do not re-derive):**
- `crypto_paired_comparison_ledger(db, *, challenger: tuple[str,int], incumbent: tuple[str,int], window_days, min_n=DEFAULT_MIN_N_FOR_CI, config=None) -> PairedComparison | None` (`monitoring/scoreboard_pairs.py:~736`). SQL `_CRYPTO_LEDGER_PAIR_SELECT` (`:~665`) windows `settled_at >= cutoff` where `cutoff = now - window_days`, in BOTH the outer WHERE and the `event_ticker IN (subquery ... GROUP BY event_ticker)`. Computes `deltas = inc_events[eid][0] - chal_events[eid][0]`; builds `PairedComparison(... higher_is_better=False, metric_kind=CRYPTO_LEDGER_METRIC_KIND="rps" ...)`.
- `_crypto_ledger_scoreable_events(rows) -> dict[event_id, (rps, frozenset[contract_id])]` (`:~683`) — reads `predicted_prob/outcome/contract_id/floor_strike/cap_strike/strike_type/predicted_at/settled_at/...` off the rows the SELECT returns.
- `pre_register_trial(db, *, model_id, model_version, domain, incumbent_id, incumbent_version, config, metric_kind=None)` (`autopilot/live_confirmation.py:317`): `mk = metric_kind or metric_kind_for_domain(domain)`; frozen via `ON CONFLICT DO NOTHING`. Both callers (`retrain_loop.py:926`, `research/tournament.py:987`) rely on the default. binary_gate (entry) does NOT read `metric_kind_for_domain` (verified — safe to change).
- `_METRIC_KIND = {"equities": EQUITIES_COMPOSITE_METRIC_KIND, "crypto": CRYPTO_METRIC_KIND}` where `CRYPTO_METRIC_KIND = "brier"` (`scoreboard_pairs.py:230`); `metric_kind_for_domain(domain)` reads it (`live_confirmation.py:122`).
- `read_pre_registration(...) -> PreRegistration | None` returns the FROZEN `metric_kind=row["metric_kind"]`, `registered_at` (`live_confirmation.py:369`). `registered_at` is NOT NULL DEFAULT now() (migration 044).
- `live_confirmation(db, *, domain, challenger_id, challenger_version, config=None, outcomes_path=None) -> LiveConfirmation` (`:626`): reads prereg → (crypto) requires `prereg.registered_at` → `d not in LIVE_GATE_DOMAINS` guard → `pc = paired_comparison(db, domain=d, ..., since=prereg.registered_at if crypto)` → NotImplementedError guard → data-quality-halt taint → `decide_live_confirmation(pc, gate_cfg, pre_registered=True)`.
- `decide_live_confirmation(pc: PairedComparison, config, *, pre_registered=True) -> LiveConfirmation` (`:446`): FIRST line `n = pc.n_matched` → a `None` pc AttributeErrors. Reads `.n_dropped_universe_mismatch/.sufficient/.low_sample/.mean_delta/.delta_ci_low/.delta_ci_high/.metric_kind`. Uses `ci_low > config.margin` for PASS_SUPERIORITY; does NOT branch on `higher_is_better` (assumes pre-oriented delta).
- `_insufficient(...)` helper + verdict constants `INSUFFICIENT`, `DEFERRED_DOMAIN`, `NO_PRE_REGISTRATION` already exist in `live_confirmation.py`.

---

### Task 1: `since` OOS filter on the ledger matcher

**Files:** Modify `src/sibyl/monitoring/scoreboard_pairs.py`; Test `tests/unit/monitoring/test_scoreboard_pairs_ledger.py`.

**Interface:** add `since: datetime | None = None` to `crypto_paired_comparison_ledger`. When given, the SQL adds `AND predicted_at >= %s AND settled_at >= %s` to BOTH the outer WHERE and the event-ticker subquery (a partition must be OOS-complete on both legs). `window_days` stays as an additional/independent bound (the effective floor is the stricter of `now - window_days` and `since`). Bind `since` params positionally alongside the existing `cutoff`.

- [ ] **Step 1 — failing tests.** (a) `since` filters rows whose `predicted_at < since` even if `settled_at >= since` (the critical OOS case: a pre-registration incumbent forecast that settled post-registration must be dropped); (b) `since` filters rows whose `settled_at < since`; (c) `since=None` → identical result to today (regression); (d) a paired event survives only when BOTH identities' rows for it are OOS on both legs. Use the existing fake-db row helper (extend it with `predicted_at`/`settled_at` if absent).
- [ ] **Step 2 — RED** (`env -u VIRTUAL_ENV uv run --no-sync pytest tests/unit/monitoring/test_scoreboard_pairs_ledger.py -q`).
- [ ] **Step 3 — implement.** Thread `since` into `_CRYPTO_LEDGER_PAIR_SELECT` (build the extra predicates as a conditional SQL fragment + params, applied to both the outer query and the subquery). Keep the query parameterized (`%s`), never string-interpolated. Update the docstring's OOS paragraph.
- [ ] **Step 4 — GREEN. Step 5 — ruff + commit** `feat(pairs): since= OOS filter on the ledger matcher (predicted_at AND settled_at)`.

### Task 2: crypto live-gate metric → `rps` (new pre-regs freeze rps)

**Files:** Modify `src/sibyl/monitoring/scoreboard_pairs.py` (a new `CRYPTO_LIVE_METRIC_KIND` OR flip the `_METRIC_KIND` map — see decision below); `src/sibyl/autopilot/live_confirmation.py`. Test: extend `tests/unit/autopilot/test_live_confirmation.py`.

**Decision (grounded):** `_METRIC_KIND` is the LIVE-gate metric map (its own docstring says "the metric the live gate compares"). Crypto's live metric is now RPS. Change `_METRIC_KIND["crypto"]` from `CRYPTO_METRIC_KIND` ("brier") to `CRYPTO_LEDGER_METRIC_KIND` ("rps"). This makes `pre_register_trial`'s default freeze `rps` for NEW crypto trials (both callers rely on the default) and `metric_kind_for_domain("crypto")` return `rps`. `CRYPTO_METRIC_KIND` ("brier") stays as-is for the STAGE-1 entry gate + the old `_crypto_paired_comparison` (validator-outcomes) which are untouched.

- [ ] **Step 1 — failing test:** `metric_kind_for_domain("crypto") == "rps"`; a freshly `pre_register_trial`'d crypto trial (fake db capturing the INSERT params) freezes `metric_kind="rps"`.
- [ ] **Step 2 — RED. Step 3 — implement** the one-line map change. **Step 4 — GREEN.**
- [ ] **Step 5 — test-fallout sweep:** run `env -u VIRTUAL_ENV uv run --no-sync pytest tests/unit/autopilot/test_live_confirmation.py tests/unit/monitoring/ tests/unit/research/ -q` and fix any test that hard-coded crypto's LIVE metric as "brier" (distinguish: stage-1 entry / validator-outcomes tests legitimately keep "brier"; only the live-gate/pre-reg metric flips). Report exactly which tests changed and why. **Commit** `feat(gate): crypto live-gate metric is rps (new pre-regs freeze rps; entry-gate Brier untouched)`.

### Task 3: route crypto live_confirmation to the ledger matcher (frozen-metric + None-guard)

**Files:** Modify `src/sibyl/autopilot/live_confirmation.py`. Test: `tests/unit/autopilot/test_live_confirmation.py`.

**Interface / behavior:** in `live_confirmation`, after the `registered_at` + `LIVE_GATE_DOMAINS` guards, branch by domain:
- **crypto** → call `crypto_paired_comparison_ledger(db, challenger=(challenger_id, challenger_version), incumbent=(prereg.incumbent_id, prereg.incumbent_version), window_days=<generous, e.g. gate_cfg-derived or 365>, since=<parse prereg.registered_at to datetime>, min_n=gate_cfg.min_n, config=gate_cfg.paired_config())`.
  - **Frozen-metric guard (BEFORE the call):** if `prereg.metric_kind != CRYPTO_LEDGER_METRIC_KIND` → return `_insufficient(... verdict=INSUFFICIENT, reason="INSUFFICIENT: crypto pre-registration frozen with metric_kind={prereg.metric_kind!r} ≠ 'rps' — unconfirmable via the ledger source; re-register or cancel this stale trial", pre_registered=True)`. (This is the in-flight-Brier case; NEVER mutate the pre-reg.)
  - **None-guard (AFTER the call, before decide):** if `pc is None` → `logger.warning("crypto live-gate: ledger matcher returned None — INSUFFICIENT (no paired OOS rows). challenger=%s v%s incumbent=%s v%s since=%s window_days=%d", ...)` then return `_insufficient(... verdict=INSUFFICIENT, reason="INSUFFICIENT: no paired ledger rows in the OOS window", pre_registered=True)`. NON-TERMINAL (re-evaluated next sweep). Do NOT touch `decide_live_confirmation`.
- **equities** → the existing `paired_comparison(...)` path, unchanged.
Keep the existing data-quality-halt taint check applied to the resulting `pc` for BOTH branches.

- [ ] **Step 1 — failing tests** (fake db + monkeypatched matcher): (a) crypto with an `rps` pre-reg + a matcher returning a superior `PairedComparison` (lower challenger RPS) → PASS-direction verdict (LOCKS the sign convention end-to-end); (b) matcher returns `None` → INSUFFICIENT, reason mentions "no paired ledger rows", no exception, WARNING logged; (c) crypto pre-reg frozen with `metric_kind="brier"` → INSUFFICIENT with the "unconfirmable via the ledger source" reason, matcher NEVER called (assert the monkeypatched matcher got 0 calls); (d) the ledger matcher is called with `since` == the prereg's registered_at (assert captured kwargs); (e) equities path still routes to `paired_comparison` unchanged (regression).
- [ ] **Step 2 — RED. Step 3 — implement** (parse `registered_at` str→datetime with the repo's existing helper — grep `fromisoformat`/`parse` usage in this module; fail-closed INSUFFICIENT if unparseable). **Step 4 — GREEN.**
- [ ] **Step 5 — full live_confirmation suite** green; ruff; **commit** `feat(gate): crypto live_confirmation confirms on the ledger matcher (OOS since, frozen-metric guard, None→INSUFFICIENT)`.

### Task 4: ship — CI, PR, panel, merge, gmk activation + live verify

- [ ] **Step 1** `just pre-push` (full mirror; OCaml env was healed 2026-07-04 so it should be fully green).
- [ ] **Step 2** push; `gh pr create` (body-file) — panel Option: REPLACE + OOS + frozen-metric-immutability + None-loud; note the deferred follow-ups (sweep dead-letter, _seen cap, loader-warn ratelimit, market-relative-skill).
- [ ] **Step 3 (STANDING GATE)** `mcp__expert-panel__panel_review` on the diff — focus: OOS SQL correctness (both predicates in both query levels; injection), the frozen-metric guard can't be bypassed, None fail-closed placement, sign-convention end-to-end, no equities regression. Fix CONFIRMED; reject FPs with file:line in a PR comment.
- [ ] **Step 4** CI green → `just safe-merge <pr>`.
- [ ] **Step 5 (gmk activation)** `git pull`; restart nothing (this is autopilot/gate code, exercised by the promotion cron, not the paper daemon — but confirm the promotion loop unit picks up the new code: `systemctl --user list-timers | grep -iE "autopilot|promote|retrain"` and restart the relevant timer's service if it's a long-lived daemon). **Pre-register the live shadow trial** so the gate has something to confirm: `pre_register_trial(db, model_id="crypto_20260704_1900", model_version=0, domain="crypto", incumbent_id="crypto_v16b", incumbent_version=0, config=<crypto live gate config>)` (via a one-shot python invocation on gmk — this freezes an `rps` pre-reg now that Task 2 changed the default). Idempotent.
- [ ] **Step 6 (live verify, hard state)** run `live_confirmation(db, domain="crypto", challenger_id="crypto_20260704_1900", challenger_version=0)` on gmk and confirm it returns a real `LiveConfirmation` (INSUFFICIENT while data is thin — expected — NOT a crash, NOT NO_PRE_REGISTRATION, NOT DEFERRED_DOMAIN). Check the WARNING log distinguishes thin-data from broken-wiring. Query the OOS window: rows for both identities with `predicted_at >= registered_at`. Update the SDD ledger + session tasks.

## Out of Scope (recorded follow-ups)

- Sweep dead-letter / window-pinning telemetry parity (from #1202 reviews). Crypto `_seen` cap. Loader-failure warning rate-limit. Market-relative rps_skill for shadow rows. The autopilot flow that AUTO-creates the pre-reg for a promoted shadow (today it's operator-pre-registered in Task 4 Step 5; auto-registration on shadow promotion is a separate wiring).

## Self-Review Notes

- Coverage: matcher `since` (T1), metric coherence (T2), the three gate branches — sign/None/frozen-metric (T3), end-to-end gmk (T4). The panel's 4 decisions each map to a task.
- Type consistency: `since: datetime` threaded T1→T3; `CRYPTO_LEDGER_METRIC_KIND="rps"` shared T2/T3; `(model_id, model_version)` tuple keying throughout.
- The one genuine judgment the plan pins: `_METRIC_KIND["crypto"]` flip is the LIVE metric (entry-gate Brier via `CRYPTO_METRIC_KIND` is a separate constant, untouched) — verified binary_gate doesn't read it.
