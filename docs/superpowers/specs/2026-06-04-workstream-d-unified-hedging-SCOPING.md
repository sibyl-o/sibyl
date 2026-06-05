# Workstream D — Unified Crypto+Equity Hedging (SCOPING — deferred, not an approved design)

**Date:** 2026-06-04
**Status:** SCOPING ONLY — deferred to its own session. This is NOT an approved design; it captures the investigation so the next session starts informed.
**Origin:** Fourth of the four workstreams spun out of the 2026-06-04 futures/options/strategies audit (A=#762 cleanup+earnings, B=#776 commodity/FX TSMOM, C=#786 weather strategies). D was deferred after investigation revealed the audit's "deploy 3 configs + wire 1 generator" framing understated the work.

## Goal (ADR-012)
"One JSON artifact, two hosts" — the SAME OCaml `Deep_hedger` strategy hedges a crypto perp book AND a SPY equity-option overlay in paper, differing only by TOML config; the Python NumPy twin (`policy_inference.py`) drives the ES futures beta overlay with byte-parity. The user's framing: *"I trade crypto the same as equities in options/futures — wire the same logic for both."* Learned NN weights stay gated by ADR-005 §5; the analytical baseline is the paper target.

## What is already built (verified 2026-06-04)
- **3 OCaml hedger configs** (`ocaml/configs/`): `paper_deep_hedger.toml` (BTC perp, Deribit testnet, run via `main.exe paper -config …`), `paper_eth_hedger.toml` (ETH perp, Deribit testnet, `paper -config …`), `paper_equity_overlay_hedger.toml` (SPY overlay, Alpaca paper, `paper-alpaca -config …`, needs `ALPACA_API_KEY`/`SECRET`). All set `weights_path = models/deep_hedge/<U>/hedge_weights.json` (absent → analytical).
- **`Deep_hedger` strategy** (`ocaml/lib/trading/deep_hedger.ml`): clean analytical fallback when no weights (`Nn_inference.load` Error → `nn=None` → `fallback_on_tick` analytical delta, no cooldown, "always allowed"). `"deep_hedger"` is in the strategy dispatch + `adr002_allowed`.
- **Gate gates promotion, not execution:** `evaluate_hedger_deploy_gate` (`src/sibyl/trading/hedging/hedger_gate.py`) is called only by `scripts/run_deep_hedger_cycle.py` to decide weight promotion. **Running analytical-baseline paper hedgers is gate-free.**
- **`OptionsSignalGenerator`** (`src/sibyl/domains/equities/options_signals.py`): converts an equity directional forecast → ATM ~30-DTE `OptionsSignal`; `write_signals_ipc()` → `/tmp/sibyl-dx/signals.json`. Dormant — instantiated nowhere (grep-verified).
- **Deployed today:** only `sibyl-deep-hedger-train.{service,timer}` (user-scope, the Python training/eval/promote cycle). **No OCaml `Deep_hedger` paper-execution unit exists.**

## Open design questions the next session MUST answer (the audit skipped these)

1. **Position-seeding — the core gap.** `Deep_hedger` only acts when there is an option position whose delta to neutralize. Fresh, isolated paper services (each dx service has its own checkpoint) have **no positions** → the hedger is a **no-op**. So "deploy the 3 configs" alone ships dormant services. The real design question: *how do option positions get created for the hedger to hedge?* Options to evaluate:
   - Run the hedger as the hedge-leg of a **composite** that also opens options (the `options_composite` path / `SIBYL_COMPOSITE_DEEP_HEDGE` exists in `main.ml` — investigate).
   - A companion option-opening strategy (vol-arb / covered-call) sharing the SAME paper account + checkpoint as the hedger (today they're isolated).
   - A seeded/synthetic option position for the soak.
2. **OptionsSignalGenerator is not a wire-up.** Two gaps: (a) `write_signals_ipc()` writes a JSON shape the OCaml `signal_consumer` can't parse — it expects the `MLSignal`/`SignalQueue` schema (`DXBridge.write_signals`), not `OptionsSignal` fields; (b) the only OCaml consumer is the generic directional `signal_consumer` (a delta-*hedger* shouldn't consume directional signals), and there is **no OCaml strategy that prices/executes an option signal**. Closing the equity-options execution path = a new IPC **option-signal protocol** (carrying strike/expiry/type) + a new OCaml **option-execution strategy** + enabling `[signal_consumer]` (off in every config today). This is a multi-component build, not a generator hookup.
3. **Stale option legs.** All 3 configs pin specific expiries (`SPY250620C00510000`, `BTC-28MAR26-100000-C`, `ETH-28MAR26-4000-C`) that roll; the config comments say "replace at deploy time." Any deploy must refresh these to live, non-expired legs (same class of roll-gotcha as the futures `contract_ids`).
4. **DL-expert gate state.** Learned weights stay gated by ADR-005 §5 (≥5 DL experts + ≥100 settlement ticks/≥3 domains + CVaR beat). MEMORY notes a v17 crypto cohort moved `count_dl_experts` 0→5 — **re-verify the live gmk count + settlement stats** before assuming the gate could pass; but the analytical-baseline paper path does not need it.

## Recommended phasing for the next session
- **Phase D0 (decide position-seeding):** resolve open question #1 first — without it, the hedgers are no-ops. Likely a composite (open+hedge) or shared-account companion. This is the brainstorm's central decision.
- **Phase D1 (deploy hedgers):** once seeding is decided, deploy the 3 paper hedger units (mirror `sibyl-dx-deribit-paper.service` for BTC/ETH, `sibyl-dx-paper-iron-condor.service` for SPY; system-scope; refresh option legs). This delivers the "same code, two asset classes, analytical baseline" headline meaningfully.
- **Phase D2 (equity-options execution path):** the OptionsSignalGenerator → IPC option-signal protocol → OCaml option-execution consumer. Larger; its own sub-cycle.

## Files / references
- Configs: `ocaml/configs/paper_{deep_hedger,eth_hedger,equity_overlay_hedger}.toml`
- OCaml: `ocaml/lib/trading/deep_hedger.ml`, `ocaml/bin/main.ml` (`paper`/`paper-alpaca` subcommands, strategy dispatch, `signal_consumer` wiring), `ocaml/lib/trading/signal_consumer.ml`
- Python: `src/sibyl/trading/hedging/` (gate, promote, policy_inference, run cycle), `src/sibyl/domains/equities/options_signals.py`, `src/sibyl/ipc/bridge.py` (`DXBridge.write_signals` / `MLSignal`)
- Mirror units: `deploy/systemd/sibyl-dx-deribit-paper.service`, `deploy/systemd/sibyl-dx-paper-iron-condor.service`
- ADRs: `docs/adr/012-deep-hedger-unfreeze.md`, `005-autonomous-multi-domain-learning.md` (§5 gate)
