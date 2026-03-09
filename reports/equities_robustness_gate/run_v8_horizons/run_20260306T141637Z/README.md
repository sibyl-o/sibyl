# Equities Robustness Gate
- Generated: 2026-03-06T14:16:37.080343+00:00
- Models: ['models/equities_v7_final', 'models/equities_v8_5d', 'models/equities_v8_10d']
- Windows: 3 x 12 months
- Universe file: `configs/equities_universe_liquid_v1.txt`
- Max tickers: 0 (`0` means full configured universe)
- Sample frequency days override: None

## Results
```
[
  {
    "model_dir": "models/equities_v7_final",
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
        "n": 6018,
        "overall": {
          "rank_ic": 0.002406,
          "rank_ic_ir": 0.0145,
          "long_short_return": 0.004847,
          "n_periods": 101
        },
        "sector_slices": [
          {
            "sector": "Information Technology",
            "n": 1519,
            "rank_ic": -0.046354,
            "long_short_return": 0.024388
          },
          {
            "sector": "Health Care",
            "n": 900,
            "rank_ic": -0.025147,
            "long_short_return": -0.018583
          },
          {
            "sector": "Financials",
            "n": 850,
            "rank_ic": -0.04741,
            "long_short_return": -0.007691
          },
          {
            "sector": "Consumer Discretionary",
            "n": 700,
            "rank_ic": 0.043651,
            "long_short_return": -0.013632
          },
          {
            "sector": "Communication Services",
            "n": 500,
            "rank_ic": 0.034925,
            "long_short_return": -0.003437
          }
        ]
      },
      {
        "window": 2,
        "start": "2024-01-30 05:00:00+00:00",
        "end": "2025-01-30 05:00:00+00:00",
        "n": 6001,
        "overall": {
          "rank_ic": 0.023773,
          "rank_ic_ir": 0.1297,
          "long_short_return": 0.013454,
          "n_periods": 100
        },
        "sector_slices": [
          {
            "sector": "Information Technology",
            "n": 1500,
            "rank_ic": -0.085521,
            "long_short_return": -0.012474
          },
          {
            "sector": "Health Care",
            "n": 900,
            "rank_ic": 0.122455,
            "long_short_return": 0.116892
          },
          {
            "sector": "Financials",
            "n": 850,
            "rank_ic": -0.002776,
            "long_short_return": 0.017994
          },
          {
            "sector": "Consumer Discretionary",
            "n": 700,
            "rank_ic": 0.018182,
            "long_short_return": 0.032033
          },
          {
            "sector": "Communication Services",
            "n": 500,
            "rank_ic": 0.086604,
            "long_short_return": 0.065862
          }
        ]
      },
      {
        "window": 3,
        "start": "2023-01-30 05:00:00+00:00",
        "end": "2024-01-30 05:00:00+00:00",
        "n": 6070,
        "overall": {
          "rank_ic": 0.316393,
          "rank_ic_ir": 1.5125,
          "long_short_return": 0.265087,
          "n_periods": 101
        },
        "sector_slices": [
          {
            "sector": "Information Technology",
            "n": 1506,
            "rank_ic": 0.27421,
            "long_short_return": 0.242016
          },
          {
            "sector": "Health Care",
            "n": 911,
            "rank_ic": 0.386064,
            "long_short_return": 0.348078
          },
          {
            "sector": "Financials",
            "n": 865,
            "rank_ic": 0.394197,
            "long_short_return": 0.344486
          },
          {
            "sector": "Consumer Discretionary",
            "n": 710,
            "rank_ic": 0.394293,
            "long_short_return": 0.36169
          },
          {
            "sector": "Industrials",
            "n": 508,
            "rank_ic": 0.3042,
            "long_short_return": 0.24049
          }
        ]
      }
    ],
    "gate": {
      "window_passes": 3,
      "sector_window_passes": 2,
      "pass": false
    }
  },
  {
    "model_dir": "models/equities_v8_5d",
    "status": "ok",
    "n_features_used": 46,
    "sample_frequency_days": 5,
    "target_horizon_days": 5,
    "target_winsor_pct": 0.01,
    "partial_universe": false,
    "windows": [
      {
        "window": 1,
        "start": "2025-02-24 05:00:00+00:00",
        "end": "2026-02-24 05:00:00+00:00",
        "n": 5977,
        "overall": {
          "rank_ic": -0.043305,
          "rank_ic_ir": -0.2751,
          "long_short_return": -0.019269,
          "n_periods": 100
        },
        "sector_slices": [
          {
            "sector": "Information Technology",
            "n": 1497,
            "rank_ic": -0.042808,
            "long_short_return": -0.023787
          },
          {
            "sector": "Health Care",
            "n": 895,
            "rank_ic": -0.047078,
            "long_short_return": 0.043556
          },
          {
            "sector": "Financials",
            "n": 849,
            "rank_ic": -0.111076,
            "long_short_return": -0.061893
          },
          {
            "sector": "Consumer Discretionary",
            "n": 696,
            "rank_ic": -0.086803,
            "long_short_return": -0.097863
          },
          {
            "sector": "Industrials",
            "n": 499,
            "rank_ic": -0.035688,
            "long_short_return": 0.014422
          }
        ]
      },
      {
        "window": 2,
        "start": "2024-02-24 05:00:00+00:00",
        "end": "2025-02-24 05:00:00+00:00",
        "n": 6000,
        "overall": {
          "rank_ic": 0.015731,
          "rank_ic_ir": 0.0932,
          "long_short_return": 0.011148,
          "n_periods": 100
        },
        "sector_slices": [
          {
            "sector": "Information Technology",
            "n": 1500,
            "rank_ic": 0.06177,
            "long_short_return": 0.021517
          },
          {
            "sector": "Health Care",
            "n": 900,
            "rank_ic": -0.005982,
            "long_short_return": 0.032358
          },
          {
            "sector": "Financials",
            "n": 850,
            "rank_ic": 0.003884,
            "long_short_return": 0.037234
          },
          {
            "sector": "Consumer Discretionary",
            "n": 700,
            "rank_ic": 0.048031,
            "long_short_return": 0.032511
          },
          {
            "sector": "Communication Services",
            "n": 500,
            "rank_ic": -0.118018,
            "long_short_return": -0.008724
          }
        ]
      },
      {
        "window": 3,
        "start": "2023-02-24 05:00:00+00:00",
        "end": "2024-02-24 05:00:00+00:00",
        "n": 6000,
        "overall": {
          "rank_ic": 0.204127,
          "rank_ic_ir": 1.0793,
          "long_short_return": 0.160085,
          "n_periods": 100
        },
        "sector_slices": [
          {
            "sector": "Information Technology",
            "n": 1500,
            "rank_ic": 0.207342,
            "long_short_return": 0.171204
          },
          {
            "sector": "Health Care",
            "n": 900,
            "rank_ic": 0.199374,
            "long_short_return": 0.210983
          },
          {
            "sector": "Financials",
            "n": 850,
            "rank_ic": 0.253038,
            "long_short_return": 0.223278
          },
          {
            "sector": "Consumer Discretionary",
            "n": 700,
            "rank_ic": 0.267036,
            "long_short_return": 0.185476
          },
          {
            "sector": "Communication Services",
            "n": 500,
            "rank_ic": 0.182009,
            "long_short_return": 0.114308
          }
        ]
      }
    ],
    "gate": {
      "window_passes": 2,
      "sector_window_passes": 2,
      "pass": false
    }
  },
  {
    "model_dir": "models/equities_v8_10d",
    "status": "ok",
    "n_features_used": 46,
    "sample_frequency_days": 5,
    "target_horizon_days": 10,
    "target_winsor_pct": 0.01,
    "partial_universe": false,
    "windows": [
      {
        "window": 1,
        "start": "2025-02-17 05:00:00+00:00",
        "end": "2026-02-17 05:00:00+00:00",
        "n": 5977,
        "overall": {
          "rank_ic": 0.008833,
          "rank_ic_ir": 0.0569,
          "long_short_return": -0.004175,
          "n_periods": 100
        },
        "sector_slices": [
          {
            "sector": "Information Technology",
            "n": 1497,
            "rank_ic": 0.013496,
            "long_short_return": 0.053827
          },
          {
            "sector": "Health Care",
            "n": 895,
            "rank_ic": 0.119608,
            "long_short_return": 0.051707
          },
          {
            "sector": "Financials",
            "n": 849,
            "rank_ic": -0.064668,
            "long_short_return": -0.063642
          },
          {
            "sector": "Consumer Discretionary",
            "n": 696,
            "rank_ic": -0.011375,
            "long_short_return": -0.055528
          },
          {
            "sector": "Industrials",
            "n": 499,
            "rank_ic": -0.03248,
            "long_short_return": -0.04133
          }
        ]
      },
      {
        "window": 2,
        "start": "2024-02-17 05:00:00+00:00",
        "end": "2025-02-17 05:00:00+00:00",
        "n": 5999,
        "overall": {
          "rank_ic": 0.010565,
          "rank_ic_ir": 0.057,
          "long_short_return": 0.012679,
          "n_periods": 100
        },
        "sector_slices": [
          {
            "sector": "Information Technology",
            "n": 1499,
            "rank_ic": 0.053627,
            "long_short_return": 0.001966
          },
          {
            "sector": "Health Care",
            "n": 900,
            "rank_ic": 0.063451,
            "long_short_return": 0.028093
          },
          {
            "sector": "Financials",
            "n": 850,
            "rank_ic": -0.008016,
            "long_short_return": -0.007129
          },
          {
            "sector": "Consumer Discretionary",
            "n": 700,
            "rank_ic": -0.022436,
            "long_short_return": 0.017358
          },
          {
            "sector": "Communication Services",
            "n": 500,
            "rank_ic": 0.031909,
            "long_short_return": 0.015153
          }
        ]
      },
      {
        "window": 3,
        "start": "2023-02-17 05:00:00+00:00",
        "end": "2024-02-17 05:00:00+00:00",
        "n": 6000,
        "overall": {
          "rank_ic": 0.150254,
          "rank_ic_ir": 0.8019,
          "long_short_return": 0.126004,
          "n_periods": 100
        },
        "sector_slices": [
          {
            "sector": "Information Technology",
            "n": 1500,
            "rank_ic": 0.195134,
            "long_short_return": 0.133229
          },
          {
            "sector": "Health Care",
            "n": 900,
            "rank_ic": 0.117049,
            "long_short_return": 0.144806
          },
          {
            "sector": "Financials",
            "n": 850,
            "rank_ic": 0.220883,
            "long_short_return": 0.152846
          },
          {
            "sector": "Consumer Discretionary",
            "n": 700,
            "rank_ic": 0.175759,
            "long_short_return": 0.167575
          },
          {
            "sector": "Communication Services",
            "n": 500,
            "rank_ic": 0.224794,
            "long_short_return": 0.106299
          }
        ]
      }
    ],
    "gate": {
      "window_passes": 2,
      "sector_window_passes": 2,
      "pass": false
    }
  }
]
```