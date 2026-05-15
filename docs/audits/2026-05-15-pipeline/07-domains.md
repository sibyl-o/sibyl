# 07 — Per-domain status

One row per domain × ADR-004 §7 promotion-gate readiness.

ADR-004 §7 gate (paper → shadow → live):
- **Paper soak**: 4-week minimum (28 days)
- **Settlement events**: 100+ recorded
- **Manual reconciliation**: operator-verified PnL match
- **Operator approval**: explicit `/promote_from_shadow` per ADR-005

## Crypto

| Aspect | Status |
|---|---|
| Production model | `crypto_v16b` · 53 features · 84.49% accuracy · 0.934 AUC · trained 2026-05-10 |
| Paper service | `deploy/systemd-user/sibyl-paper-crypto.service` + `sibyl-paper-crypto-v7.service` + `sibyl-paper-crypto-v9.service` |
| Data freshness | Daily timer + intraday 4h timer (PR #72 fix: single `asyncio.run`) |
| Tournament | 1 baseline registered (`scripts/seed_crypto_tournament_baseline.py`). 5 differentiated v17 challengers open. |
| Promotion gate readiness | **Not ready** — needs differentiated challengers to do meaningful tournament. Paper book live; settlement events accumulating. |
| Open blockers | Per-challenger inference (v17_macro / v17_onchain / v17_microstructure / etc) |
| Strategies | DirectionalStrategy + market makers + copy trader (Polymarket wallet mimicry) + cross-exchange arb |
| OCaml integration | `signal_consumer.ml` reads `edge_scanner_service.py` output via IPC; arb_executor.ml runs Kalshi↔Polymarket arb |
| ADR-004 §7 | **Not promoted** — paper soak ongoing |

## Equities

| Aspect | Status |
|---|---|
| Production model | `equities_v7` · 97 features · IC=0.139 · IR=1.056 · trained 2026-04-12 · **FROZEN** per ADR-002 |
| Shadow | `equities_v8c` · 102 features · IC=0.112 · soak since 2026-04-23 (22d in as of audit anchor) |
| Paper service | `sibyl-paper-equities.service` (user) + `sibyl-equities-paper.timer` |
| Festina runner | `sibyl-festina-run.timer` weekly + `sibyl-festina-execute.timer` post-run |
| Data freshness | Daily ingest 06:00 UTC + 11 sparse-source `.last_check` sidecars (PR #82/#84) |
| Tournament | `EquityTournament` (`research/tournament.py:224`) is the canonical impl. 4 candidates + 1 shadow tracked. |
| Promotion gate readiness | **Equities is production-promoted** (per ADR-004 §1 "Primary production"). v8c is in shadow soak; graduation gate ends ~2026-05-21. |
| Strategies | Festina (ADR-002) + Value (ValuePortfolioBuilder) + Options overlay (covered_call / csp via OCaml) + Futures (TSMOM + beta hedge — code present, runtime not wired) |
| OCaml integration | UW sources via `sibyl score-uw-*`; OCaml sources stubbed pending writer ship |
| ADR-004 §7 | **LIVE** for v7 |

## Weather

| Aspect | Status |
|---|---|
| Production model | `weather_v2` · 34 features · bias-corrected GFS-Ensemble · trained 2026-05-10 |
| Paper service | `deploy/systemd-user/sibyl-paper-weather.service` + `sibyl-paper-weather-fx.service` (system) |
| Data freshness | Fetch-on-demand inside paper trader loop (no dedicated ingest timer) |
| Tournament | Not implemented |
| Promotion gate readiness | Soak status unknown — need 100+ settlement events count from `paper_state` |
| Strategies | CycleSniper / HRRROverride / PairTrader / TailHarvester / PrecipTiming / WeatherMM |
| Scanners | Kalshi `weather/market_scanner.py` + IBKR ForecastEx `weather/forecastex_scanner.py` |
| ADR-004 §7 | **Not promoted** — paper soak ongoing |

## Economics

| Aspect | Status |
|---|---|
| Production model | **🚩 ALL DEPRECATED in JSON registry** (`economics_bayesian_v{1,2,3}` = deprecated). PG registry on gmk may differ; verify with `psql sibyl -c "SELECT model_id, status FROM model_registry WHERE domain='economics'"` |
| Paper service | `sibyl-paper-economics.service` (user) — `Restart=always`, currently running on gmk per audit doc |
| Data sources | FRED 22 series + FOMC text + FedWatch CME + consensus + nowcast |
| Tournament | Not implemented |
| Promotion gate readiness | **Blocked on registry inconsistency** — see T1 in `04-model-training.md` |
| Strategies | DirectionalStrategy with macro-rule-based + Bayesian (Stan) hybrid scoring. KXRATECUTCOUNT settler shipped 2026-05-10. |
| Kelly cap | Recently tuned: `kelly_fraction_cap = 0.10` (was 0.20 — reverted 2026-05-14 due to 1,250 risk_breach events/3 days). Audit TODO #30. |
| ADR-004 §7 | **Cannot evaluate** until registry is consistent |

## NFL

| Aspect | Status |
|---|---|
| Production model | `nfl_v3` · 418 features · 61.8% accuracy · trained 2026-05-10 |
| Paper service | `deploy/systemd-user/sibyl-paper-nfl.service` (likely; verify) |
| Data freshness | R-script ingest via `sibyl-ingest-nfl.timer` (user) |
| Tournament | Not implemented |
| Promotion gate readiness | Paper soak ongoing |
| Strategies | DirectionalStrategy + NFLFuturesModel (Elo+MC) for SB/conference/division contracts |
| Scanners | `nfl/market_scanner.py` for KXNFL contracts |
| Dedup | Scanner-level `dedupe_binary_pairs` + factory-level `dedupe_contract_ids_by_event` (CLAUDE.md "Correlated-Bet Trap") |
| ADR-004 §7 | **Not promoted** |

## MLB

| Aspect | Status |
|---|---|
| Production model | `mlb_v1` · 53 features · trained 2026-05-10 |
| Paper service | `deploy/systemd-user/sibyl-paper-mlb.service` |
| Data freshness | `sibyl-ingest-mlb.timer` (user) + `sibyl-mlb-on-completion.timer` (user) |
| Tournament | Not implemented |
| Promotion gate readiness | Paper soak ongoing |
| Strategies | DirectionalStrategy + MLB scanner |
| Scanners | `mlb/market_scanner.py` for KXMLB contracts |
| Dedup | Same dual-layer pattern as NFL |
| ADR-004 §7 | **Not promoted** |

## NHL

| Aspect | Status |
|---|---|
| Production model | `nhl_v1` · 54 features · trained 2026-05-10 |
| Paper service | `deploy/systemd-user/sibyl-paper-nhl.service` |
| Data freshness | `sibyl-ingest-nhl.timer` (system) + `sibyl-ingest-nhl-edge.timer` + `sibyl-nhl-on-completion.timer` (user) |
| Tournament | Not implemented |
| Promotion gate readiness | Paper soak ongoing |
| Strategies | DirectionalStrategy + NHLFuturesModel (Cup/conference/division MC bracket via Elo + nhl_standings top-4-per-division) |
| Scanners | `nhl/market_scanner.py` for KXNHLGAME/KXNHL contracts |
| ADR-004 §7 | **Not promoted** |

## Cross-cutting

```mermaid
flowchart TD
  subgraph LIVE["Live capital"]
    EQ[Equities v7 — Festina ADR-002 ]
  end
  subgraph SHADOW["Shadow soak"]
    V8C[equities_v8c — ends ~2026-05-21]
  end
  subgraph PAPER["Paper / autonomous"]
    CR[Crypto v16b]
    WE[Weather v2]
    EC[Economics ???]
    NF[NFL v3]
    ML[MLB v1]
    NH[NHL v1]
  end
  PAPER -->|ADR-004 §7 gate| SHADOW
  SHADOW -->|operator /promote_from_shadow| LIVE
```

## Findings

| # | Severity | Finding | Where |
|---|---|---|---|
| D1 | BLOCK_DEPLOY | Economics paper trader runs without a registered production model in JSON registry. See T1 in `04-model-training.md`. | `models/registry.json` |
| D2 | WARN | 6 of 7 domains are in paper-soak but no `paper_soak_progress` dashboard panel exists. Operator can't see at a glance how far each domain is along ADR-004 §7 (28d / 100 events / reconciliation / approval). Phase B item #4. | `monitoring/portal_routes.py`, ADR-004 §7 |
| D3 | WARN | Per-domain tournament missing for 6 of 7. Only equities has `EquityTournament` + `auto_promote_eligible`. Phase B item #2. | `research/tournament.py:224` |
| D4 | INFO | Sport domains (NFL/MLB/NHL) all use the dual-layer dedup pattern (scanner + factory). NFL and MLB contract IDs lack a date field so they pass through the string-level fallback unchanged — they rely entirely on scanner-level fix. Audit TODO if scanner is bypassed by a direct caller. | `domains/{nfl,mlb,nhl}/market_scanner.py`, `exchanges/kalshi/dedup.py` |
| D5 | INFO | Crypto: 1 baseline challenger registered for the tournament substrate. 5 differentiated v17 variants are an open thread per 2026-05-10 session log. The tournament substrate is ready but the model variants need to ship. | `scripts/seed_crypto_tournament_baseline.py` |
| D6 | INFO | Sports domains are the **lowest data-freshness urgency** — they tick on game completion via `*-on-completion.timer` rather than continuous ingest. This is the right shape; don't change. | `deploy/systemd-user/sibyl-*-on-completion.timer` |
