# OCaml & R Expansion Audit (2026-06-20)

**How produced:** Two adversarial multi-agent workflows (71 subagents total) mapping the OCaml↔Python and R/Stan↔Python alpha boundaries, generating directions through 6 alpha lenses each, then adversarially killing "rewrite-for-no-edge" ideas. OCaml: 22 candidates → 5 kept, 17 killed. R: 23 candidates → 9 kept, 14 killed. Full raw outputs were in `/tmp/.../tasks/{w60hcyanz,wo0pl22gj}.output` (ephemeral — this memory + `docs/audits/ocaml_r_expansion_audit.md` are the durable record). Execution todolist + PR-per-chunk plan lives in `docs/audits/ocaml_r_expansion_audit.md`.

## THE META-FINDING (both workflows converged here)

**The binding constraint is DEPLOYMENT/live-routing, not modeling or language choice.** Everything is paper; Festina routes only to Alpaca paper-API; live capital is ~$100 Kalshi + a tiny Public.com book. A better Σ, sharper posterior, or beautiful paper PSR earns **$0 live**. Operator's own backtests already show within-cap sizing tilts are flat (#1024 γ=0; v8-shadow IR 1.056→0.908). See `mem:systems/festina_covariance_aware_sizing`.

The right question is NOT "where can OCaml/R generate alpha" but **"what dark, built-but-unconsumed infra can I light up + measure, and is the live-routing leg wired so it earns anything?"** Language is mostly noise. **DARK-INFRA-DOMINATES:** the highest-leverage moves are wiring built-but-unconsumed Python modules; that's Python plumbing, not new OCaml/R.

`★` Recurring kill reason in BOTH piles: the "why OCaml/R" rationale was **false on inspection** (strategy read a Python scalar; the math was 6 trivial lines; Python already reaches the venue; the capability already exists in-tree but unwired).

## OCaml — KEPT (5)

- **T1 (do-first): True net-Greeks gate input.** `iron_condor_strategy.ml:229-234` computes `portfolio_greeks()` as `Hashtbl.length × constant`, feeding `greeks_risk.check_greeks` — a gate that ACTUALLY FIRES in the live-wired `gated.ml` ladder (`trader.ml:745-774`). Python twin `multi_leg_option_limits.py` is UNWIRED into `risk_manager.py`. This is the ONE OCaml change that flips a real gate decision; ADR-012 deep hedger inherits the same garbage input. Effort M (NOT S — strikes are written as `0.0` at on_fill lines 217-218; must capture leg data at fill + thread live spot/IV into closures). Earns: correctness, $0 live.
- **T2: Deribit perp funding-harvest** as a futures-tournament entrant. ONLY genuine OCaml-only-venue (authenticated trade path place_order/get_positions/get_balance exists only in OCaml; Python hardcodes Deribit into `_PRODUCTION_FORBIDDEN_VENUES` live_trader.py:228). Testnet-only, no live capital. Effort L. DEFER behind deployment + a funded-crypto-venue decision.
- **T3: Iron-condor/VRP short-vol book as CVaR-gated tournament entrant** — only AFTER net-Greeks fix. Paper only.
- **T3: VIX-futures term-structure carry** — weak why-OCaml (carry math ~6 lines), blocked on missing VXn feeder. Low priority.
- **T3: Consume Kyle-λ + Bouchaud propagator for slice sizing.** OCaml computes both on every fill (`trader.ml:806`) but reads back NEITHER (propagator explicitly ignored `trader.ml:351`). Kyle-λ read-back is effort S, zero-IPC local read. Paper TCA only.

OCaml KILLED highlights: skew/RR RV source (sign backwards, $0), dispersion-as-Festina-source (reads Python UW scalar not OCaml SVI), Rough-Heston Hurst (unidentifiable from 2-tenor interp), **"flip --enable-bates ON" (ALREADY in production since 2026-05-25)**, cross-venue funding arb (Python already reaches Deribit).

## R — KEPT (9)

- **T1 (do-first, NO R): Light the dark Festina uncertainty column.** `allocator.py:417-431 _effective_composite` applies `composite/(1+λ·unc)`; `_file_backed.py:121-172` already READS `payload["uncertainty"]` and plumbs it. **BASE-TRUTH CORRECTION (verified 2026-06-20): plumbing is COMPLETE; the gap is (a) no PRODUCER writes an `uncertainty` map into the source payloads, (b) `uncertainty_penalty_lambda` defaults 0.** Fix belongs in the equities source PRODUCER (not `_file_backed.py` reader as the audit said), + config flip + FestinaIC backtest. Pure Python (EWMA realized-vol band or lightgbm-quantile spread — the column wants RANKER-NOISE width, NOT brms sector-shrink credibility). Effort S. This is the decision gate for the whole uncertainty/SNR thesis under the min_conviction=0.3 cap.
- **T2 (only if T1 lifts IR): Train + wire orphaned `train_pooled_alpha.R`** (brms `alpha_resid ~ 1+(1|sector)+(1|sector:ticker)`) → richer `posterior_std` into same column. NEVER trained, no posterior.json, zero call sites. R credit = sunk infra only (numpyro fits it trivially; recommend numpyro twin to dodge unproven gmk cmdstanr). Rank-tilt half is a VERIFIED MIS-ATTRIBUTION (lands on holding-horizon soak services, not Festina); only the SNR-sizing half touches Festina. Effort M→L.
- **T3: `r_strategy_runner` adapter** — Rscript `<strategy>.R --as-of DATE → returns.jsonl → ChallengerSpec` → StrategyTournament PSR/DSR entrant. The one genuinely-novel R substrate. Rides existing `returns_path` contract (`strategy_tournament._load_returns`/`_make_pnl_scorer`) + `futures_efficacy` producer pattern. Justified only if 2-3 future R overlays expected. Effort M.
- **T3: Johansen-VECM basket stat-arb (`urca::ca.jo`)** as first rider. R's ONE genuine-unique capability here (statsmodels coint_johansen is a thin sparse port, no proper VECM; urca already in install_r_worker_deps.sh). DROP the vars::vec2var half-life claim (one-line pure-Python AR(1) OU). Effort L. Paper-only (no L/S equity venue wired).
- **T4 (defer, R wrong framing): DCC-GARCH Σ** — rmgarch genuine but `risk/dcc.py` upgradeable in Python (arch GJR marginals); γ=0 prior says flat. **Tail-inflated Σ** — "KILL THE R, KEEP IDEA": `monitoring/tail_dependence.py` already computes λ_U in Python with ZERO callers; wire into `festina/covariance.py`, effort S. **Regime gross-scaling** — "KILL THE R": hmmlearn 3-state HMM already in orchestrator + Stan `equities_sector_regime` evolves `regime_probs` NO production decision reads; pure-Python consumption wiring.
- **T5 (paper hygiene bug-fixes): MLB Statcast NA columns** — `ingest_statcast.R` hardcodes whiff/sprint/chase=NA → `pitching.py` trains always-NaN feature. **Orphaned NHL xG extractors** — `xgoals.py`/`skill_xgoals.py` tested but `extractor.py` never imports them; "NO R FIRST" — wire+measure dead Python before buying hockeyR.

R KILLED highlights: hierarchical team-strength sizing (`monitoring/drift_scale.py` already de-levers Kelly by PSI-drift), vine-copula Σ (γ=0 refutes; tail_dependence.py already in Python).

## CROSS-LANGUAGE RANKING (what to actually do, in order)

1. **Wire ADR-020 live-routing** — the true binding constraint (live path EXISTS, §7 gate decorative, safety stack bypassed; 3-phase plan in `mem:` project_soak_prep / docs/adr/020). Touches REAL $ → needs explicit operator go-ahead before execution. Everything else compounds the moment it lands.
2. **R-T1: light Festina uncertainty column** (S, no R, decides the whole uncertainty thesis cheaply).
3. **OCaml-T1: net-Greeks fix** (M, the one OCaml change flipping a live-wired gate; de-risks ADR-012 deep hedger).
4. **The two flywheel adapters** (returns-tap for OCaml, r_strategy_runner for R) — same idea both languages: make sidecar strategies PSR/DSR tournament entrants that compound autonomously.
5. Then the Python-consumption-wiring chunks (tail-inflated Σ, regime gross-scaling) each gated on an offline FestinaIC backtest FIRST (γ=0 prior is strong — assume flat until proven).
6. Hygiene bug-fixes (NHL xG wiring, MLB statcast NA) as scoped one-PR fixes.

## EXECUTION DISCIPLINE
- PR per individual chunk (coherent review), worktree per chunk (primary is git-read-only).
- VERIFY base truth before every change (audit was wrong on Festina-uncertainty producer location, OCaml iron_condor strike storage, --enable-bates already-shipped).
- Every sizing/Σ lever gated on offline FestinaIC/composite-IC backtest BEFORE wiring (cap-neuters-sizing; γ=0).
- gmk net-new-R-package tax: lands on SHARED user R lib (renv gitignored, RENV_CONFIG_AUTOLOADER_ENABLED=FALSE), copula/libgsl fragility class (#758); silent numpy fallback on CI → green-but-never-exercised. Prefer numpyro/pure-Python twins.
