# Equities Robustness Gate
- Generated: 2026-03-05T13:30:13.702761+00:00
- Models: ['models/equities_v6']
- Windows: 3 x 12 months
- Universe file: `configs/equities_universe_liquid_v1.txt`
- Max tickers: 40
- Sample frequency days: 10

## Results
```
[
  {
    "model_dir": "models/equities_v6",
    "status": "ok",
    "n_features_used": 27,
    "windows": [
      {
        "window": 1,
        "start": "2025-02-02T05:00:00.000000000",
        "end": "2026-01-28T05:00:00.000000000",
        "n": 1000,
        "overall": {
          "rank_ic": -0.068681,
          "rank_ic_ir": -0.2547,
          "long_short_return": -0.071728,
          "n_periods": 50
        },
        "sector_slices": [
          {
            "sector": "Information Technology",
            "n": 600,
            "rank_ic": -0.021754,
            "rank_ic_ir": -0.0961,
            "long_short_return": -0.0046
          },
          {
            "sector": "Financials",
            "n": 125,
            "rank_ic": 0.0,
            "rank_ic_ir": 0.0,
            "long_short_return": 0.0
          },
          {
            "sector": "Communication Services",
            "n": 100,
            "rank_ic": 0.0,
            "rank_ic_ir": 0.0,
            "long_short_return": 0.0
          },
          {
            "sector": "Consumer Discretionary",
            "n": 75,
            "rank_ic": 0.0,
            "rank_ic_ir": 0.0,
            "long_short_return": 0.0
          },
          {
            "sector": "Consumer Staples",
            "n": 50,
            "rank_ic": 0.0,
            "rank_ic_ir": 0.0,
            "long_short_return": 0.0
          }
        ]
      },
      {
        "window": 2,
        "start": "2024-02-08T05:00:00.000000000",
        "end": "2025-02-02T05:00:00.000000000",
        "n": 974,
        "overall": {
          "rank_ic": 0.02133,
          "rank_ic_ir": 0.0729,
          "long_short_return": -0.001553,
          "n_periods": 49
        },
        "sector_slices": [
          {
            "sector": "Information Technology",
            "n": 581,
            "rank_ic": 0.055495,
            "rank_ic_ir": 0.2313,
            "long_short_return": 0.027083
          },
          {
            "sector": "Financials",
            "n": 125,
            "rank_ic": 0.0,
            "rank_ic_ir": 0.0,
            "long_short_return": 0.0
          },
          {
            "sector": "Communication Services",
            "n": 96,
            "rank_ic": 0.0,
            "rank_ic_ir": 0.0,
            "long_short_return": 0.0
          },
          {
            "sector": "Consumer Discretionary",
            "n": 72,
            "rank_ic": 0.0,
            "rank_ic_ir": 0.0,
            "long_short_return": 0.0
          },
          {
            "sector": "Consumer Staples",
            "n": 50,
            "rank_ic": 0.0,
            "rank_ic_ir": 0.0,
            "long_short_return": 0.0
          }
        ]
      },
      {
        "window": 3,
        "start": "2023-02-13T05:00:00.000000000",
        "end": "2024-02-08T05:00:00.000000000",
        "n": 998,
        "overall": {
          "rank_ic": 0.393739,
          "rank_ic_ir": 1.4799,
          "long_short_return": 0.355316,
          "n_periods": 50
        },
        "sector_slices": [
          {
            "sector": "Information Technology",
            "n": 599,
            "rank_ic": 0.417449,
            "rank_ic_ir": 1.83,
            "long_short_return": 0.3516
          },
          {
            "sector": "Financials",
            "n": 125,
            "rank_ic": 0.0,
            "rank_ic_ir": 0.0,
            "long_short_return": 0.0
          },
          {
            "sector": "Communication Services",
            "n": 100,
            "rank_ic": 0.0,
            "rank_ic_ir": 0.0,
            "long_short_return": 0.0
          },
          {
            "sector": "Consumer Discretionary",
            "n": 75,
            "rank_ic": 0.0,
            "rank_ic_ir": 0.0,
            "long_short_return": 0.0
          }
        ]
      }
    ],
    "gate": {
      "window_passes": 1,
      "sector_window_passes": 0,
      "pass": false
    }
  }
]
```