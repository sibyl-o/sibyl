# Workstream B — Commodity + FX TSMOM Sleeve (Paper)

**Date:** 2026-06-04
**Status:** Design approved — pending spec review
**Branch:** `claude/ws-b-commodity-fx-tsmom-2026-06-04`
**Scope:** Second of four independent workstreams (A=cleanup ✅ PR #762; **B=this**; C=weather strategies; D=unified hedging).

## Context

The 2026-06-04 state audit found the commodity/FX futures substrate is ~90% shipped: `configs/futures_specs.json` defines **35 families** (energy CL/NG/HO/RB/BZ, metals GC/SI/HG/PL/PA, grains ZC/ZW/ZS/ZL/ZM, FX 6E/6J/6B/6A/6C/6S, plus the already-enabled index/treasury/vol roots), `FuturesContractRegistry` loads all 35 (test asserts `==35`), `scripts/build_futures_continuous_parquet.py` maps all 35 to yfinance `=F` series, and the deployed `sibyl-futures-continuous.service` already builds all 35 daily. `TSMOMStrategy` is fully family-agnostic (iterates `enabled_roots`). The **only real gate is the paper config's `enabled_roots`/`contract_ids`** — the TSMOM strategy emits `Signal(domain="futures")` directly and registers its contract IDs with `PaperMarketClient`, so it bypasses parser-based routing entirely (the trader runs with explicit `--domain futures`). ADR-003 §4 names exactly these roots as the intended Phase-5 expansion (deferred for sequencing + soak, not feasibility).

Operator decisions (2026-06-04):
- **Separate sleeve** — a new isolated paper book + service, NOT folded into the running index/treasury book (keeps the in-flight ADR-003 Phase-1 soak clean; clean P&L attribution). TSMOM vol-targets per-root, so splitting the basket costs nothing in sizing.
- **Diversified core 8 roots**: `CL, NG, GC, SI, HG, ZC, ZS, 6E` (one–two liquid names per sector: energy, metals, grains, FX).
- **$500k paper bankroll**, conservative 7% vol target.
- **No parser change (B1 dropped, 2026-06-05).** Empirically verified the audit's "expand the 13-root whitelist to open commodity/FX routing" premise was wrong: `parser.can_handle("GCM26")` stays `False` even with the root whitelisted, because the parser regex expects `ROOT+YEAR+MONTH` (`GC26M`) while the registry/strategy/config use `ROOT+MONTH+YEAR` (`GCM26`). `can_handle` is already `False` for the live ES book (`ESM26`) and isn't on the trader's path. So expanding the whitelist would route nothing — see **Discovered** below.

### Sizing constraint (the load-bearing design fact)

TSMOM vol-targets each root to `target_vol_annualized` then floors to an integer contract count, so a root trades only if **one** full-size contract fits its per-root vol budget: `base_capital ≥ contract_notional × realized_vol ÷ target_vol`. The registry has **no micro crude/gold** (MCL/MGC), so the sleeve uses full-size contracts (the existing $100k index book works only because MES is a micro ~$7.5k notional).

**At the chosen conservative 7% vol target on $500k, the basket self-selects.** The highest `notional × realized_vol` roots sit near the 1-contract floor: gold ≈ 1.2 → 1 (trades), silver ≈ 0.9 → **0 most weeks** (won't usually hold a position), while crude/nat-gas/copper/corn/soybeans/euro size to ≥1 (low-vol FX/grains size to several). This is **accepted** — the sleeve trades the 6–7 roots where vol-targeting affords ≥1 contract; silver participates only when its realized vol dips. Reliably trading every root would require a higher vol target or larger bankroll (both rejected in favor of the conservative posture). The gmk smoke reports the actual per-root contract counts.

Consequence: the index book's **notional-based** risk caps (`max_position_pct=0.25`, `max_total_exposure_pct=0.50`) would clip full-size GC/SI to zero (1 GC ≈ $200k ≈ 40% of $500k; 8 roots aggregate ≈ $0.7–1.0M ≈ 1.4–2.0× capital). Futures notional inherently exceeds capital (they're margined), so the equity-style 0.25/0.50 caps would over-clip. The real risk control is the 7% annual vol target; the exposure cap is a secondary brake. **CORRECTION (deploy-time, 2026-06-05):** the framework caps `max_exposure_pct ∈ (0, 1]` — `factory.py:1250` maps `max_total_exposure_pct` → `PositionLimits.LimitConfig.max_exposure_pct`, whose `__post_init__` (`position_limits.py:60`) validates `(0, 1]` at trader construction. The original spec wrongly claimed "no upper-bound validator" (the schema *field* has none, but the runtime validator does), and `2.0` crash-looped the service on first deploy. Corrected to `max_total_exposure_pct = 1.0` (the ceiling); the tomllib-only unit test missed it, so a `test_risk_values_pass_position_limit_validator` guard (constructs `LimitConfig`) was added. On a broad full-size-commodity book the 1.0 cap may bind — accepted; the gmk soak's per-root counts are the tuning signal.

## Components

### B1 — New sleeve config `configs/paper_futures_commodity.toml`
Clone of `configs/paper_futures.toml` with:
- `[strategy.futures] enabled_roots = ["CL", "NG", "GC", "SI", "HG", "ZC", "ZS", "6E"]`, `series_source = "parquet"`, `target_vol_annualized = 0.07` (conservative — this is the real risk control; ~$35k expected annual P&L swing on $500k), `max_contracts_per_family = 10`, `max_leverage_per_family = 2.0`, `base_capital_cents = 50_000_000` ($500k), monthly `rebalance_cooldown_seconds`, `beta_hedge_enabled = false`.
- `[risk] bankroll_cents = 50_000_000`, `max_position_pct = 0.50`, `max_total_exposure_pct = 2.0` (futures leverage *guardrail*, not the control — see sizing constraint; rarely binds at 7% vol), other brakes mirror the index book.
- `[trader] domain = "futures"`, `checkpoint_path = "data/paper_futures_commodity_state.json"`, monthly `poll_interval_seconds`.
- `[trader] contract_ids` — front-month IDs for the 8 roots, **derived programmatically** at plan time via `f"{root}{FuturesContractRegistry().front_month(root, as_of=date.today()).contract_month}"` (this is exactly what `TSMOMStrategy` emits, so registration matches). Verified output as of 2026-06-05: `CLN26, NGN26, GCM26, SIN26, HGN26, ZCN26, ZSN26, 6EM26` (note the mixed month codes — commodities have non-quarterly active-month cycles, so they are NOT all `*M26`). Pinned with the same "update on roll" comment as the index book (PaperMarketClient requires explicit registration).

### B2 — New service `deploy/systemd-user/sibyl-paper-futures-commodity.service`
Mirror of `deploy/systemd-user/sibyl-paper-futures.service` (**user-scope**, like every `sibyl-paper-*` trader — auto-synced by `scripts/sync_user_units.sh` on `git pull`, no sudo) with `--config configs/paper_futures_commodity.toml` and `SyslogIdentifier=sibyl-paper-futures-commodity`. No OCaml change; reuses the existing `sibyl-futures-continuous.service` parquet feed (already builds all 35 roots daily).

### B3 — Dashboard registration
Add `data/paper_futures_commodity_state.json` to the paper-state registry in `src/sibyl/monitoring/ops_dashboard.py` (the index book is discovered by file presence + `_PAPER_STATE_REGISTRY`) so the sleeve appears as its own book on the dashboard. (Plan verifies whether auto-discovery already covers it; if so, this step is a no-op.)

## Discovered (pre-existing bug, out of scope — follow-up TODO)
The futures `FuturesContractParser.can_handle()` / `DomainRegistry.find_domain()` path is **dead for all futures**, not just commodities: the parser regex matches `ROOT+YEAR+MONTH` (e.g. `GC26M`) and its test (`tests/unit/domains/futures/test_parser_plugin.py:21`, `MES26H`) asserts that same shape and claims it is "the symbol shape TSMOMStrategy emits" — but `TSMOMStrategy` actually emits `ROOT+MONTH+YEAR` (`tsmom_strategy.py:392`, `f"{root}{front.contract_month}"` → `MESM26`). So `can_handle` returns `False` for every real futures contract ID (verified: `can_handle("ESM26") = False`). It's benign today because the trader uses the explicit `--domain futures` path, but contract-id→domain inference (settlement/reconciliation fallbacks) silently can't classify futures. **Fix = align the parser regex + test to the `ROOT+MONTH+YEAR` form the strategy emits, then the whitelist expansion becomes meaningful.** Filed as a follow-up TODO; NOT done in B (it touches the equity-ticker-collision guard + rewrites the parser test — its own change).

## Out of scope
- **Parser whitelist / `can_handle` (B1, dropped)** — see Discovered. The sleeve trades without it.
- **Live IBKR routing** for non-CME roots (COMEX/NYMEX/ICE/CFE) — `IBKRClient._infer_product`/`_build_contract_spec` hardcode `exchange='CME'` and the `'FUT'`-substring heuristic. Deferred until the paper soak proves the alpha (per audit + ADR-003 §4). Paper uses `PaperMarketClient` regardless of `--exchange`, so this is genuinely not needed for B.
- The **other 27 roots** (HO, RB, BZ, PL, PA, ZW, ZL, ZM, 6J, 6B, 6A, 6C, 6S, NQ, MNQ, RTY, M2K, YM, MYM, ZF, ZT, VXM, …): defined in the registry but NOT enabled — adding them is a later config-only change.
- Micro commodity contracts (MCL/MGC) — not in the registry.
- VX/index/treasury — already in the separate `paper_futures.toml` book.
- Any v8-lever / model change — futures emit Signals directly; the `FuturesPredictionModel` stub is unchanged.

## Verification plan
- **Unit:** config-load test (`paper_futures_commodity.toml`: 8 single-name roots, `$500k`, `paper_mode`, `domain=futures`, `target_vol_annualized=0.07`, leverage caps); systemd-wiring test (config path + `series_source=parquet` + parquet-feed dependency + SyslogIdentifier); a contract_id-format test asserting each pinned ID matches what `TSMOMStrategy` emits (`f"{root}{registry.front_month(root, …).contract_month}"`) so a hand-edit can't drift the registration.
- `sibyl config validate` accepts the leverage caps (>1.0).
- `just pre-push` green.
- **gmk smoke (paper, gated on go-ahead):** confirm `data/futures/{CL,NG,GC,SI,HG,ZC,ZS,6E}_continuous.parquet` exist (build them via `scripts/build_futures_continuous_parquet.py --roots …` if missing); start the service; confirm it parses the config and ticks; report the **per-root contract count**. Expect ~6–7 roots trading at 7% vol (silver near the 1-contract floor is expected to be 0 most weeks per the sizing note — that's fine). The thing to *catch* is a root clipped by the **exposure guardrail** rather than its vol budget (i.e. vol-budget wanted ≥1 but `max_total_exposure_pct`/`max_position_pct` blocked it) — if so, that's the guardrail mis-binding and we loosen it. Confirm the new book appears on the dashboard.

## Rollback
`systemctl disable --now sibyl-paper-futures-commodity.service` + delete the config/unit + revert the one-line dashboard-registry entry. Paper-only; no real positions; no shared code touched (the index book is unaffected).

## Open questions
None blocking. Risk posture is set: conservative 7% vol target (the real control), generous guardrails (`max_position_pct = 0.50`, `max_total_exposure_pct = 2.0`) that should rarely bind. At this posture silver is expected to sit at 0 most weeks (accepted, not a bug); the gmk smoke reports actual per-root counts and we only retune if the *guardrail* (not the vol budget) is the thing clipping a root.
