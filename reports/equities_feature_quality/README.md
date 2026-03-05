# Equities Feature Quality Audit
**Generated**: 2026-03-05T09:23:59.413659+00:00

## Scope
- Tickers audited: `20`
- Samples: `320`
- Features audited: `191`
- Coverage threshold: `< 0.30` => drop
- Staleness threshold: `> 0.98` => drop

## Summary
- Keep: `118`
- Drop: `73`
- Target retained range from plan: `25-40` robust features

## Top Keep Candidates (by coverage/stability)
```
         feature  non_null_count coverage staleness std_non_null
    sma_20_ratio             320   1.0000    0.0000       0.0538
    sma_50_ratio             320   1.0000    0.0000       0.0909
   sma_200_ratio             320   1.0000    0.0000       0.2225
 sma_20_50_cross             320   1.0000    0.0000       0.0502
sma_50_200_cross             320   1.0000    0.0000       0.1382
          rsi_14             320   1.0000    0.0000      13.2562
           rsi_7             320   1.0000    0.0000      18.1009
     macd_signal             320   1.0000    0.0000       1.2152
  macd_histogram             320   1.0000    0.0000       1.2152
        bb_pct_b             320   1.0000    0.0000       0.3376
        bb_width             320   1.0000    0.0000       0.0820
          atr_14             320   1.0000    0.0000       0.0091
       atr_ratio             320   1.0000    0.0000       0.0775
volume_zscore_20             320   1.0000    0.0000       1.0593
    volume_ratio             320   1.0000    0.0000       0.4755
          ret_1d             320   1.0000    0.0000       0.0229
          ret_5d             320   1.0000    0.0000       0.0488
         ret_21d             320   1.0000    0.0000       0.0981
         ret_63d             320   1.0000    0.0000       0.2042
        ret_126d             320   1.0000    0.0000       0.3403
        ret_252d             320   1.0000    0.0000       0.3094
         vol_21d             320   1.0000    0.0000       0.1332
         vol_63d             320   1.0000    0.0000       0.1130
       vol_ratio             320   1.0000    0.0000       0.2246
    high_52w_pct             320   1.0000    0.0000       0.2992
```

## Top Drop Candidates (sparse or stale)
```
                        feature  non_null_count coverage staleness std_non_null
          analyst_target_upside               4   0.0125       nan       0.1888
                  analyst_count               4   0.0125       nan       9.2150
                  buyback_yield               0   0.0000       nan          nan
             revenue_growth_qoq               0   0.0000       nan          nan
         llm_management_quality               0   0.0000       nan          nan
            llm_moat_durability               0   0.0000       nan          nan
            llm_revenue_quality               0   0.0000       nan          nan
          llm_growth_trajectory               0   0.0000       nan          nan
              llm_risk_severity               0   0.0000       nan          nan
       llm_accounting_red_flags               0   0.0000       nan          nan
llm_forward_guidance_confidence               0   0.0000       nan          nan
 llm_competitive_position_delta               0   0.0000       nan          nan
           llm_catalyst_present               0   0.0000       nan          nan
      llm_catalyst_type_encoded               0   0.0000       nan          nan
            llm_sector_tailwind               0   0.0000       nan          nan
   llm_valuation_attractiveness               0   0.0000       nan          nan
         llm_overall_conviction               0   0.0000       nan          nan
                   llm_used_llm               0   0.0000       nan          nan
          llm_analysis_age_days               0   0.0000       nan          nan
           insider_net_buys_90d               0   0.0000       nan          nan
              insider_buy_ratio               0   0.0000       nan          nan
           insider_officer_buys               0   0.0000       nan          nan
          insider_director_buys               0   0.0000       nan          nan
            insider_cluster_buy               0   0.0000       nan          nan
            insider_total_value               0   0.0000       nan          nan
           insider_recency_days               0   0.0000       nan          nan
            macro_credit_spread               0   0.0000       nan          nan
   sector_relative_strength_21d               0   0.0000       nan          nan
             macro_hawkish_prob               0   0.0000       nan          nan
          macro_regime_shift_1m               0   0.0000       nan          nan
           macro_cpi_surprise_z               0   0.0000       nan          nan
           macro_nfp_surprise_z               0   0.0000       nan          nan
           macro_gdp_surprise_z               0   0.0000       nan          nan
            macro_fed_sentiment               0   0.0000       nan          nan
         news_sentiment_avg_30d               0   0.0000       nan          nan
         news_volume_zscore_30d               0   0.0000       nan          nan
        news_sentiment_momentum               0   0.0000       nan          nan
   institutional_holders_change               0   0.0000       nan          nan
    institutional_shares_change               0   0.0000       nan          nan
    institutional_concentration               0   0.0000       nan          nan
    institutional_ownership_pct               0   0.0000       nan          nan
                short_pct_float               0   0.0000       nan          nan
               short_change_30d               0   0.0000       nan          nan
                  days_to_cover               0   0.0000       nan          nan
               eps_revision_pct               0   0.0000       nan          nan
         options_put_call_ratio               0   0.0000       nan          nan
          options_iv_percentile               0   0.0000       nan          nan
         options_unusual_volume               0   0.0000       nan          nan
           options_volume_ratio               0   0.0000       nan          nan
          congress_net_buys_90d               0   0.0000       nan          nan
```
