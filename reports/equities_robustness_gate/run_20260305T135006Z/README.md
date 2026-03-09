# Equities Robustness Gate
- Generated: 2026-03-05T13:50:06.831122+00:00
- Models: ['models/equities_v6']
- Windows: 3 x 12 months
- Universe file: `configs/equities_universe_liquid_v1.txt`
- Max tickers: 30 (`0` means full configured universe)
- Sample frequency days override: 10

## Results
```
[
  {
    "model_dir": "models/equities_v6",
    "status": "ok",
    "n_features_used": 27,
    "sample_frequency_days": 10,
    "target_horizon_days": 21,
    "target_winsor_pct": 0.01,
    "partial_universe": true,
    "windows": [
      {
        "window": 1,
        "start": "2025-01-28 05:00:00+00:00",
        "end": "2026-01-28 05:00:00+00:00",
        "n": 754,
        "overall": {
          "rank_ic": -0.062687,
          "rank_ic_ir": -0.3481,
          "long_short_return": -0.053667,
          "n_periods": 25
        },
        "sector_slices": [
          {
            "sector": "Information Technology",
            "n": 604,
            "rank_ic": -0.021754,
            "long_short_return": -0.032962
          },
          {
            "sector": "Communication Services",
            "n": 100,
            "rank_ic": 0.0,
            "long_short_return": -0.165774
          },
          {
            "sector": "Consumer Discretionary",
            "n": 50,
            "rank_ic": 0.0,
            "long_short_return": -0.069318
          }
        ]
      },
      {
        "window": 2,
        "start": "2024-01-28 05:00:00+00:00",
        "end": "2025-01-28 05:00:00+00:00",
        "n": 750,
        "overall": {
          "rank_ic": 0.075195,
          "rank_ic_ir": 0.4072,
          "long_short_return": 0.040333,
          "n_periods": 25
        },
        "sector_slices": [
          {
            "sector": "Information Technology",
            "n": 600,
            "rank_ic": 0.065416,
            "long_short_return": 0.028082
          },
          {
            "sector": "Communication Services",
            "n": 100,
            "rank_ic": 0.0,
            "long_short_return": 0.130003
          },
          {
            "sector": "Consumer Discretionary",
            "n": 50,
            "rank_ic": 0.0,
            "long_short_return": 0.091856
          }
        ]
      },
      {
        "window": 3,
        "start": "2023-01-28 05:00:00+00:00",
        "end": "2024-01-28 05:00:00+00:00",
        "n": 750,
        "overall": {
          "rank_ic": 0.404497,
          "rank_ic_ir": 1.8757,
          "long_short_return": 0.351333,
          "n_periods": 25
        },
        "sector_slices": [
          {
            "sector": "Information Technology",
            "n": 600,
            "rank_ic": 0.418432,
            "long_short_return": 0.339583
          },
          {
            "sector": "Communication Services",
            "n": 100,
            "rank_ic": 0.0,
            "long_short_return": 0.316667
          },
          {
            "sector": "Consumer Discretionary",
            "n": 50,
            "rank_ic": 0.0,
            "long_short_return": 0.465278
          }
        ]
      }
    ],
    "gate": {
      "window_passes": 2,
      "sector_window_passes": 0,
      "pass": false
    }
  }
]
```