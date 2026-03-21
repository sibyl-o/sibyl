# Configs

Paper trading configuration profiles for local development and testing. Each TOML file defines a complete trading setup: risk limits, strategy parameters, domain selection, and trader behavior.

## Profiles at a Glance

```
  configs/
  ├── paper_crypto.toml        Crypto-only (v6), $10K bankroll, 30s poll
  ├── paper_crypto_v6.toml     Crypto v6 A/B control, isolated state
  ├── paper_crypto_v7.toml     Crypto v7 A/B experiment, isolated state
  ├── paper_crypto_v8.toml     Crypto v8 (CUSUM+TailGAN+TFT), isolated state
  ├── paper_crypto_v9.toml     Crypto v9 (uniqueness+denoise), isolated state
  ├── paper_crypto_v10.toml    Crypto v10 (118→32 Boruta, PBO 0.867), isolated state
  ├── paper_crypto_v11.toml    Crypto v11 (+ChronosLite+NeuralRegime+HMM), isolated state
  ├── paper_crypto_v12.toml    Crypto v12 (all 9 experts, 6 DL artifacts), isolated state
  ├── paper_crypto_v13.toml    Crypto v13 (60-feature, 7-expert stacker), isolated state
  ├── paper_crypto_dx.toml     Crypto + OCaml DX bridge, isolated state
  ├── live_crypto.toml         Crypto LIVE ($100 real money, conservative risk)
  ├── paper_economics.toml     Economics-only, $10K bankroll, 60s poll
  ├── paper_multi.toml         NFL + Crypto, $1K bankroll, 30s poll
  ├── paper_nfl.toml           NFL game-level, $1K bankroll, 5s poll
  ├── paper_nfl_futures.toml   NFL futures (Elo+MC), $1K bankroll, 30s poll
  ├── paper_mlb.toml           MLB game-level, $1K bankroll
  ├── paper_nhl.toml           NHL game-level, $1K bankroll
  ├── paper_weather_v1.toml    Weather v1 (bias-corrected GFS), $1K bankroll
  ├── paper_weather_v2.toml    Weather v2 (ensemble + strategies), $1K bankroll
  ├── paper_equities.toml      Equities (Claude analyst + XGBoost), $15K bankroll
  ├── paper_all_domains.toml   All 7 domains, $20K bankroll, multi-domain
  └── paper_copy_trader.toml   Copy trader (Polymarket wallet mirroring), $100 bankroll
```

## Profile Comparison

| Config | Domain(s) | Bankroll | Max Daily Loss | Kelly Cap | Poll Interval | Contracts |
|--------|-----------|----------|----------------|-----------|---------------|-----------|
| `paper_crypto` | crypto (v6) | $10,000 | 10% | 0.15 | 30s | auto-generated |
| `paper_crypto_v6` | crypto (v6) | $10,000 | 10% | 0.15 | 30s | auto-generated |
| `paper_crypto_v7` | crypto (v7) | $10,000 | 10% | 0.15 | 30s | auto-generated |
| `paper_crypto_v8` | crypto (v8) | $10,000 | 10% | 0.15 | 30s | auto-generated |
| `paper_crypto_v9` | crypto (v9) | $10,000 | 10% | 0.15 | 30s | auto-generated |
| `paper_crypto_v10` | crypto (v10) | $10,000 | 10% | 0.15 | 30s | auto-generated |
| `paper_crypto_v11` | crypto (v11) | $10,000 | 10% | 0.15 | 30s | auto-generated |
| `paper_crypto_v12` | crypto (v12) | $10,000 | 10% | 0.15 | 30s | auto-generated |
| `paper_crypto_v13` | crypto (v13) | $10,000 | 10% | 0.15 | 30s | auto-generated |
| `paper_crypto_dx` | crypto (DX) | $10,000 | 10% | 0.15 | 30s | auto-generated |
| `live_crypto` | crypto (v9) | **$100** | **1%** | **0.10** | 60s | real only |
| `paper_economics` | economics | $10,000 | 5% | 0.10 | 60s | manual list |
| `paper_multi` | nfl, crypto | $1,000 | 5% | 0.12 | 30s | manual list |
| `paper_nfl` | nfl | $1,000 | 5% | 0.25 | 5s | manual list |
| `paper_nfl_futures` | nfl (futures) | $1,000 | 5% | 0.15 | 30s | manual list |
| `paper_mlb` | mlb | $1,000 | 5% | 0.15 | 30s | manual list |
| `paper_nhl` | nhl | $1,000 | 5% | 0.15 | 30s | manual list |
| `paper_weather_v1` | weather (v1) | $1,000 | 5% | 0.15 | 30s | auto-generated |
| `paper_weather_v2` | weather (v2) | $1,000 | 5% | 0.15 | 30s | auto-generated |
| `paper_equities` | equities | $15,000 | 5% | 0.10 | 300s | universe scan |
| `paper_all_domains` | all 7 | $20,000 | 10% | 0.15 | 30s | mixed |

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

## VPIN Gate

The VPIN (Volume-Synchronized Probability of Informed Trading) gate is **disabled** (`enforce_vpin_gate = false`) in paper configs v8–v12. Paper clients only see the trader's own fills — no simulated market flow — so VPIN always reads 1.000 imbalance (100% toxic), blocking all trades. Live config keeps `enforce_vpin_gate = true` since real market flow provides meaningful toxicity signals.

| Config | VPIN Gate |
|--------|-----------|
| `paper_crypto_v6/v7` | `true` (legacy, pre-fix) |
| `paper_crypto_v8–v13` | `false` |
| `live_crypto` | `true` |

## Production Configs

Production config templates live in `deploy/`:
- `deploy/config.prod.toml` -- live trading (NFL + crypto)
- `deploy/config.paper-crypto.toml` -- production paper trading on mini PC

These reference `/opt/sibyl/shared/` paths and read secrets from `/etc/sibyl/env` via systemd `EnvironmentFile`.
