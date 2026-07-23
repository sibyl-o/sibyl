# Flywheel Actuation Close: `@paper_active` wire + crypto LLM training consumer

**Date:** 2026-07-23 · **Origin:** 4-leg flywheel coupling audit (post-WS2-B) + live gmk state read · **Operator directive:** "do both 1 and 2, make sure you can read DB, proceed until verification complete, panel-check when done."

## Audit facts driving this (all source/live-verified)

- `paper_active` (WS1, mig 055) has **zero rows ever** and **zero readers on any trader path**: paper configs resolve `@production` → `get_production()` (excludes it); `get_paper_active`'s only caller is the promotion state machine itself (`retrain_loop.py:1583`). WS1 moved the `shadow_production` dead seam down one tier instead of closing it.
- The stalled domains (crypto/equities: 1 `shadow_production` each; `auto_promotion` frozen since 2026-06-04) don't even use `@production` — `paper_crypto.toml`/`paper_equities.toml` are hardcode-pinned, and the crypto factory site (factory.py:578) passes `model_dir` raw into `configure()` with **no resolver at all**.
- WS2-A's `llm_signal_snapshots.jsonl` (3,336 rows; 772 differentiated `paper-crypto`) is **write-only exhaust**: zero non-self consumers; v16b's frozen feature list excludes `llm_*`. Accrual span is only ~1.4 days — a challenger trained now would see ~all-NaN history (the #1363 skew trap).
- #1442 (news quota tripwire) left an open item: "exclude limited-window rows from training join" — no per-row marker exists yet.

## Task A — wire `@paper_active` into paper actuation

1. `factory._REGISTRY_MODEL_DIR_SENTINELS` += `"@paper_active"`; `_resolve_model_dir` branches on it → `get_paper_active(domain) or get_production(domain)` (the exact fallback the registry docstring at `registry.py:293-296` prescribes but nothing calls), loud log of which tier won, ValueError if neither.
2. Crypto factory site routes through `_resolve_model_dir` (behavior-preserving for plain paths — non-sentinels pass through unchanged).
3. **Identity follows the served model** (measurement-correctness): `_resolve_production_model_id` becomes sentinel-aware (`@paper_active` → resolved entry's id), and when a domain follows a registry sentinel the resolved id **overrides** a stale `[tournament].model_id` TOML hardcode (warn on mismatch). Behavior-preserving today (registry production crypto id == `crypto_v16b` == the hardcode); correct on the day paper_active activates.
4. `configs/paper_crypto.toml` `model_dir` → `"@paper_active"`. **Equities stays pinned** — honors the recorded #1050 live-safety decision; flipping it is an explicit operator call, documented not assumed.
5. Wiring guard: source-scan regression test asserting every promotable registry status has ≥1 reader outside the registry+promotion machinery (would have caught both dead seams), plus functional resolver tests (tier present → its path; tier empty → production fallback; neither → loud error).

## Task B — crypto LLM-signal training consumer

1. Snapshot schema v2→v3 (additive): `news_rate_limited` bool threaded from the fetch layer's Type-99 detection — closes #1442's open item at write time.
2. `llm_signals/training_join.py`: v1/v2/v3-tolerant JSONL loader; `writer_id` allowlist (`paper-crypto`); drops rate-limited rows (v3) and pre-key degenerate rows (v1/v2 heuristic: `llm_backed` false); `LlmSignalLookup` backward as-of (`refreshed_at <= ts < next`, per-asset) matching the snapshot-log's documented join contract; `accrual_status()` maturity gate — pre-registered thresholds `MIN_SPAN_DAYS=28`, `MIN_DIFFERENTIATED_ROWS=3000` (env-overridable `SIBYL_LLM_JOIN_*`), declared BEFORE the data exists (prereg discipline).
3. Train==serve parity seam: `generate_samples(..., llm_signal_lookup=None)` injects `context["llm_signals"]` per row — the SAME extractor path (`_llm_signal_features`) the serve side uses. No parallel feature implementation.
4. `scripts/seed_crypto_llm_challenger.py`: idempotent; registers the `ChallengerSpec` (v17-cohort `model_id_filter` pattern — dormant until an artifact registers under `crypto_v16b_llm`); prints accrual status; exit 0 NOT_READY / exit 2 READY (train wiring is the fast-follow when data matures — it cannot execute for ~4 weeks regardless).
5. `deploy/systemd-user/sibyl-crypto-llm-challenger.{service,timer}`: weekly `--check`.

## Non-goals

- Flipping `paper_equities.toml` (operator decision; recorded pin precedent).
- Making `live_confirmation` reach power faster (data, not code).
- Training the challenger now (would encode the #1363 skew; maturity gate exists precisely to prevent it).

## Verification

Unit suites + `just pre-push`; PR; **expert-panel review of the diff** (operator-mandated); merge; gmk deploy; live-verify: paper-crypto restart logs the resolver falling back `paper_active→production (crypto_v16b)`; seed script registers the spec and reports NOT_READY with real accrual numbers; timer installed and scheduled.
