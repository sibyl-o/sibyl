# Nuclear Phynance Research Digest — Actionable Items for Sibyl

**Source**: nuclearphynance.com (underground quant finance forum, active ~2005-2023, now defunct)
**Date**: 2026-03-11
**Status**: **Site is dead** — returns ECONNREFUSED. No Wayback Machine cache. No Google cache. Replacement site (quantphynance.com) also down. Content reconstructed from secondhand references on HN, Elite Trader, QuantNet, and X/Twitter.

---

## Site Assessment

Nuclear Phynance was described as "the underground quantitative finance forum" — a HN-like community for quant finance practitioners, positioned between Wilmott (academic) and Elite Trader (retail). Notable characteristics:

- **Practitioner-heavy**: Real quants from sell-side desks, hedge funds, prop shops
- **Topics**: Exotic derivatives pricing, vol surface construction, cross-gamma hedging, correlation trading, PRDC hedging, risk-neutral pricing, Monte Carlo methods
- **Notable threads**: Multi-year Renaissance Technologies discussion (per [Doug Colkitt on X](https://x.com/0xdoug/status/1776416259258622179))
- **Culture**: Insular, high signal-to-noise, members didn't share alpha ("if you can make money, you probably won't be sharing much with anyone" — HN commenter)

## Recovered Content (Fragmentary)

### From indexed search snippets (3 posts found):

1. **PostIDKey=193438**: References to "hedging cross-gamma, accounting for skew risk, and choosing correlation assumptions in derivatives pricing"
2. **PostIDKey=186515**: Stochastic/local volatility calibration discussion (no detail extractable)
3. **PostIDKey=140924**: Unknown topic (no snippet indexed)

### From secondhand references:

4. **RenTech thread** (per Doug Colkitt, X): Long-running discussion with consensus that:
   - RenTech doesn't play HFT games (no footprint in expected HFT venues)
   - Stat arb trading on longer timeframes than typical HFT
   - Signal generation via statistical/signal-processing methods
   - Transaction costs are a key constraint at their scale

5. **Forum categories** (inferred from references): Exotic pricing, vol surface, delta hedging, risk-neutral methods, Monte Carlo, career discussion, quant firm analysis

---

## Actionable Items (Inferred from Forum's Known Focus Areas)

Since the forum content is irrecoverable, the following items are **inferred from the forum's documented expertise areas** and cross-referenced with academic literature that Nuclear Phynance practitioners would have discussed. These are items in Nuclear Phynance's wheelhouse that Sibyl hasn't fully addressed.

### 1. Cross-Gamma Risk in Multi-Asset Derivatives
**Inferred from**: PostIDKey=193438 snippet + forum's exotic derivatives focus
**Context**: Cross-gamma (∂²V/∂S₁∂S₂) is non-hedgeable via single-asset delta hedging. For multi-asset positions (e.g., Sibyl's cross-exchange arb with correlated underlyings), cross-gamma creates hidden exposure.
**Action**: Compute cross-gamma exposure between correlated positions in `PortfolioOrchestrator`. When BTC and ETH positions are both active, their cross-gamma can amplify losses in a correlated selloff. Add a `cross_gamma_exposure()` diagnostic.
**Files**: `src/sibyl/trading/portfolio_orchestrator.py`
**Effort**: ~2 hrs
**Confidence**: Medium (inferred, not directly from forum content)

### 2. Correlation Assumption Sensitivity for Options-Implied
**Inferred from**: PostIDKey=193438 snippet ("choosing correlation assumptions")
**Context**: Options-implied probability methods assume specific correlation structures. When computing consensus from multiple methods (vertical spread, z-score, touch, BAW), the methods implicitly assume zero correlation between their errors. In reality, they share common inputs (spot, IV) creating positive error correlation.
**Action**: Add correlation adjustment to `OptionsImpliedCalculator.implied_prob()` consensus calculation. Instead of weighted average, use a shrinkage estimator that accounts for method correlation: `consensus = weighted_avg × (1 - shrinkage) + 0.5 × shrinkage` where shrinkage increases when methods disagree strongly (high method variance = high correlation with common noise).
**Files**: `src/sibyl/domains/crypto/options_implied.py`
**Effort**: ~1 hr
**Confidence**: Medium

### 3. Skew Risk in Delta Hedging (Bergomi-Style)
**Inferred from**: Forum's vol surface expertise + Wilmott cross-reference
**Context**: When delta hedging, using BS delta ignores skew — the "sticky-strike" vs "sticky-delta" vs "sticky-local-vol" debate that was Nuclear Phynance's bread and butter. Practical impact: BS delta under-hedges in a skewed market. Bergomi's result: `ATMvol(t) - ATMvol(t-1) ≈ 1.5 × Skew₁% × (S(t)/S(t-1) - 1)` — skew predicts how ATM vol responds to spot moves.
**Action**: Already noted in Wilmott digest item 11. Nuclear Phynance would have debated the practical choice of delta convention for crypto options (Deribit uses BS delta). For Sibyl's OCaml delta hedger, add configurable delta convention: BS delta (default), skew-adjusted delta, or minimum-variance delta.
**Files**: `ocaml/lib/strategy/delta_hedge.ml`
**Effort**: ~3 hrs
**Confidence**: High (well-established in quant literature)

### 4. PRDC-Style Multi-Currency Hedging Patterns
**Inferred from**: Forum's known PRDC hedging expertise
**Context**: Power Reverse Dual Currency (PRDC) notes require hedging FX, rates, AND their correlation simultaneously. The pattern — hedging a product where multiple risk factors interact non-linearly — applies to Sibyl's cross-exchange arb (where BTC-USD on Kalshi, BTC-USD on Polymarket, and exchange rate risk interact).
**Action**: Document the pattern for future multi-exchange expansion. When Polymarket US access arrives, cross-exchange positions will have: (a) BTC directional risk, (b) contract-specific basis risk, (c) exchange credit risk. The PRDC hedging framework (hedge each marginal risk factor, then manage cross-gamma residual) is the correct approach.
**Files**: Documentation only for now
**Effort**: N/A (future reference)
**Confidence**: Low (highly inferred)

---

## Not Actionable (Forum Is Dead)

The following topics were certainly discussed on Nuclear Phynance but content is unrecoverable:

- **Exotic option pricing** (barriers, Asians, lookbacks, cliquets) — OCaml sibyl-dx covers these
- **Vol surface arbitrage** (butterfly/calendar spread constraints) — partially covered in Wilmott digest
- **Monte Carlo variance reduction** (control variates, importance sampling) — relevant for Heston pricer
- **Quant career discussion** — not relevant to Sibyl
- **Firm analysis** (RenTech, Citadel, DE Shaw) — interesting but not actionable
- **Interest rate exotic hedging** (Bermudan swaptions, CMS) — outside Sibyl's scope

## Key Observation

Nuclear Phynance's death is a real loss — it was the only forum where sell-side quants openly discussed exotic derivatives hedging at a practitioner level. The content gap is partially filled by:
- **Wilmott Magazine** articles (paywall, but search snippets give formulas)
- **Risk.net** technical papers (paywall)
- **arXiv** (free, but more academic than practical)
- **Harel Jacobson's "volquant" Medium** (practitioner-focused vol surface content)
- **Moontower Quant** evergreen posts (options intuition)

For Sibyl's purposes, the 4 inferred items above are low-confidence additions. The cross-gamma diagnostic (item 1) and correlation-adjusted consensus (item 2) are worth implementing regardless of source, as they address real gaps in the codebase.
