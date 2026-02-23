# Research Registry Summary

High-level overview of Sibyl's ML research registry: 60 tracked enhancement items across 12 categories, backed by academic papers and mapped to specific code targets.

## Status at a Glance

```
  31 Implemented  ████████████████████░░░░░░░░░░░░░░░░░░░  52%
  29 Proposed     ████████████████████░░░░░░░░░░░░░░░░░░░  48%
  ─────────────────────────────────────────────────────────
  60 Total Items   across 12 categories, 4 priority phases
```

## How It All Fits Together

The 12 research categories map onto the production trading pipeline. Each category addresses a different layer of the system:

```
                              RESEARCH CATEGORY MAP
                     ─────────────────────────────────────

  Raw Data    ──▶ ┌───────────────────┐
                  │ FEATURE ENG       │  Transform raw signals
                  │  sequential-boot  │  (7 items)
                  │  frac-diff        │
                  │  dollar-bars      │
                  │  vol-surface      │
                  │  + 3 more         │
                  └────────┬──────────┘
                           ▼
  Features    ──▶ ┌───────────────────┐
                  │ FEATURE SELECTION │  Which features survive?
                  │  boruta-shap      │  (2 items)
                  │  target-permutation│
                  └────────┬──────────┘
                           ▼
  Model Output ──▶ ┌───────────────────┐
                   │   CALIBRATION     │  Are probabilities honest?
                   │  beta-calibration │  (8 items)
                   │  venn-abers       │
                   │  + 6 more         │
                   └────────┬──────────┘
                            ▼
  Predictions  ──▶ ┌───────────────────┐     ┌───────────────────┐
                   │    ENSEMBLE       │     │     REGIME        │
                   │  deep-ensemble    │     │   regime-moe      │
                   │  dirichlet-stack  │     │  (1 item)         │
                   │  + 5 more         │     └─────────┬─────────┘
                   │  (7 items)        │───────────────┘
                   └────────┬──────────┘
                            ▼
  Position Size ──▶ ┌───────────────────┐     ┌───────────────────┐
                    │     SIZING        │     │    PORTFOLIO      │
                    │  bounded-kelly    │     │  covariance-      │
                    │  regime-kelly     │     │  denoising        │
                    │  + 5 more (7 items│     │  (1 item)         │
                    └────────┬──────────┘     └─────────┬─────────┘
                             │                          │
                             └──────────┬───────────────┘
                                        ▼
  Trade Signal ──▶ ┌───────────────────┐     ┌───────────────────┐
                   │   EXECUTION       │     │   MONITORING      │
                   │  microprice       │     │  alpha-decay-     │
                   │  adverse-sel      │     │  monitor          │
                   │  intra-arb        │     │  (1 item)         │
                   │  + 9 more         │     └─────────┬─────────┘
                   │  (12 items)       │               │
                   └────────┬──────────┘───────────────┘
                            ▼
  Risk Gates   ──▶ ┌───────────────────┐     ┌───────────────────┐
                   │      RISK         │     │      DRIFT        │
                   │  kill-switch      │     │  drift-detection   │
                   │  vpin-toxicity    │     │  pca-drift         │
                   │  expiry-gamma     │     │  per-feature-psi   │
                   │  + 4 more         │     │  + 2 more          │
                   │  (7 items)        │     │  (5 items)         │
                   └────────┬──────────┘     └─────────┬─────────┘
                            │                          │
                            └──────────┬───────────────┘
                                       ▼
  Validation   ──▶ ┌───────────────────┐
                   │   BACKTESTING     │  Is it real alpha?
                   │  cpcv-backtest    │  (2 items)
                   │  tail-gan         │
                   └───────────────────┘
```

## Priority Roadmap

Items are organized into 4 priority phases. Higher priority = foundational infrastructure that other items build upon.

```
  ┌─────────────────────────────────────────────────────────────────────┐
  │ P1: FOUNDATIONS (12 items)                        ALL IMPLEMENTED   │
  │─────────────────────────────────────────────────────────────────────│
  │ bounded-kelly        Baker-McHale shrinkage    calibration-model-sel│
  │ beta-calibration     deep-ensemble             adaptive-correlation │
  │ liquidity-scoring    feature-health-system      boruta-shap         │
  │ signal-ensemble      thompson-strategy         cross-exchange-arb   │
  └─────────────────────────────────────────────────────────────────────┘
                                   │
                                   ▼
  ┌─────────────────────────────────────────────────────────────────────┐
  │ P2: ADVANCED INFERENCE (13 items)                 ALL IMPLEMENTED   │
  │─────────────────────────────────────────────────────────────────────│
  │ venn-abers           pca-drift-detection        glicko2-ratings     │
  │ bayesian-kelly       microprice                 per-model-tracker   │
  │ dirichlet-stacking   conformal-prediction       evt-cvar            │
  │ cpcv-backtest        autoencoder-drift          catboost-stacking   │
  │ black-litterman                                                     │
  └─────────────────────────────────────────────────────────────────────┘
                                   │
                                   ▼
  ┌─────────────────────────────────────────────────────────────────────┐
  │ P3: EXTENDED CAPABILITIES (27 items)        4 impl / 23 proposed   │
  │─────────────────────────────────────────────────────────────────────│
  │ IMPLEMENTED:                                                        │
  │   drift-detection      wasserstein-kelly     target-permutation     │
  │   shap-drift                                                        │
  │ PROPOSED (Tier 1 — low effort):                                     │
  │   sequential-bootstrap  sample-uniqueness     regime-kelly-fraction  │
  │   vpin-toxicity-gate    alpha-decay-monitor   adverse-selection-cost │
  │   expiry-gamma-scaler   options-divergence    intra-market-microarb  │
  │   polymarket-wash-discount                                          │
  │ PROPOSED (Tier 2 — medium effort):                                  │
  │   fractional-diff       per-feature-psi-drift  volume-dollar-bars   │
  │   dynamic-pot-evt       regime-weighted-conformal                    │
  │   lascal-label-shift    covariance-denoising   vol-surface-fitting  │
  │ PROPOSED (existing):                                                │
  │   stacking-ensemble     tabpfn-ensemble        regime-moe           │
  │   tail-gan              drawdown-prediction                         │
  └─────────────────────────────────────────────────────────────────────┘
                                   │
                                   ▼
  ┌─────────────────────────────────────────────────────────────────────┐
  │ P4: FRONTIER RESEARCH (8 items)            2 impl / 6 proposed     │
  │─────────────────────────────────────────────────────────────────────│
  │ IMPLEMENTED:                                                        │
  │   meta-labeling          contextual-bandits                         │
  │ PROPOSED:                                                           │
  │   ppo-strategy-tuning    tft-crypto           cusum-structural-brea │
  │   implementation-shortfall                    propagator-impact     │
  │   entropy-features                                                  │
  └─────────────────────────────────────────────────────────────────────┘
```

## Dependency Graph

Items with explicit `depends_on` / `blocks` relationships. Arrows point from dependency to dependent.

```
  venn-abers ──────────────▶ conformal-prediction ──▶ bayesian-kelly
                                    │                      ▲
                                    ▼                      │
                             regime-weighted-conformal     │
                                                           │
  baker-mchale-kelly ──────────────────────────────────────┘

  catboost-stacking ──────▶ stacking-ensemble

  thompson-strategy ──────▶ contextual-bandits
        │
        └─────────────────▶ ppo-strategy-tuning

  sequential-bootstrap ───▶ sample-uniqueness-weights

  evt-cvar ───────────────▶ dynamic-pot-evt

  beta-calibration ───────▶ lascal-label-shift

  black-litterman ────────▶ covariance-denoising

  (All other 42 items have no cross-item dependencies)
```

## Knowledge Graph Visualizations

> Mermaid diagrams render natively on GitHub. In terminals or viewers without Mermaid support, refer to the ASCII diagrams above.

### Full Research Item Graph

All 60 items grouped by category, with dependency edges and status coloring. Green = implemented, orange = proposed.

```mermaid
graph TB
    subgraph FE["Feature Engineering (7)"]
        seqboot["sequential-bootstrap"]:::todo
        uniqueness["sample-uniqueness"]:::todo
        fracdiff["fractional-diff"]:::todo
        dollarbars["volume-dollar-bars"]:::todo
        volsurf["vol-surface-fitting"]:::todo
        cusum["cusum-structural"]:::todo
        entropy["entropy-features"]:::todo
    end

    subgraph FS["Feature Selection (2)"]
        boruta["boruta-shap"]:::done
        targetperm["target-permutation"]:::done
    end

    subgraph CAL["Calibration (8)"]
        betacal["beta-calibration"]:::done
        calsel["calib-model-selection"]:::done
        conformal["conformal-prediction"]:::done
        glicko["glicko2-ratings"]:::done
        permodel["per-model-tracker"]:::done
        venn["venn-abers"]:::done
        rwc["regime-weighted-conformal"]:::todo
        lascal["lascal-label-shift"]:::todo
    end

    subgraph ENS["Ensemble (7)"]
        deepens["deep-ensemble"]:::done
        dirichlet["dirichlet-stacking"]:::done
        signalens["signal-ensemble"]:::done
        cbstack["catboost-stacking"]:::done
        stackens["stacking-ensemble"]:::todo
        tabpfn["tabpfn-ensemble"]:::todo
        tft["tft-crypto"]:::todo
    end

    subgraph REG["Regime (1)"]
        regime["regime-moe"]:::todo
    end

    subgraph SIZ["Sizing (7)"]
        bounded["bounded-kelly"]:::done
        baker["baker-mchale"]:::done
        bayesk["bayesian-kelly"]:::done
        adaptcor["adaptive-correlation"]:::done
        bl["black-litterman"]:::done
        wass["wasserstein-kelly"]:::done
        regkelly["regime-kelly-fraction"]:::todo
    end

    subgraph PORT["Portfolio (1)"]
        covdenoise["covariance-denoising"]:::todo
    end

    subgraph EXE["Execution (12)"]
        micro["microprice"]:::done
        thompson["thompson-strategy"]:::done
        ctxban["contextual-bandits"]:::done
        metalab["meta-labeling"]:::done
        xarb["cross-exchange-arb"]:::done
        ppo["ppo-strategy-tuning"]:::todo
        advsel["adverse-selection"]:::todo
        optdiv["options-divergence"]:::todo
        microarb["intra-market-arb"]:::todo
        polywash["polymarket-wash"]:::todo
        implshort["impl-shortfall"]:::todo
        propagator["propagator-impact"]:::todo
    end

    subgraph MON["Monitoring (1)"]
        alphadecay["alpha-decay-monitor"]:::todo
    end

    subgraph RISK["Risk (7)"]
        liq["liquidity-scoring"]:::done
        fh["feature-health"]:::done
        cvar["evt-cvar"]:::done
        ddpred["drawdown-prediction"]:::todo
        vpin["vpin-toxicity"]:::todo
        expgamma["expiry-gamma"]:::todo
        dynpot["dynamic-pot-evt"]:::todo
    end

    subgraph DRIFT["Drift Detection (5)"]
        adwin["drift-detection"]:::done
        pca["pca-drift"]:::done
        ae["autoencoder-drift"]:::done
        shapdr["shap-drift"]:::done
        psidrift["per-feature-psi"]:::todo
    end

    subgraph BT["Backtesting (2)"]
        cpcv["cpcv-backtest"]:::done
        tailgan["tail-gan"]:::todo
    end

    venn -->|depends| conformal
    conformal -->|depends| bayesk
    conformal -->|depends| rwc
    baker -->|blocks| bayesk
    cbstack -->|blocks| stackens
    thompson -->|blocks| ctxban
    thompson -->|blocks| ppo
    seqboot -->|blocks| uniqueness
    cvar -->|blocks| dynpot
    betacal -->|blocks| lascal
    bl -->|blocks| covdenoise

    classDef done fill:#2d6a4f,stroke:#1b4332,color:#d8f3dc
    classDef todo fill:#9a3412,stroke:#7c2d12,color:#fed7aa
```

### Pipeline Flow

How the 12 research categories connect through the production trading pipeline:

```mermaid
graph LR
    FE["Feature Eng\n7 items"]:::cat --> FS["Feature Sel\n2 items"]:::cat
    FS --> CAL["Calibration\n8 items"]:::cat
    CAL --> ENS["Ensemble\n7 items"]:::cat
    REG["Regime\n1 item"]:::cat --> ENS
    ENS --> SIZ["Sizing\n7 items"]:::cat
    PORT["Portfolio\n1 item"]:::cat --> SIZ
    SIZ --> EXE["Execution\n12 items"]:::cat
    MON["Monitoring\n1 item"]:::cat --> EXE
    EXE --> RISK["Risk\n7 items"]:::cat
    DRIFT["Drift\n5 items"]:::cat --> RISK
    RISK --> TRADE(("Trade\nExecuted")):::endpoint
    BT["Backtesting\n2 items"]:::cat -.->|validates| ENS

    classDef cat fill:#1e3a5f,stroke:#2d5f8a,color:#b8d4e8
    classDef endpoint fill:#4a7c59,stroke:#2d6a4f,color:#d8f3dc
```

### Dependency Chains (Detail)

Focused view of items involved in dependency relationships:

```mermaid
graph LR
    subgraph sizing ["Sizing Chain"]
        VA["venn-abers\n(B3)"]:::done --> CP["conformal-prediction\n(D2)"]:::done
        CP --> BK["bayesian-kelly\n(B4)"]:::done
        BMK["baker-mchale\n(B4)"]:::done --> BK
        CP --> RWC["regime-weighted-conformal\n(proposed)"]:::todo
    end

    subgraph ensemble_chain ["Ensemble Chain"]
        CS["catboost-stacking\n(D2)"]:::done -.->|blocks| SE["stacking-ensemble\n(proposed)"]:::todo
    end

    subgraph execution_chain ["Execution Chain"]
        TS["thompson-strategy\n(C4)"]:::done --> CB["contextual-bandits\n(C10)"]:::done
        TS -.->|blocks| PPO["ppo-strategy-tuning\n(proposed)"]:::todo
    end

    subgraph new_chains ["New P3 Chains"]
        SB["sequential-bootstrap\n(proposed)"]:::todo --> SUW["sample-uniqueness\n(proposed)"]:::todo
        CVAR["evt-cvar\n(C10)"]:::done --> DPOT["dynamic-pot-evt\n(proposed)"]:::todo
        BCAL["beta-calibration\n(B5)"]:::done --> LASC["lascal-label-shift\n(proposed)"]:::todo
        BL["black-litterman\n(D2)"]:::done --> COV["covariance-denoising\n(proposed)"]:::todo
    end

    classDef done fill:#2d6a4f,stroke:#1b4332,color:#d8f3dc
    classDef todo fill:#9a3412,stroke:#7c2d12,color:#fed7aa
```

### Category Distribution

```mermaid
pie title Research Items by Category
    "Execution" : 12
    "Calibration" : 8
    "Ensemble" : 7
    "Sizing" : 7
    "Risk" : 7
    "Feature Engineering" : 7
    "Drift" : 5
    "Feature Selection" : 2
    "Backtesting" : 2
    "Regime" : 1
    "Monitoring" : 1
    "Portfolio" : 1
```

### Implementation Timeline

```mermaid
gantt
    title Research Implementation by Session
    dateFormat X
    axisFormat %s

    section Calibration
    drift-detection (B1)           :done, 1, 2
    per-model-tracker (B2)         :done, 2, 3
    venn-abers (B3)                :done, 3, 4
    glicko2-ratings (B3)           :done, 3, 4
    calibration-model-sel (B4)     :done, 4, 5
    beta-calibration (B5)          :done, 5, 6
    conformal-prediction (D2)      :done, 12, 13

    section Sizing
    bounded-kelly (B4)             :done, 4, 5
    baker-mchale (B4)              :done, 4, 5
    bayesian-kelly (B4)            :done, 4, 5
    microprice (B4)                :done, 4, 5
    adaptive-correlation (B7)      :done, 6, 7
    black-litterman (D2)           :done, 12, 13

    section Ensemble
    dirichlet-stacking (B5)        :done, 5, 6
    deep-ensemble (B7)             :done, 6, 7
    catboost-stacking (D2)         :done, 12, 13
    signal-ensemble (C10)          :done, 10, 11

    section Sizing (cont.)
    wasserstein-kelly (D8)         :done, 14, 15

    section Feature Selection
    boruta-shap (C5)               :done, 9, 10
    target-permutation (D8)        :done, 14, 15

    section Risk + Drift
    pca-drift (B3)                 :done, 3, 4
    liquidity-scoring (B7)         :done, 6, 7
    feature-health (B8)            :done, 7, 8
    evt-cvar (C10)                 :done, 10, 11
    autoencoder-drift (D2)         :done, 12, 13
    cpcv-backtest (D2)             :done, 12, 13
    shap-drift (D8)                :done, 14, 15

    section Execution
    meta-labeling (C3)             :done, 8, 9
    thompson-strategy (C4)         :done, 9, 10
    cross-exchange-arb (C7)        :done, 10, 11
    contextual-bandits (C10)       :done, 10, 11
```

### Domain Coverage Graph

Which domains each category primarily serves:

```mermaid
graph LR
    CRYPTO["Crypto\n59 items"]:::domain
    NFL["NFL\n39 items"]:::domain
    MLB["MLB\n32 items"]:::domain
    NHL["NHL\n31 items"]:::domain
    ECON["Economics\n22 items"]:::domain

    CAL["Calibration"]:::cat
    ENS["Ensemble"]:::cat
    SIZ["Sizing"]:::cat
    EXE["Execution"]:::cat
    RISK["Risk"]:::cat
    DRI["Drift"]:::cat
    FS["Feature Sel"]:::cat
    FE["Feature Eng"]:::cat
    BT["Backtesting"]:::cat

    CAL --- CRYPTO & NFL & MLB & NHL
    ENS --- CRYPTO & NFL
    SIZ --- CRYPTO & NFL
    EXE --- CRYPTO & NFL
    RISK --- CRYPTO & NFL & MLB & NHL & ECON
    DRI --- CRYPTO & NFL & MLB & NHL & ECON
    FS --- CRYPTO & NFL & MLB & NHL
    FE --- CRYPTO & NFL & MLB & NHL
    BT --- CRYPTO & NFL & MLB & NHL

    classDef domain fill:#4a3728,stroke:#6b4f3a,color:#e8d5c4
    classDef cat fill:#1e3a5f,stroke:#2d5f8a,color:#b8d4e8
```

## Domain Coverage

Which research items apply to which prediction domains:

| Item | Crypto | NFL | MLB | NHL | Econ | Weather |
|------|:------:|:---:|:---:|:---:|:----:|:-------:|
| **Feature Engineering** | | | | | | |
| sequential-bootstrap | x | x | x | x | | |
| sample-uniqueness-weights | x | x | x | x | | |
| fractional-differentiation | x | x | x | x | | |
| volume-dollar-bars | x | | | | | |
| vol-surface-fitting | x | | | | | |
| cusum-structural-breaks | x | | | | | |
| entropy-features | x | | | | | |
| **Feature Selection** | | | | | | |
| boruta-shap | x | x | x | x | | |
| target-permutation | x | x | x | x | | |
| **Calibration** | | | | | | |
| beta-calibration | x | x | x | x | | |
| calibration-model-selection | x | x | x | x | | |
| conformal-prediction | x | x | | | | |
| glicko2-ratings | | x | x | x | | |
| per-model-tracker | x | x | x | x | x | |
| venn-abers | x | x | | | | |
| regime-weighted-conformal | x | | | | | |
| lascal-label-shift | x | x | x | x | x | |
| **Ensemble** | | | | | | |
| catboost-stacking | x | x | x | x | | |
| deep-ensemble | x | x | | | | |
| dirichlet-stacking | x | | | | | |
| signal-ensemble | x | x | x | x | x | |
| stacking-ensemble | x | | | | | |
| tabpfn-ensemble | x | x | x | | | |
| tft-crypto | x | | | | | |
| **Sizing** | | | | | | |
| adaptive-correlation | x | | | | | |
| baker-mchale-kelly | x | x | | | | |
| bayesian-kelly | x | x | | | | |
| black-litterman | x | x | x | x | x | |
| bounded-kelly | x | x | x | x | x | |
| wasserstein-kelly | x | x | x | x | x | |
| regime-kelly-fraction | x | | | | | |
| **Portfolio** | | | | | | |
| covariance-denoising | x | x | x | x | x | |
| **Execution** | | | | | | |
| contextual-bandits | x | x | | | | |
| cross-exchange-arb | x | | | | | |
| meta-labeling | x | x | | | | |
| microprice | x | x | x | x | x | |
| ppo-strategy-tuning | x | x | x | x | x | |
| thompson-strategy | x | x | x | x | x | |
| adverse-selection-cost | x | | | | | |
| options-divergence-signal | x | | | | | |
| intra-market-microarb | x | | | | | |
| polymarket-wash-discount | x | | | | | |
| implementation-shortfall | x | x | x | x | x | |
| propagator-impact-model | x | | | | | |
| **Monitoring** | | | | | | |
| alpha-decay-monitor | x | x | x | x | x | |
| **Risk** | | | | | | |
| evt-cvar | x | x | x | x | x | |
| feature-health-system | x | x | x | x | x | |
| liquidity-scoring | x | x | x | x | x | |
| drawdown-prediction | x | x | x | x | x | |
| vpin-toxicity-gate | x | | | | | |
| expiry-gamma-scaler | x | | | | | |
| dynamic-pot-evt | x | x | x | x | x | |
| **Drift** | | | | | | |
| autoencoder-drift | x | x | x | x | x | |
| drift-detection | x | | | | | |
| pca-drift-detection | x | x | x | x | x | |
| shap-drift | x | x | x | x | x | |
| per-feature-psi-drift | x | x | x | x | x | |
| **Backtesting** | | | | | | |
| cpcv-backtest | x | x | x | x | | |
| tail-gan | x | | | | x | |
| **Regime** | | | | | | |
| regime-moe | x | | | | | |

**Coverage by domain**: Crypto (59), NFL (39), MLB (32), NHL (31), Economics (22), Weather (0)

## Implementation Timeline

When each item was implemented, grouped by development session:

```
  Session    Items Implemented                              Count
  ───────────────────────────────────────────────────────────────
  B1         drift-detection                                  1
  B2         per-model-tracker                                1
  B3         glicko2-ratings, pca-drift-detection,            3
             venn-abers
  B4         baker-mchale-kelly, bayesian-kelly,              5
             bounded-kelly, calibration-model-selection,
             microprice
  B5         beta-calibration, dirichlet-stacking             2
  B7         adaptive-correlation, deep-ensemble,             3
             liquidity-scoring
  B8         feature-health-system                            1
  C3         meta-labeling                                    1
  C4         thompson-strategy                                1
  C5         boruta-shap                                      1
  C7/C9      cross-exchange-arb                               1
  C10        contextual-bandits, evt-cvar,                    3
             signal-ensemble
  D2         autoencoder-drift, black-litterman,              5
             catboost-stacking, conformal-prediction,
             cpcv-backtest
  D8         target-permutation, wasserstein-kelly,          3
             shap-drift
  ───────────────────────────────────────────────────────────────
  Total                                                      31
```

## Category Summaries

### Feature Engineering (7 items, all proposed)

Transforming raw data into better model inputs via information-theoretic and financial-specific techniques.

| Item | Status | Source | Key Idea |
|------|--------|--------|----------|
| sequential-bootstrap | **proposed** | De Prado AFML Ch.4 | Uniqueness-weighted bootstrap for overlapping labels |
| sample-uniqueness-weights | **proposed** | De Prado AFML Ch.4 | `uniqueness(i) = mean(1/c_t)` concurrency weighting |
| fractional-differentiation | **proposed** | De Prado AFML Ch.5 | Min-d fractional differencing preserving memory |
| volume-dollar-bars | **proposed** | De Prado AFML Ch.2 | Information-driven sampling (bar per $X volume) |
| vol-surface-fitting | **proposed** | Gatheral SVI 2014 | Parametric vol surface for stable options-implied probs |
| cusum-structural-breaks | **proposed** | De Prado AFML Ch.17 | Hard structural break detection (complements HMM) |
| entropy-features | **proposed** | De Prado AFML Ch.18 | Shannon entropy + LZ complexity as predictability signal |

### Calibration (8 items, 6 implemented / 2 proposed)

Ensuring model probabilities are honest and well-calibrated for profitable Kelly sizing.

```
  Raw Model P(win)
       │
       ▼
  BetaCalibrator ──── 3-param (a,b,c), Kull 2017
       │
       ▼
  Venn-ABERS ──────── conformal intervals [p_lo, p_hi]
       │
       ├──▶ ConformalPredictor ── finite-sample coverage
       │         └──▶ RegimeWeightedConformal (proposed)
       │
       ▼
  PerModelTracker ─── Beta posteriors per domain
       │
       ├──▶ BayesianRefitTrigger
       ├──▶ EloRefitTrigger (NFL/MLB/NHL thresholds)
       └──▶ EconomicsRefitTrigger (per-indicator)
```

| Item | Status | Paper | Key Idea |
|------|--------|-------|----------|
| beta-calibration | impl | Kull et al. 2017 | 3-param beta: `1/(1 + 1/(e^c * p^a * (1-p)^b))` |
| calibration-model-selection | impl | Walsh & Joshi 2024 | Optimize for Brier score, not AUC |
| conformal-prediction | impl | Barber et al. 2024 | Split conformal + adaptive online alpha |
| glicko2-ratings | impl | Glickman 2013 | Dynamic mu/phi/sigma ratings for sports |
| per-model-tracker | impl | -- | Beta posteriors on per-domain accuracy |
| venn-abers | impl | Vovk & Petej 2014 | PAVA isotonic regression intervals |
| regime-weighted-conformal | **proposed** | arXiv 2025 | HMM-weighted nonconformity scores |
| lascal-label-shift | **proposed** | NeurIPS 2024 | Unsupervised recalibration under label shift |

### Ensemble (7 items, 4 implemented / 3 proposed)

Combining multiple model predictions for robust probability estimates.

```
  ┌─────────────────────────────────────────────────┐
  │              Ensemble Architecture              │
  │                                                 │
  │   XGBoost (5 seeds)                             │
  │       │         ┌──── LightGBM (seed 45)        │
  │       │         │     CatBoost (seed 46)        │
  │       ▼         ▼                               │
  │   Deep Ensemble    Diverse BaseLearners         │
  │       │                │                        │
  │       └────┬───────────┘                        │
  │            ▼                                    │
  │   DirichletStacker ─── ML + BS expert weights   │
  │       │                                         │
  │       ▼                                         │
  │   CatBoostMetaStacker ─ 8 meta-features,        │
  │       │                  non-linear combination  │
  │       ▼                                         │
  │   SignalEnsembleStrategy ── multi-strategy       │
  │                              majority vote       │
  └─────────────────────────────────────────────────┘
```

| Item | Status | Paper | Key Idea |
|------|--------|-------|----------|
| deep-ensemble | impl | Lakshminarayanan 2017 | 5-seed variance as epistemic uncertainty |
| dirichlet-stacking | impl | -- | Responsibility-weighted ML+BS combination |
| signal-ensemble | impl | FinRL 2025 | Confidence-weighted majority voting |
| catboost-stacking | impl | Prokhorenkova 2018 | Ordered boosting, 8 meta-features |
| stacking-ensemble | **proposed** | Wolpert 1992 | XGB+LGB+CB + logistic meta-learner |
| tabpfn-ensemble | **proposed** | Hollmann 2025 | Tabular foundation model member |
| tft-crypto | **proposed** | Lim et al. 2021 | Temporal Fusion Transformer |

### Sizing (7 items, 6 implemented / 1 proposed)

Position sizing: from raw edge to final bet size.

```
  Model Edge
      │
      ├──▶ Bounded Kelly ──── KL-divergence for [0,1] markets (Meister 2024)
      │         │
      │         ▼
      ├──▶ Bayesian Kelly ─── integrate over Venn-ABERS interval
      │         │
      │         ▼
      ├──▶ Baker-McHale ───── shrinkage: k*(1 - 1/(n*edge^2))
      │         │
      │         ▼
      ├──▶ EWMA Correlation ─ scale down when |BTC↔ETH corr| > 0.85
      │         │
      │         ▼
      ├──▶ Wasserstein-Kelly ─ DRO worst-case via L1 ball (alt. to Bayesian)
      │         │
      │         ▼
      ├──▶ Regime-Kelly ────── HMM-gated fraction (proposed)
      │         │
      │         ▼
      └──▶ Black-Litterman ── cross-domain capital allocation (6x6 cov)
                │
                ▼
          Final Size (cents)
```

| Item | Status | Paper | Key Idea |
|------|--------|-------|----------|
| bounded-kelly | impl | Meister 2024 | KL-divergence bound for binary contracts |
| baker-mchale-kelly | impl | Baker & McHale 2013 | Shrinkage under parameter uncertainty |
| bayesian-kelly | impl | Meister 2024 | Integrate Kelly over posterior interval |
| adaptive-correlation | impl | Engle 2002 | EWMA cross-asset correlation (lambda=0.94) |
| black-litterman | impl | Black & Litterman 1992 | Domain views + equilibrium weights |
| wasserstein-kelly | impl | Sun & Zou 2025 | Distributionally robust via Wasserstein ball |
| regime-kelly-fraction | **proposed** | Hsieh et al. 2025 | Full/half/quarter Kelly gated by HMM regime |

### Execution (12 items, 5 implemented / 7 proposed)

Trade execution: strategy selection, microstructure alpha, cross-exchange arbitrage, and execution quality measurement.

```
  Market Data
      │
      ▼
  Microprice (Stoikov) ──── BBO imbalance-adjusted mid
      │
      ▼
  ContextualStrategySelector
      │  LinUCB (7-dim context)
      │  ↓ fallback
      │  ThompsonStrategySelector
      │  (Beta posterior bandit)
      │
      ├──▶ DirectionalStrategy
      │         ├──▶ OptionsImplied divergence signal (proposed)
      │         └──▶ Adverse selection tracking (proposed)
      ├──▶ CrossExchangeArbStrategy
      │         └──▶ Polymarket wash discount (proposed)
      ├──▶ IntraMarketMicroArb (proposed)
      └──▶ MetaLabeler gate ──── P(profitable) from 12 meta-features
```

| Item | Status | Paper | Key Idea |
|------|--------|-------|----------|
| microprice | impl | Stoikov 2018 | `mid + imbalance * half_spread * adj` |
| thompson-strategy | impl | Various 2024 | Beta posterior bandit switching |
| contextual-bandits | impl | Li et al. 2010 | LinUCB, 7-dim context, Sherman-Morrison |
| meta-labeling | impl | De Prado 2018 | 2nd-level XGBoost on 12 meta-features |
| cross-exchange-arb | impl | Becker 2025 | Kalshi-Polymarket price divergence |
| adverse-selection-cost | **proposed** | Harris 2003 | Post-fill price impact at multiple horizons |
| options-divergence-signal | **proposed** | -- | Options-implied vs market price divergence alpha |
| intra-market-microarb | **proposed** | CoinDesk 2026 | YES+NO < $1 exploitation on thin books |
| polymarket-wash-discount | **proposed** | Columbia 2025 | 0.75x volume discount on Polymarket depth |
| implementation-shortfall | **proposed** | Bacidore et al. 2003 | Delay + impact + opportunity + timing decomposition |
| propagator-impact-model | **proposed** | Lehalle 2014 | Power-law transient impact decay (t^{-0.5}) |
| ppo-strategy-tuning | **proposed** | Schulman 2017 | RL-based dynamic config tuning |

### Risk (7 items, 3 implemented / 4 proposed)

Pre-trade risk gating: the 6-layer hierarchy that every signal must pass through.

```
  Signal ──▶ KillSwitch ──▶ PositionLimits ──▶ LiquidityGate
                                                     │
             ┌───────────────────────────────────────┘
             ▼
         FeatureHealth ──▶ CVaRGate ──▶ DriftGate ──▶ Approved
                              │
                              └──▶ Dynamic POT-EVT (proposed)
                                   VPIN gate (proposed)
                                   Expiry gamma scaler (proposed)
```

| Item | Status | Paper | Key Idea |
|------|--------|-------|----------|
| liquidity-scoring | impl | CME Group 2025 | Hard-block spread >15%, soft-scale 8-15% |
| feature-health-system | impl | -- | Per-group NaN/zero ratio monitoring |
| evt-cvar | impl | Various 2024 | GPD tail fit, CVaR-based scaling/blocking |
| drawdown-prediction | **proposed** | Various 2025 | ML proactive drawdown classifier |
| vpin-toxicity-gate | **proposed** | Easley et al. 2012 | Volume-bucketed informed trading detection |
| expiry-gamma-scaler | **proposed** | Taleb 1997 | Exponential size reduction near binary expiry |
| dynamic-pot-evt | **proposed** | McNeil & Frey 2000 | Regime-conditional GPD parameters |

### Drift Detection (5 items, 4 implemented / 1 proposed)

Detecting when model assumptions have shifted and predictions may be unreliable.

```
  Feature Vectors                     Settlement Errors
       │                                    │
       ▼                                    ▼
  PCADriftDetector ───┐             CalibrationDriftDetector
  (SVD recon error)   │             (ADWIN from River)
                      │                     │
  AutoencoderDriftDet─┤                     │
  (d→d/2→d/4→d/2→d)  │                     │
                      │                     │
  SHAPMonitor ────────┤                     │
  (per-feature KS)    │                     │
                      │                     │
  PSI Drift (proposed)┤                     │
  (per-feature PSI)   │                     │
                      ▼                     ▼
               FeatureHealthChecker    DriftGate (scale 0.5x)
               (Layer 4 in risk)       (Layer 6 in risk)
```

| Item | Status | Paper | Key Idea |
|------|--------|-------|----------|
| drift-detection | impl | Bifet & Gavalda 2007 | ADWIN adaptive windowing |
| pca-drift-detection | impl | -- | SVD reconstruction error threshold |
| autoencoder-drift | impl | Various 2025 | Pure-numpy autoencoder OOD |
| shap-drift | impl | Various 2024 | SHAP value distribution KS test |
| per-feature-psi-drift | **proposed** | -- | Per-feature PSI/Wasserstein distance tracking |

### Feature Selection (2 items, all implemented)

Pruning features to those with genuine predictive signal.

| Item | Status | Paper | Key Idea |
|------|--------|-------|----------|
| boruta-shap | impl | Keany 2020 | Shadow features + SHAP/gain importance |
| target-permutation | impl | Various 2025 | P-value via permuted-target null distribution |

### Portfolio (1 item, proposed)

Cross-domain capital allocation optimization.

| Item | Status | Paper | Key Idea |
|------|--------|-------|----------|
| covariance-denoising | **proposed** | De Prado 2020 | Marcenko-Pastur RMT denoising of 6x6 domain covariance |

### Monitoring (1 item, proposed)

Tracking signal quality and alpha persistence over time.

| Item | Status | Paper | Key Idea |
|------|--------|-------|----------|
| alpha-decay-monitor | **proposed** | Narang 2013 | Signal half-life via autocorrelation at multiple lags |

### Backtesting (2 items, 1 implemented / 1 proposed)

Validating that observed alpha is real, not overfit.

| Item | Status | Paper | Key Idea |
|------|--------|-------|----------|
| cpcv-backtest | impl | Various 2024 | CPCV + PBO + Deflated Sharpe (De Prado) |
| tail-gan | **proposed** | Cont et al. 2023 | GAN-generated extreme stress scenarios |

### Regime (1 item, proposed)

Adapting model behavior to market regimes.

| Item | Status | Paper | Key Idea |
|------|--------|-------|----------|
| regime-moe | **proposed** | Various 2025 | Mixture of Experts with HMM gating |

## Proposed Items (Future Work)

29 items remain in the pipeline, organized by priority and effort:

### P3 Tier 1: High Impact, Low Effort (10 items)

| Item | Category | Impact | Extends |
|------|----------|:------:|---------|
| sequential-bootstrap | feature_engineering | significant | All 4 trainers |
| sample-uniqueness-weights | feature_engineering | significant | All 4 trainers |
| regime-kelly-fraction | sizing | significant | directional.py + HMM |
| vpin-toxicity-gate | risk | significant | risk/ + features |
| alpha-decay-monitor | monitoring | moderate | monitoring/ |
| adverse-selection-cost | execution | significant | trade_logger |
| expiry-gamma-scaler | risk | significant | position_limits |
| options-divergence-signal | execution | significant | options_implied |
| intra-market-microarb | execution | significant | execution/ |
| polymarket-wash-discount | execution | moderate | liquidity_gate |

### P3 Tier 2: High Impact, Medium Effort (8 items)

| Item | Category | Impact | Extends |
|------|----------|:------:|---------|
| fractional-differentiation | feature_engineering | significant | crypto features |
| per-feature-psi-drift | drift | significant | feature_health |
| volume-dollar-bars | feature_engineering | significant | crypto data |
| dynamic-pot-evt | risk | significant | tail_risk |
| regime-weighted-conformal | calibration | significant | conformal + HMM |
| lascal-label-shift | calibration | significant | beta_calibrator |
| covariance-denoising | portfolio | moderate | BL allocator |
| vol-surface-fitting | feature_engineering | significant | options_implied |

### P3 Existing Proposed (5 items)

| Item | Category | Effort | Impact | New Deps |
|------|----------|:------:|:------:|----------|
| stacking-ensemble | ensemble | medium | moderate | lightgbm, catboost |
| tabpfn-ensemble | ensemble | medium | moderate | tabpfn |
| regime-moe | regime | medium | significant | hmmlearn |
| tail-gan | backtesting | medium | moderate | torch |
| drawdown-prediction | risk | medium | moderate | -- |

### P4: Frontier Research (6 items)

| Item | Category | Effort | Impact | New Deps |
|------|----------|:------:|:------:|----------|
| cusum-structural-breaks | feature_engineering | medium | moderate | -- |
| entropy-features | feature_engineering | medium | moderate | -- |
| implementation-shortfall | execution | medium-high | moderate | -- |
| propagator-impact-model | execution | medium-high | moderate | -- |
| ppo-strategy-tuning | execution | high | significant | stable-baselines3 |
| tft-crypto | ensemble | high | significant | torch, pytorch-lightning |

## Academic References

48+ unique papers underpin the registry. Key foundational works:

- **De Prado AFML**: Ch.2 (dollar bars), Ch.4 (sequential bootstrap, uniqueness), Ch.5 (frac diff), Ch.17 (CUSUM), Ch.18 (entropy)
- **Kelly Sizing**: Meister 2024 (bounded Kelly), Baker & McHale 2013 (shrinkage), Black & Litterman 1992 (allocation), Sun & Zou 2025 (Wasserstein DRO)
- **Calibration**: Kull et al. 2017 (beta calibration), Vovk & Petej 2014 (Venn-ABERS), Glickman 2013 (Glicko-2)
- **Ensemble**: Lakshminarayanan 2017 (deep ensemble), Wolpert 1992 (stacking), Prokhorenkova 2018 (CatBoost)
- **Execution**: Stoikov 2018 (microprice), De Prado 2018 (meta-labeling), Li et al. 2010 (LinUCB), Harris 2003 (adverse selection)
- **Risk**: Easley et al. 2012 (VPIN), Taleb 1997 (gamma), McNeil & Frey 2000 (EVT)
- **Microstructure**: Lehalle & Laruelle 2014 (propagator model, VPIN), Bacidore et al. 2003 (implementation shortfall)
- **Risk/Drift**: Bifet & Gavalda 2007 (ADWIN), Various 2024 (EVT-GPD)
- **Validation**: Various 2024 (CPCV + PBO), Walsh & Joshi 2024 (Brier model selection)

Paper notes are in `research/papers/<item-id>.md`.

## CLI Access

```bash
sibyl research list                            # All items with status
sibyl research show <item-id>                  # Full details + dependencies
sibyl research roadmap                         # Priority-grouped view
sibyl research status <item-id> <new-status>   # Update lifecycle
sibyl research benchmark <item-id> brier=0.18  # Record evaluation results
```
