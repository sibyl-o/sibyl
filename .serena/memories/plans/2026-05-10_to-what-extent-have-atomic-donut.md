# Crypto Trading Domain — Ground Truth + Improvement Plan

## Decisions confirmed (2026-05-10)

- **Strategic intent: robust research substrate.** ADR-002 stance preserved (no live crypto orders). Crypto becomes a disciplined R&D ground via the tournament substrate. Promotion gates stay strict; pillar 3 strategies live in paper only.
- **Data budget: free tier only.** Etherscan (free, 5/sec), Glassnode community (free, daily), DefiLlama (free), Deribit IV (free). CryptoQuant stays disabled-with-short-circuit. No paid feeds without explicit green-light.

## CURRENT FOCUS (2026-05-10, mid-execution): Deploy Pillar 1.2 + verify NaN ratio drops

User has approved option A: deploy the Pillar 1.2 wiring to gmk and verify it unblocks the paper-crypto trader. This block is what this plan-mode re-entry is about; the rest of the document is the original strategy and remains valid.

### Immediate steps

1. **Commit** the Pillar 1.2 + 2.1 work as one focused commit:
   - `src/sibyl/domains/crypto/data/price_service.py` — 4 new getters + cache slots + preload warming
   - `src/sibyl/domains/crypto/plugin.py` — populate 4 new ctx keys
   - `tests/unit/domains/crypto/test_plugin.py` — `test_passes_supplementary_data_to_context`
   - `research/categories/crypto.json` — 10 proposed-status HYPOTHESIS entries
   - Exclude unrelated dirty files (`.serena/memories/plans/*`, `ocaml/lib/ipc/*`, `equities/festina/*`, `tests/unit/trading/test_ocaml_festina_sources.py`) — those belong to other work in flight.
2. **Push** to `origin/docs/v7-validation-status`.
3. **SSH to gmk**, `git pull` in `/home/sibyl/sibyl`.
4. **Restart** `systemctl --user restart sibyl-paper-crypto.service`.
5. **Verify** within 1-2 cycles (~2-5 minutes): tail journalctl, look for `feature_nan_ratio` in PredictionQualityGate log lines. Success = drops below 30%; partial = drops materially but still >30% (then triage which extractor methods still NaN); failure = unchanged (then debug context wiring at runtime).
6. **Report back** with the observed NaN ratio + whether trades resume.

### Verification commands

- `ssh gmk 'systemctl --user restart sibyl-paper-crypto.service && sleep 10 && journalctl --user -u sibyl-paper-crypto.service -n 30 --no-pager | grep -E "(feature_nan_ratio|cycle_summary|equity=)"'`

### What does NOT happen on this deploy

- No tournament work (Pillar 2.2 blocked by substrate gap — see updated section below).
- No new feature additions, no model retraining, no config changes.
- No production crypto orders (ADR-002 still holds; this is paper).

## Status of original 3-pillar plan (mid-execution)

| Pillar | Status | Notes |
|---|---|---|
| 1.1 Diagnose ingest staleness | DONE | gmk ingest is healthy; daily timer fires, parquets fresh. Audit's "frozen at 2026-03-22" was about local Mac data, not production. |
| 1.2 Wire coinmetrics/exchange_flow/defi/onchain into context | CODE DONE, DEPLOY PENDING | Adds 4 ctx keys; expected to drop NaN feature ratio meaningfully. THE BIG UNBLOCKER. |
| 1.3 Etherscan fetcher | DEFERRED | Existing parquets now flow; only revisit if Pillar 2 tournament shows on-chain has IC. |
| 1.4 Freshness alerts hard-fail | DEFERRED | Ingest is healthy; not urgent. |
| 2.1 Create research/categories/crypto.json | DONE | 10 HYPOTHESIS entries seeded. |
| 2.2 Register 6 v17 challengers | BLOCKED | Substrate gap: scorer has no per-challenger filter; no per-challenger inference; no validator outcomes (no trades). All 3 must be addressed. |
| 2.3 Crypto-specific anomaly→ticket routes | UNBLOCKED but not started | Can proceed independently after Pillar 1.2 deploys. |
| 2.4 Calibration dashboard panel | UNBLOCKED but not started | Independent of paper-trader resumption. |
| 3.A Activate MarketMaker / MeanReversion in paper | UNBLOCKED but only useful after paper trader resumes trades | Wait for Pillar 1.2 verification before enabling more strategies. |
| 3.B / 3.C | DEFERRED | Per original plan. |

## Context

You asked: *to what extent have we improved the crypto trading system, what strategies are working, and what's a creative plan to improve crypto trading?*

Three parallel Explore audits revealed a sharper picture than the docs suggest. **The improvements have been mostly defensive (audit fixes, hardening, intraday bars, asset expansion to SOL/AVAX). The offensive surface — model edge, strategy diversity, tournament-driven R&D — has not moved.** The infrastructure to do real R&D exists and is idle.

This plan is about **closing the gap between aspirational architecture and live signal** by (a) fixing what's silently broken, (b) establishing honest ground truth on edge, and (c) using the tournament substrate to systematically test strategies you already have code for.

---

## Ground Truth Summary

### What improved (real wins)

- **2026-05-09 ADR-004 fan-out**: SOL + AVAX added to OHLCV ingest (4 assets), 5m/15m/30m intraday bars wired (`sibyl-ingest-crypto-intraday.{service,timer}`), feeding a new microstructure feature lane (kyle_lambda, hawkes, trade_imbalance — 6 features in v16b).
- **2026-04 audit shutdowns**: 12-expert DirichletStacker disabled (only 2 inputs in prod = ML + BS, too sparse), BS fallback removed from decision path (`should_trade=False` if ML unavailable, line 944 `model.py`), kill switch + velocity trigger + settlement bus retry shipped.
- **Production model crypto_v16b**: 53 features (down from 104 via Boruta+RFE), BetaCal calibration, in-sample 84.49% acc / 0.934 AUC.

### What's silently broken

| Issue | Evidence | Impact |
|---|---|---|
| Daily ingest parquets frozen at **2026-03-22** despite timer firing | `data/*.parquet` mtimes for fear_greed, macro_*, coinmetrics_*, onchain_*, tvl, stablecoin_supply | 47 days of stale features feeding production predictions; macro/on-chain features effectively constant |
| `CryptoDomainPlugin.get_prediction_context()` never passes `coinmetrics_data` or `exchange_flow_data` to extractor | `src/sibyl/domains/crypto/plugin.py:64-171` populates prices/funding/OI/IV/macro/fear_greed/options but not these | ~5 feature methods (`_network_health_features`, exchange flows) silently NaN-default |
| CryptoQuant **disabled** (free tier covers only BTC OHLCV; all flow endpoints 403) | `cryptoquant_fetcher.py` has per-instance `_tier_locked` short-circuit added 2026-05-09 | All "exchange flow" features unreachable; never made it to model |
| Walk-forward IC = **−0.0218**, Sharpe **−0.365**, hit rate **48.1%** | `data/validation/crypto_v16b_walkforward.parquet`, `docs/decisions/crypto_v16b_validation_2026-04-24.md` | **Production model has no documented out-of-sample edge.** In-sample 84.49% acc is overfitting artifact |
| `sibyl-data-freshness-alert` timer exists but isn't catching the staleness | Stale parquets unflagged for 47 days | Monitoring blind spot |

### What's dormant

- **8/9 strategies disabled in `paper_crypto.toml`**: only DirectionalStrategy is enabled. MarketMaker (Avellaneda-Stoikov), MeanReversion, IntraMarketMicroArb, LongshotFader, CrossExchangeArb, ArbitrageStrategy, VRPHarvest, HybridStrategy — all implemented, zero activation.
- **5 OCaml options strategies**: VRP, delta hedge, covered call, vol arb, market maker. None wired to live crypto IPC.
- **12 DL experts** (TFT, Mamba, iTransformer, KAN, ChronosLite, …): infrastructure present, **0/12 trained** in v16b.
- **CryptoTournament**: registered (`tournament_registry.py:54,115`), baseline 0.75 / +0.005 delta / 4-week streak / DSR≥0.6, walk-forward 30d. **Zero challengers registered.** No `crypto.json` in `research/categories/`. AnomalyToTicketSubscriber doesn't enqueue crypto-specific tickets.

---

## Plan: Three Pillars

Sequential ordering matters — Pillar 1 unblocks Pillar 2, which unblocks Pillar 3. Don't reorder.

### Pillar 1 — Fix the pipes (Week 1, ~2-3 days)

**Goal: stop trading on 47-day-stale features. Get real data into the model.**

**1.1 Diagnose ingest staleness.** Why are parquets frozen at 2026-03-22 when `sibyl-ingest-crypto-daily.timer` fires daily? Likely candidates: (a) writes succeeding but to wrong path (gmk vs Mac mismatch — the parquets I'm seeing are local), (b) fetcher silently swallowing exception after 403/401, (c) write happens to `data/parquet/crypto/` on gmk but the model reads `data/`. Verify by SSHing to gmk (`ssh gmk`), running `ls -la /home/sibyl/sibyl/data/*.parquet` and `journalctl --user -u sibyl-ingest-crypto-daily.service -n 200`. **Critical files:** `src/sibyl/domains/crypto/data/ingest_cli.py`, `deploy/systemd-user/sibyl-ingest-crypto-daily.service`, `scripts/check-deploy-extras.sh`.

**1.2 Wire `coinmetrics_data` and `exchange_flow_data` into prediction context.** Edit `src/sibyl/domains/crypto/plugin.py:64-171`. After `ctx["fear_greed"] = ...`, add:
```python
ctx["coinmetrics_data"] = self._price_service.get_coinmetrics(asset)
ctx["exchange_flow_data"] = self._price_service.get_exchange_flow(asset)
ctx["defi_data"] = self._price_service.get_defi_metrics()
```
Verify the extractor's signature in `src/sibyl/domains/crypto/extractor.py` to confirm field names. Add unit test fixture in `tests/unit/domains/crypto/test_plugin_context.py`.

**1.3 Replace failed CryptoQuant with free-tier alternatives.** CryptoQuant Pro is ~$500/mo for the flow data; free alternatives that cover ~80% of the signal:
- **Etherscan API** (free, 5 calls/sec) for ERC-20 exchange flows — `src/sibyl/domains/crypto/data/etherscan_fetcher.py` (new)
- **Glassnode community** (free, daily resolution) for BTC realized cap, NUPL, SOPR
- **DefiLlama** (already wired but stale) for stablecoin supply changes — fix the daily refresh
- Keep CryptoQuant fetcher in code with `_tier_locked` short-circuit; document in `data/README.md` that it's paywalled.

**1.4 Wire freshness alerts properly.** `src/sibyl/monitoring/data_freshness_alert.py` should hard-fail any parquet > 24h old. Add a per-domain SLA table and route to webhook. Integration test: simulate stale parquet, assert alert fires.

**Verification for Pillar 1**:
- `ls -lat data/*.parquet` on gmk — all daily-cadence files within 36h
- `uv run pytest tests/unit/domains/crypto/test_plugin_context.py -v` passes with new fixtures
- Run `sibyl run --paper --domain crypto --dry-run` and inspect a single prediction: `coinmetrics_data` and `exchange_flow_data` should be non-empty in the logged context.

### Pillar 2 — Establish honest ground truth (Week 2, ~3-4 days)

**Goal: stop guessing whether the model has edge. Use the tournament infra you already built.**

**2.1 Create `research/categories/crypto.json`.** Mirror the structure of `equities.json`. Seed with 8-12 crypto-specific HYPOTHESIS entries (the 5 from the tournament audit are the starting point):
- Brier decomposition by confidence bucket (calibration vs refinement)
- Validator-outcome dataset SLA audit
- Cross-contract correlation under regime shifts (bull/bear/consolidation)
- Feature drift PSI on v16b inputs (60d windows)
- Venn-Abers online recalibration shadow test
- Funding-rate momentum overlay
- Realized-vs-implied vol skew as standalone signal
- On-chain whale-flow (Etherscan) as feature
- Microstructure imbalance + ML hybrid exit
- Fed-decision regime gating (hours-to-FOMC × prediction)

**2.2 Register 6 challenger variants in `CryptoTournament`.** All variants train on the same window; only the feature set or calibrator changes. This isolates lever effects:

| Challenger | Feature set | Calibrator | Hypothesis |
|---|---|---|---|
| `v17_price_only` | 14 price/vol features only | BetaCal | Baseline: how much does ANY non-price feature add? |
| `v17_macro` | price + macro (FRED) | BetaCal | Does macro context help binary outcome? |
| `v17_onchain` | price + on-chain (Glassnode + Etherscan) | BetaCal | Does on-chain add edge over price? |
| `v17_micro` | price + 6 microstructure features | BetaCal | Does intraday microstructure beat daily? |
| `v17_full` | all 53 v16b features | BetaCal | Does v16b reproduce — is anything broken? |
| `v17_full_vennabers` | all 53 v16b features | Venn-Abers | Does better calibration win even without new features? |

Register via `Tournament.register_challenger(ChallengerSpec(...))` in `src/sibyl/research/tournament_registry.py`. Run weekly walk-forward for 4-6 weeks. **Critical: if `v17_price_only` ties or beats `v17_full`, you've proven that all the non-price feature engineering is noise — that's a research conclusion, not a failure.**

**2.3 Wire crypto-specific anomaly→ticket routes.** Edit `src/sibyl/learning/anomaly_router.py`: add domain-specific thresholds for crypto (e.g., `CRYPTO_FUNDING_SPIKE_BPS = 50`, `CRYPTO_IV_REGIME_CHANGE_PCT = 25`). When triggered, enqueue a HYPOTHESIS ticket with `origin="crypto_anomaly"` so the next round of challengers can target the regime.

**2.4 Add a calibration dashboard panel.** Reliability diagram for crypto_v16b on the rolling 90d window (already have ECE in monitoring; just bind to the dashboard). This is the canary: if calibration drifts but overall Brier is flat, you'll see it here first.

**Verification for Pillar 2**:
- `sibyl tournament status crypto` shows 6 challengers + 1 baseline, with at least 1 weekly round recorded
- `select * from research_queue where domain='crypto' order by created_at desc limit 20;` shows fresh tickets
- Dashboard `/portal/crypto` shows reliability diagram + per-challenger leaderboard

### Pillar 3 — Activate dormant strategies (Week 3+, ongoing)

**Goal: trade more than one strategy. Use paper to learn which actually generates P&L without microstructure cost destroying it.**

The dormant strategies fall into three risk tiers. Activate one tier at a time, measure 4 weeks of paper P&L per strategy before promoting.

**Tier A — Microstructure-driven (lowest assumption stack):**

- **MarketMaker on Kalshi crypto contracts** with widest spreads (BTCD, ETH-monthly, FOMC-week BTC > $X). Avellaneda-Stoikov, conservative inventory limits ($25 paper capital, max 10 contracts/side). Add to `configs/paper_crypto.toml` strategy list. Why first: no directional view required; pure spread capture; fast feedback loop.
- **MeanReversion on BTC 5m bars** — already have intraday data via 2026-05-09 wiring. Bollinger 2σ entry, MA reversion exit, $25 paper. Why: tests whether the new 5m lane is signal or noise.

**Tier B — Cross-venue / cross-instrument arb:**

- **CrossExchangeArbStrategy on Kalshi↔Polymarket** for shared crypto events (e.g., "BTC > $X by Friday" listed on both). Polymarket.us is on waitlist but you can paper-shadow today using public Polymarket CLOB feed. Detection only at first; flip to paper-execute once spreads validated.
- **VRP on Deribit options via OCaml DX**. Wire IV + RV pipeline to `/tmp/sibyl-dx/` IPC. OCaml `vrp_strategy.ml` already exists and tested. Sell IV when `iv_rv_gap > X bps`. Why second tier: requires more plumbing (IPC, Greeks feed) but the strategy code is mature.

**Tier C — Model-dependent (only after Pillar 2 proves edge):**

- **Funding-rate momentum overlay** on DirectionalStrategy: when funding > +X bps, bias bullish; < −X bias bearish. New strategy class.
- **HybridStrategy** (directional + MM combined). Activate once both A.1 and the directional model show paper P&L > microstructure cost.

**Creative additions (the genuinely novel pieces):**

- **LLM-driven hypothesis generation loop.** Weekly: have Claude/Gemini consume the last 7 days of validator outcomes + lessons + market commentary, propose 3 new HYPOTHESIS tickets, auto-enqueue. The CryptoTournament evaluates them. If 1 in 10 produces a positive challenger, that's free alpha discovery. Implementation: extend the existing weekly synthesizer in `src/sibyl/learning/lessons.py` (already auto-enqueues HYPOTHESIS tickets per memory).
- **News→event mapping via existing RAG/chart-vision/on-chain LLM analyzers.** Per CLAUDE.md these analyzers exist in the crypto domain but aren't wired to signal generation. Pipe them into a feature: `news_event_signal = LLM_analyzer(news_window).signal_strength`. Add as challenger feature in v17 cohort.
- **Cross-domain alpha hand-off**: BTC realized vol → equities QQQ vol-targeting strategy (already in `shared/`, verify wiring). When crypto vol spikes, equity sizing dampens.
- **Microstructure exit on directional entries**: enter on ML signal, exit when order-book imbalance flips (uses the new kyle_lambda + hawkes features as exit signal, not entry signal). Cheap to test; existing infra.

**Verification for Pillar 3**:
- Each activated strategy has 4 weeks of paper P&L logged in `data/paper_state_crypto_<strategy>_*.json`
- `sibyl monitor strategy --domain crypto` shows P&L by strategy with cost decomposition
- Promotion gate: 4-week paper Sharpe > 0.5 *after* modeled microstructure cost (50-300 bps for crypto binaries) → eligible for shadow live

---

## Critical Files to Modify

| File | Pillar | Change |
|---|---|---|
| `src/sibyl/domains/crypto/plugin.py:64-171` | 1.2 | Wire coinmetrics + exchange_flow + defi to context |
| `src/sibyl/domains/crypto/data/ingest_cli.py` | 1.1 | Fix silent error swallowing on 403/401 |
| `src/sibyl/domains/crypto/data/etherscan_fetcher.py` | 1.3 | New fetcher for free on-chain flow |
| `src/sibyl/monitoring/data_freshness_alert.py` | 1.4 | Per-domain SLA + hard-fail on >24h staleness |
| `research/categories/crypto.json` | 2.1 | New file mirroring equities.json |
| `src/sibyl/research/tournament_registry.py` | 2.2 | Register 6 v17 challengers |
| `src/sibyl/learning/anomaly_router.py:77-226` | 2.3 | Add crypto-specific thresholds + routes |
| `configs/paper_crypto.toml` | 3.A | Enable MarketMaker + MeanReversion strategy entries |
| `src/sibyl/trading/festina/` | n/a | Out of scope — Festina is equities-only by ADR-002 |

## Existing Functions/Utilities to Reuse

- `Tournament.register_challenger()` + `ChallengerSpec` — already supports `source_ticket_id` linkage
- `LessonsStore.write()` (`src/sibyl/learning/lessons.py:116-150`) — for cross-side knowledge persistence
- `AnomalyToTicketSubscriber` — already routes; just needs crypto thresholds
- `deflated_sharpe_ratio()` — Bailey & López de Prado 2014 implementation already in tournament.py
- `EWMACorrelationTracker` — already used for BTC↔ETH; reusable for cross-asset cohorts
- `OptionsImpliedCalculator` — fully wired to Deribit summaries; just needs to be exposed as a challenger feature
- `MicroKyle/Hawkes` extractors — already producing 6 features in v16b; available as exit signals

## What's Out of Scope (explicit non-goals)

- **Reversing ADR-002.** Crypto remains research-only per the unanimous Gemini/GPT-5/Qwen consultation. This plan does NOT route live crypto orders.
- **Paid data subscriptions** (CryptoQuant Pro, Glassnode Plus, Coinglass). Free tier alternatives only unless you explicitly green-light a budget.
- **Festina mode for crypto.** Festina is the equities production loop. Crypto stays in the standard SettlementBus → online-learning loop.
- **OCaml DX deep-hedger training.** That's a separate workstream; defer until Pillar 2 proves there's something worth hedging.

## Verification (end-to-end)

1. **Data**: `ssh gmk 'ls -lat /home/sibyl/sibyl/data/*.parquet | head -20'` — all daily files within 36h
2. **Context**: `uv run python -c "from sibyl.domains.crypto.plugin import CryptoDomainPlugin; ..."` returns ctx with all 9 keys (prices, cross_asset, funding, OI, IV, macro, fear_greed, **coinmetrics_data, exchange_flow_data, defi_data**)
3. **Tests**: `uv run pytest tests/unit/domains/crypto/ -o "addopts=" -q` — 0 failures, +N new tests for plugin context wiring
4. **Tournament**: `uv run sibyl tournament status crypto` shows ≥6 challengers, ≥4 weekly rounds, with leaderboard ordered by mean Brier-skill
5. **Paper**: `journalctl --user -u sibyl-paper-crypto.service -n 100` shows trades from ≥2 strategies (DirectionalStrategy + MarketMaker) with per-strategy P&L attribution
6. **Dashboard**: `https://sibyl.oldham.io/portal/crypto` shows live reliability diagram, per-challenger leaderboard, 4-strategy P&L panel

## Risks & Tradeoffs

- **Pillar 1 might reveal that ingest never persisted writes on gmk** (Mac-vs-gmk path mismatch). If so, the staleness is not a bug in the fetcher but in the deploy unit's working directory or volume mount. Larger blast radius than expected; budget +1 day.
- **Pillar 2's tournament might confirm no edge exists** in the current crypto feature set — i.e., `v17_price_only` ties `v17_full`. That's a *valid research outcome*, not a failure. The plan accommodates this: we'd then enqueue qualitatively different hypothesis classes (cross-venue arb, microstructure-only, sentiment-only) rather than re-engineering features.
- **Pillar 3's MarketMaker on Kalshi crypto** may fail because Kalshi's spreads are wider than the audit suggested (10-15% claim) due to thin liquidity. If post-cost Sharpe is negative after 4 weeks, kill it; don't escalate. The discipline is "kill anything that doesn't beat costs in paper."
