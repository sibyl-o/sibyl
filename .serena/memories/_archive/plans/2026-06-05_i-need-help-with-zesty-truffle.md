# Sibyl — Derivatives / Hedging / Flywheel + PR Reconciliation (762–782)

## Context

You asked for help on five intertwined things, and after reviewing the last ~100 commits/PRs, a 7-agent read-only survey of the codebase, and an expert-panel consult (Gemini-3-flash + GPT-5.1), they resolve into one coherent program of work:

1. **Reconcile PRs 762–779 + the "MS" (MESM26) contamination.** A merged PR (#782) and an open PR (#777) both rewrote the equity-cohort shadow ledger with *different* designs — they collide. Separately, a CME Micro E-mini S&P future lot (`MESM26`) physically contaminated 8+ non-futures paper checkpoints and must be excised.
2. **Status of futures / derivatives / options / deep hedging** — captured in the Status Snapshot below.
3. **Wire the leftover strategies** that were built but never connected.
4. **Options/derivatives/futures across commodities, crypto, equities** — expand the tradeable surface.
5. **Inspect & generalize the flywheel** (settlement→anomaly→ticket→tournament→auto-promote) as strategies and domains diversify.
6. **Go MAX on hedging** — a substantial multi-component build: position-seeding (give the hedgers a book), an options-signal IPC protocol, and an OCaml option-execution consumer.

**Scope decisions you made (all the aggressive option):**
- **Standalone options across equities/crypto/commodities** — supersede ADR-002 §1's microstructure ban. Done *responsibly*: a new **ADR-014** redoes the edge-vs-cost analysis and **gates live routing**; standalone options run **paper/shadow only** until ADR-014 passes its own gate.
- **Drive DL-expert count → ≥5 and unfreeze** the deep-hedger NN promotion + the crypto DirichletStacker.
- **Full flywheel integration + auto-promote** for the new sleeves (auto-promote = **to shadow**; shadow→live stays operator-gated per ADR-005).

**Invariants honored throughout:** paper-first, no live capital in this effort; all money in integer cents; ADR-005 promote asymmetry (paper→shadow autonomous, shadow→live operator sign-off); fail-closed gates stay fail-closed; **one canonical position book, one writer**.

---

## Status Snapshot (the "what's the status" ask)

| Layer | State | Detail |
|---|---|---|
| **Futures (ADR-003)** | Phase-1 **live-paper** | `TSMOMStrategy` wired (`factory.py:1010`), 5 roots (ES/MES/ZN/ZB/VX), continuous parquet feed for all 35 roots (`sibyl-futures-continuous.service`). **Bug:** parser `_KNOWN_ROOTS`=13 vs `futures_specs.json`=35. `EquityIndexBetaHedge` fully built but **no production caller**. |
| **Commodity/FX futures (#776)** | **open PR, paper** | CL/NG/GC/SI/HG/ZC/ZS/6E sleeve, 7% vol target, $500k. Blocked by parser 13→35 + #777 guard. |
| **OCaml derivatives** | **mature** | BS/SVI/SABR/Heston/Rough-Heston + Greeks + phantom-type risk ladder (`gated.ml`). 18 selectable strategies. |
| **Options on paper** | **partial-live** | dx-paper units deployed: iron-condor, vol-arb, covered-call (W6 shadow), Deribit delta-hedge/MM. **No Python→OCaml→broker execution bridge** (the gap). |
| **Deep hedger (ADR-012)** | **built, FROZEN** | Train→eval-CVaR→**fail-closed gate**→promote cycle exists; **0 production weights** (gate holds on "≥5 DL experts"); OCaml `Deep_hedger` + Python `EquityIndexBetaHedge` on analytical baseline. **The hedgers have nothing to hedge.** |
| **Flywheel** | **7 domains wired, sleeves OFF-loop** | settlement→anomaly→tournament→auto-promote works for equities + 6 binary domains (7 `Tournament` subclasses). Futures/commodities/options/hedger emit **no settlement events**, have **no tournament/backtester**. `tournament_registry` has no `futures`. Weather backtester = `NO_BASELINE`. |
| **Crypto derivatives** | **analytics-live, stacker frozen** | SVI/eSSVI surface, BAW American pricer, options-implied calc all live as features. DirichletStacker + DL experts (TFT/Mamba/iTransformer/KAN/WaveNet) **frozen** pending ≥5-expert gate. |

---

## Part A — Handle ALL open PRs

| PR | What | Disposition | Order |
|---|---|---|---|
| **#778** weather σ guard (`math.isfinite(ens_std)`) | recovered gmk work, 1-line, independent | **Merge now** (safe, no deps) | 1 |
| **#779** deploy-aware watchdog flap suppression | recovered gmk work, ops scripts, independent | **Merge now** (safe, no deps) | 1 |
| **#777** MESM26 containment | **collides with merged #782** | **Reconcile then merge** — see WS-MESM. Keep containment (guard + structlog clear + resolver + repair script); **graft monotonic `event_seq` into #782's design** (don't drop it); drop #777's cohort-ledger rewrite. **Prereq: parser 13→35 (WS-P).** | 3 (after WS-P) |
| **#762** Workstream A | earnings-straddle activation + park 3 orphans + remove dead `sibyl-model-server` | **Merge** after CI green (independent of the ledger work) | 2 |
| **#776** Workstream B | commodity/FX TSMOM sleeve | **Merge after WS-P (parser 13→35) + #777 guard** — else the guard blocks `CLN26` as "foreign" | 4 |
| #780/#781/#782 | **merged** — boot self-heal, reconcile_on_boot fix, cohort residual emitters | Context only; #782 is the design #777 must reconcile to. **#780 boot-reseed re-bakes contaminant** if a trader boots on a dirty checkpoint → drives WS-MESM cleanup ordering | — |
| **Workstream C (weather)** | **landed this session (other session)** | Verify it closed the weather `NO_BASELINE` backtester gap; if not, fold into WS-FLY. The 6 weather strategies are now wired (no longer orphaned). | verify |

---

## Part B — Workstreams

### WS-P — Futures parser prerequisite (unblocks #776 + #777) ⚠️ TWO bugs, not one
**Files:** `src/sibyl/domains/futures/parser.py` (regex + `_KNOWN_ROOTS` + docstring), `configs/futures_specs.json` (SoT, 35 families), `src/sibyl/markets/futures_registry.py` (`has_family`, `front_month`), `src/sibyl/trading/futures/tsmom_strategy.py` (emit site), `tests/unit/domains/futures/test_futures_specs.py`.

**Bug 1 — FORMAT ORDERING (verified, load-bearing):** the parser regex expects `{ROOT}{YY}{MONTH_CODE}` (`ES26N`, year-first) but `front_month()` (`futures_registry.py:327`, `contract_month=f"{month_code}{year:02d}"`) and `TSMOMStrategy._build_signal` (`tsmom_strategy.py:392`, `f"{root}{front.contract_month}"`) actually emit `{ROOT}{MONTH_CODE}{YY}` (`ESN26`, `CLN26`, **`MESM26`** — month-first). So `can_handle()` returns **False for every real futures contract, including the live ES/MES book's own signals.** It's harmless *today* only because the futures trader routes via explicit `--domain futures` and never calls the parser — **but #777's guard puts the parser on the submit path**, so unfixed it would block the entire futures book + #776's commodity contracts as "foreign." **Fix: swap the regex to `^{root}(?P<month>[{codes}])(?P<year>\d{{2}})$` and fix the contradictory docstring.** This is why #777's guard **cannot deploy before WS-P** (sequencing step 1 → step 3).

**Bug 2 — ROOT COUNT:** expand `_KNOWN_ROOTS` 13→35 to match `futures_specs.json` (registry + parquet builder already cover 35; parser is the lone bottleneck for `CL/NG/GC/SI/HG/ZC/ZS/6E`).

- **Trichotomy (expert input):** `can_handle()` must distinguish **ParseError** (malformed symbology) vs **RegistryMiss** (well-formed root we don't trade yet) vs **Foreign** (parses to a *different* domain). The #777 guard must **quarantine, not silently drop**, on a domain-mismatch within an explicitly-routed book — silent drop on parse-bug = a re-run of the contamination class.
- Add CI test asserting **parser roots ≡ registry roots** AND a round-trip test: `parser.can_handle(f"{root}{registry.front_month(root).contract_month}")` is True for all 35 roots (locks format + roots to the emit sites so they can never silently diverge again).

### WS-MESM — #777 reconcile + physical contamination cleanup
**Files:** `src/sibyl/trading/equities_value.py`, `src/sibyl/execution/live_trader.py`, `src/sibyl/learning/ticker_domain_resolver.py`, `src/sibyl/markets/futures_registry.py`, `src/sibyl/cli/factory.py`, `scripts/repair_mesm26_contamination.py`, `docs/runbooks/mesm26_contamination_cleanup.md`.

**Reconcile #777 ⟂ #782:**
- **KEEP from #777** (the genuinely novel containment): `LiveTrader._foreign_contract_blocked` at both submit sites (fail-open w/o registry + `SIBYL_DISABLE_FOREIGN_CONTRACT_GUARD=1` escape); structlog `contract_id` clear-before-bind (3 sites); `ticker_domain_resolver` futures path + `FuturesContractRegistry.has_family`; the repair script + runbook; `LiveTraderConfig.ledger_domain` / `_process_ledger_domain` (still useful for non-cohort single-domain books).
- **DROP from #777**: its `equities_value.py` cohort-ledger rewrite — #782's residual-book design (`_emit_realized` + `_write_residual_snapshot`, tag `equities_<H>d`) is merged and authoritative.
- **GRAFT (expert-mandated):** add a monotonic `event_seq` field into #782's `_Ledger` (audit/corrections/intraday round-trips). Keep #782's per-ticker-per-day as the **dedup key**, but carry `event_seq` so a second same-day close or a corrected restatement isn't silently lost. Add an assertion/alert when >1 close/ticker/day occurs.

**Physical cleanup ordering (CRITICAL — #780 boot-reseed re-bakes the lot):**
1. Deploy #777 guard to gmk (surgical, per `mem:gmk surgical deploy`).
2. **STOP** the affected paper services (never clean a running trader).
3. `repair_mesm26_contamination.py` → excise the `MESM26` lot from the 6 non-cohort checkpoints (crypto/mlb/economics/nhl/futures/weather) — decide `futures` separately (MES is legit there; its 50¢ lot is a stub).
4. `DELETE` MESM26 rows from `paper_ledger_events` (both the 06-04 `unknown` fills and the 06-05 per-domain reseed rows).
5. Restart → #780 now reseeds a **clean** log; the guard blocks any new foreign fill.
6. Verify: soak `--tolerance 5` green AND no `MESM26` in any non-futures checkpoint.

### WS-A — #762 finalize + full unwired-strategy disposition
**Activate** earnings-straddle (OCaml selector exists at `ocaml/bin/main.ml:759`; producer `sibyl-earnings-calendar.{service,timer}` + `sibyl-dx-paper-earnings-straddle.service`).
**Unwired-strategy dispositions** (survey Thread 5):

| Strategy | Path | Disposition |
|---|---|---|
| `pead_options` | `trading/pead_options.py` | **Abandon** (park w/ banner) — superseded by `earnings_drift.py` |
| `garleanu_pedersen` | `trading/garleanu_pedersen.py` | **Abandon** — superseded by `rebalancing_engine.py` + `equities_value.py` |
| `model_performance` | `monitoring/model_performance.py` | **Abandon** — superseded by DriftGate/ADWIN/PSI/conformal |
| `EquityIndexBetaHedge` | `trading/futures/equity_index_beta_hedge.py` | **WIRE in WS-D** — this is the first production hedger caller |
| `VRPHarvestStrategy` | `trading/vrp_harvest.py` | **Wire** (targets VX/VXM futures, not options → ADR-002-clean) as a futures-overlay candidate |
| `IntraMarketMicroArbStrategy` | `trading/microarb.py` | **Park** w/ banner (prototype; revisit) |
| OCaml orphans (butterfly/calendar/dispersion/gamma_scalp/protective_put/collar/put_write) | `ocaml/lib/trading/*` | Governed by **ADR-014** allowlist (WS-OPT) — promote per-strategy via shadow-soak, not all-or-nothing |
| 6 weather strategies | `domains/weather/*`, `trading/weather_straddle.py` | **Now wired** via landed Workstream C |

### WS-B — #776 commodity/FX TSMOM + flywheel wiring
**Verified config** (`configs/paper_futures_commodity.toml` on `origin/claude/ws-b-commodity-fx-tsmom-2026-06-04`): 8 roots `CL/NG/GC/SI/HG/ZC/ZS/6E`, `bankroll_cents=50_000_000` ($500k), **7% vol target is the real risk control** (`max_total_exposure_pct=2.0`, `max_position_pct=0.50` are leverage guardrails; full-size commodity notional exceeds capital by design — silver often sits at 0 contracts, basket self-selects to ~6–7 roots), `series_source="parquet"`, `beta_hedge_enabled=false`, `max_contracts_per_family=10`. New `deploy/systemd-user/sibyl-paper-futures-commodity.service` (user-scope) + dashboard registry line. Reuses family-agnostic `TSMOMStrategy` + the already-deployed `sibyl-futures-continuous.service` feed (all 35 roots built daily).
- **`contract_ids` are `{ROOT}{MONTH_CODE}{YY}`** (`CLN26 NGN26 GCM26 SIN26 HGN26 ZCN26 ZSN26 6EM26`) — the month-first format **WS-P Bug 1 must fix** for #777's guard to recognize them. #776's PR explicitly **dropped its own parser-whitelist task (B1)** reasoning "the parser is a no-op since we route via `--domain futures`." **That reasoning is now invalid** once #777's guard consults the parser — so WS-P (both bugs) is a hard prerequisite, and #776 must merge **after** WS-P + #777.
- **Operator burden:** `contract_ids` are hardcoded front-months → need manual roll-date updates. Add a roll-detection check or a regen snippet to the runbook.
- Then wire into WS-FLY (PnL settlement adapter on the separate channel + a `CommodityTournament`/`FuturesTournament` entry scored on PSR/DSR).

### WS-FLY — Flywheel generalization (full integration + auto-promote-to-shadow)
**Files:** `src/sibyl/learning/settlement_bus.py`, `anomaly_router.py`, `anomaly_to_ticket.py`, `research/tournament.py`, `research/tournament_registry.py`, `autopilot/retrain_loop.py`, `autopilot/promotion_gate.py`.
- **(a) Strategy-PnL settlement adapter** on a **SEPARATE event channel** (expert-critical): converts daily mark-to-market / realized PnL of continuous strategies into a settlement-like artifact. Anomaly detectors for this channel **trained from scratch on continuous data** — **no thresholds inherited from binary domains** (else an E-mini vol spike spawns phantom tickets).
- **(b) Generic `StrategyTournament`** scored on **PSR/DSR** (probabilistic/deflated Sharpe — robust to short-window luck + multiple-testing), **NOT** rolling Sharpe. **Hedgers scored separately** on **CVaR/variance-reduction-vs-analytical-baseline** + hedging efficiency (cost-of-carry vs protection), never on absolute return.
- **(c) Register** futures, commodity/FX, options-overlay, and hedger entries; add `FuturesTournament` (and friends) to `tournament_registry` (currently raises `KeyError` on `'futures'`).
- **Weather `NO_BASELINE`:** build `HistoricalWeatherDataLoader` + wire `retrain_loop._run_walk_forward()` weather branch (if not closed by the landed Workstream C).
- **Auto-promote = to shadow** only; shadow→live keeps the operator `/promote_from_shadow` gate (ADR-005). Initially keep the continuous tournaments **out of any global research-budget/auto-decommission logic** until one full observe cycle validates them.

### WS-D — MAX hedging (centerpiece, expert-designed)
**The three pieces you named, plus the wiring to make them real.**

**1. Canonical position book — one writer.** New Python **Book Manager** owns `/tmp/sibyl-dx/book/state.v1.json` (versioned snapshot, monotonic `sequence`, atomic tmp+rename). Every other process (OCaml pricers, hedger, strategies) is a **pure reader**; Greeks are **derived** from the book, never a second ledger. Updates on broker fills (paper), synthetic seeds, close/roll. Files: `src/sibyl/ipc/book_state.py` (model+load/save), `book_broker_sync.py` (fills↔broker), `book_seed.py` (synthetic).

**2. Options-signal IPC protocol — two rails, versioned, idempotent.**
- **Signals/intents rail** (`/tmp/sibyl-dx/signals/`, `/order_intents/`): Python ML + OCaml hedger emit messages; **only the Python Executor acts on them.** Schema: `schema_version`, `signal_id`/`intent_id` (+ `idempotency_key`), `correlation_id`, `leg_group_id` (multi-leg up to 4), `valid_until_ts`, `book_sequence` (the snapshot the calc used), and **`spot_at_calc`** (stale-spot guard).
- **State rail**: Book Manager → readers (snapshot above).
- **Idempotency/sequencing:** monotonic `seq` with **gap-detection halt** (OCaml sees seq jump → alarm); Python Executor keeps a persistent SQLite of `(signal_id → status, broker_order_ids)`, skips terminal-status replays.
- **Schema-share via `atdgen`** to generate **both** OCaml types and Python pydantic models from one `.atd` — kills the documented "Python `OptionsSignal` ≠ OCaml `MLSignal`" drift (options-platform-research Gap 1).

**3. OCaml option-execution consumer — Intent-Ack pattern ("OCaml=brain, Python=hands").**
- OCaml computes Greeks/hedge + writes `order_intent_<uuid>.json`. OCaml **never** calls a broker.
- Python **Execution Engine** (one process, `watchdog`/inotify) validates **ADR-002/ADR-014 constraints** (covered-call ⇒ own the underlying? CSP ⇒ cash-secured? overlay vs standalone per ADR-014 gate), executes via Public.com/Alpaca SDK, writes `order_ack_<uuid>.json` (fill price/status). Closes options-platform-research Gap 2.
- **Failure modes:** partial fills (track requested/filled per broker order, `min_fill_ratio`), stale book (reject/downsize if `book.sequence > intent.book_sequence + tol`), double-submission (SQLite + broker open-order reconcile on restart), **stale-spot race** (abort if `|current_spot − spot_at_calc| > ε`; **limit orders at OCaml mid + short TTL, never market orders**).

**4. Position-seeding:** synthetic seed (`book_seed.py`) for **D0 soak**; **companion hedger** (reads canonical book, neutralizes net Greeks) for **production**; "composite open+hedge" is just two order-intents sharing a `leg_group_id` — **not** a separate subsystem.

**5. Friction-aware rebalance (expert-critical):** analytical baseline needs a **gamma/min-move threshold** or it burns 50–300bp round-trips on noise faster than gamma-rent pays.

**Phased rollout:**
- **D0** — Book Manager + schema + synthetic seed + OCaml hedger reads book/emits intents + Executor skeleton in **dry-run** (logs, no broker). NN **off**, analytical only. Validate seed→hedge→intent→book-update→Greeks move correctly.
- **D1** — Live paper book sync (read real Public.com/Alpaca positions); OCaml computes real net Greeks; **no orders yet.** Wire `EquityIndexBetaHedge` as the first caller; deploy 3 paper hedger units (BTC/ETH/SPY) on analytical baseline.
- **D2** — Enable paper execution via Executor, **friction-throttled**, ADR-002/014-gated overlays, tight notional caps.
- **D3** — NN in **shadow mode**: compute NN hedge alongside analytical, compare; fail-closed to analytical if `|NN−BS| > threshold`.
- **D4** — NN active (gated by WS-DL), within a ±band around analytical, alarm-on-divergence.

### WS-DL — DL-expert cohort → ≥5 → unfreeze NN + DirichletStacker
**Files:** `src/sibyl/learning/adr005_gate.py` (`count_dl_experts`), `models/registry.py`, `domains/crypto/{model.py,stacker_gate.py}`, `trading/hedging/hedger_gate.py`, `scripts/run_deep_hedger_cycle.py`.
- **First: verify the count** (`count_dl_experts()` on current registry) — survey read 0, memory suggests v17 cohort may have hit 5. (This is the only check I couldn't run — you declined the tool call; it's step 1 of execution.)
- If <5: train/tag the missing diverse DL experts (TFT/ChronosLite/PatchTST/Mamba/iTransformer/KAN/WaveNet) so ≥5 are registry-tagged `dl_expert` across ≥3 domains + ≥100 settlement ticks.
- Then the deep-hedger gate and `stacker_gate` pass → promote NN weights (WS-D D4) + re-enable DirichletStacker (`SIBYL_CRYPTO_STACKER_ENABLED=1`).
- **Define "diverse"** explicitly (architecture family, not just count) so the gate isn't gamed by 5 near-identical nets.

### WS-OPT — Standalone options expansion (equities/crypto/commodities) — NEW ADR-014
**`docs/adr/014-options-market-taking.md`** redoes ADR-002 §1's microstructure analysis with current fills/spreads per asset class. **ADR-014 gates LIVE routing**; until it passes, standalone options run **paper/shadow only**.
- **Equities (highest ROI, ADR-004 already permits overlays):** wire `OptionsSignalGenerator` (`domains/equities/options_signals.py`) → WS-D Executor, Festina-gated (covered calls on HOLD, CSPs on WATCH). This ships under existing ADRs immediately; standalone equity options await ADR-014.
- **Crypto:** Deribit via OCaml; covered-call overlays on BTC/ETH holds first; standalone awaits ADR-014. Tied to WS-DL stacker unfreeze.
- **Commodities:** futures via #776 now; **commodity options need a vol surface + pricer** (none today) and ADR-014 — sequence last.
- Unify Alpaca/Public.com chain fetchers under one `OptionChainFetcher` ABC (Gap 4: range-expiry vs single-date APIs).

---

## Part C — Global sequencing

1. **WS-P** parser 13→35 + parser≡registry CI test. *(unblocks everything futures)*
2. **#778 + #779** merge (independent, safe).
3. **WS-MESM**: reconcile #777 (graft `event_seq`, keep containment, drop cohort rewrite) → merge → physical cleanup in the exact order above.
4. **#762 (WS-A)** merge + unwired-strategy parks.
5. **#776 (WS-B)** merge (now guard-safe) + settlement adapter.
6. **WS-FLY** separate channel + PSR/DSR `StrategyTournament` + register sleeves (observe one cycle before auto-decommission wiring).
7. **WS-D** D0→D4 (analytical value first; NN gated).
8. **WS-DL** verify count → close ≥5 → unfreeze (enables WS-D D4 + crypto stacker).
9. **WS-OPT** ADR-014 + equity overlay execution (rides WS-D) → crypto → commodity options.

*(Expert ordering principle: instrument-integrity + ledger-correctness + event-semantics BEFORE the glamorous flywheel/NN work — foundational risks first.)*

---

## Part D — Verification

- **Per PR:** `just pre-push` green + CI green before each merge; `just safe-merge <pr>` (gates on green required checks).
- **WS-MESM:** soak `--tolerance 5` green on all books AND `grep` proves no `MESM26` in any non-futures checkpoint / no MES rows under non-futures domains; bounce a previously-contaminated trader and confirm the guard drops MES (no new `fill|MESM26`).
- **WS-P:** new CI test parser-roots ≡ registry-roots; commodity `CLN26` routes to `futures` (not blocked as foreign).
- **WS-D:** D0 end-to-end dry-run (synthetic seed → hedge intent → book update → Greeks move in expected direction); D1 live book sync reconciles to broker positions; D2 stale-spot abort fires on injected drift; idempotency test re-submits same `signal_id` → no double order.
- **WS-FLY:** integration test — mock continuous strategy → PnL adapter → separate-channel anomaly → ticket → `StrategyTournament` (PSR) → mock promote-to-shadow; assert binary-domain anomaly gates do **not** fire on continuous-PnL jitter.
- **WS-DL:** `count_dl_experts() ≥ 5`; deep-hedger gate transitions hold→pass; one `run_deep_hedger_cycle.py` writes promoted weights; OCaml `Deep_hedger` loads NN (not analytical fallback).

---

## Part E — Open risks / honest caveats

- **ADR-014 is load-bearing.** ADR-002 retired standalone retail options because 50–300bp round-trip spreads dominate any pricing edge — the expert panel reaffirmed this. "Full relax" is honored, but **no standalone options trade live until ADR-014's fresh edge-vs-cost analysis passes**; everything runs paper/shadow first. If the analysis can't beat costs, the overlay-only path (still shipped) is the fallback.
- **Biggest correctness traps (expert consensus):** (1) **state divergence** from >1 position book → enforce one canonical book/one writer from D0; (2) **stale-spot race** → `spot_at_calc` + abort-on-drift + limit-orders/TTL; (3) **silent reconciliation drift** → daily `cash + open_cost − realized == initial` assertion or the flywheel trains on hallucinations; (4) **anomaly pollution** → separate event channel + from-scratch continuous thresholds.
- **DL-expert count unverified** (you declined the check) — step 1 of WS-DL. If already ≥5, WS-DL collapses to just flipping the gates.
- **Deep-hedger validation:** generic gate counts (≥5 experts, ≥100 ticks) are necessary but **not sufficient** — add domain-specific OOS hedging-efficiency-under-stress before NN goes active (D4).
