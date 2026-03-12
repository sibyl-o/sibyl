# Research Scout Digest — Batch 4
# Generated from scout sweep 2026-03-12

## Sports Analytics

### 1.1 Hockey Expected Goals Momentum Model [Tier 1]
**Sources**: ArXiv 2511.00615 (Barré-Camboulive et al. — "An Expected Goals Model for Quantifying Scoring Dynamics in Ice Hockey")
**Finding**: Expected goals (xG) model trained on 541K shot events captures scoring momentum dynamics. Key insight: momentum-adjusted xG is a better predictor of future performance than raw xG because it encodes shot quality trends (high-danger chances clustering) rather than just volume. Models using xG momentum features outperform static xG by 3-5% in next-game prediction.
**Action**: Add xG momentum features to NHL feature extractor. Current extractor has basic shot stats — adding rolling xG, xG momentum (derivative), and high-danger chance clustering would capture scoring dynamics that simple shot counts miss.
**Files**: `domains/nhl/feature_extractor.py`, `domains/nhl/model.py`
**Effort**: ~3 hrs
**Domains**: nhl

### 1.2 Dynamic Team Ranking with Point Process Models [Tier 2]
**Sources**: ArXiv 2409.05714 (dynamic ranking model for sports competitions)
**Finding**: Point process model for team ranking captures time-varying team strength with uncertainty quantification. Unlike Glicko-2 which updates discretely per game, point process models provide continuous-time strength estimates with confidence intervals, enabling better predictions for teams with irregular schedules or mid-season roster changes.
**Action**: Evaluate point process ranking as a complement to existing Glicko-2. The continuous-time estimates could improve pre-season and early-season predictions where Glicko-2 has high uncertainty. Lower priority since Glicko-2 already works well mid-season.
**Files**: `domains/shared/glicko2.py`, `domains/nfl/feature_extractor.py`, `domains/mlb/feature_extractor.py`, `domains/nhl/feature_extractor.py`
**Effort**: ~5 hrs
**Domains**: nfl, mlb, nhl

### 1.3 Pitch Type Prediction from Biomechanics [Tier 1]
**Sources**: ArXiv 2603.04874 (pitch type prediction from kinematics — 80.4% accuracy)
**Finding**: Pitch type can be predicted with 80.4% accuracy using only pitcher biomechanical kinematics (arm angle, release point, stride length) without needing pitch outcome data. Key: the kinematic signature of a pitch type is established before ball release, making this a true pre-pitch predictor. Transfer learning from one pitcher to another works with ~5 labeled examples.
**Action**: Add pitcher release-point features to MLB extractor. Statcast provides release point (release_pos_x/y/z) and extension data. Computing per-pitcher release point entropy and consistency metrics would capture deception and predictability signals that current features miss.
**Files**: `domains/mlb/feature_extractor.py`, `domains/mlb/data/statcast_fetcher.py`
**Effort**: ~3 hrs
**Domains**: mlb

### 1.4 LLM Pitch Sequence Prediction [Tier 2]
**Sources**: ArXiv 2602.07030 (LLM for pitch sequence modeling — 64% next-pitch, 78% pitch-type accuracy)
**Finding**: Large language models trained on pitch sequence data achieve 64% next-pitch prediction accuracy and 78% pitch-type classification. The key insight is that pitch sequences have linguistic structure — count-dependent patterns, batter-adaptive sequencing, and situational grammar that LLMs capture naturally without hand-engineered features.
**Action**: Lower priority — evaluate LLM pitch modeling as a future MLB expert. Current MLB model uses XGBoost on tabular features. An LLM encoding pitch sequences as "language" could complement tabular features with sequence-level patterns. Requires Statcast pitch-by-pitch data already available.
**Files**: `domains/mlb/model.py`, `domains/mlb/feature_extractor.py`
**Effort**: ~6 hrs
**Domains**: mlb

### 1.5 Bayesian Matchup Win Probability [Tier 1]
**Sources**: ArXiv 2511.17733 (Bayesian matchup model for team sports)
**Finding**: Bayesian hierarchical model for team matchup win probability outperforms Elo and Glicko variants by explicitly modeling team-vs-team interaction effects. The posterior over matchup parameters provides natural uncertainty quantification. Key: partial pooling across matchups prevents overfitting to small head-to-head sample sizes while capturing genuine stylistic advantages.
**Action**: Add Bayesian matchup features to sports extractors. Current Glicko-2 captures team strength but not matchup-specific effects. A hierarchical model with partial pooling across head-to-head records would add matchup-aware predictions that complement overall strength ratings.
**Files**: `domains/nfl/feature_extractor.py`, `domains/mlb/feature_extractor.py`, `domains/nhl/feature_extractor.py`
**Effort**: ~4 hrs
**Domains**: nfl, mlb, nhl

### 1.6 Park Factor Personnel Adjustment [Tier 2]
**Sources**: ArXiv 2506.22350 (personnel-adjusted park factors for baseball)
**Finding**: Standard park factors confound park effects with roster effects — a park looks hitter-friendly if the home team has good hitters. Personnel-adjusted park factors decompose the raw park factor into true park effect and roster composition, improving prediction accuracy for visiting team performance by 2-4%.
**Action**: Enhance park factor computation in MLB extractor. Current park factors from FanGraphs are raw (not personnel-adjusted). Adding roster-composition correction would improve visitor team total predictions. The adjustment uses batting average against quality of pitching as a control.
**Files**: `domains/mlb/feature_extractor.py`
**Effort**: ~3 hrs
**Domains**: mlb

### 1.7 NFL Win Probability Calibration Benchmark [Tier 1]
**Sources**: ArXiv 2601.18774 (benchmarking win probability models — NFL)
**Finding**: Comprehensive benchmark of NFL win probability models reveals that gradient boosted trees achieve best calibration (ECE < 0.02) when trained with proper temporal cross-validation. Key finding: most public WP models are overconfident in close games and underconfident in blowouts. The benchmark provides a calibration reference for any sports prediction model.
**Action**: Use as calibration benchmark for NFL model. Current NFL model (0.661 AUC) should be evaluated against this benchmark's calibration curves. The ECE < 0.02 standard provides a target for the conformal prediction pipeline.
**Files**: `domains/nfl/model.py`, `learning/calibration.py`
**Effort**: ~2 hrs
**Domains**: nfl

### 1.8 SOS-Adjusted Ordinal Regression for Sports Prediction [Tier 2]
**Sources**: ArXiv 2506.03057 (strength-of-schedule adjusted ordinal regression)
**Finding**: Ordinal regression with explicit strength-of-schedule adjustment outperforms standard logistic regression for predicting game outcomes with margin. Key: treating the outcome as ordinal (blowout loss, close loss, close win, blowout win) rather than binary captures more information from each game. SOS adjustment prevents overrating teams with weak schedules.
**Action**: Add SOS-adjusted features to NFL/NHL extractors. Current Glicko-2 implicitly handles SOS through opponent ratings, but explicit SOS features (rolling opponent Glicko-2 average, opponent win%, schedule strength rank) would give the model direct access to schedule difficulty information.
**Files**: `domains/nfl/feature_extractor.py`, `domains/nhl/feature_extractor.py`
**Effort**: ~2 hrs
**Domains**: nfl, nhl

## Strategy

### 2.1 Quantitative Sports Model Building Methodology [Tier 1]
**Sources**: Pinnacle Betting Resources — "How to build a predictive model for football", "How to build a betting model", "Poisson distribution for sports betting", "Monte Carlo method for sports betting"
**Finding**: Pinnacle's model-building methodology emphasizes: (1) Poisson distribution for low-scoring sports (soccer, hockey, baseball) with correction for over-dispersion, (2) Monte Carlo simulation for derived markets (totals, spreads) from match probability, (3) Dixon-Coles model (bivariate Poisson with correlation correction for low-scoring draws) as baseline, (4) closing line efficiency as the ultimate model validation metric — not ROI or accuracy.
**Action**: Implement Dixon-Coles baseline for NHL and MLB totals prediction. Current models predict win/spread/total independently — a bivariate Poisson (home goals, away goals) with correlation correction would produce joint distributions enabling spread and total predictions from a single model. Also add Monte Carlo total simulation from win probability + Poisson rates.
**Files**: `domains/nhl/model.py`, `domains/mlb/model.py`, `learning/calibration.py`
**Effort**: ~4 hrs
**Domains**: nfl, mlb, nhl
