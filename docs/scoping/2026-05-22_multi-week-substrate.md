# Multi-Week Substrate Scoping — 2026-05-22

Companion to the 2026-05-21 audit deliverable (`docs/audits/2026-05-21/00-summary.md`). After the merge cascade landing PRs #299–#354, the remaining genuinely-open items in TODOS.md are all multi-week projects. This doc scopes each so the next-session implementer has unambiguous resumption points without re-deriving context.

Four items in scope: **E3** (v8 lever one-at-a-time), **FU1** (futures Phase 2 real TSMOM), **FU2** (OCaml ES vol surface), **O4** (Bates jump-diffusion stress headroom).

Each item gets:
1. **Acceptance criteria** — when is "done" measurable
2. **First-PR substrate cut** — the minimum-deliverable initial chunk
3. **Follow-up sequencing** — what lands after, in what order

---

## E3 — v8 levers re-test, one-at-a-time (~2 weeks total)

**Source**: CLAUDE.md mandate ("ablate one-at-a-time, not stacked") + `docs/audits/equities_v8_levers_forensic.md`. Stacked levers (`residualize_target + rank_normalize + use_meta_features`) degraded rank_ic by 21% vs v7. The forensic recommends ablating to identify which lever is destroying signal vs which (if any) is neutral or additive.

### Acceptance criteria

For each of the 3 levers, a model trained with **only that lever on** + the v7 baseline configuration, registered as `equities_v8_<lever>_<date>`, with `models/registry.json` entries showing:
- `rank_ic`, `rank_ic_ir`, `hit_rate` per the canary triple
- Direct comparison row to v7 (delta + %)

Outcome classification per lever:
- **NEUTRAL** (|Δrank_ic| < 1%): keep the lever default False but document it's safe to enable
- **ADDITIVE** (Δrank_ic > +2%): promote as a v9 candidate
- **DEGRADES** (Δrank_ic < −2%): document and permanently disable the lever in `v8_alpha_preset()`

### First-PR substrate cut (~3 days)

`scripts/train_equities_v8_lever_ablation.py` — runs ONE lever in isolation, registers the model, emits the comparison row. Three command-line invocations sweep all three levers; orchestration is a separate `Makefile`/`just` recipe.

Specifically:
```python
# scripts/train_equities_v8_lever_ablation.py --lever residualize_target
# scripts/train_equities_v8_lever_ablation.py --lever rank_normalize
# scripts/train_equities_v8_lever_ablation.py --lever use_meta_features
```

Each invocation:
1. Loads the v7 baseline config from `configs/paper_equities.toml`
2. Flips the named lever to True; all others stay False
3. Trains via existing `sibyl train equities` path
4. Posts the result to `models/registry.json` with status `experimental`
5. Writes a comparison row to `data/equities_v8_lever_ablation_<lever>.json`

The substrate gives the operator + autopilot a uniform place to look ("did the lever ablation run?") without requiring the full forensic-doc workflow each time.

### Follow-up sequencing

1. **PR 1 (substrate)**: the ablation script + registry-write integration. No actual training. Wires the run-once-per-lever loop with config flips.
2. **PR 2 (operator runs ablations on gmk, ~3 days)**: actually trains 3 models. Operator-action. Each takes ~1-2 hours.
3. **PR 3 (forensic write-up)**: update `docs/audits/equities_v8_levers_forensic.md` with the per-lever results + promote/retire decision.
4. **(conditional)** **PR 4**: if any lever shows ADDITIVE, promote as v9 candidate to shadow_production with the existing canary gate.

---

## FU1 — Futures Phase 2 real TSMOM (~3 weeks total)

**Source**: ADR-003 §"Phase 2 trigger". Phase 1 (PR #157) shipped a stub TSMOM on 5 enabled roots (ES/MES/ZN/ZB/VX) with a default `lookback_observations=252` (1Y). Phase 2 is Moskowitz-Ooi-Pedersen (2012) on the full 58-future basket with **multiple-horizon lookbacks** (1m, 3m, 12m) and **vol-targeted sizing** at the portfolio level.

### Acceptance criteria

A `MOPTSMOMStrategy` (or extension of existing `TSMOMStrategy`) that:
- Reads 58 continuous futures parquets (vs current 13)
- Computes signed momentum at 3 horizons (21d, 63d, 252d) per family
- Combines signals via equal-volatility blend (each horizon's signal scaled by 1/realized-vol)
- Targets portfolio annualized vol of 10% via leverage
- Emits Signals through the same risk pipeline as Phase 1

### First-PR substrate cut (~5 days)

**Data layer expansion**. Phase 1 covers 13 roots; Phase 2 needs 58. The substrate is the **continuous-futures builder** extension:
- Add 45 new roots to `configs/futures_specs.json` (the major CME/CBOT/CME-FX/CFE futures)
- `scripts/build_continuous_futures.py` already handles the format-agnostic build path — verify it works against new roots without code changes
- Backfill at least 252d of history per root (so the lookback-window math is computable on day 1)

Output: 58 parquets in `data/futures/`. Day 1 of new substrate.

### Follow-up sequencing

1. **PR 1 (substrate)**: configs + backfill + verify-builder. Operator action: run builder once for the new 45 roots.
2. **PR 2 (multi-horizon helper)**: `MOPSignalComputer` — computes (sign, magnitude) at each of 3 horizons for one root, returns a horizon-blended signed strength. Pure function, unit-testable without market connection.
3. **PR 3 (portfolio vol target)**: `PortfolioVolTargetSizer` — given per-root signal strengths + realized-vol, returns target contract counts. Existing `_vol_target_leverage()` in `TSMOMStrategy` is a starting point.
4. **PR 4 (wire to LiveTrader cycle hook)**: subclass or rewrite `TSMOMStrategy` to use the new pieces. The `_run_cycle_signals` hook from PR #318 already routes; the strategy just needs to emit signals.

---

## FU2 — OCaml ES vol surface (~2-3 weeks total)

**Source**: TODOS.md FU2. The OCaml DX engine already prices SVI / SABR / Heston for crypto. The ask is to repurpose the same machinery for ES futures options, emit `es_iv_surface.json` to IPC, and have `PortfolioOrchestrator` bias `futures_share` when ES surface implies stress.

### Acceptance criteria

`sibyl-dx-festina-writer.timer` (existing) writes `es_iv_surface.json` to `/tmp/sibyl-dx/` daily. Python side: `PortfolioOrchestrator` reads it via existing `Bridge.read_*` IPC reader, computes a stress-signal scalar, and adjusts `futures_share` in the range `[0.20, 0.40]` (default 0.30) based on the signal.

### First-PR substrate cut (~3-4 days)

**IBKR CME options chain reader** — a Python script that fetches the front-month ES options chain via `ib_async` and writes a normalized JSON to `/tmp/sibyl-dx/es_options_chain.json` (mirroring the existing Alpaca-side `options_chain.json` shape). The OCaml surface fitter then has data to consume.

Substrate scope:
- New script `scripts/es_options_chain_fetcher.py`
- New systemd unit `deploy/systemd-user/sibyl-es-options-chain.service` + timer (every 5min during market hours)
- Output schema matches the existing Alpaca chain so the OCaml reader doesn't need a new parser

### Follow-up sequencing

1. **PR 1 (substrate)**: Python fetcher + timer. Output JSON. Verify on gmk (IBKR Gateway connection required; cannot test on Mac).
2. **PR 2 (OCaml surface fit)**: `ocaml/lib/trading/es_surface.ml` mirrors `live_surface.ml` but reads the ES chain. SVI fit + ATM-vol extraction.
3. **PR 3 (OCaml writer)**: emit `es_iv_surface.json` from `festina_writer.ml`. Same atomic-write pattern as `vol_term.json`.
4. **PR 4 (Python consumer)**: `PortfolioOrchestrator` reads the artifact, computes stress signal, biases `futures_share`. Soak before going live.

---

## O4 — Bates jump-diffusion stress headroom (~2-3 weeks total)

**Source**: TODOS.md O4. Current `stress_headroom.json` uses a sign-honest SVI wing-slope proxy. The ask is to replace with a Bates (Heston + Poisson jumps) tail simulator that calibrates from the same SVI surface.

### Acceptance criteria

`festina_writer.ml::stress_headroom_of_surface` returns a value computed from a calibrated Bates model's left-tail Monte Carlo (e.g. expected loss at p99 over a 30d horizon), not the wing-slope proxy. Calibration shares the SVI fit already in `Live_surface` — no separate IV data needed.

### First-PR substrate cut (~3-4 days)

**Bates parameter calibrator** — given the SVI smile at a single maturity, solve for the 7 Bates parameters (κ, θ, σ, ρ, v0, λ, μJ, σJ) that match the smile. Standard nonlinear least-squares with Bates characteristic function. Pure math; doesn't change any existing behavior.

Output: `ocaml/lib/pricing/bates_calibrator.ml` with `calibrate(svi_params: Svi.params) -> Bates.params` returning the fitted parameters.

### Follow-up sequencing

1. **PR 1 (substrate)**: Bates parameter calibrator + alcotest unit tests with known-input/known-output cases.
2. **PR 2 (Monte Carlo engine)**: `Bates_simulator` that runs N=10k paths under the calibrated dynamics, returns the left-tail loss distribution.
3. **PR 3 (writer integration)**: replace `stress_headroom_of_surface`'s proxy with the simulator's expected-tail-loss output. Sign convention preserved.
4. **PR 4 (Python sanity check)**: compare new-vs-old stress_headroom values on a 30d backfill; document the magnitude shift in `docs/adr/`.

---

## Operator-decision items (not in this doc's scope)

- **E1** v8c soak verdict — operator runs the 6-metric gate
- **O1** OCaml→Festina shadow activation — operator flips `FESTINA_OCAML_MODE=--shadow`
- **WX1** weather v3 — operator cost-decision on ECMWF/NAM/NDFD subscriptions
- **S1/S2/S3** sports cohort training — multi-week operator-driven compute on gmk

These don't need scoping docs; they're waiting on operator input, not implementer ambiguity.

---

## Common patterns across the four

**Substrate-first deliveries**: each item's PR 1 is "the data flow / scaffolding the rest depends on" — never the math itself. The pattern:
- E3 PR 1: ablation runner script (no training)
- FU1 PR 1: new continuous futures parquets (no strategy change)
- FU2 PR 1: ES options chain fetcher (no surface fit)
- O4 PR 1: Bates calibrator (no MC simulator)

This shape lets the operator review the substrate independently of the algorithmic work that comes after. Failure modes are localized: a broken substrate fails the substrate test; a broken simulator doesn't ship until PR 2-3-4.

**Independent of each other**: none of E3/FU1/FU2/O4 depend on each other. The implementer can pick whichever has the freshest context. Parallel sessions are also viable per-item.

**Touch points the implementer should know about**:
- All four eventually update `models/registry.json` or write to `/tmp/sibyl-dx/`
- All four require gmk-side operator action for the substantive run (M4 Mac dev for substrate; gmk for ML/Monte-Carlo)
- All four have existing forensic / ADR / TODOS context that's worth re-reading before resuming
