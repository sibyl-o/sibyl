# ADR-012: Deep-Hedger NN Cross-Domain Rollout (Gated Unfreeze)

**Date:** 2026-05-25
**Status:** Accepted
**Renumbered:** 2026-06-02 — was filed as ADR-006, renumbered to ADR-012 to resolve a number collision with [ADR-006: v1.0 GA Readiness](006-v1.0-ga-readiness.md) (written 2026-05-16). Historical references to "ADR-006" for the deep-hedger unfreeze (incl. ADR-005 §5's forward-reference) point here.
**Builds on:** ADR-005 §5 (deferral of PPO RL + deep-hedger NN training), ADR-003 (futures overlay), ADR-002 §1 (OCaml DX equity-option overlay)
**Defers to ADR-005 §5 preconditions:** this ADR describes the rollout; it does **not** declare the gate met.

## Context

ADR-005 §5 deferred deep-hedger NN training until two preconditions hold:

1. **≥5 diverse DL experts** trained and serving calibrated probabilities in a production prediction stack (the DirichletStacker re-enable trigger, tracked by `src/sibyl/domains/crypto/stacker_gate.py`).
2. **≥100 settlement-conditioned scoring ticks** across ≥3 of the 7 domains.

ADR-005 §140 said: "once §5's two preconditions are both met … write a focused ADR-006 (or an §5 amendment) describing the rollout of the deferred pieces." This is that ADR (filed as ADR-006, since renumbered to ADR-012 — see the **Renumbered** note above).

The deep-hedger *substrate* already exists but is dormant:

- **OCaml inference** — `ocaml/lib/nn/nn_inference.ml` (JSON loader, used by the strategy) and `ocaml/lib/deep_hedger/weights_loader.ml` (SBDH binary, tests + RL only). The strategy `ocaml/lib/trading/deep_hedger.ml` is portfolio-Greek-aware (hedges net delta/gamma/vega from `Portfolio.t`) and **falls back to the analytical delta hedge when no weights load**.
- **Python trainer** — `src/sibyl/domains/crypto/deep_hedge_trainer.py` (`DeepHedgeTrainer`: Heston MC + CVaR loss + JSON export) and `scripts/train_deep_hedger.py` (train/evaluate/export-ocaml).
- **No weights were ever deployed** → the strategy always runs analytical fallback; the registry shows 0 DL experts, so §5's gate is not yet met.

## Decision

Ship the cross-domain hedger infrastructure now, but keep every learned weight behind a programmatic deploy gate so production behavior does not change until §5 clears. Concretely:

**1. The deploy gate is the single chokepoint.** `src/sibyl/trading/hedging/hedger_gate.py::evaluate_hedger_deploy_gate` is fail-closed and mirrors `stacker_gate.py`. It passes only when all of:
   - ≥5 DL experts serving (default reads `dl_expert`-tagged registry entries, ADR-005 Verification (f)),
   - ≥100 settlement ticks across ≥3 domains (production injects a `sibyl_events` query; default `(0,0)` holds),
   - the staged policy's out-of-sample **CVaR₉₅ beats the analytical Black-Scholes delta hedge** by ≥ `min_cvar_improvement_pct` (read from the staged `eval.json`).
   Operator escape hatch: `SIBYL_DEEP_HEDGER_BYPASS_GATE=1` (offline experiments only).

**2. The gate is enforced by file presence.** Training writes to `models/deep_hedge/<U>/staging/`. `promote.py::promote_if_gated` copies staging → the OCaml-read `models/deep_hedge/<U>/{hedge_weights,hedge_normalizer}.json` **only** when the gate passes. Absent the prod file, `Nn_inference.load` returns `Error` → `nn = None` → analytical fallback. So shipping this with the gate held changes **zero** production behavior — the no-regression invariant.

**3. Policies are per-underlying and surface-calibrated.** `heston_calibrator.py::calibrate_heston_seed` seeds `v0`/`theta` from the live ATM term structure (OCaml `vol_term.json`, written by `festina_writer.ml`) plus a realized-vol estimate, instead of the static presets. Documented fallback to presets when the feed is stale/absent. Underlyings: BTC, ETH (crypto), SPY (equity-option overlay), ES (futures beta overlay).

**4. Two inference hosts share one JSON artifact.**
   - **OCaml host** — `Deep_hedger.create_strategy` hedges the crypto options book (`paper_deep_hedger.toml`, `paper_eth_hedger.toml`; hedge = BTC/ETH perp) and the Festina equity-option overlay residual delta (`paper_equity_overlay_hedger.toml`; hedge = SPY). No OCaml code change — the strategy was already portfolio-aware; only per-underlying configs are added.
   - **Python host** — `EquityIndexBetaHedge` (ADR-003) optionally consults a promoted ES policy via `policy_inference.py` (activation-aware NumPy forward: ReLU hidden + **tanh terminal**, byte-parity with `Nn_inference.forward_scalar`). The policy modulates *how far* to rebalance toward the analytical dollar-beta target each cycle, clamped to the band between the current position and the analytical target — it can never overhedge or flip sign. Absent/ungated → byte-identical to the analytical overlay.

**5. Training is scheduled, not manual.** `scripts/run_deep_hedger_cycle.py` runs calibrate → train(staging) → evaluate → gate → promote per underlying, logging one JSONL line each. Driven weekly by `deploy/systemd-user/sibyl-deep-hedger-train.{service,timer}` (Sun 03:30 CT, after the DL-expert retrain at 02:00).

## Additional integration points (2026-05-25 follow-on)

The same substrate plugs into five more places. All default to the existing analytical behavior — each is opt-in and reuses the shared gate / inference twin.

1. **Shared §5 gate.** The DL-expert + settlement preconditions are factored into `src/sibyl/learning/adr005_gate.py::evaluate_adr005_preconditions`. Both `hedger_gate` and the new `src/sibyl/execution/rl_deploy_gate.py::evaluate_execution_deploy_gate` call it, so the deep-hedger *and* the deferred PPO RL execution agent (ADR-005 §5's other half) share identical §5 semantics. `sibyl rl-train` now stages weights and only promotes to the OCaml-consumed path when the execution gate passes (corpus-ready + §5); escape hatch `SIBYL_RL_EXECUTION_BYPASS_GATE=1`.
2. **Model-registry lifecycle.** `registry_sync.register_hedger_policy` upserts a `ModelEntry` per underlying each cycle (`shadow_production` when promoted, else `experimental`), so hedge policies surface in `models/registry.json` like every other model. (Tags live under `metrics` — `ModelEntry` is asdict-serialized with no top-level `tags` field.)
3. **Dashboard.** `GET /api/portal/deep-hedger` (→ `hedging/status.py::deep_hedger_status`) reports per-underlying gate reason, eval CVaR, and `active_path` (`nn` vs `analytical_fallback`) from the cycle log + on-disk weight presence.
4. **OCaml `options_composite` hedge sleeve.** `ocaml/bin/main.ml` can delegate the composite's auto-hedge leg to the SPY `Deep_hedger` (which is itself NN-or-analytical) behind `SIBYL_COMPOSITE_DEEP_HEDGE=1`. **Off by default → composite unchanged.** *Compile-unverified in the authoring environment (no OCaml toolchain); must pass `dune build`/`dune test` before merge — CI / `just pre-push` gate it.*
5. **Market-maker inventory skew.** `MarketMaker` (`trading/market_maker.py`) gains optional `policy_path` + `max_skew_boost`: a promoted policy's `|tanh|` boosts the inventory-clearing skew by `1 + |out|*max_skew_boost`. Both defaults (no file, `max_skew_boost=0`) → multiplier 1.0 → identical analytical skew.

## Consequences

**Positive:**
- The deferred §5 pieces become *mechanical*: the gate reads the same DL-expert and settlement signals ADR-005 defined, so "is it safe to ship the hedger?" is a function call, not a judgment call.
- One trained artifact (JSON) serves both OCaml and Python hosts with provable inference parity.
- Per-underlying calibration removes the train/serve regime mismatch that made the static-preset crypto policy untrustworthy.

**Negative:**
- The SBDH binary path (`weights_loader.ml`) is now a second, unused-in-production loader (tests + RL export only). Promotion ships JSON only. Documented to avoid a future reader wiring the identity-terminal binary into the tanh-terminal strategy by mistake.
- The Python futures-host policy is a heuristic transfer of an option-hedging MDP onto beta-overlay rebalancing (gamma/vega features degenerate to 0). It is deliberately constrained to under-rebalancing only; treat its lift as unvalidated until the ES shadow soak reports.

**Neutral:**
- `paper_deep_hedger.toml` now points at `models/deep_hedge/BTC/…` (per-underlying layout) instead of the old flat path. Safe: no weights existed at either path.

## Verification

```bash
# (a) Gate holds today (0 DL experts) — promotion is a no-op, no prod weights.
uv run python -c "from sibyl.trading.hedging.hedger_gate import evaluate_hedger_deploy_gate as g; \
  d=g(eval_report={'nn_cvar_95':1,'analytical_cvar_95':2,'improvement_pct':50}, \
      settlement_stats_fn=lambda:(500,5)); print(d.passed, d.reason)"
# expect: False insufficient_dl_experts

# (b) Cross-host inference parity + safety invariants.
uv run --extra dev python -m pytest tests/unit/trading/hedging/ \
  tests/unit/trading/futures/test_equity_index_beta_hedge.py -o "addopts=" -q

# (c) Gated cycle writes staging only (needs the `deep` extra for torch).
uv run python scripts/run_deep_hedger_cycle.py --underlying BTC --epochs 50
ls models/deep_hedge/BTC/staging/   # weights present
test ! -f models/deep_hedge/BTC/hedge_weights.json && echo "prod empty (fallback)"

# (d) OCaml strategy stays in fallback with no prod weights.
cd ocaml && dune build && dune test   # deep_hedger + weights_loader suites unchanged

# (e) Unfreeze precondition tracking (ADR-005 Verification (f)).
uv run python -c "from sibyl.trading.hedging.hedger_gate import count_dl_experts; \
  print(f'DL experts: {count_dl_experts()} / 5 needed')"
```

## Revisit triggers

- When `count_dl_experts() >= 5` and the per-domain settlement query clears ≥100 ticks / ≥3 domains, wire the production `settlement_stats_fn` into the cycle and let the gate promote the first qualifying policy. Re-read ADR-005 §5.
- If the ES futures-host policy fails to beat the analytical overlay in shadow soak, retire the `policy_path` config and keep the analytical beta hedge.
