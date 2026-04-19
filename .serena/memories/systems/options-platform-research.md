# Options Trading Platform Research (2026-04-11)

## Key Findings

### OCaml Engine (Keep It)
- 87 lib files, 1131 tests, mature and battle-tested
- Full pricing: BS, SVI (Gatheral 2004), SABR (Hagan 2002), Heston (Albrecher 2007), Rough Heston (El Euch 2019)
- 7 strategies: delta hedge (Whalley-Wilmott), vol arb, A-S market maker, deep hedger (Bühler 2019 NN), covered call (Israelov-Nielsen), edge harvester, copy trader
- OCaml is 18-60x faster than Python for numerical computation
- Jane Street runs entire operation on OCaml — right tool for derivatives pricing
- IPC architecture (Python ML → OCaml pricing) is sound

### 5 Gaps to Close
1. **IPC schema mismatch**: Python OptionsSignal ≠ OCaml MLSignal (different fields)
2. **No signal → execution path**: OptionsSignalGenerator writes IPC, nothing calls PublicClient
3. **VRPHarvestStrategy wrong type**: Produces Side.YES/NO (prediction market), not OptionsSignal
4. **Fetchers Alpaca-only**: expiration_date_gte/lte API ≠ Public.com single-date API
5. **UW untrained**: 22 features declared, model trained without them

### UW API ($125/month)
- 100+ endpoints: options flow, dark pool, congress, insider, GEX, short interest
- Python SDK: `unusualwhales-python-client` on PyPI
- Already integrated: 4 fetchers, 22 features, wired into ingestion pipeline
- Highest-value: options flow alerts, dark pool prints, GEX levels, congressional trades
- Rate limit: 120 req/min (our client uses 108/min = 1.8 req/s)

### Public.com Options
- Commission-free + REBATES ($0.06-$0.18/contract paid TO you)
- Multi-leg up to 4 legs (iron condors, butterflies)
- Preflight API, Greeks endpoint, cancel-and-replace for options
- Limit orders only for multi-leg (no market/stop for spreads)
- Levels: L1=covered calls/CSP, L2=long options, L3=spreads, L4=naked

### Best Strategies for Sibyl
- Covered calls on existing positions (LOW conviction → sell calls)
- Wheel strategy (CSP → assignment → CC cycle)
- Credit spreads (IV Rank > 50 + directional forecast)
- Iron condors (range-bound + high IV)
- VRP harvesting (systematic vol premium capture with regime gating)
