# Scripts

Utility and diagnostic scripts for development, debugging, and Polymarket wallet operations. Not part of the main `sibyl` CLI -- these are standalone Python scripts run directly.

## Script Inventory

| Script | Purpose | Usage |
|--------|---------|-------|
| `diagnose_paper.py` | Trace why paper trading produces zero signals | `uv run python scripts/diagnose_paper.py` |
| `run_diag_trader.py` | Run paper trader for 3 cycles with DEBUG logging | `uv run python scripts/run_diag_trader.py` |
| `validate_dirichlet.py` | Validate Dirichlet stacking vs ML-only/BS-only baselines | `uv run python scripts/validate_dirichlet.py` |
| `setup_polymarket_creds.py` | Generate Polymarket API creds from Polygon wallet key | `python scripts/setup_polymarket_creds.py` |
| `test_polymarket_connection.py` | Validate Polymarket API credentials and connectivity | `uv run python scripts/test_polymarket_connection.py` |
| `return_funds_to_ledger.py` | Send USDC + POL from hot wallet back to Ledger | `uv run python scripts/return_funds_to_ledger.py` |
| `swap_usdc_to_usdce.py` | Swap native USDC to USDC.e via ParaSwap (Polymarket requires USDC.e) | `uv run python scripts/swap_usdc_to_usdce.py` |
| `compare_paper.py` | Compare paper trading results across model versions | `uv run python scripts/compare_paper.py` |
| `migrate_registry.py` | Migrate research registry from single JSON to per-category files | `uv run python scripts/migrate_registry.py` |
| `economics_edge_scan.py` | Live edge comparison: model prob vs Kalshi market price for economics contracts | `uv run python scripts/economics_edge_scan.py --min-edge 3` |
| `analyze_vrp_history.py` | Historical VRP analysis from local VIX+SPY parquets (regime patterns, signal frequency) | `uv run python scripts/analyze_vrp_history.py` |

## Categories

### Diagnostics

Scripts for debugging the paper trading pipeline:

- **`diagnose_paper.py`** -- Simulates one prediction+pricing cycle end-to-end, printing what each component (data fetcher, price service, model, strategy) produces. Used to trace zero-signal bugs.

- **`run_diag_trader.py`** -- Runs the actual LiveTrader for 3 cycles with DEBUG logging enabled on key modules (directional strategy, price feed, paper client). Useful for seeing the full async flow.

- **`validate_dirichlet.py`** -- Runs CryptoBacktester comparing Dirichlet-combined predictions against ML-only and BS-only. Exits 0 if both Brier and Kelly ROI improve, 1 otherwise.

### Polymarket Wallet Operations

Scripts for managing the Polymarket hot wallet on Polygon:

- **`setup_polymarket_creds.py`** -- One-time setup. Prompts for your Polygon private key, derives CLOB API credentials (apiKey, secret, passphrase) via L1 auth, prints env vars for `.env`.

- **`test_polymarket_connection.py`** -- 5-stage connectivity test: env vars present, Gamma API (public), CLOB API (public orderbook), authenticated balance, authenticated positions.

- **`return_funds_to_ledger.py`** -- Sends all native USDC and remaining POL (minus gas) back to the Ledger Polygon address. Dry-run by default, `--execute` to send.

- **`swap_usdc_to_usdce.py`** -- Polymarket requires bridged USDC.e, not native USDC. Uses ParaSwap aggregator API (no API key) to find the best DEX route. Dry-run by default, `--execute` to swap. Optional `--amount` to swap partial balance.

### Safety

The wallet scripts (`return_funds_to_ledger.py`, `swap_usdc_to_usdce.py`) default to **dry-run mode** and require explicit `--execute` to perform transactions.
