# Crypto P1b — Full-Ladder Partition Recording (Design)

**Date:** 2026-07-14
**Status:** Design approved pending user review → implementation plan
**Author:** brainstorming skill (5-agent understand workflow + 6-leg external panel + live go/no-go verification)

## Goal

Make the crypto scalar-bracket RPS measurement gate scoreable by recording the **complete** per-event partition (all ~188 brackets) instead of only the ~8 traded near-money brackets — so the recorded partition telescopes to Σp≈1 and clears the ε=0.01 coherence firewall — **without** changing the live paper book, the scorer, or the settlement contract, and **without** fabricating any forecast the model never emitted (ADR-021 honest-or-empty).

## Background

- **P1a (#1346)** made `CryptoPredictionModel.predict_full` emit a coherent partition: the model's own P(spot>boundary) at every ladder boundary, isotonic-regularized (PAVA) via `event_ladder.band_probabilities`, telescopes to Σ≈1 over the **full** ladder. The result is memoized per `(event, spot, vol, tte)` in `self._ladder_cache` (LRU 512) and already holds P(YES) for **all** ~188 brackets, not just the queried contract.
- **#1348** registers **all** open events' full ladders into `bracket_scan._SCANNED_MARKETS` (the scoring cache), decoupled from the capped soonest ladder that gets traded.
- **The residual gap (P1b):** the daemon records a ledger row only for the traded contract set `contract_ids[:max_contracts_per_cycle]` (~8 near-money brackets). An up-to-188-bracket event therefore records a partition summing to Σp<1 (e.g. 0.87 or 0.34); `scoreboard_metrics.partition_sum_coherent` (PARTITION_SUM_TOL=0.01, #1339) DROPS it. Only ~11/720 settled partitions currently pass. The RPS gate is starved.

Crypto paper runs `SIBYL_TRADE_APPROVAL_MODE=observe` ($0 live capital). The Aug-19 decision protocol §§1-8 are FROZEN; coverage/plumbing changes go in an append-only, forward-only §9 amendment.

## Go/No-Go verification — PASSED (2026-07-14, live gmk data)

The single existential risk (flagged by both the internal review and all 6 panel legs): *are all ~188 brackets exchange-listed markets that finalize?* Verified against 8 settled events via the public Kalshi endpoint the settlement resolver uses:

| Event | Brackets | All finalized | Exactly-1-YES | →None |
|---|---|---|---|---|
| KXBTC-26JUL1318/1319/1320/1220/1221/1223 | 188 each | ✅ | ✅ | 0 (list endpoint) |
| KXETH-26JUL1219/1221 | 75 each | ✅ | ✅ | 0 (list endpoint) |

- Every bracket is Kalshi-listed; **every never-traded, zero-volume, far-OTM bracket still finalizes to a definitive yes/no** — Kalshi resolves the whole partition regardless of open interest.
- Exactly one YES per event (clean mutually-exclusive resolution).
- **Caveat (load-bearing):** the *real* resolver does 188 sequential per-market GETs; a fresh burst returned 4 transient `None` (rate-limit), which would trip the `any(None)` gate. A throttled retry (0.15s) cleared all 4. → **resolver retry/backoff is a hard prerequisite** (companion change #1), and a transient None only *delays* an event to a later sweep (never partial-settles, since `any(None)` is checked before `mark_settled`).

**Verdict: GO.** P1b is feasible as designed.

## Design

### Recording — end-of-cycle record-only pass, in the trading process

A fail-soft pass at the **tail of `_poll_cycle`** (after the traded-contract loop, mirroring the `shadow_forecaster.maybe_reload` hook placement). For each event **scored this cycle**:

1. Read the already-computed coherent partition from the production model's warm `_ladder_cache` via a small new accessor `latest_partition(event_ticker) -> {ticker: P(YES)} | None` (returns the freshest cached `probs` dict for the event). **Zero extra model inferences** — the first traded leg this cycle already warmed the memo.
2. For every bracket `(ticker, p_yes)` in the partition, synthesize a `quantity=0` crypto `Signal(contract_id=ticker, side=YES, domain='crypto', created_at=cycle_snapshot_ts, metadata={'forecast_prob': p_yes, 'record_only': True})` and route it through the **existing** `self._record_alpha_prediction`. This inherits for free: the domain gate, record-once `_forecast_seen` dedup (the ~8 traded brackets are already seen → skipped), model-identity resolution, provenance mint, crypto geometry/horizon stamping (geometry resolves from `_SCANNED_MARKETS` via the parser), and the idempotent natural-key insert.
3. **Same coherence basis:** all 188 rows must carry the SAME `(spot, vol, tte)` snapshot as the traded rows (single basis → telescopes to Σ≈1). `metadata['forecast_prob']` MUST be set on every synthesized signal (else `record_prediction` falls back to `model_prob` and, on side=no, trips the ADR-021 #24 side-relative corruption tripwire).

**Both identities.** The operative Aug-19 gate is the *paired* comparator `crypto_paired_comparison_ledger`, which scores an event only when production AND the shadow identity recorded the **identical frozenset** of bracket contract_ids. So the pass records the full ladder for **both** the production model (`crypto_v16b`) and the in-process shadow (`crypto_20260704_1900`). Production is ~free (warm memo); the shadow's memo is cold → it pays ~188 inferences per event **once** (then memoized on its own `_ladder_cache`). This shadow cost is unavoidable and acceptable (~48 events/day × 188 ≈ 9k shadow inferences/day).

### Settlement — no contract change (already position-independent)

`_settle_crypto_brackets` fetches every open recorded row via `open_forecast_rows_for_domain` (no position join) and settles each via `mark_settled_forecasts` using authoritative per-contract Kalshi results (`fetch_kalshi_public_results`). Recording the full ladder is the **only** upstream change needed:
- The `n_yes==1` completeness gate now passes (the realized YES bracket is guaranteed present) → closes the "0-YES void".
- Σp≈1 clears the scorer firewall.

Settle-from-spot stays REJECTED (prior unanimous panel: boundary flips poison RPS).

### Coverage scope — scored-events-only, exact-context

Record the full ladder **only for events actually scored this cycle** (the model genuinely emitted a coherent partition at a real snapshot). Never force-compute non-traded events at approximate context — that fabricates a forecast the model never emitted (ADR-021 violation; unanimous panel). Never-traded events stay honestly **unmeasured** (empty, not fabricated). Coverage relies on every event passing through the "soonest/traded" window before expiry — which holds structurally (every event is the soonest for the window just before it expires), and record-once persists the 188 rows once written.

## Mandatory companion changes

1. **Resolver retry/backoff + throttle** (`kalshi_public_results.fetch_kalshi_public_results`). 188 sequential GETs transiently rate-limit; one `None` blanks the whole event. Add bounded retry-with-backoff per contract (and optionally a small concurrency pool with a rate-limit-aware throttle). Keep the `any(None)` gate STRICT (drop, never guess) — retry hardens it, does not relax it.
2. **Raise/paginate the open-fetch cap** (`OPEN_FORECAST_DEFAULT_LIMIT=500`). It counts distinct `(contract, model, version)` identity-rows; 188 × N_events × 2 identities easily exceeds 500 → silent truncation → events never settle. Raise to a safe bound (~2000) AND/OR paginate the domain fetch by `event_ticker`.
3. **Forward-only write-off of pre-cutover partials.** Events partially settled under the old ~8-bracket regime cannot heal to 188 in place (`event_has_settled_bracket` is fail-closed per identity). They are written off, not back-recorded. No historical rewrite.

## Failure modes addressed (from the panel)

- **Restart snapshot-split** (Gemini/DeepSeek/Kimi): if the process dies between the traded writes and the end-of-cycle pass, on restart the 180 rows get a NEW snapshot; the natural key includes `predicted_at`, so they're new rows, and the read-side earliest-per-contract dedup mixes 8-old + 180-new → Σp≠1 → dropped. **Mitigation:** write the full partition (all 188, including the traded brackets, at the same snapshot) as the authoritative partition — either (a) make the record-only pass the SOLE writer of the crypto partition (record all 188 at end-of-cycle from the one warm snapshot; drop the per-loop pre-gate crypto write), or (b) add a partition-coherence-basis tag and make the read-side dedup group by `(event, basis)` so a split partition is dropped as incomplete rather than silently mixed. Option (a) is preferred (one writer, one snapshot, atomic-per-cycle). To be finalized in the plan.
- **Record-once is per-process** (Kimi): the pass MUST run in the trading process (it does — end-of-`_poll_cycle`), so `_forecast_seen` truly skips the traded brackets and a q=0 row can never out-rank/evict a real trade row.
- **Ladder-symmetry across identities** (GLM/Kimi): production and shadow must enumerate the identical contract_id set. Both read the same `scanned_event_ladder(event)` from the shared `_SCANNED_MARKETS`, so the sets match by construction — assert this with a startup/invariant check.
- **Cache-key recoverability / snapshot drift** (GLM/DeepSeek): the pass reuses the warm memo at the same cycle; if spot drifts mid-cycle the key changes → recompute (still correct, not free). The pass reads the cache immediately at end-of-cycle, same snapshot as the traded legs.
- **`record_only` consumer audit** (GLM/Kimi): tag rows `record_only=True` (metadata or a column) and audit every consumer that filters on `quantity>0` / treats q=0 as "no forecast" (fill-rate, execution-quality, P&L) so 180 new rows/event don't distort them. Forecast-skill readers include them; execution readers exclude them.

## Pre-registration — §9 amendment (append-only, forward-only)

Title: **"2026-07-14 — Crypto scalar-bracket full-ladder recording (P1b coverage completion)"**, mirroring the 2026-07-13 firewall amendment's (a)-(e) template:
- **(a)** Effective on merge date, forward-only; every look from 2026-08-19. Pre-cutover partials are written off, not healed.
- **(b)** Scope: the daemon additionally records a `record_only` (quantity=0, observe-channel) row for every bracket of the event's full coherent partition — for BOTH production and shadow identities so the paired composition matches — at the traded snapshot's `(spot, vol, tte)`, with `metadata['forecast_prob']` = the model's coherent P(YES). Settlement UNCHANGED. Companion plumbing (resolver retry, open-fetch limit) declared as evaluability/plumbing inputs with no §1-8 effect.
- **(c)** Modifies nothing in §§1-8; raises which crypto partitions are scoreable (an evaluability input), leaning on §8 fix-forward. The ε=0.01 firewall is NOT tuned.
- **(d)** Panel-review record (this design's 6-leg consult + the go/no-go verification + the eventual PR diff review).
- **(e)** No historical rewrite; only post-cutover partitions gain rows.
- Pre-declared expected coverage jump: from ~11/720 toward near-full coverage for events whose complete Kalshi-listed ladder finalizes (verified GO). Residual drops are only events whose ladder is genuinely incomplete or that a transient resolver failure delays past the 14-day window.

## Non-goals / out of scope

- No scorer/SQL change (the read already pulls the whole partition; the pipeline handles arbitrary M).
- No settle-from-spot (stays rejected).
- No tail-calibration model change (P1a coherence + full-ladder recording is expected to suffice per the GO; tail-calibration remains separately tracked if coverage falls short).
- No change to what the ~8 traded brackets *trade* (the traded ladder return is untouched).

## Testing strategy

- **Unit:** `latest_partition` accessor (freshest key, event filter, None on miss); the record-only pass synthesizes valid q=0 signals with `forecast_prob` set; skips already-`_forecast_seen` contracts; fail-soft (an exception never escapes `_poll_cycle`); records both identities with the identical bracket set.
- **Coherence:** a recorded full ladder from one snapshot telescopes to |Σp−1|≤0.01 (passes `partition_sum_coherent`); a split-snapshot partition is dropped (not mixed).
- **Resolver:** retry/backoff clears transient None; `any(None)` stays strict on a genuinely-unfinalized bracket.
- **Integration (gmk soak):** post-deploy, a settled full-ladder event scores (n_scoreable > 0 in `compute_scalar_bracket_scoreboard`), and a paired event clears the composition-match in `crypto_paired_comparison_ledger`.
- **Consumer audit:** assert no execution/P&L/fill-rate metric shifts from the new q=0 rows.

## Task decomposition sketch (for writing-plans)

1. Resolver hardening (retry/backoff/throttle) — standalone, testable, un-blocks flaky settlement.
2. Open-fetch limit raise/paginate — standalone plumbing.
3. `latest_partition` accessor on `CryptoPredictionModel` + unit tests.
4. The end-of-cycle full-ladder record-only pass (production + shadow, single-snapshot, `record_only` tag, fail-soft) + unit tests. Finalize the single-writer vs basis-tag decision here.
5. `record_only` consumer audit + guard.
6. §9 prereg amendment.
7. gmk deploy (observe-only) + soak verification (scoreboard n_scoreable > 0; paired composition matches).

## Open questions to resolve in the plan

- **Single-writer vs basis-tag** for the restart snapshot-split (Design §Failure modes, option a vs b). Recommend option (a): the end-of-cycle pass is the sole crypto partition writer at one snapshot.
- **Exact open-fetch limit** value / pagination shape (measure real concurrent open-event × identity count on gmk).
- **`record_only` representation:** metadata flag vs a dedicated ledger column (schema migration). Metadata avoids a migration; a column is queryable — decide by which consumers need to filter.
