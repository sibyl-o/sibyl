# OCaml & R Expansion Audit + Execution Todolist (2026-06-20)

> **Question that started this:** "How else can I expand the use of OCaml / R — across any domain — to
> improve Sibyl in a meaningful way (generating alpha, new strategies, actual src — not just testing/wiring)?"

**How produced:** two adversarial multi-agent workflows (71 subagents) mapped the OCaml↔Python and
R/Stan↔Python alpha boundaries, generated directions through 6 alpha lenses each, then adversarially
killed "rewrite-for-no-edge" ideas.

- OCaml: 22 candidates → **5 kept, 17 killed**.
- R: 23 candidates → **9 kept, 14 killed**.

Companion record: Serena memory `systems/ocaml_r_alpha_expansion_audit_2026-06-20`.

---

## The meta-finding (both workflows converged here)

**The binding constraint is DEPLOYMENT / live-routing, not modeling or language choice.** Everything is
paper; Festina routes only to the Alpaca paper-API; live capital is ~$100 Kalshi + a tiny Public.com book.
A better Σ, a sharper posterior, or a beautiful paper PSR earns **$0 live**. The operator's own backtests
already show within-cap sizing tilts are flat (#1024 `γ=0`; v8-shadow IR 1.056→0.908).

The right question is **not** "where can OCaml/R generate alpha?" but **"what dark, built-but-unconsumed
infra can I light up and *measure*, and is the live-routing leg wired so it earns anything?"** Language is
mostly noise. **Dark-infra dominates** the opportunity set, and lighting it up is mostly *Python plumbing*.

The most common kill reason in *both* piles: the "why OCaml / why R" rationale was **false on inspection**
— the strategy read a Python scalar, the math was six trivial lines, Python already reached the venue, or
the capability already existed in-tree but unwired.

### Standing execution discipline

- **One PR per chunk** (coherent review). **One worktree per chunk** (the primary checkout is git-read-only).
- **Verify base truth before every change.** The audit was already wrong three times: the Festina-uncertainty
  *producer location*, the OCaml `iron_condor` strike storage, and "`--enable-bates` not shipped" (it shipped
  2026-05-25). Trust the code, not the audit prose.
- **Every sizing / Σ / regime lever is gated on an offline FestinaIC (or composite-IC) backtest BEFORE wiring.**
  The cap-neuters-sizing prior is strong (`γ=0`) — assume flat until a backtest proves otherwise.
- **gmk net-new-R-package tax:** new R deps land on the *shared* user R lib (renv lib gitignored,
  `RENV_CONFIG_AUTOLOADER_ENABLED=FALSE`), the copula/libgsl fragility class (#758); CI silently falls back
  to numpy → green-but-never-exercised. Prefer numpyro / pure-Python twins.

---

## Cross-language execution order

| # | Chunk | Lang | Effort | Earns | PR |
|---|-------|------|--------|-------|----|
| — | **ADR-020 live-routing** (the actual binding constraint) | — | L | **real $** | DEFERRED — operator go-ahead |
| 1 | This doc + todolist | docs | S | — | PR-1 |
| 2 | Light the Festina uncertainty column | Python | S | paper (decision gate) | PR-2 |
| 3 | OCaml true net-Greeks gate input | OCaml | M | correctness | PR-3 |
| 4 | Tail-inflated Σ wiring | Python | S | paper | PR-4 |
| 5 | Regime gross-scaling consumption | Python | M | paper | PR-5 |
| 6 | OCaml paper returns-tap → tournament | Python | M | flywheel | PR-6 |
| 7 | `r_strategy_runner` adapter | Python+R | M | flywheel | PR-7 |
| 8 | Wire orphaned NHL xG extractors | Python | S | paper | PR-8 |
| 9 | MLB Statcast NA columns fix | R+Python | M | paper | PR-9 |

Everything below #1 earns $0 live until ADR-020 lands; they are sizing-quality / correctness / flywheel work
that *compounds the instant routing is wired*. **Nothing here should jump the queue ahead of live-routing.**

---

## OCaml — kept directions

### O1 · True net-Greeks gate input  *(→ PR-3, do-first)*
`iron_condor_strategy.ml:229-234` computes `portfolio_greeks()` as `Hashtbl.length × a constant`, and feeds
it into `greeks_risk.check_greeks` — a gate that **actually fires** in the live-wired `gated.ml` ladder
(`trader.ml:745-774`). The Python twin `multi_leg_option_limits.py` is **unwired** into `risk_manager.py`,
so fixing Python protects nothing. This is the one OCaml change that flips a real gate decision, and the
ADR-012 deep hedger inherits the same input.
- **Base-truth caveat:** strikes are written as `0.0` at `on_fill` (lines 217-218); you must first capture
  real leg data at fill and thread live spot/IV from `on_tick` into the closures. Effort **M, not S**.
- **Earns:** correctness only ($0 live — ADR-002 retired retail options taking).

### O2 · Deribit perp funding-harvest as a futures-tournament entrant  *(DEFERRED)*
The single genuine OCaml-only-venue case: authenticated trading (`place_order`/`get_positions`/`get_balance`)
exists only in OCaml; Python hardcodes Deribit into `_PRODUCTION_FORBIDDEN_VENUES` (`live_trader.py:228`).
Delta-hedged perpetual funding carry is recurring cash-flow alpha nobody harvests. **Testnet-only, no live
capital, US/KYC friction, off-axis from the equity book.** Effort L. Defer behind deployment + a deliberate
funded-crypto-venue decision (ADR-002's "new venue with real fills" trigger).

### O3 · Iron-condor / VRP short-vol book as a CVaR-gated tournament entrant  *(after O1)*
Route the already-built atomic strategies through `StrategyTournament` for a measured PSR (carry) + hedger
CVaR-reduction score. Only bites *after* O1 lands (else the gate scores garbage). Paper only.

### O4 · VIX-futures term-structure carry  *(low priority)*
Short front-VX roll-down — the carry TSMOM is structurally blind to. **Weak why-OCaml** (carry math ~6 lines),
blocked on a missing VXn-curve feeder (`build_futures_continuous_parquet.py` is continuous-only; VX falls back
to `^VIX` spot). Paper only; futures sleeve PSR-clamped to 0 (#1020).

### O5 · Consume Kyle-λ + Bouchaud propagator for slice sizing
OCaml computes both impact estimates on every fill (`Kyle_lambda.update` at `trader.ml:806`) but reads back
**neither** (propagator explicitly ignored at `trader.ml:351`). Kyle-λ read-back is effort **S**, a zero-IPC
local-state read. Paper TCA only; do after live-routing.

### OCaml — notable kills
- Skew/risk-reversal RV source — sign backwards (rich put skew is bearish), $0, options overlay retired.
- Dispersion as a Festina source — reads a Python/UW `iv_30d` scalar, not an OCaml SVI surface → no OCaml edge.
- Rough-Heston Hurst stress companion — `H` unidentifiable from a 2-tenor interpolated grid (regularization noise).
- **"Flip `--enable-bates` ON"** — already in production since 2026-05-25 (deployed with a 98% sign-agreement soak).
- Cross-venue funding arb (Deribit vs Bybit) — Python already reaches Deribit; double fees dominate the spread.

---

## R — kept directions

### R1 · Light the dark Festina uncertainty column  *(→ PR-2, do-first — NO R)*
`allocator.py:417-431 _effective_composite` applies `composite / (1 + λ·uncertainty)`, and
`_file_backed.py:121-172` already reads `payload["uncertainty"]` and plumbs it onto each `SignalValue`.
- **Base-truth correction (verified 2026-06-20):** the plumbing is **complete**. The gap is (a) no *producer*
  writes an `uncertainty` map into the source payloads (always missing → 0.0), and (b)
  `uncertainty_penalty_lambda` defaults to 0. The fix belongs in the equities **producer**, *not* the
  `_file_backed.py` reader as the audit claimed.
- The column wants v7 **ranker-noise width** (lightgbm-quantile spread / EWMA realized-vol band — pure Python),
  **not** a brms sector-shrink credibility (that is a category error and double-dips a quantity the value
  portfolio already consumes). **Drop the R here.**
- Effort **S**. The cheapest risk-adjusted-sizing win on the one live-capital-shaped strategy, and the decision
  gate for the entire uncertainty/SNR thesis under the binding `min_conviction=0.3` cap.

### R2 · Train + wire the orphaned `train_pooled_alpha.R`  *(only if R1 lifts IR)*
`alpha_resid ~ 1 + (1|sector) + (1|sector:ticker)` — fully orphaned (never trained, no `posterior.json`,
zero call sites). Train it (or a **numpyro twin** to dodge the unproven gmk `cmdstanr` toolchain) to source a
richer `posterior_std` into the same column R1 lights.
- R credit is **sunk-infra only**, not capability (pymc/numpyro fit this vanilla 2-level varying-intercept model
  trivially). The rank-tilt half is a **verified mis-attribution** (it lands on the holding-horizon soak
  services, not the Festina book); only the SNR-sizing half touches Festina. Effort M→L.

### R3 · `r_strategy_runner` adapter  *(durable enabler)*
`Rscript <strategy>.R --as-of DATE → data/<name>_returns.jsonl → ChallengerSpec(returns_path=...)` →
`StrategyTournament` PSR/DSR entrant. The one genuinely-novel R substrate; rides the existing `returns_path`
contract (`strategy_tournament._load_returns` / `_make_pnl_scorer`) and the `futures_efficacy` producer pattern
at batch cadence. Justified only if 2-3 future R overlays are expected. Effort M.

### R4 · Johansen-VECM basket stat-arb (`urca::ca.jo`)  *(first rider — paper only)*
Market-neutral cointegrating-basket convergence (sector ETF vs constituents; rank `r>1` space, ECM-half-life
spread z) emitting a daily-return series → tournament. R's **one genuine-unique capability** here: statsmodels'
`coint_johansen` is a thin, sparsely-maintained port with no proper VECM; `urca` is already in
`install_r_worker_deps.sh`. **Drop** the `vars::vec2var` half-life claim (one-line pure-Python AR(1) OU). Effort
L. Earns $0 until BOTH the sleeve proves out AND an L/S-equity routing path exists (it does not).

### R5 · DCC-GARCH conditional Σ for the allocator  *(defer)*
`rmgarch` is the only mature multivariate DCC (`arch` is univariate-only; in-tree `risk/dcc.py` is an EWMA
roll-your-own). But `risk/dcc.py` is upgradeable **in Python** (arch GJR marginals + the existing DCC recursion)
at zero provisioning fragility, and DCC degrades to ~static Σ in the calm/short-history regime a <10-name weekly
book lives in. `γ=0` prior says flat. Run `risk/dcc.py` offline vs Ledoit-Wolf first; if flat, stop.

### R6 · Tail-inflated Σ  *(→ PR-4 — KILL THE R, KEEP THE IDEA)*
`monitoring/tail_dependence.py` **already** computes a conditional upper-tail-dependence λ_U (P(X>VaR|Y>VaR)) +
Clayton θ in pure Python with **zero callers** — exactly the object the lever needs. `extRemes`/`texmex`
Heffernan-Tawn adds only profile-likelihood CIs over an already-built Python λ_U (moot on an 8-name index-beta
book, and a new gmk dep). Wire the dark Python module into `festina/covariance.py::build_tail_inflated_covariance()`
(scale off-diagonals by λ_U, `κ=0` default = no-op), A/B through the festina-backtest harness. Effort **S**.

### R7 · Statistical regime detection → Festina gross-scaling  *(→ PR-5 — KILL THE R)*
`regime_sizing.py` is literally `size_multiplier(vix)`. Python already runs an `hmmlearn` 3-state regime HMM in
the orchestrator, **and** the Stan `equities_sector_regime` HMM already evolves `regime_probs` that **no
production decision reads** (persisted by `EquitiesBayesianUpdateSubscriber`, `factory.py:169`). Surface the
already-evolving `risk_on/risk_off` P(regime) into `ConvictionComposite` as a gross-exposure multiplier, ship
dark, backtest regime-conditional scaling vs the flat/VIX baseline on FestinaIC before any flip. `bsts`/
`strucchange` is an unjustified gmk-fragile add-on. Effort M (Python core).

### R8 · Pitch-level Statcast micro-features  *(→ PR-9 — paper hygiene)*
`ingest_statcast.R` hardcodes `whiff_pct`/`sprint_speed`/`chase_pct = NA`, so `pitching.py` trains a silently
always-NaN feature. Pull pitch-level `statcast_search` (baseballr already loaded; pybaseball wraps the identical
Savant endpoint so R is *not* uniquely capable), aggregate, populate the 3 declared-but-NA columns
(`schema.sql:98-100` already `REAL` — no migration), extend the `pitching.py` reader, retrain MLB v2, gate on an
offline IC lift. Scope as a **one-PR data-quality fix**, not an alpha program.

### R9 · Wire the orphaned NHL xG extractors  *(→ PR-8 — paper hygiene, NO R first)*
NHL already has xG/danger/shot-quality extractors (`xgoals.py`, `skill_xgoals.py`, both tested) — **orphaned,
never imported by `extractor.py`**. Wire them into the feature pipeline and measure NHL v1 calibration lift
*before* buying any new R data substrate. Only if the proxy lifts does the L-effort `hockeyR` ingestion (real
MoneyPuck shot-location data, genuinely R-unique) become justified. Effort S (wiring).

### R — notable kills
- Hierarchical team-strength → sizing — `monitoring/drift_scale.py` already de-levers Kelly by a live PSI-drift
  proxy; this is a marginal source-substitution, not an enabler.
- Vine-copula Σ — `γ=0` refutes the IR thesis; `tail_dependence.py` already builds λ_U in Python; an 8-name
  index-beta book has little pairwise tail heterogeneity for a vine to resolve.

---

## Deferred / operator-gated

- **ADR-020 live-routing** — the true binding constraint. The live path exists, the §7 gate is decorative, the
  safety stack is bypassed (3-phase plan in `project_soak_prep_4items_2026-06-20`). **Touches real money → must
  not be executed autonomously; needs explicit operator go-ahead.** Everything above compounds the moment it lands.
- O2 Deribit funding-harvest, R5 DCC-GARCH, R4 Johansen-VECM, R2 pooled-alpha brms, O4 VIX carry, O5 Kyle-λ
  read-back — sequence behind deployment and/or a specific prerequisite (a funded venue, an R1 IR lift, a VXn feeder).

---

## Progress log

| PR | Chunk | Status | Branch / link |
|----|-------|--------|---------------|
| 1 | audit doc + todolist | in progress | `claude/ocaml-r-audit-docs-*` |
