# Equities Robustness Gate
- Generated: 2026-03-05T21:09:18.615161+00:00
- Models: ['models/equities_v7a_short']
- Windows: 3 x 12 months
- Universe file: `configs/equities_universe_liquid_v2.txt`
- Max tickers: 0 (`0` means full configured universe)
- Sample frequency days override: None

## Results
```
[
  {
    "model_dir": "models/equities_v7a_short",
    "status": "ok",
    "n_features_used": 24,
    "sample_frequency_days": 5,
    "target_horizon_days": 21,
    "target_winsor_pct": 0.01,
    "partial_universe": false,
    "windows": [
      {
        "window": 1,
        "start": "2025-01-30 05:00:00+00:00",
        "end": "2026-01-30 05:00:00+00:00",
        "n": 15205,
        "overall": {
          "rank_ic": 0.052106,
          "rank_ic_ir": 0.2929,
          "long_short_return": 0.045233,
          "n_periods": 151
        },
        "sector_slices": [
          {
            "sector": "Information Technology",
            "n": 2388,
            "rank_ic": -0.005705,
            "long_short_return": 0.022376
          },
          {
            "sector": "Industrials",
            "n": 2200,
            "rank_ic": 0.019174,
            "long_short_return": -0.018901
          },
          {
            "sector": "Health Care",
            "n": 1849,
            "rank_ic": 0.029298,
            "long_short_return": -0.00021
          },
          {
            "sector": "Financials",
            "n": 1843,
            "rank_ic": -0.01251,
            "long_short_return": -0.037368
          },
          {
            "sector": "Consumer Discretionary",
            "n": 1750,
            "rank_ic": 0.020255,
            "long_short_return": -0.03886
          }
        ]
      },
      {
        "window": 2,
        "start": "2024-01-30 05:00:00+00:00",
        "end": "2025-01-30 05:00:00+00:00",
        "n": 15252,
        "overall": {
          "rank_ic": 0.03642,
          "rank_ic_ir": 0.2071,
          "long_short_return": 0.021853,
          "n_periods": 150
        },
        "sector_slices": [
          {
            "sector": "Information Technology",
            "n": 2400,
            "rank_ic": -0.033877,
            "long_short_return": -0.012043
          },
          {
            "sector": "Industrials",
            "n": 2200,
            "rank_ic": -0.027802,
            "long_short_return": 0.005866
          },
          {
            "sector": "Health Care",
            "n": 1851,
            "rank_ic": 0.062162,
            "long_short_return": 0.05686
          },
          {
            "sector": "Financials",
            "n": 1850,
            "rank_ic": -0.043087,
            "long_short_return": -0.022083
          },
          {
            "sector": "Consumer Discretionary",
            "n": 1750,
            "rank_ic": 0.003602,
            "long_short_return": 0.001435
          }
        ]
      },
      {
        "window": 3,
        "start": "2023-01-30 05:00:00+00:00",
        "end": "2024-01-30 05:00:00+00:00",
        "n": 15452,
        "overall": {
          "rank_ic": 0.29315,
          "rank_ic_ir": 1.2809,
          "long_short_return": 0.241402,
          "n_periods": 151
        },
        "sector_slices": [
          {
            "sector": "Information Technology",
            "n": 2411,
            "rank_ic": 0.328114,
            "long_short_return": 0.25223
          },
          {
            "sector": "Industrials",
            "n": 2229,
            "rank_ic": 0.363812,
            "long_short_return": 0.32629
          },
          {
            "sector": "Financials",
            "n": 1891,
            "rank_ic": 0.392777,
            "long_short_return": 0.346217
          },
          {
            "sector": "Health Care",
            "n": 1875,
            "rank_ic": 0.41393,
            "long_short_return": 0.333339
          },
          {
            "sector": "Consumer Discretionary",
            "n": 1775,
            "rank_ic": 0.313256,
            "long_short_return": 0.290087
          }
        ]
      }
    ],
    "gate": {
      "window_passes": 3,
      "sector_window_passes": 1,
      "pass": false
    }
  }
]
```