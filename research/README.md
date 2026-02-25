# Research Registry Summary

High-level overview of Sibyl's ML research registry: 78 tracked enhancement items across 14 categories, backed by academic papers and mapped to specific code targets.

## Status at a Glance

```
  65 Implemented  █████████████████████████████████░░░░░░░  83%
  12 Proposed     █████░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░  15%
   1 Superseded   ░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░   1%
  ─────────────────────────────────────────────────────────
  78 Total Items   across 14 categories, 5 priority phases
```

## How It All Fits Together

The 14 research categories map onto the production trading pipeline. Each category addresses a different layer of the system:

```
                              RESEARCH CATEGORY MAP
                     ─────────────────────────────────────

  Raw Data    ──▶ ┌───────────────────┐
                  │ FEATURE ENG       │  Transform raw signals
                  │  sequential-boot  │  (9 items)
                  │  frac-diff        │
                  │  dollar-bars      │
                  │  vol-surface      │
                  │  + 4 more         │
                  └────────┬──────────┘
                           ▼
  Features    ──▶ ┌───────────────────┐
                  │ FEATURE SELECTION │  Which features survive?
                  │  boruta-shap      │  (4 items)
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
                   │  + 7 more         │     └─────────┬─────────┘
                   │  (9 items)        │───────────────┘
                   └────────┬──────────┘
                            ▼
  Position Size ──▶ ┌───────────────────┐     ┌───────────────────┐
                    │     SIZING        │     │    PORTFOLIO      │
                    │  bounded-kelly    │     │  covariance-      │
                    │  regime-kelly     │     │  denoising        │
                    │  + 5 more (7 items│     │  (3 items)        │
                    └────────┬──────────┘     └─────────┬─────────┘
                             │                          │
                             └──────────┬───────────────┘
                                        ▼
  Trade Signal ──▶ ┌───────────────────┐     ┌───────────────────┐
                   │   EXECUTION       │     │   MONITORING      │
                   │  microprice       │     │  alpha-decay-     │
                   │  adverse-sel      │     │  monitor          │
                   │  intra-arb        │     │  (2 items)        │
                   │  + 11 more        │     └─────────┬─────────┘
                   │  (18 items)       │               │
                   └────────┬──────────┘───────────────┘
                            ▼
  Risk Gates   ──▶ ┌───────────────────┐     ┌───────────────────┐
                   │      RISK         │     │      DRIFT        │
                   │  kill-switch      │     │  drift-detection  │
                   │  vpin-toxicity    │     │  pca-drift        │
                   │  expiry-gamma     │     │  per-feature-psi  │
                   │  + 5 more         │     │  + 2 more         │
                   │  (8 items)        │     │  (5 items)        │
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

Items are organized into 5 priority phases. Higher priority = foundational infrastructure that other items build upon.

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
  │ P3: EXTENDED CAPABILITIES (28 items)       27 impl / 1 superseded    │
  │─────────────────────────────────────────────────────────────────────│
  │ IMPLEMENTED:                                                        │
  │   drift-detection        wasserstein-kelly     target-permutation   │
  │   shap-drift             sequential-bootstrap  sample-uniqueness    │
  │   regime-kelly-fraction  vpin-toxicity-gate    alpha-decay-monitor  │
  │   adverse-selection-cost expiry-gamma-scaler   options-divergence   │
  │   intra-market-microarb  polymarket-wash-discount                   │
  │   fractional-diff        per-feature-psi-drift regime-moe           │
  │   volume-dollar-bars     dynamic-pot-evt       lascal-label-shift   │
  │   covariance-denoising   vol-surface-fitting   tabpfn-ensemble      │
  │   drawdown-prediction    regime-weighted-conf  tail-gan             │
  │ SUPERSEDED:                                                         │
  │   stacking-ensemble                                                 │
  └─────────────────────────────────────────────────────────────────────┘
                                   │
                                   ▼
  ┌─────────────────────────────────────────────────────────────────────┐
  │ P4: FRONTIER RESEARCH (8 items)                    ALL IMPLEMENTED   │
  │─────────────────────────────────────────────────────────────────────│
  │   meta-labeling          contextual-bandits    entropy-features     │
  │   implementation-shortfall propagator-impact   ppo-strategy-tuning  │
  │   tft-crypto             cusum-structural-break                     │
  └─────────────────────────────────────────────────────────────────────┘
                                  │
                                  ▼
  ┌─────────────────────────────────────────────────────────────────────┐
  │ P5: FUTURE ENHANCEMENTS (12 items)                  ALL PROPOSED    │
  │─────────────────────────────────────────────────────────────────────│
  │ TIER 1 (highest impact):                                            │
  │   live-pnl-attribution      correlation-shock-stress                │
  │   regime-execution-tactics   slippage-attribution                   │
  │ TIER 2 (good impact):                                               │
  │   transformer-xl-expert      multi-task-domain-learning             │
  │   active-learning-query      vwap-twap-execution                    │
  │ TIER 3 (solid, can defer):                                          │
  │   rfe-stability-selection    dynamic-portfolio-rebalancing          │
  │   market-microstructure-feat tail-dependence-monitoring             │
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

  black-litterman ────────▶ dynamic-portfolio-rebalancing

  regime-kelly-fraction ─▶ regime-execution-tactics

  (All other 57 items have no cross-item dependencies)
```

## Knowledge Graph Visualizations

> Mermaid diagrams render natively on GitHub. In terminals or viewers without Mermaid support, refer to the ASCII diagrams above.

### Full Research Item Graph

All 78 items grouped by category, with dependency edges and status coloring. Green = implemented, orange = proposed.

```mermaid
graph TB
    subgraph FE["Feature Engineering (9)"]
        seqboot["sequential-bootstrap"]:::done
        uniqueness["sample-uniqueness"]:::done
        fracdiff["fractional-diff"]:::done
        dollarbars["volume-dollar-bars"]:::done
        volsurf["vol-surface-fitting"]:::done
        cusum["cusum-structural"]:::done
        entropy["entropy-features"]:::done
        sentiment["crypto-sentiment"]:::done
        microstruct["microstructure-features"]:::todo
    end

    subgraph FS["Feature Selection (4)"]
        boruta["boruta-shap"]:::done
        targetperm["target-permutation"]:::done
        activelearn["active-learning"]:::todo
        rfestab["rfe-stability"]:::todo
    end

    subgraph CAL["Calibration (8)"]
        betacal["beta-calibration"]:::done
        calsel["calib-model-selection"]:::done
        conformal["conformal-prediction"]:::done
        glicko["glicko2-ratings"]:::done
        permodel["per-model-tracker"]:::done
        venn["venn-abers"]:::done
        rwc["regime-weighted-conformal"]:::done
        lascal["lascal-label-shift"]:::done
    end

    subgraph ENS["Ensemble (9)"]
        deepens["deep-ensemble"]:::done
        dirichlet["dirichlet-stacking"]:::done
        signalens["signal-ensemble"]:::done
        cbstack["catboost-stacking"]:::done
        stackens["stacking-ensemble"]:::superseded
        tabpfn["tabpfn-ensemble"]:::done
        tft["tft-crypto"]:::done
        txlexpert["transformer-xl"]:::todo
        multitask["multi-task-domain"]:::todo
    end

    subgraph REG["Regime (1)"]
        regime["regime-moe"]:::done
    end

    subgraph SIZ["Sizing (7)"]
        bounded["bounded-kelly"]:::done
        baker["baker-mchale"]:::done
        bayesk["bayesian-kelly"]:::done
        adaptcor["adaptive-correlation"]:::done
        bl["black-litterman"]:::done
        wass["wasserstein-kelly"]:::done
        regkelly["regime-kelly-fraction"]:::done
    end

    subgraph PORT["Portfolio (3)"]
        covdenoise["covariance-denoising"]:::done
        corrshock["correlation-shock"]:::todo
        dynrebal["dynamic-rebalancing"]:::todo
    end

    subgraph EXE["Execution (18)"]
        micro["microprice"]:::done
        thompson["thompson-strategy"]:::done
        ctxban["contextual-bandits"]:::done
        metalab["meta-labeling"]:::done
        xarb["cross-exchange-arb"]:::done
        ppo["ppo-strategy-tuning"]:::done
        advsel["adverse-selection"]:::done
        optdiv["options-divergence"]:::done
        microarb["intra-market-arb"]:::done
        polywash["polymarket-wash"]:::done
        implshort["impl-shortfall"]:::done
        propagator["propagator-impact"]:::done
        settlement["settlement-rules"]:::done
        pricehist["price-history"]:::done
        eventcal["event-calendar"]:::done
        websocket["websocket-streaming"]:::done
        slippage["slippage-attribution"]:::todo
        vwaptwap["vwap-twap-execution"]:::todo
    end

    subgraph STRAT["Strategy (2)"]
        meanrev["mean-reversion"]:::done
        regimetactics["regime-tactics"]:::todo
    end

    subgraph MON["Monitoring (2)"]
        alphadecay["alpha-decay-monitor"]:::done
        pnlattrib["pnl-attribution"]:::todo
    end

    subgraph RISK["Risk (8)"]
        liq["liquidity-scoring"]:::done
        fh["feature-health"]:::done
        cvar["evt-cvar"]:::done
        ddpred["drawdown-prediction"]:::done
        vpin["vpin-toxicity"]:::done
        expgamma["expiry-gamma"]:::done
        dynpot["dynamic-pot-evt"]:::done
        taildep["tail-dependence"]:::todo
    end

    subgraph DRIFT["Drift Detection (5)"]
        adwin["drift-detection"]:::done
        pca["pca-drift"]:::done
        ae["autoencoder-drift"]:::done
        shapdr["shap-drift"]:::done
        psidrift["per-feature-psi"]:::done
    end

    subgraph BT["Backtesting (2)"]
        cpcv["cpcv-backtest"]:::done
        tailgan["tail-gan"]:::done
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

    bl -->|blocks| dynrebal
    regkelly -->|blocks| regimetactics

    classDef done fill:#2d6a4f,stroke:#1b4332,color:#d8f3dc
    classDef todo fill:#9a3412,stroke:#7c2d12,color:#fed7aa
    classDef superseded fill:#6b7280,stroke:#4b5563,color:#d1d5db
```

### Pipeline Flow

How the 12 research categories connect through the production trading pipeline:

```mermaid
graph LR
    FE["Feature Eng\n9 items"]:::cat --> FS["Feature Sel\n4 items"]:::cat
    FS --> CAL["Calibration\n8 items"]:::cat
    CAL --> ENS["Ensemble\n9 items"]:::cat
    REG["Regime\n1 item"]:::cat --> ENS
    ENS --> SIZ["Sizing\n7 items"]:::cat
    PORT["Portfolio\n3 items"]:::cat --> SIZ
    SIZ --> EXE["Execution\n18 items"]:::cat
    MON["Monitoring\n2 items"]:::cat --> EXE
    EXE --> RISK["Risk\n8 items"]:::cat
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
        CP --> RWC["regime-weighted-conformal\n(E4)"]:::done
    end

    subgraph ensemble_chain ["Ensemble Chain"]
        CS["catboost-stacking\n(D2)"]:::done -.->|blocks| SE["stacking-ensemble\n(superseded)"]:::superseded
    end

    subgraph execution_chain ["Execution Chain"]
        TS["thompson-strategy\n(C4)"]:::done --> CB["contextual-bandits\n(C10)"]:::done
        TS -.->|blocks| PPO["ppo-strategy-tuning\n(I4)"]:::done
    end

    subgraph new_chains ["P3+ Chains"]
        SB["sequential-bootstrap\n(E5)"]:::done --> SUW["sample-uniqueness\n(E5)"]:::done
        CVAR["evt-cvar\n(C10)"]:::done --> DPOT["dynamic-pot-evt\n(H2)"]:::done
        BCAL["beta-calibration\n(B5)"]:::done --> LASC["lascal-label-shift\n(G7)"]:::done
        BL["black-litterman\n(D2)"]:::done --> COV["covariance-denoising\n(H6)"]:::done
    end

    subgraph p5_chains ["P5 Chains"]
        BL2["black-litterman\n(D2)"]:::done --> DPR["dynamic-portfolio\nrebalancing"]:::todo
        RK["regime-kelly\n(E1)"]:::done --> RET["regime-execution\ntactics"]:::todo
    end

    classDef done fill:#2d6a4f,stroke:#1b4332,color:#d8f3dc
    classDef todo fill:#9a3412,stroke:#7c2d12,color:#fed7aa
    classDef superseded fill:#6b7280,stroke:#4b5563,color:#d1d5db
```

### Category Distribution

```mermaid
pie title Research Items by Category
    "Execution" : 18
    "Feature Engineering" : 9
    "Ensemble" : 9
    "Calibration" : 8
    "Risk" : 8
    "Sizing" : 7
    "Drift" : 5
    "Feature Selection" : 4
    "Portfolio" : 3
    "Strategy" : 2
    "Backtesting" : 2
    "Monitoring" : 2
    "Regime" : 1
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

    section E-Series (Phase 2+)
    regime-kelly (E1)              :done, 15, 16
    options-divergence (E2)        :done, 16, 17
    frac-diff (E2)                 :done, 16, 17
    psi-drift (E2)                 :done, 16, 17
    entropy (E2)                   :done, 16, 17
    regime-moe (E4)                :done, 17, 18
    regime-conformal (E4)          :done, 17, 18
    8 P3 quick wins (E5)           :done, 18, 19

    section F/G/H-Series
    mean-reversion (F1)            :done, 19, 20
    settlement-rules (F2)          :done, 19, 20
    price-history (F3)             :done, 20, 21
    event-engine (F4)              :done, 20, 21
    lascal (G7)                    :done, 21, 22
    sentiment (G9)                 :done, 21, 22
    streaming (G10)                :done, 21, 22
    tabpfn (H1)                    :done, 22, 23
    dynamic-pot-evt (H2)           :done, 22, 23
    drawdown-pred (H3)             :done, 22, 23
    vol-surface (H4)               :done, 23, 24
    dollar-bars (H5)               :done, 23, 24
    cov-denoising (H6)             :done, 23, 24
    impl-shortfall (H7)            :done, 24, 25
    propagator (H8)                :done, 24, 25
```

### Domain Coverage Graph

Which domains each category primarily serves:

```mermaid
graph LR
    CRYPTO["Crypto\n77 items"]:::domain
    NFL["NFL\n51 items"]:::domain
    MLB["MLB\n44 items"]:::domain
    NHL["NHL\n43 items"]:::domain
    ECON["Economics\n31 items"]:::domain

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
| crypto-sentiment-pipeline | x | | | | | |
| market-microstructure-features | x | | | | | |
| **Feature Selection** | | | | | | |
| boruta-shap | x | x | x | x | | |
| target-permutation | x | x | x | x | | |
| active-learning-query | x | x | x | x | | |
| rfe-stability-selection | x | x | x | x | | |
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
| transformer-xl-expert | x | | | | | |
| multi-task-domain-learning | x | x | x | x | | |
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
| correlation-shock-stress | x | x | x | x | x | |
| dynamic-portfolio-rebalancing | x | x | x | x | x | |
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
| settlement-rules-engine | x | | | | | |
| price-history-tracker | x | x | x | x | x | |
| event-driven-calendar | x | x | | | x | |
| websocket-streaming | x | | | | | |
| slippage-attribution | x | x | x | x | x | x |
| vwap-twap-execution | x | x | x | x | | |
| **Strategy** | | | | | | |
| mean-reversion-strategy | x | | | | | |
| regime-execution-tactics | x | | | | | |
| **Monitoring** | | | | | | |
| alpha-decay-monitor | x | x | x | x | x | |
| live-pnl-attribution | x | x | x | x | x | x |
| **Risk** | | | | | | |
| evt-cvar | x | x | x | x | x | |
| feature-health-system | x | x | x | x | x | |
| liquidity-scoring | x | x | x | x | x | |
| drawdown-prediction | x | x | x | x | x | |
| vpin-toxicity-gate | x | | | | | |
| expiry-gamma-scaler | x | | | | | |
| dynamic-pot-evt | x | x | x | x | x | |
| tail-dependence-monitoring | x | x | x | x | x | |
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

**Coverage by domain**: Crypto (77), NFL (51), MLB (44), NHL (43), Economics (31), Weather (6)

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
  E1         regime-kelly-fraction                           1
  E2         options-divergence-signal, fractional-diff,     4
             per-feature-psi-drift, entropy-features
  E4         regime-moe, regime-weighted-conformal           2
  E5         sequential-bootstrap, sample-uniqueness,        8
             vpin-toxicity-gate, expiry-gamma-scaler,
             adverse-selection-cost, alpha-decay-monitor,
             intra-market-microarb, polymarket-wash-discount
  F1         mean-reversion-strategy                         1
  F2         settlement-rules-engine                         1
  F3         price-history-tracker                           1
  F4         event-driven-calendar                           1
  G7         lascal-label-shift                              1
  G9         crypto-sentiment-pipeline                       1
  G10        websocket-streaming                             1
  H1         tabpfn-ensemble                                 1
  H2         dynamic-pot-evt                                 1
  H3         drawdown-prediction                             1
  H4         vol-surface-fitting                             1
  H5         volume-dollar-bars                              1
  H6         covariance-denoising                            1
  H7         implementation-shortfall                        1
  H8         propagator-impact-model                         1
  I1         cusum-structural-breaks                         1
  I2         tail-gan                                        1
  I3         tft-crypto                                      1
  I4         ppo-strategy-tuning                             1
  ───────────────────────────────────────────────────────────────
  Total                                                      65
```

## Category Summaries

### Feature Engineering (9 items, 8 implemented / 1 proposed)

Transforming raw data into better model inputs via information-theoretic and financial-specific techniques.

| Item | Status | Source | Key Idea |
|------|--------|--------|----------|
| sequential-bootstrap | impl | De Prado AFML Ch.4 | Uniqueness-weighted bootstrap for overlapping labels |
| sample-uniqueness-weights | impl | De Prado AFML Ch.4 | `uniqueness(i) = mean(1/c_t)` concurrency weighting |
| fractional-differentiation | impl | De Prado AFML Ch.5 | Min-d fractional differencing preserving memory |
| volume-dollar-bars | impl | De Prado AFML Ch.2 | Information-driven sampling (bar per $X volume) |
| vol-surface-fitting | impl | Gatheral SVI 2014 | Parametric vol surface for stable options-implied probs |
| cusum-structural-breaks | impl | De Prado AFML Ch.17 | Batch CUSUM features in crypto extractor (5 features, I1) |
| entropy-features | impl | De Prado AFML Ch.18 | Shannon entropy + LZ complexity as predictability signal |
| crypto-sentiment-pipeline | impl | -- | CryptoCompare social stats + contra-signal Kelly filter |
| market-microstructure-features | **proposed** | Kyle 1985, Amihud 2002 | Kyle lambda, Amihud illiquidity, Roll spread estimator |

### Calibration (8 items, all implemented)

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
       │         └──▶ RegimeWeightedConformal (E4)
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
| regime-weighted-conformal | impl | arXiv 2025 | HMM-weighted nonconformity scores |
| lascal-label-shift | impl | NeurIPS 2024 | Unsupervised recalibration under label shift |

### Ensemble (9 items, 6 implemented / 1 superseded / 2 proposed)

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
  │       │                  non-linear combination │
  │       ▼                                         │
  │   SignalEnsembleStrategy ── multi-strategy      │
  │                              majority vote      │
  └─────────────────────────────────────────────────┘
```

| Item | Status | Paper | Key Idea |
|------|--------|-------|----------|
| deep-ensemble | impl | Lakshminarayanan 2017 | 5-seed variance as epistemic uncertainty |
| dirichlet-stacking | impl | -- | Responsibility-weighted ML+BS combination |
| signal-ensemble | impl | FinRL 2025 | Confidence-weighted majority voting |
| catboost-stacking | impl | Prokhorenkova 2018 | Ordered boosting, 8 meta-features |
| stacking-ensemble | superseded | Wolpert 1992 | Superseded by CatBoostMetaStacker + RegimeMOEStacker + DirichletStacker |
| tabpfn-ensemble | impl | Hollmann 2025 | Tabular foundation model member |
| tft-crypto | impl | Lim et al. 2021 | TFT as 5th DirichletStacker expert (I3) |
| transformer-xl-expert | **proposed** | Dai et al. 2019 | Transformer-XL as 6th DirichletStacker expert |
| multi-task-domain-learning | **proposed** | Caruana 1997, Ruder 2017 | Shared backbone with domain-specific heads |

### Sizing (7 items, all implemented)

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
      ├──▶ Regime-Kelly ────── HMM-gated fraction (E1)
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
| regime-kelly-fraction | impl | Hsieh et al. 2025 | Full/half/quarter Kelly gated by HMM regime |

### Execution (18 items, 16 implemented / 2 proposed)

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
      │         ├──▶ OptionsImplied divergence signal (E2)
      │         └──▶ Adverse selection tracking (E5)
      ├──▶ CrossExchangeArbStrategy
      │         └──▶ Polymarket wash discount (E5)
      ├──▶ IntraMarketMicroArb (E5)
      └──▶ MetaLabeler gate ──── P(profitable) from 12 meta-features
```

| Item | Status | Paper | Key Idea |
|------|--------|-------|----------|
| microprice | impl | Stoikov 2018 | `mid + imbalance * half_spread * adj` |
| thompson-strategy | impl | Various 2024 | Beta posterior bandit switching |
| contextual-bandits | impl | Li et al. 2010 | LinUCB, 7-dim context, Sherman-Morrison |
| meta-labeling | impl | De Prado 2018 | 2nd-level XGBoost on 12 meta-features |
| cross-exchange-arb | impl | Becker 2025 | Kalshi-Polymarket price divergence |
| adverse-selection-cost | impl | Harris 2003 | Post-fill price impact at multiple horizons |
| options-divergence-signal | impl | -- | Options-implied vs market price divergence alpha |
| intra-market-microarb | impl | CoinDesk 2026 | YES+NO < $1 exploitation on thin books |
| polymarket-wash-discount | impl | Columbia 2025 | 0.75x volume discount on Polymarket depth |
| implementation-shortfall | impl | Bacidore et al. 2003 | Delay + impact + opportunity + timing decomposition |
| propagator-impact-model | impl | Lehalle 2014 | Power-law transient impact decay (t^{-0.5}) |
| settlement-rules-engine | impl | -- | Timezone-aware settlement zone detection + edge boost |
| price-history-tracker | impl | -- | Shared per-contract ring buffer for strategies |
| event-driven-calendar | impl | -- | FOMC/CPI/JOBS/GDP event triggers + surprise detector |
| websocket-streaming | impl | -- | Dual-mode WS+REST trader with exponential backoff |
| ppo-strategy-tuning | impl | Schulman 2017 | PPO RL agent for online min_edge + kelly_cap tuning (I4) |
| slippage-attribution | **proposed** | Bacidore et al. 2003 | Expected vs realized fill price decomposition |
| vwap-twap-execution | **proposed** | Bertsimas & Lo 1998 | Volume/time-weighted execution algorithms |

### Risk (8 items, 7 implemented / 1 proposed)

Pre-trade risk gating: the 6-layer hierarchy that every signal must pass through.

```
  Signal ──▶ KillSwitch ──▶ PositionLimits ──▶ LiquidityGate
                                                     │
             ┌───────────────────────────────────────┘
             ▼
         FeatureHealth ──▶ CVaRGate ──▶ DriftGate ──▶ Approved
                              │
                              └──▶ Dynamic POT-EVT (H2)
                                   VPIN gate (E5)
                                   Expiry gamma scaler (E5)
                                   Drawdown predictor (H3)
```

| Item | Status | Paper | Key Idea |
|------|--------|-------|----------|
| liquidity-scoring | impl | CME Group 2025 | Hard-block spread >15%, soft-scale 8-15% |
| feature-health-system | impl | -- | Per-group NaN/zero ratio monitoring |
| evt-cvar | impl | Various 2024 | GPD tail fit, CVaR-based scaling/blocking |
| drawdown-prediction | impl | Various 2025 | ML proactive drawdown classifier |
| vpin-toxicity-gate | impl | Easley et al. 2012 | Volume-bucketed informed trading detection |
| expiry-gamma-scaler | impl | Taleb 1997 | Exponential size reduction near binary expiry |
| dynamic-pot-evt | impl | McNeil & Frey 2000 | Regime-conditional GPD parameters |
| tail-dependence-monitoring | **proposed** | McNeil et al. 2005 | Copula-based upper/lower tail dependence index |

### Drift Detection (5 items, all implemented)

Detecting when model assumptions have shifted and predictions may be unreliable.

```
  Feature Vectors                     Settlement Errors
       │                                    │
       ▼                                    ▼
  PCADriftDetector ───┐             CalibrationDriftDetector
  (SVD recon error)   │             (ADWIN from River)
                      │                     │
  AutoencoderDriftDet─┤                     │
  (d→d/2→d/4→d/2→d)   │                     │
                      │                     │
  SHAPMonitor ────────┤                     │
  (per-feature KS)    │                     │
                      │                     │
  PSI Drift (E2) ────┤                     │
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
| per-feature-psi-drift | impl | -- | Per-feature PSI/Wasserstein distance tracking |

### Feature Selection (4 items, 2 implemented / 2 proposed)

Pruning features to those with genuine predictive signal.

| Item | Status | Paper | Key Idea |
|------|--------|-------|----------|
| boruta-shap | impl | Keany 2020 | Shadow features + SHAP/gain importance |
| target-permutation | impl | Various 2025 | P-value via permuted-target null distribution |
| active-learning-query | **proposed** | Settles 2009 | Uncertainty sampling for contract prioritization |
| rfe-stability-selection | **proposed** | Meinshausen & Bühlmann 2010 | Recursive elimination with stability selection |

### Portfolio (3 items, 1 implemented / 2 proposed)

Cross-domain capital allocation optimization.

| Item | Status | Paper | Key Idea |
|------|--------|-------|----------|
| covariance-denoising | impl | De Prado 2020 | Marcenko-Pastur RMT denoising of 6x6 domain covariance |
| correlation-shock-stress | **proposed** | Embrechts et al. 1997 | Copula-based correlated tail event stress testing |
| dynamic-portfolio-rebalancing | **proposed** | DeMiguel et al. 2009 | Time-varying allocation via rolling Sharpe + correlation |

### Monitoring (2 items, 1 implemented / 1 proposed)

Tracking signal quality and alpha persistence over time.

| Item | Status | Paper | Key Idea |
|------|--------|-------|----------|
| alpha-decay-monitor | impl | Narang 2013 | Signal half-life via autocorrelation at multiple lags |
| live-pnl-attribution | **proposed** | Grinold & Kahn 1999 | Decompose P&L into edge + cost + timing + slippage |

### Backtesting (2 items, all implemented)

Validating that observed alpha is real, not overfit.

| Item | Status | Paper | Key Idea |
|------|--------|-------|----------|
| cpcv-backtest | impl | Various 2024 | CPCV + PBO + Deflated Sharpe (De Prado) |
| tail-gan | impl | Cont et al. 2023 | WGAN-GP tail-risk training augmentation (I2) |

### Regime (1 item, implemented)

Adapting model behavior to market regimes.

| Item | Status | Paper | Key Idea |
|------|--------|-------|----------|
| regime-moe | impl | Various 2025 | Mixture of Experts with HMM gating |

### Strategy (2 items, 1 implemented / 1 proposed)

Standalone trading strategies beyond directional.

| Item | Status | Paper | Key Idea |
|------|--------|-------|----------|
| mean-reversion-strategy | impl | -- | Bollinger-band Z-score mean-reversion with velocity filter |
| regime-execution-tactics | **proposed** | Ang & Timmermann 2012 | HMM regime-gated entry/exit/sizing multipliers |

## Registry Status

Of 78 total items: 65 implemented, 12 proposed (P5), 1 superseded (stacking-ensemble, replaced by CatBoostMetaStacker + RegimeMOEStacker + DirichletStacker).

The 12 P5 proposed items fill gaps in underrepresented categories (monitoring, portfolio, strategy, feature_selection) and add depth to execution, ensemble, feature_engineering, and risk.

## Academic References

58+ unique papers underpin the registry. Key foundational works:

- **De Prado AFML**: Ch.2 (dollar bars), Ch.4 (sequential bootstrap, uniqueness), Ch.5 (frac diff), Ch.17 (CUSUM), Ch.18 (entropy)
- **Kelly Sizing**: Meister 2024 (bounded Kelly), Baker & McHale 2013 (shrinkage), Black & Litterman 1992 (allocation), Sun & Zou 2025 (Wasserstein DRO)
- **Calibration**: Kull et al. 2017 (beta calibration), Vovk & Petej 2014 (Venn-ABERS), Glickman 2013 (Glicko-2)
- **Ensemble**: Lakshminarayanan 2017 (deep ensemble), Wolpert 1992 (stacking), Prokhorenkova 2018 (CatBoost), Dai et al. 2019 (Transformer-XL), Caruana 1997 (multi-task)
- **Execution**: Stoikov 2018 (microprice), De Prado 2018 (meta-labeling), Li et al. 2010 (LinUCB), Harris 2003 (adverse selection), Bertsimas & Lo 1998 (VWAP/TWAP)
- **Risk**: Easley et al. 2012 (VPIN), Taleb 1997 (gamma), McNeil & Frey 2000 (EVT), McNeil et al. 2005 (tail dependence), Embrechts et al. 1997 (extremal events)
- **Microstructure**: Lehalle & Laruelle 2014 (propagator model, VPIN), Bacidore et al. 2003 (implementation shortfall, slippage), Kyle 1985 (lambda), Amihud 2002 (illiquidity)
- **Portfolio**: Grinold & Kahn 1999 (P&L attribution), DeMiguel et al. 2009 (rebalancing), Ang & Timmermann 2012 (regime changes)
- **Risk/Drift**: Bifet & Gavalda 2007 (ADWIN), Various 2024 (EVT-GPD)
- **Feature Selection**: Settles 2009 (active learning), Meinshausen & Bühlmann 2010 (stability selection)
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
