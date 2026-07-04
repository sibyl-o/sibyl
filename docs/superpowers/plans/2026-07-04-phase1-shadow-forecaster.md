# Phase 1: In-Process Shadow Forecaster (crypto) — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Close the promotion→order-path transmission for crypto: the `shadow_production` model predicts **in-process** alongside production on the *same tick and same context* (record-only, no orders), its forecasts flow through the alpha ledger → settle sweep → per-`(model,version)` RPS series, and a ledger-backed paired comparison accrues — un-starving the mandatory live-gate's paired-comparison requirement.

**Architecture (panel-unanimous Option B, 2026-07-04 consult):** A `ShadowForecaster` sidecar owned by `LiveTrader`, injected into the strategy. At the prediction seam (`DirectionalStrategy._get_prediction`, after the production `predict_full`), the forecaster runs the shadow model on the **identical `context` dict** (never re-calling `get_prediction_context` — it mutates EWMA state), mints provenance with the **explicit shadow identity**, and records to the ledger. Model discovery/reload: per-poll-cycle `get_shadow_production("crypto")` SELECT at top-of-cycle (NO pg_notify/LISTEN — a LISTEN connection is silently-dying surface). Absence is LOUD (hourly WARNING + counter), never a silent skip. The settle sweep generalizes to all crypto identities so shadow rows can't strand. **Deferred indefinitely:** the `@shadow` sentinel / separate shadow trading service — triggered only if a PnL-based crypto gate is ever specified (ADR-023 records the pivot from the spec's original sketch).

**Tech Stack:** Python 3.13, pytest, existing `AlphaEventLedger`/`ModelRegistry`/scoreboard machinery. No new services, no new timers, no migrations.

## Global Constraints

- **The shadow path must never block, throw into, or delay the production cycle.** Every forecaster entry point is fail-soft (`except Exception → warning + counter`); it never holds the order path.
- **Explicit identity, never inferred:** shadow rows are minted via `mint_signal_provenance(signal, model_id=<shadow>, model_version=<shadow>, model_dir=<shadow>)` and recorded via a DIRECT `AlphaEventLedger.record_prediction` call. **NEVER route shadow signals through `LiveTrader._record_alpha_prediction`** — it resolves identity from `tournament_model_id`/`production_model_id` (live_trader.py:4637-4643) and would mis-attribute to production.
- The shadow `model_id` **must already exist in `model_registry`** (FK, migration 039) — guaranteed by construction since the forecaster only loads what `get_shadow_production()` returns.
- **Separate dedup state:** the forecaster keeps its OWN per-process seen-set (contract_id-keyed). Sharing `LiveTrader._forecast_seen` would let production's record-once block the shadow row for the same contract (and vice versa). The DB natural key `(model_id, model_version, contract_id, predicted_at)` + `ON CONFLICT DO NOTHING` backstops restarts.
- **Reload only at top-of-cycle** (`maybe_reload()` from `_poll_cycle`), never mid-contract-loop. Model load ≈ seconds — acceptable at a 30–60s poll boundary.
- **No shadow registered → idle + loud:** WARNING at most once per hour, `cycles_without_shadow` counter incremented every cycle; production trading entirely unaffected.
- Two `CryptoPredictionModel` instances coexist safely (verified: no hazardous module globals; `implied_density._surface_cache` sharing is benign and desirable). The model object carries NO identity — identity lives on the forecaster, sourced from the `ModelEntry`.
- Ruff check+format clean per task; `env -u VIRTUAL_ENV uv sync --all-extras` once, then `uv run --no-sync` for ALL test runs (the venv-leak recipe — a sibling worktree burned us on this yesterday).
- **Before ANY merge:** `just pre-push` green → PR → `mcp__expert-panel__panel_review` on the diff → address CONFIRMED findings (reject false positives with file:line evidence) → `just safe-merge`.
- Build in this worktree; at ship time cherry-pick onto a fresh branch off `origin/main` (this branch's pre-squash history would pollute a PR — same maneuver as #1201).

**Verified interfaces consumed (grounded 2026-07-04 — do not re-derive):**
- Seam: `DirectionalStrategy._get_prediction` (`src/sibyl/trading/directional.py:1658`); production call at `:1691` `result = model.predict_full(contract_id, metadata, **context)`; `context` (built once at `:1690`) is the reuse point. Mirror seam: `HybridStrategy._get_prediction` (`src/sibyl/trading/hybrid.py:290`). The crypto paper book runs `[strategy.directional]`.
- `CryptoPredictionModel(model_dir: str = "", *, interval: str = "1d", ...)` (`domains/crypto/model.py:302`), then `.load()`. `predict_full(contract_id, metadata, **context) -> dict`.
- `mint_signal_provenance(signal, *, model_id, model_version, model_dir=None, regime_id=None, challenger_name=None) -> str` (`learning/alpha_event_ledger.py:191`).
- `AlphaEventLedger.record_prediction(signal, *, market_price_cents=None, ..., is_backtest=False) -> str | None` (`alpha_event_ledger.py:520`); reads identity off `signal.metadata`; missing identity → dropped+counted, never fabricated.
- `mark_settled` joins on `prediction_id` (fallback natural key), never re-reads the registry at settle time (`alpha_event_ledger.py:786-818`) — attribution is swap-safe. ✔ panel audit (a).
- Scoreboard scalar series keys on `(model_id, model_version, domain)` (`scoreboard.py:1926-1937`). ✔ panel audit (b).
- Settle gap: `_settle_crypto_brackets` (`live_trader.py:4023`) queries ONLY `open_forecast_contracts(configured_model_id, version, "crypto")` (`:4049-4058`); the domain-wide `open_forecast_rows_for_domain(domain, *, limit=...)` (`alpha_event_ledger.py:383`) already exists and is used by the generic sweep (`live_trader.py:3843`).
- Pairing gap: `scoreboard_pairs._crypto_paired_comparison` (`scoreboard_pairs.py:451-639`) reads `validator_outcomes.jsonl` keyed `model_id`-only — NOT the ledger. Phase 1 adds a ledger-backed matcher; wiring it into `live_confirmation` is a **separate follow-up PR** (kept out of this one deliberately).
- Config precedent (3-hop, #1191 pattern): dataclass in `config/schema.py` (cf. `MarketBandFilterConfig` :804) → explicit build in `cli/factory.py:3240-3296` → flat fields on `LiveTraderConfig` (`live_trader.py:430-445`).
- Idempotency: insert `ON CONFLICT ON CONSTRAINT alpha_event_ledger_natural_key DO NOTHING` (`alpha_event_ledger.py:652`).

**Two bounded verify-and-adapt notes (pin the contract, adapt only the named detail):**
1. `Signal` construction for a record-only shadow signal: extract the exact dataclass fields with `rg -n "class Signal" -A 30 src/sibyl/markets/base.py src/sibyl/trading/*.py` and mirror how the crypto pre-gate WATCH/HOLD record-only signals are built (`rg -n "_is_pre_gate_record_signal" -B 5 -A 30 src/sibyl/execution/live_trader.py`). The forecaster's contract — `observe()` records one row per (shadow model, contract) with `forecast_prob`/side/edge in metadata — must not change.
2. `predict_full`'s probability key: extract from `rg -n "def predict_full" -A 60 src/sibyl/domains/crypto/model.py` and from how `DirectionalStrategy._get_prediction` consumes the dict (`directional.py:1691-1740`). Use the same key production uses (#1189 made `forecast_prob` coherence explicit); the tests pin whatever key is real.

---

### Task 1: `ShadowForecaster` core — identity, fail-soft observe, explicit mint+record

**Files:**
- Create: `src/sibyl/execution/shadow_forecaster.py`
- Test: `tests/unit/execution/test_shadow_forecaster.py`

**Interfaces:**
- Produces: `ShadowForecaster(ledger, registry_fetch, model_loader, *, domain="crypto", clock=None)` where `registry_fetch: Callable[[], ModelEntry | None]` (production wires `lambda: ModelRegistry().get_shadow_production("crypto")`) and `model_loader: Callable[[str], Any]` (production wires a `CryptoPredictionModel(model_dir=...).load()` factory) — both injected so tests never touch PG/disk.
- Methods: `maybe_reload() -> None` (Task 2); `observe(contract_id: str, metadata: Any, context: dict, *, market_price_cents: int | None) -> None` — runs shadow predict on the SAME context, builds a record-only Signal, mints provenance with the shadow's `(model_id, version, path)`, calls `ledger.record_prediction`; own `_seen: set[str]` dedup; EVERY exception → `logger.warning` + `self.errors += 1`, never raises.
- Counters (read by logs/portal later): `recorded`, `errors`, `cycles_without_shadow`, `reloads`.
- State: `self._entry: ModelEntry | None`, `self._model: Any | None` — `observe()` is a no-op (not an error) when no model is loaded.

- [ ] **Step 1: Write the failing tests** — fakes only: a fake ledger capturing `record_prediction` calls (returning "pid-1"), a fake model whose `predict_full` returns the real probability-key shape (pinned per verify-note 2), a fake `ModelEntry` (`model_id="crypto_v14_shadow"`, `version=3`, `path="/models/x"`). Tests: (a) `observe` records exactly one row with `signal.metadata["model_id"] == "crypto_v14_shadow"` and `model_version == 3` (assert via the minted metadata — this is THE mis-attribution regression test); (b) second `observe` same contract → no second record (own seen-set); (c) production contract in a fake `LiveTrader._forecast_seen`-style set does NOT block the shadow (no shared state — construct forecaster, record, assert independent); (d) `predict_full` raising → no record, `errors == 1`, **no exception propagates**; (e) `observe` with no model loaded → no record, no error (idle).
- [ ] **Step 2: Run** `env -u VIRTUAL_ENV uv run --no-sync pytest tests/unit/execution/test_shadow_forecaster.py -q` — Expected: FAIL (module missing).
- [ ] **Step 3: Implement.** Key mechanics: `observe()` calls `self._model.predict_full(contract_id, metadata, **context)`; builds the record-only Signal (verify-note 1 shape) carrying the shadow forecast prob/side/edge; `mint_signal_provenance(sig, model_id=self._entry.model_id, model_version=self._entry.version, model_dir=self._entry.path)`; `pid = self._ledger.record_prediction(sig, market_price_cents=market_price_cents)`; add to `_seen` ONLY when `pid` is not None (mirrors live_trader.py:4697 discipline). Module docstring states the panel design (Option B, never-blocks, explicit identity, no NOTIFY).
- [ ] **Step 4: Run to green.** **Step 5: Ruff clean + commit** `feat(shadow): ShadowForecaster — same-tick record-only shadow predictions with explicit identity`.

### Task 2: Reload + loud-absence semantics

**Files:** Modify: `src/sibyl/execution/shadow_forecaster.py`; Test: append to its test file.

- [ ] **Steps (TDD):** `maybe_reload()`: call `registry_fetch()`; None → `self._entry = self._model = None`, `cycles_without_shadow += 1`, WARNING at most once per 3600s (injected `clock` for tests): `"shadow forecaster: no shadow_production model for crypto — paired-gate data NOT accruing (cycle N)"`. Entry present and `(model_id, version)` unchanged → no-op. Changed → `model_loader(entry.path)`; load failure → keep OLD model + identity, WARNING + `errors += 1` (a bad artifact must not take out a working shadow). Success → swap model + entry, `reloads += 1`, INFO log, **clear `_seen`** (new identity ⇒ new natural key — re-records are legitimate rows for the new model). Tests: absence counter + rate-limited warning; identity-change reload; load-failure keeps old; seen-set cleared on swap; unchanged → no loader call. Commit `feat(shadow): per-cycle registry reload with loud absence`.

### Task 3: Config 3-hop + seam wiring (LiveTrader + both strategies)

**Files:**
- Modify: `src/sibyl/config/schema.py` (add `ShadowPredictorConfig`: `enabled: bool = False`, `domains: list[str] = ["crypto"]`; nest on `TraderConfig` as `shadow_predictor`)
- Modify: `src/sibyl/cli/factory.py` (build block alongside `_mbf`/`_qq` at :3240-3296 → flat `LiveTraderConfig` fields `shadow_predictor_enabled` / `shadow_predictor_domains`; construct the forecaster when enabled — ledger from the existing alpha-ledger wiring, `registry_fetch`/`model_loader` lambdas — and attach via `trader.set_shadow_forecaster(...)`)
- Modify: `src/sibyl/execution/live_trader.py` (`set_shadow_forecaster`; call `forecaster.maybe_reload()` at the TOP of `_poll_cycle`, wrapped fail-soft; pass the forecaster to the active strategy via `strategy.set_shadow_forecaster(...)` if the strategy exposes it)
- Modify: `src/sibyl/trading/directional.py` (`set_shadow_forecaster`; in `_get_prediction`, immediately after `:1691`'s production `predict_full`, when the contract's domain is in the enabled domains: `self._shadow_forecaster.observe(contract_id, metadata, context, market_price_cents=<same source the production record path uses — extract per verify-note 1>)` — fail-soft is INSIDE observe, no try/except needed at the seam beyond a None-check)
- Modify: `src/sibyl/trading/hybrid.py` (same hook in ITS `_get_prediction` at `:290` — the mirror seam)
- Test: `tests/unit/trading/test_shadow_seam.py` + config-schema test additions per existing schema-test conventions

- [ ] **Step 0 (HARD PREREQUISITE — T1-review finding): bracket-geometry forwarding.** Shadow rows with NULL `floor_strike/cap_strike/strike_type` produce **silently-wrong RPS** — `_bracket_sort_key` (`scoreboard.py:582-596`) defaults missing floors to −inf so the bracket sort degrades to arbitrary order (wrong RPS, not a dropped row). Extend `ShadowForecaster.observe()` with optional `event_ticker/strike_type/floor_strike/cap_strike/horizon_bucket` kwargs forwarded to `record_prediction`; at the seam, derive them EXACTLY as production does — mirror/reuse `_crypto_scalar_bracket_fields` + `_crypto_horizon_bucket` (`live_trader.py:4664-4675`; extract their source with rg and, if they only need `metadata`, lift them to module-level functions both callers share rather than duplicating). TDD: a geometry-forwarding test asserting the ledger fake receives non-None floor/cap/strike_type for a bracket contract.
- [ ] **Steps (TDD):** (a) schema: TOML `[trader.shadow_predictor] enabled=true` round-trips to the flat fields (mirror an existing MarketBandFilter schema test); (b) seam: a `DirectionalStrategy` with a fake forecaster + fake model/registry — one `on_market_data` cycle calls `observe` EXACTLY once with the SAME `context` object identity (`assert captured_context is context` — the no-recompute guarantee); (c) forecaster absent (None) → cycle unaffected; (d) `observe` raising (defensive double-cover) → signal still produced. **Do not re-call `plugin.get_prediction_context` anywhere in the shadow path** (EWMA mutation — plugin.py:99-115). Dead-config trap: every TOML knob must reach a consumed `LiveTraderConfig` field. Commit `feat(shadow): config knobs + seam wiring in directional/hybrid + per-cycle reload`.

### Task 4: Settle-sweep generalization (`_settle_crypto_brackets`)

**Files:** Modify: `src/sibyl/execution/live_trader.py` (`_settle_crypto_brackets`, :4023-4180); Test: extend the existing crypto-settle tests (find via `rg -ln "_settle_crypto_brackets" tests/`).

- [ ] **Steps (TDD):** Replace the single-identity `open_forecast_contracts(model_id, version, "crypto")` fetch with the domain-wide `open_forecast_rows_for_domain("crypto", limit=<existing limit>)`, grouping rows per `(model_id, model_version)` and running the EXISTING per-contract Kalshi resolution + `mark_settled_forecasts(contract_id=..., model_id=..., model_version=..., ...)` per identity group — the Kalshi outcome for a contract is identity-independent, so resolve each contract ONCE and fan the settlement out to every identity holding an open row on it (do not re-hit the Kalshi API per identity). This also heals HISTORICAL stranding (a demoted shadow's old rows settle too). Tests: two identities open rows on the same contract → both settled from one resolution, correct per-identity attribution; production-only behavior unchanged (regression: existing tests stay green). Commit `fix(settle): crypto bracket sweep settles ALL ledger identities, not just the configured one`.

### Task 5: Ledger-backed paired comparison (data + function; gate wiring = follow-up PR)

**Files:** Modify: `src/sibyl/monitoring/scoreboard_pairs.py` (new `crypto_paired_comparison_ledger(db, *, challenger: tuple[str, int], incumbent: tuple[str, int], window_days: int) -> <same result shape paired_comparison returns>`); Test: `tests/unit/monitoring/test_scoreboard_pairs_ledger.py`.

- [ ] **Steps (TDD):** Pair on settled `alpha_event_ledger` rows: join challenger and incumbent rows by `(contract_id)` where both are settled within the window, keyed **`(model_id, model_version)`** (the panel's grouping demand — the JSONL path's model_id-only pairing is the documented deficiency this fixes). Compute per-event RPS for each side over the paired set only; return the same result shape `paired_comparison` produces (extract with `rg -n "def paired_comparison" -A 40 src/sibyl/monitoring/scoreboard_pairs.py` — pin the shape, adapt only construction), with `source="alpha_ledger"` provenance. Reuse `scoreboard_metrics`' RPS helpers rather than re-deriving (`rg -n "def.*rps" src/sibyl/monitoring/scoreboard_metrics.py`). Include the self-comparison guard (#1185 precedent: identical `(model_id, version)` → refuse). Tests with a fake db returning canned paired rows: correct pairing (unpaired rows excluded), RPS delta sign, self-comparison refusal, empty-window → None-not-zero. **Explicitly out of scope (next PR): making `live_confirmation` consume this matcher.** Commit `feat(pairs): ledger-backed crypto paired comparison keyed (model_id, model_version)`.

### Task 6: Ship — full mirror, fresh branch, PR, panel gate, merge, gmk activation + live verify

- [ ] **Step 1:** `just pre-push` (full mirror; OCaml shard may be red LOCALLY from brew drift — Python gates must be fully green; CI arbitrates OCaml).
- [ ] **Step 2:** Cherry-pick the Phase-1 commits onto `claude/shadow-forecaster-<date>` off fresh `origin/main` (the #1201 maneuver); push; `gh pr create` from that worktree with a body-file (backticks rule) covering: panel Option-B verdict, the three grounding corrections (mis-attribution guard, settle stranding, JSONL pairing), never-blocks contract, deferred @shadow sentinel.
- [ ] **Step 3 (STANDING GATE):** `mcp__expert-panel__panel_review` on the full diff — focus: production-cycle safety (can the shadow path EVER block/throw/slow the order loop), attribution (any path where a shadow row gets production identity or vice versa), settle-sweep regression risk, pairing statistics. Fix CONFIRMED findings; reject false positives with file:line evidence in a PR comment; re-run focused tests.
- [ ] **Step 4:** CI green → `just safe-merge <pr>`.
- [ ] **Step 5 (gmk activation):** `git pull`; enable `[trader.shadow_predictor] enabled=true` in the crypto paper config on gmk (`/etc/sibyl/paper_crypto.toml` — check the ExecStart's actual config path first); restart `sibyl-paper-crypto.service` (persistent daemon, stale-code gotcha). Check whether a crypto `shadow_production` row exists (`sibyl model list --domain crypto` or the models CLI equivalent — discover exact subcommand on gmk); if none, promote a real candidate (e.g. the v14/v11 dirs referenced by research configs) to `shadow_production` via the models CLI (paper-autonomous per ADR-005 — shadow promotion needs no operator sign-off).
- [ ] **Step 6 (live verify, hard state):** within 2 poll cycles: journal shows the forecaster reload INFO; PG: `SELECT model_id, model_version, count(*) FROM alpha_event_ledger WHERE domain='crypto' AND predicted_at > now() - interval '1 hour' GROUP BY 1,2` shows BOTH identities with comparable row counts (perfect pairing = near-equal counts); after the next settle poller pass: shadow rows gain `settled_at`; `model_performance_series` gains rows for the shadow identity. Absence-path check: temporarily nothing registered → hourly WARNING visible. Update the SDD ledger + session tasks.

## Out of Scope (explicit)

- Wiring `crypto_paired_comparison_ledger` into `live_confirmation`'s mandatory gate — **next PR** (small, but gate changes deserve their own review).
- The `@shadow` factory sentinel / separate shadow trading service — deferred indefinitely (panel: category error for a forecast-skill gate).
- Portal surfacing of forecaster counters — follow-up with the Phase-5 measurement-health ratchet (which should alert on `cycles_without_shadow` and on shadow-vs-production row-count divergence).
- Non-crypto domains (weather/economics record-only shadows) — after crypto proves the lap.

## Self-Review Notes

- Spec coverage: transmission-closing re-scoped from the spec's @shadow-sentinel sketch to panel-unanimous Option B; recorded for ADR-023. All three grounding corrections have dedicated tasks (T1 identity, T4 stranding, T5 pairing).
- Type consistency: `ShadowForecaster` surface (`maybe_reload`/`observe`/counters) identical across T1–T3; `(model_id, model_version)` tuple keying identical across T4–T5.
- Placeholders: two bounded verify-and-adapt notes (Signal ctor, predict_full prob key) pin their contracts and name exact extraction commands — same discipline that worked in Phase 0 (RoundResult, SibylDatabase).
