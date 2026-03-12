# Research Scout Digest — Batch 10
# Generated from ArXiv tabular ML sweep, r/rstats, Hacker News 2026-03-12

## Calibration

### 10.1 LoBoost: Leaf-Native Conformal Prediction for XGBoost [Tier 1]
**Sources**: ArXiv 2602.22432 (LoBoost: Fast Model-Native Local Conformal Prediction for Gradient-Boosted Trees)
**Finding**: Standard split conformal prediction uses a single global residual quantile, which performs poorly under heteroscedastic data (varying uncertainty across input space). LoBoost exploits the XGBoost tree structure itself: each input is encoded by its sequence of visited leaves, and at resolution level k, points sharing leaf prefixes across the first k trees form calibration groups. Local residual quantiles within each group produce adaptive prediction intervals. Requires no retraining, no auxiliary models, no extra data splits beyond standard train/calibration. Large speedups vs competing adaptive conformal methods.
**Action**: Add LoBoost as a conformal prediction method alongside existing Split/Adaptive/RegimeConformal. Current conformal predictors use global or regime-stratified quantiles. LoBoost would: (1) reuse existing XGBoost ensemble structure (zero overhead), (2) produce input-adaptive prediction intervals, (3) replace the need for regime stratification in conformal step since leaf groups naturally capture input heterogeneity. Implement as a new class inheriting from base conformal predictor interface, applied as post-hoc step on any trained XGBoost model.
**Files**: `learning/conformal.py`, `domains/crypto/model.py`, `domains/nfl/model.py`
**Effort**: ~3 hrs
**Domains**: crypto, nfl, mlb, nhl

### 10.2 Shift-Aware Bayesian-XGBoost Fusion with Post-Hoc Calibration [Tier 2]
**Sources**: ArXiv 2603.06733 (Calibrated Credit Intelligence: Shift-Robust and Fair Risk Scoring with Bayesian Uncertainty and Gradient Boosting)
**Finding**: CCI framework combines (1) Bayesian neural scorer for epistemic uncertainty, (2) fairness-constrained XGBoost for tabular performance, (3) shift-aware fusion + post-hoc calibration for temporal stability. Achieves Brier 0.087, ECE 0.015, AUC-PR drop of only 0.017 across time periods. Key insight: the shift-aware fusion detects when input distribution drifts and reweights the Bayesian vs XGBoost components accordingly — the Bayesian model is more robust to shift while XGBoost is more accurate in-distribution.
**Action**: Add shift-aware fusion to DirichletStacker or as alternative combiner. Current stacker treats all experts equally regardless of drift state. CCI's approach: (1) monitor input distribution shift (we already have PSI/CUSUM), (2) upweight Bayesian experts when drift is detected (they handle uncertainty better), (3) post-hoc recalibrate the fused output on recent data. This naturally integrates with existing CalibrationDriftDetector and BayesianExpert infrastructure.
**Files**: `learning/dirichlet_stacker.py`, `learning/calibration_drift_detector.py`, `domains/crypto/model.py`
**Effort**: ~4 hrs
**Domains**: crypto, equities, economics

## Deep Learning

### 10.3 Discrete Tokenization for Calibrated Tabular Transformers [Tier 2]
**Sources**: ArXiv 2603.07448 (Discrete Tokenization Unlocks Transformers for Calibrated Tabular Forecasting)
**Finding**: Simple discrete tokenization of continuous features enables Transformers to beat tuned XGBoost by 10.8% on tabular benchmarks (600K entities, 5M samples). Key innovations: (1) deliberate discretization of continuous features into token vocabulary, (2) adaptive Gaussian label smoothing to produce calibrated PDFs, (3) time-delta tokens for temporal signals. Achieves KS=0.0045 calibration (extremely well-calibrated). Calibration-optimal checkpoint selection outperforms MAE-optimal selection for probabilistic predictions — directly relevant to prediction market probability estimation.
**Action**: Evaluate discrete tokenization for TransformerExpert. Current TransformerExpert uses continuous input embeddings. The discrete approach would: (1) bin each feature into learned discrete tokens (similar to how prediction market contracts are already discretized to cents), (2) add Gaussian smoothing to output layer for calibrated probability distributions, (3) use calibration-aware checkpoint selection during training. This could make TransformerExpert competitive with XGBoost while producing better-calibrated probabilities.
**Files**: `learning/transformer_expert.py`, `learning/transformer_trainer.py`, `domains/crypto/trainer.py`
**Effort**: ~5 hrs
**Domains**: crypto, equities

## Feature Selection

### 10.4 Causal Discovery with Temporal Tiered Knowledge (causalDisco) [Tier 2]
**Sources**: r/rstats u/causalDisco (89 upvotes, "causalDisco 1.0: Causal Discovery in R — unified framework on CRAN")
**Finding**: causalDisco 1.0 provides unified interface for causal discovery algorithms (PC, GES, TPC) with support for background knowledge via tiered temporal ordering. In Sibyl's context: features naturally have temporal tiers (e.g., pre-game stats computed before game, live features during game, outcome after). The `tier()` function encodes this knowledge to constrain causal graph discovery — causal flow can only go forward in time. This prevents spurious edges from post-hoc features leaking into the causal graph. Also supports multiple backends (pcalg, bnlearn, Tetrad).
**Action**: Enhance CausalFeatureSelector with tiered temporal knowledge. Current implementation uses PC algorithm but doesn't encode temporal ordering of features. Add: (1) automatic feature tier assignment based on extraction timestamp metadata, (2) pass temporal constraints to PC algorithm (features from later time periods cannot cause earlier ones), (3) optionally use GES as alternative to PC for better edge orientation. This reduces false causal edges and could improve feature selection quality.
**Files**: `learning/causal_feature_selector.py`, `domains/crypto/feature_extractor.py`
**Effort**: ~3 hrs
**Domains**: crypto, nfl, mlb, nhl

## Ensemble

### 10.5 XGenBoost: XGBoost-Native Synthetic Data for Augmentation [Tier 3]
**Sources**: ArXiv 2603.06904 (XGenBoost: Synthesizing Small and Large Tabular Datasets with XGBoost)
**Finding**: Generative models built on XGBoost tree ensembles for tabular data synthesis. Unlike VAE/GAN approaches, XGenBoost uses the discriminative tree structure to generate synthetic samples that preserve feature correlations and decision boundaries. Particularly effective for small datasets where deep generative models underfit. This complements Sibyl's existing VAEAugmentor (β-VAE) and TailGAN (WGAN-GP) with a tree-native approach that may better preserve the feature relationships XGBoost models actually exploit.
**Action**: Evaluate XGenBoost as alternative/complement to VAEAugmentor for data augmentation. Current augmentation uses VAEAugmentor (β-VAE) and TailGAN (stress scenarios). XGenBoost would: (1) generate synthetic training samples that preserve XGBoost-compatible feature distributions, (2) augment rare event classes (tail outcomes, extreme market conditions), (3) potentially produce higher-fidelity augmented data since it uses the same model family as the downstream predictor.
**Files**: `domains/shared/vae_augmentor.py`, `domains/crypto/trainer.py`, `domains/mlb/trainer.py`
**Effort**: ~5 hrs
**Domains**: crypto, mlb, nhl

### 10.6 Hardware-Aware Post-Hoc Ensemble Pruning [Tier 3]
**Sources**: ArXiv 2603.10582 (HAPEns: Hardware-Aware Post-Hoc Ensembling for Tabular Data)
**Finding**: Method for pruning ensemble members post-training to balance accuracy vs compute cost. Given a trained ensemble of N models, selects the optimal subset of K models that maximizes accuracy per unit of inference time. Particularly relevant for Sibyl's DirichletStacker with up to 12 experts — at inference time, running all 12 experts (including 7 DL models) is expensive. Pruning to the top-K most complementary experts per prediction context could reduce latency without sacrificing much accuracy.
**Action**: Add ensemble pruning to DirichletStacker inference. Current stacker runs all available experts and combines. Add: (1) profile per-expert inference time, (2) compute pairwise expert complementarity (which experts provide unique information), (3) at inference, run only the top-K experts that maximize accuracy/time ratio. Can also be context-dependent — use fewer experts for high-confidence predictions, all experts for uncertain ones. Fallback: always run the cheap experts (XGBoost, BS), only add DL experts when uncertainty is high.
**Files**: `learning/dirichlet_stacker.py`, `learning/neural_stacker.py`, `domains/crypto/model.py`
**Effort**: ~4 hrs
**Domains**: crypto, equities

## Backtesting

### 10.7 Leakage-Safe Nested CV with Group-Aware Splitting [Tier 2]
**Sources**: ArXiv 2603.06671 (ERP-RiskBench: Leakage-Safe Ensemble Learning for Financial Risk)
**Finding**: Comprehensive study showing that standard ML pipelines for financial risk inflate accuracy when they leak information via: (1) future data in time splits, (2) related entities in same fold (group leakage), (3) feature engineering computed on full dataset before splitting. Nested cross-validation with both time-aware AND group-aware splitting reduces inflated estimates by "a notable margin." The group-aware aspect is critical — in sports, same-team games or same-day markets are correlated and should not appear in both train/test.
**Action**: Audit and harden training pipelines with group-aware splitting. Current trainers use time-based splits (train on older data, test on newer) but don't enforce group separation. For sports: ensure same-team games on the same day don't appear in both train/test folds. For crypto: ensure contracts on the same underlying event are grouped. For economics: ensure related FOMC/CPI contracts from the same event are kept together. Add `group_col` parameter to CPCVSplitter and domain trainers.
**Files**: `domains/shared/cpcv_splitter.py`, `domains/mlb/trainer.py`, `domains/nhl/trainer.py`, `domains/crypto/trainer.py`
**Effort**: ~3 hrs
**Domains**: crypto, nfl, mlb, nhl, economics

## Feature Engineering

### 10.8 TabPFN as Feature Generator for GBDT Ensembles [Tier 2]
**Sources**: r/MachineLearning u/hcarlens (219 upvotes, "Analysis of 350+ ML competitions in 2025" — mlcontests.com)
**Finding**: Competition-winning analysis of 350+ ML competitions shows TabPFN's first appearance as a winning ingredient — but NOT as direct predictor. Winners used TabPFN to generate features that were then fed into GBDT models (XGBoost/LightGBM). This "TabPFN-as-feature-generator" pattern outperformed using TabPFN alone. Also: AutoGluon beat manual XGBoost+LightGBM+TabM ensemble in one competition. XGBoost and LightGBM tied at 14 winning solutions each; CatBoost in 8.
**Action**: Add TabPFN-generated features to XGBoost input. Current TabPFNExpert produces a direct probability estimate fed to DirichletStacker. Instead: also extract TabPFN's internal predictions/embeddings as features for the main XGBoost model. Specifically: (1) TabPFN predicted probability as a meta-feature, (2) TabPFN's attention weights or uncertainty as additional features, (3) feed these into the primary domain XGBoost model alongside raw features. This "stacking as feature engineering" pattern leverages TabPFN's in-context learning while maintaining XGBoost's tabular dominance.
**Files**: `learning/tabpfn_expert.py`, `domains/crypto/feature_extractor.py`, `domains/crypto/trainer.py`
**Effort**: ~3 hrs
**Domains**: crypto, equities
