# Crypto NaN upstream-data scope (2026-05-26)

Plan for closing the **130/214 NaN floor** that blocks
PredictionQualityGate on every crypto signal. Per the 2026-05-25
diagnostic (see `~/.claude/projects/-Users-dro-rice-sibyl/memory/project_crypto_nan_not_wiring_2026-05-25.md`),
this is **not** a plugin-wiring fix —
`load_supplementary_context()` already lands every dict the
extractor consumes. The work is upstream-data, split into three
independent streams.

## Stream A — Coin Metrics list correction (1 PR, ~30 min)

**Finding (2026-05-26):** Three metrics on the cohort daemon's
`_COINMETRICS_METRICS` list — `NVTAdj`, `CapRealUSD`, `SplyActPct` —
moved to Coin Metrics' **paid** tier on 2026-05-09. The fetcher
already documents this (`coinmetrics_fetcher.py:12-16`) and dropped
them from `COINMETRICS_METRICS`. Callers were not updated. The
parquets on gmk are 0-row by design.

Three of the 130 NaN features are pinned to this gap:
`nvt_ratio`, `realized_cap_change_30d`, `supply_active_pct`.

**Fix:** Update the constant in two places to match the fetcher's
free-tier list:

- `src/sibyl/domains/crypto/cohort_shadow_daemon.py` —
  `_COINMETRICS_METRICS` → `("AdrActCnt", "CapMVRVCur")` (drop the 3
  paid metrics).
- `src/sibyl/domains/crypto/data/store_loaders.py` — `_CM_METRICS`
  (or equivalent) → same shape.

Then either: (a) delete the corresponding feature computations in
the extractor (silent NaN, but the gate counts them); or (b) leave
them — they'll continue to surface as NaN but with one named source
(less confusing during audit).

**Decision needed:** prefer (a) — every feature the extractor
declares should be sourced from a live feed or paid tier we've
committed to.

**Effort:** ≤30 min coding + 1 cycle on gmk to verify NaN ratio
drops by ~3 features (130 → 127).

## Stream B — Crypto vol surface IPC writer (mirror Festina #160/#162)

**Finding:** 8+ NaN features depend on a fitted vol-surface
(`vol_surface_atm_level`, `vol_surface_skew`, `vol_surface_curvature`,
`vol_surface_min_variance_moneyness`, `vol_surface_smile_width`,
`vol_surface_term_slope`, `vol_surface_power_law_gamma`,
`vol_surface_vol_of_vol`). Plus `implied_vol`, `iv_skew_25d`,
`iv_term_structure`, `vrp_*` (3), `implied_skewness_25d`, `net_vega`,
`atm_theta_avg` — ~16 features total.

The Festina substrate (PR #160/#162) ships
`sibyl-dx-festina-writer.timer` that writes JSON IPC at
`${IPC_BASE_DIR}/{vol_term,vrp,stress_headroom}.json` from a
calibrated SVI surface. Crypto needs the analogous writer for BTC +
ETH chains (Deribit live, free).

**Substrate to mirror:**
- `ocaml/lib/trading/festina_writer.ml` — calibrated SVI + JSON emit
- `sibyl-dx-festina-writer.timer` — 22:15 ET daily systemd timer
- IV inversion fallback (`live_surface.ml::effective_iv`) — already
  exists, BS-inverts when chain `iv=0` (free Alpaca)

**Crypto twist:** Deribit IV is reliable; no inversion fallback
needed for the primary path. Twin writer:
- Path: `${IPC_BASE_DIR}/crypto_{btc,eth}_{vol_term,vol_surface}.json`
- Cadence: every 5 min during US hours (crypto runs 24/7 but
  Deribit liquidity is concentrated around US/EU sessions)

**Effort:** 1 OCaml writer + 1 systemd timer + 1 store_loader entry
to read the JSON back into Python context. ~1 day of work.
Unblocks ~16 features.

## Stream C — Orphan feeds (per-feed scoping)

Seven feature groups have no producer wired:

| Feed prefix | Features | Source | Acquisition cost |
|---|---|---|---|
| `fomc_*` (2) | `fomc_hawkish_score`, `fomc_surprise_delta` | shared FOMC calendar + RoBERTa stress | Wired in economics domain — just needs cross-domain plumbing |
| `news_*` (2) | `news_sentiment_score`, `news_sentiment_volume` | crypto-specific news RSS + LLM scorer | New ingest pipeline |
| `social_*` (2) | `social_sentiment_*` | Reddit/Twitter sentiment | New ingest |
| `mev_*` (3) | MEV bot activity proxies | Etherscan + Flashbots feed | New ingest |
| `scof_*` (2) | sCOF (stablecoin order flow) | Custom — needs spec | Research item |
| `ocaml_*` (2) | OCaml-side derivatives signals | Existing `sibyl-dx` engine | IPC bridge only |
| `dex_*` (2) | DEX flow / Uniswap volume | The Graph subgraph | New ingest |
| `hmm_*` (3) | `hmm_regime`, `hmm_bull_prob`, `hmm_bear_prob` | Existing `HMMDetector` | Wired in model.py:1130 — context plumbing only |

**Quick wins (no new ingestion):**
- `hmm_*` (3) — wire `hmm_regime` dict into ctx (model.py:1130 already
  computes it for the DX bridge but doesn't store back in context).
- `ocaml_*` (2) — read from existing `sibyl-dx` IPC files.
- `fomc_*` (2) — pull from economics domain via cross-domain priors
  (substrate landed in PR #371).

Together: ~7 features for a few hours of plumbing.

**Medium effort (new ingest pipelines, 1-2 days each):**
- `news_*`, `social_*`, `dex_*` — each is its own fetcher + parquet
  store + extractor connector.

**Defer:**
- `scof_*` — needs research spec first; flag as deprecated if no
  longer relevant.
- `mev_*` — only valuable if the strategy actually trades on MEV
  flow; if not, drop the features.

## Suggested sequencing

| PR | Streams | Features unblocked (est) | Effort |
|----|---------|--------------------------|--------|
| Day 1 | A | 3 | 30 min |
| Day 1 | C/quick (hmm, ocaml, fomc) | 7 | 4 hours |
| Day 2-3 | B (vol-surface writer) | 16 | 1 day |
| Day 4-7 | C/medium (news + social + dex) | 6 | 3 days |
| Day 7+ | C/defer (mev, scof) | 5 | TBD per research |

After streams A + B + C/quick land, NaN ratio expectation: ~130 - 26
= **104/214 = 49%**. Still above the 30% threshold; need streams
C/medium too.

After all of A + B + C land: ~130 - 37 = **93/214 = 43%**. Still
gated. Indicates the 214-feature schema also contains stale features
that should be retired in a v17 refresh, or the extractor needs
hard-fill rules for known-non-trading-relevant features.

## Decision points

Before starting:
1. Are NVTAdj/CapRealUSD/SplyActPct strategically valuable enough to
   pay Coin Metrics? If yes, set `COINMETRICS_API_KEY` in the env
   instead of dropping them.
2. Is the `scof_*` family load-bearing for any current model? If no,
   delete the feature definitions.
3. Should the v17 cohort refresh strip declared-but-never-trading
   features from the schema, or do we treat them as "ready when
   ingest catches up"?

These three calls should be the first move; everything else flows
from them.

## See also

- Diagnostic script (re-runnable):
  `/Users/dro/.claude/projects/-Users-dro-rice-sibyl/memory/project_crypto_nan_not_wiring_2026-05-25.md`
- Festina writer pattern: `ocaml/lib/trading/festina_writer.ml`, PRs #160 and #162
- ADR-006 §C12 — production-health gate (depends indirectly on
  feature_nan_ratio so signals start flowing)
