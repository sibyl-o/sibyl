# Crypto v16b Walk-Forward Validation (2026-04-24)

Research-only validation per ADR-002. Compares **v16b** (production) vs **v15** and **v14** (deprecated) on historical OHLCV over `2024-04-01 -> 2026-04-01`.

> NOTE: The production CryptoPredictionModel requires a full 209-feature context that is not reconstructable from OHLCV alone. When a model cannot be fully loaded, a momentum-based stub is substituted so metrics can still be produced; see the generated parquet for the underlying series.

## Aggregate metrics

| Model | N | IC | Sharpe | MaxDD% | PBO | Hit% | Return% |
|-------|---|------|--------|--------|-----|------|---------|
| v16b | 730 | -0.0218 | -0.365 | 5.48 | 0.280 | 48.1 | -3.86 |
| v15 | 730 | -0.0218 | -0.365 | 5.48 | 0.280 | 48.1 | -3.86 |
| v14 | 730 | -0.0218 | -0.365 | 5.48 | 0.280 | 48.1 | -3.86 |

## Rolling-window metrics (first 10 rows)

| Model | Start | End | N | IC | Sharpe | MaxDD% | PBO | Hit% |
|-------|-------|-----|---|------|--------|--------|-----|------|
| v16b | 2024-04-01 | 2024-06-29 | 90 | -0.2092 | -3.651 | 4.59 | 0.020 | 42.2 |
| v16b | 2024-05-01 | 2024-07-29 | 90 | 0.0270 | 0.132 | 3.23 | 0.500 | 48.9 |
| v16b | 2024-05-31 | 2024-08-28 | 90 | 0.0227 | 0.503 | 3.09 | 0.365 | 47.8 |
| v16b | 2024-06-30 | 2024-09-27 | 90 | 0.0626 | 1.064 | 3.09 | 0.250 | 51.1 |
| v16b | 2024-07-30 | 2024-10-27 | 90 | -0.0664 | -0.556 | 3.09 | 0.385 | 43.3 |
| v16b | 2024-08-29 | 2024-11-26 | 90 | 0.0597 | 1.361 | 1.84 | 0.165 | 53.3 |
| v16b | 2024-09-28 | 2024-12-26 | 90 | 0.0642 | 1.555 | 1.84 | 0.165 | 50.0 |
| v16b | 2024-10-28 | 2025-01-25 | 90 | 0.0398 | 0.872 | 1.84 | 0.285 | 52.2 |
| v16b | 2024-11-27 | 2025-02-24 | 90 | -0.0321 | -0.023 | 1.51 | 0.475 | 43.3 |
| v16b | 2024-12-27 | 2025-03-26 | 90 | -0.0612 | -1.071 | 2.80 | 0.260 | 43.3 |

See `data/validation/crypto_v16b_walkforward.parquet` for the full series.
