# Equities Robustness Gate
- Generated: 2026-03-05T20:47:55.909790+00:00
- Models: ['models/equities_v7']
- Windows: 3 x 12 months
- Universe file: `configs/equities_universe_liquid_v2.txt`
- Max tickers: 0 (`0` means full configured universe)
- Sample frequency days override: None

## Results
```
[
  {
    "model_dir": "models/equities_v7",
    "status": "ok",
    "n_features_used": 26,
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
          "rank_ic": -0.055448,
          "rank_ic_ir": -0.2911,
          "long_short_return": -0.026964,
          "n_periods": 151
        },
        "sector_slices": [
          {
            "sector": "Information Technology",
            "n": 2388,
            "rank_ic": 0.024374,
            "long_short_return": 0.014694
          },
          {
            "sector": "Industrials",
            "n": 2200,
            "rank_ic": -0.091596,
            "long_short_return": -0.056991
          },
          {
            "sector": "Health Care",
            "n": 1849,
            "rank_ic": -0.107404,
            "long_short_return": -0.028727
          },
          {
            "sector": "Financials",
            "n": 1843,
            "rank_ic": -0.073848,
            "long_short_return": -0.06979
          },
          {
            "sector": "Consumer Discretionary",
            "n": 1750,
            "rank_ic": -0.014341,
            "long_short_return": -0.00404
          }
        ]
      },
      {
        "window": 2,
        "start": "2024-01-30 05:00:00+00:00",
        "end": "2025-01-30 05:00:00+00:00",
        "n": 15252,
        "overall": {
          "rank_ic": 0.013562,
          "rank_ic_ir": 0.0679,
          "long_short_return": 0.023758,
          "n_periods": 150
        },
        "sector_slices": [
          {
            "sector": "Information Technology",
            "n": 2400,
            "rank_ic": -0.071583,
            "long_short_return": -0.050346
          },
          {
            "sector": "Industrials",
            "n": 2200,
            "rank_ic": -0.011776,
            "long_short_return": 0.01869
          },
          {
            "sector": "Health Care",
            "n": 1851,
            "rank_ic": 0.034073,
            "long_short_return": 0.050468
          },
          {
            "sector": "Financials",
            "n": 1850,
            "rank_ic": -0.088869,
            "long_short_return": -0.056249
          },
          {
            "sector": "Consumer Discretionary",
            "n": 1750,
            "rank_ic": -0.007667,
            "long_short_return": -0.060921
          }
        ]
      },
      {
        "window": 3,
        "start": "2023-01-30 05:00:00+00:00",
        "end": "2024-01-30 05:00:00+00:00",
        "n": 15452,
        "overall": {
          "rank_ic": 0.329694,
          "rank_ic_ir": 2.1057,
          "long_short_return": 0.285694,
          "n_periods": 151
        },
        "sector_slices": [
          {
            "sector": "Information Technology",
            "n": 2411,
            "rank_ic": 0.301993,
            "long_short_return": 0.280676
          },
          {
            "sector": "Industrials",
            "n": 2229,
            "rank_ic": 0.354101,
            "long_short_return": 0.329044
          },
          {
            "sector": "Financials",
            "n": 1891,
            "rank_ic": 0.341432,
            "long_short_return": 0.332826
          },
          {
            "sector": "Health Care",
            "n": 1875,
            "rank_ic": 0.409071,
            "long_short_return": 0.352534
          },
          {
            "sector": "Consumer Discretionary",
            "n": 1775,
            "rank_ic": 0.373906,
            "long_short_return": 0.302497
          }
        ]
      }
    ],
    "gate": {
      "window_passes": 2,
      "sector_window_passes": 1,
      "pass": false
    }
  }
]
```