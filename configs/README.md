# Configs

Paper trading configuration profiles for local development and testing. Each TOML file defines a complete trading setup: risk limits, strategy parameters, domain selection, and trader behavior.

## Profiles at a Glance

```
  configs/
  ├── paper_crypto.toml        Crypto-only (v16b), $10K bankroll, 30s poll
  ├── paper_crypto_v11.toml    Crypto v11 (+ChronosLite+NeuralRegime+HMM), isolated state
  ├── paper_crypto_v14.toml    Crypto v14 A/B experiment, isolated state
  ├── paper_crypto_v17_cohort.toml  Crypto v17 challenger cohort declaration — SUBSTRATE ONLY (no bankroll/risk knobs; not a runnable trading profile), shadow-only, superseded by v18 (2026-07-21, see docs/superpowers/specs/2026-07-21-crypto-rv-overlay-design.md)
  ├── paper_crypto_dx.toml     Crypto + OCaml DX bridge, isolated state
  ├── live_crypto.toml         Crypto LIVE ($100 real money, conservative risk)
  ├── paper_economics.toml     Economics-only, $10K bankroll, 60s poll
  ├── paper_multi.toml         NFL + Crypto, $1K bankroll, 30s poll
  ├── paper_nfl.toml           NFL game-level, $1K bankroll, 5s poll
  ├── paper_nfl_futures.toml   NFL futures (Elo+MC), $1K bankroll, 30s poll
  ├── paper_mlb.toml           MLB game-level, $1K bankroll
  ├── paper_nhl.toml           NHL game-level, $1K bankroll
  ├── paper_weather_v1.toml    Weather v1 (bias-corrected GFS), $5K bankroll
  ├── paper_weather.toml       Weather v2 directional book, $1K bankroll. gmk runs /etc/sibyl/paper_weather.toml, which differs from this file only in its line-2 usage comment (sha256 c407ef9a… there, e1dbc26f… here; read 2026-10-03T17:49Z)
  ├── paper_weather_ensemble.toml  Weather ensemble book (`--strategy weather_ensemble`): 4 children via SignalEnsemble, tail_harvester excluded (#2466), $1K bankroll
  ├── paper_equities.toml      Equities (Claude analyst + LightGBM), $25K bankroll
  ├── paper_all_domains.toml   All 7 domains, $5K bankroll, multi-domain
  └── paper_copy_trader.toml   Copy trader (Polymarket wallet mirroring), $100 bankroll
```

> The directory also contains many additional profiles not enumerated above —
> options/DX strategy configs (`paper_alpaca_*`, `paper_deribit`, `paper_kalshi_dx`,
> `paper_ibkr_dx`, `paper_vrp`, `paper_harvester`), venue configs (`paper_public`,
> `paper_kraken`, `paper_all_venues`), equities horizon sweeps
> (`paper_equities_{30,60,90,120,250}d`, `paper_equities_alpaca`, `paper_equities_v8c`),
> shadow/cohort configs (`shadow_crypto_v16b`, `paper_nfl_cohort`), and infra configs
> (`allocation`, `architect`, `autopilot`, `supervisor`, `tournament`, `watchdog`,
> `cross_domain_priors`, `research_sources`, `strategy_manifest` — the Phase-4
> pre-registration manifest for the 12 measured paper sleeves, fail-closed loader
> `trading/sleeves/manifest.py`, etc.). Run `ls configs/*.toml` for the full list.

## Profile Comparison

| Config | Domain(s) | Bankroll | Max Daily Loss | Kelly Cap | Poll Interval | Contracts |
|--------|-----------|----------|----------------|-----------|---------------|-----------|
| `paper_crypto` | crypto (v16b) | $10,000 | 10% | 0.15 | 30s | auto-generated |
| `paper_crypto_v11` | crypto (v11) | $10,000 | 10% | 0.15 | 30s | auto-generated |
| `paper_crypto_v14` | crypto (v14) | $10,000 | 10% | 0.15 | 30s | auto-generated |
| `paper_crypto_dx` | crypto (DX) | $10,000 | 10% | 0.15 | 30s | auto-generated |
| `live_crypto` | crypto (v16b) | **$100** | **1%** | **0.10** | 60s | real only |
| `paper_economics` | economics | $10,000 | 5% | 0.10 | 60s | manual list |
| `paper_multi` | nfl, crypto | $1,000 | 5% | 0.12 | 30s | manual list |
| `paper_nfl` | nfl | $1,000 | 5% | 0.25 | 5s | manual list |
| `paper_nfl_futures` | nfl (futures) | $1,000 | 5% | 0.15 | 30s | manual list |
| `paper_mlb` | mlb | $1,000 | 5% | 0.15 | 30s | manual list |
| `paper_nhl` | nhl | $1,000 | 5% | 0.15 | 30s | manual list |
| `paper_weather_v1` | weather (v1) | $5,000 | 5% | 0.10 | 300s | auto-generated |
| `paper_weather` | weather (v2) | $1,000 | 10% | 0.15 | 300s | auto-generated |
| `paper_weather_ensemble` | weather (ensemble) | $1,000 | 10% | — (not set) | 300s | auto-generated |
| `paper_equities` | equities | $25,000 | 5% | 0.10 | 86400s (daily) | universe scan |
| `paper_all_domains` | all 7 | $5,000 | 5% | 0.12 | 30s | mixed |

## Usage

```bash
# Run with a specific config profile
uv run sibyl run --paper --config configs/paper_crypto.toml --domain crypto

# Economics (requires FRED_API_KEY in .env)
uv run sibyl run --paper --config configs/paper_economics.toml --domain economics

# Multi-domain
uv run sibyl run --paper --config configs/paper_multi.toml --domain nfl,crypto
```

## TOML Structure

All config files follow this schema:

```toml
paper_mode = true                          # Paper vs live trading

[risk]
bankroll_cents = 1_000_000                 # All monetary values in cents
max_daily_loss_pct = 0.10                  # Kill switch trigger
max_drawdown_pct = 0.10                    # Max peak-to-trough drawdown
max_consecutive_errors = 10                # Error threshold before pause
max_total_exposure_pct = 0.50              # Portfolio-wide exposure limit
max_position_pct = 0.10                    # Per-position size limit
enforce_feature_health = false             # Feature health gate (needs live data)
enforce_kill_switch = true                 # Daily loss kill switch
enforce_position_limits = true             # Position sizing limits
enforce_vpin_gate = false                  # VPIN gate (false for paper — see below)

[strategy.directional]
enabled = true
min_edge_cents = 5                         # Minimum edge to trade (5 = 5%)
max_contracts_per_signal = 100             # Position size cap
kelly_fraction_cap = 0.15                  # Kelly fraction ceiling
use_meta_labeling = false                  # MetaLabeler profitability gate
min_meta_prob = 0.40                       # MetaLabeler threshold
prediction_cache_seconds = 60              # Avoid redundant predictions
cooldown_seconds = 30                      # Time between re-evaluating same contract
group_kelly_cap = 0.12                     # Per-asset Kelly budget (BTC or ETH)
portfolio_kelly_cap = 0.20                 # Cross-asset Kelly budget
cross_group_correlation = 0.70             # Assumed BTC/ETH correlation

[monitoring]
log_trades = true
log_dir = "logs/trading"                   # JSONL trade logs

[domains.crypto]                           # Enable specific domains
enabled = true
model_dir = "models/crypto_v6"
price_interval = "1h"                      # OHLCV bar interval

[trader]
mode = "paper"
poll_interval_seconds = 30.0               # Main loop cycle time
auto_generate_contracts = true             # Generate tickers from spot prices
contract_refresh_interval_seconds = 3600.0 # Refresh auto-generated contracts
checkpoint_path = "data/paper_state.json"  # State persistence for crash recovery
empty_cycle_warn_threshold = 10            # Warn after N empty cycles
```

## Profile Details

### paper_crypto.toml
Primary development profile. Auto-generates BTC/ETH contract tickers from spot prices. Aggressive parameters for testing signal flow. Correlation-aware Kelly sizing (BTC/ETH group cap 12%, portfolio cap 20%).

### paper_economics.toml
Rule-based model (no ML). Manually specified macro contract IDs (CPI, GDP, PAYROLLS, RATE_CUTS). Conservative Kelly (0.10) and lower exposure (30%). Requires `FRED_API_KEY` in `.env`.

### paper_multi.toml
Multi-domain simultaneous trading. Tests DomainRegistry routing with both NFL futures and crypto binary contracts. Conservative sizing across domains.

### paper_nfl.toml
NFL game-level predictions using XGBoost v3. Fast 5s poll interval for testing. Meta-labeling enabled (profitability gate at 0.40). Uses NFL win contracts.

### paper_nfl_futures.toml
NFL futures using Elo + Monte Carlo model. Slow-moving contracts (season-long). 1-hour prediction cache. Covers Super Bowl, AFC, and NFC championship markets.

## Risk Fractions Are Fractions, Not Percents

Every `[risk]` sizing cap — `max_position_pct`, `max_exposure_pct`,
`max_concentration`, `max_underlying_pct`, `min_margin_reserve_pct`,
`max_total_exposure_pct`, `max_daily_loss_pct`, `max_drawdown_pct`,
`max_rolling_realized_loss_pct`, `max_correlation_pct`, `drawdown_target_pct`,
and the four `margin_*_pct` knobs — is a **fraction in (0, 1]**, never a whole
percent. Both consumers agree: `config/schema.py` defaults them as fractions
(0.50 / 0.10 / 0.20) and the OCaml path parses with a bare `Float.of_string` and
no `/100`, then multiplies equity by the value directly
(`ocaml/lib/risk/position_limits.ml`, own default 0.15).

14 OCaml-consumed configs (`paper_alpaca_*`, `paper_ibkr_dx`, `paper_kalshi_dx`)
nonetheless shipped whole numbers — `max_position_pct = 8.0`,
`max_exposure_pct = 40.0`, up to `70.0` — so the effective caps were 800%–7000%
of equity and **the position and exposure limits never bound at any equity
value** (on the shared ~$100k Alpaca paper account, `40.0` is a $4,000,000
ceiling). Fixed in #1863; it was the missing half of the M2 root cause.

What made it survive review is that the two conventions sit side by side inside
one block: `paper_alpaca_butterfly.toml` wrote `max_position_pct = 8.0` two
lines from `max_daily_loss_pct = 0.03`, which genuinely IS a fraction. So the
guard is mechanical, not visual — `scripts/check_risk_pct_units.py` (in
`just pre-push` and CI) fails closed on any `[risk]` fraction key outside
(0, 1], on a quoted `"8.0"` (a string to every TOML reader, so the consumer
silently falls back to its default), and on an unparseable file. It scans BOTH
`configs/` and `ocaml/configs/`. **Not** every `*_pct` in the tree is a
fraction — `min_options_divergence_pct` defaults to `8.0` and is a real
percentage, and `strategy_manifest.toml`'s `[[strategy]]` rows use percent
`max_drawdown_pct` (divided by 100 in `trading/sleeves/kill_criteria.py`) —
which is why the lint is an allowlist scoped to `[risk]` sections rather than a
name pattern.

## VPIN Gate

The VPIN (Volume-Synchronized Probability of Informed Trading) gate (`enforce_vpin_gate`) can over-block in paper mode: paper clients only see the trader's own fills — no simulated market flow — so VPIN can read 1.000 imbalance (100% toxic), blocking all trades. Live config keeps `enforce_vpin_gate = true` since real market flow provides meaningful toxicity signals. Check each config's `[risk]` block (`grep enforce_vpin_gate configs/*.toml`) for the current setting.

## Production Configs

Production config templates live in `deploy/`:
- `deploy/config.prod.toml` -- live trading (crypto; its `[domains.nfl]` is disabled)
- `deploy/config.paper-crypto.toml` -- production paper trading on mini PC
- `deploy/config.paper-equities.toml` -- production paper trading for equities

These reference `/opt/sibyl/shared/` paths and read secrets from `/etc/sibyl/env` via systemd `EnvironmentFile`.
