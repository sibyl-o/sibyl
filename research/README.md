# Research Registry Summary

High-level overview of Sibyl's ML research registry: 138 tracked enhancement items across 16 categories, backed by academic papers and mapped to specific code targets.

## File Architecture

The registry migrated from a single `registry.json` to per-category files under `research/categories/` with `research/index.json` as the manifest:

```
research/
  index.json                  # Category → filename manifest
  categories/
    backtesting.json          # 3 items
    calibration.json          # 9 items
    deep_learning.json        # 15 items  (NEW in P5)
    drift.json                # 5 items
    ensemble.json             # 10 items
    execution.json            # 28 items
    feature_engineering.json  # 12 items
    feature_selection.json    # 5 items
    llm_signals.json          # 12 items  (NEW in P5)
    microstructure.json       # 14 items  (NEW in P5)
    monitoring.json           # 3 items
    portfolio.json            # 3 items
    regime.json               # 2 items
    risk.json                 # 8 items
    sizing.json               # 7 items
    strategy.json             # 2 items
  benchmarks/                 # Evaluation results
  papers/                     # Paper notes per item
```

## Status at a Glance

```
  65 Implemented  ████████████████████░░░░░░░░░░░░░░░░░░░░  47%
  72 Proposed     ██████████████████████░░░░░░░░░░░░░░░░░░░  52%
   1 Superseded   ░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░   1%
  ─────────────────────────────────────────────────────────
  138 Total Items   across 16 categories, 5 priority phases
```

## How It All Fits Together

The 16 research categories map onto the production trading pipeline. Each category addresses a different layer of the system:

```
                              RESEARCH CATEGORY MAP
                     ─────────────────────────────────────

  Raw Data    ──▶ ┌───────────────────┐   ┌───────────────────┐
                  │ FEATURE ENG       │   │ DEEP LEARNING     │
                  │  sequential-boot  │   │  foundation-model │  NEW
                  │  frac-diff        │   │  mamba-ssm        │
                  │  dollar-bars      │   │  patch-tst        │
                  │  vol-surface      │   │  wavenet-crypto   │
                  │  + 8 more         │   │  + 11 more        │
                  │  (12 items)       │   │  (15 items)       │
                  └────────┬──────────┘   └────────┬──────────┘
                           │                       │
                           └───────────┬───────────┘
                                       ▼
  Features    ──▶ ┌───────────────────┐   ┌───────────────────┐
                  │ FEATURE SELECTION │   │ LLM SIGNALS       │
                  │  boruta-shap      │   │  claude-signal-v2 │  NEW
                  │  target-permutation│   │  news-sentiment   │
                  │  + 3 more         │   │  fomc-minutes     │
                  │  (5 items)        │   │  + 9 more         │
                  └────────┬──────────┘   │  (12 items)       │
                           │              └────────┬──────────┘
                           └───────────┬───────────┘
                                       ▼
  Model Output ──▶ ┌───────────────────┐
                   │   CALIBRATION     │  Are probabilities honest?
                   │  beta-calibration │  (9 items)
                   │  venn-abers       │
                   │  + 7 more         │
                   └────────┬──────────┘
                            ▼
  Predictions  ──▶ ┌───────────────────┐     ┌───────────────────┐
                   │    ENSEMBLE       │     │     REGIME        │
                   │  deep-ensemble    │     │   regime-moe      │
                   │  dirichlet-stack  │     │  cross-asset-corr │
                   │  + 8 more         │     │  (2 items)        │
                   │  (10 items)       │     └─────────┬─────────┘
                   └────────┬──────────┘───────────────┘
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
                   │  almgren-chriss   │     │  (3 items)        │
                   │  + 25 more        │     └─────────┬─────────┘
                   │  (28 items)       │               │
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
  Microstructure ──▶ ┌───────────────────┐
                     │  MICROSTRUCTURE   │  Market mechanics
                     │  kyle-lambda      │  NEW
                     │  pin-model        │
                     │  hawkes-arrival   │
                     │  + 11 more        │
                     │  (14 items)       │
                     └────────┬──────────┘
                              ▼
  Validation   ──▶ ┌───────────────────┐
                   │   BACKTESTING     │  Is it real alpha?
                   │  cpcv-backtest    │  (3 items)
                   │  tail-gan         │
                   │  multi-domain-bt  │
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
  │ P4: FRONTIER RESEARCH (13 items)                    ALL IMPLEMENTED │
  │─────────────────────────────────────────────────────────────────────│
  │   meta-labeling          contextual-bandits    entropy-features     │
  │   implementation-shortfall propagator-impact   ppo-strategy-tuning  │
  │   tft-crypto             cusum-structural-break                     │
  │   mean-reversion-strategy settlement-rules-engine                   │
  │   price-history-tracker  event-driven-calendar websocket-streaming  │
  └─────────────────────────────────────────────────────────────────────┘
                                  │
                                  ▼
  ┌─────────────────────────────────────────────────────────────────────┐
  │ P5: NEXT-GEN RESEARCH (72 items)                     ALL PROPOSED   │
  │─────────────────────────────────────────────────────────────────────│
  │                                                                     │
  │ DEEP LEARNING (15 items):                                           │
  │   foundation-model-finetune  mamba-ssm            patch-tst         │
  │   itransformer               graph-neural-market   wavenet-crypto   │
  │   tft-v2                     diffusion-forecasting kan-predictor    │
  │   self-supervised-pretraining temporal-contrastive                  │
  │   attention-feature-selection neural-calibration                    │
  │   neural-ensemble-weighting  neural-regime-detector                │
  │                                                                     │
  │ MICROSTRUCTURE (14 items):                                          │
  │   kyle-lambda          amihud-illiquidity    roll-spread            │
  │   pin-model            lob-shape-features    hawkes-arrival         │
  │   queue-position-model price-discovery-share realized-measures      │
  │   spread-decomposition tick-imbalance-bars   trade-informativeness  │
  │   flash-crash-detector vpin-v2                                      │
  │                                                                     │
  │ LLM SIGNALS (12 items):                                             │
  │   claude-signal-v2     news-sentiment-llm    fomc-minutes-analysis  │
  │   event-extraction     narrative-regime      social-sentiment-llm   │
  │   contract-understanding onchain-llm-analysis rag-research-assistant│
  │   anomaly-explanation  embedding-similarity   multimodal-chart      │
  │                                                                     │
  │ EXECUTION (12 items):                                               │
  │   almgren-chriss       market-making-v2      smart-order-routing    │
  │   adaptive-aggression  cross-exchange-latency-arb                   │
  │   adverse-selection-aware-mm  execution-ml    fill-probability      │
  │   latency-aware-execution     post-trade-tca  slippage-attribution  │
  │   vwap-twap-execution                                               │
  │                                                                     │
  │ FEATURE ENGINEERING (4 items):                                      │
  │   causal-inference     feature-store                                │
  │   market-microstructure-features  synthetic-data-augmentation       │
  │                                                                     │
  │ FEATURE SELECTION (3 items):                                        │
  │   active-learning-query online-feature-selection                    │
  │   rfe-stability-selection                                           │
  │                                                                     │
  │ ENSEMBLE (3 items):                                                 │
  │   model-distillation   multi-task-domain-learning                   │
  │   transformer-xl-expert                                             │
  │                                                                     │
  │ PORTFOLIO (2 items):                                                │
  │   correlation-shock-stress   dynamic-portfolio-rebalancing          │
  │                                                                     │
  │ MONITORING (2 items):                                               │
  │   data-quality-monitoring    live-pnl-attribution                   │
  │                                                                     │
  │ REGIME (1 item):                                                    │
  │   cross-asset-correlation-regime                                    │
  │                                                                     │
  │ CALIBRATION (1 item):                                               │
  │   uncertainty-decomposition                                         │
  │                                                                     │
  │ RISK (1 item):                                                      │
  │   tail-dependence-monitoring                                        │
  │                                                                     │
  │ STRATEGY (1 item):                                                  │
  │   regime-execution-tactics                                          │
  │                                                                     │
  │ BACKTESTING (1 item):                                               │
  │   multi-domain-backtest                                             │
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

  amihud-illiquidity ────▶ roll-spread

  regime-moe ────────────▶ cross-asset-correlation-regime

  (All other 113 items have no cross-item dependencies)
```

## Knowledge Graph Visualizations

> Mermaid diagrams render natively on GitHub. In terminals or viewers without Mermaid support, refer to the ASCII diagrams above.

### Full Research Item Graph

All 138 items grouped by category, with dependency edges and status coloring. Green = implemented, orange = proposed.

```mermaid
graph TB
    subgraph FE["Feature Engineering (12)"]
        seqboot["sequential-bootstrap"]:::done
        uniqueness["sample-uniqueness"]:::done
        fracdiff["fractional-diff"]:::done
        dollarbars["volume-dollar-bars"]:::done
        volsurf["vol-surface-fitting"]:::done
        cusum["cusum-structural"]:::done
        entropy["entropy-features"]:::done
        sentiment["crypto-sentiment"]:::done
        microstruct["microstructure-features"]:::todo
        causal["causal-inference"]:::todo
        featstore["feature-store"]:::todo
        synthdata["synthetic-data-augmentation"]:::todo
    end

    subgraph FS["Feature Selection (5)"]
        boruta["boruta-shap"]:::done
        targetperm["target-permutation"]:::done
        activelearn["active-learning"]:::todo
        rfestab["rfe-stability"]:::todo
        onlinefs["online-feature-selection"]:::todo
    end

    subgraph CAL["Calibration (9)"]
        betacal["beta-calibration"]:::done
        calsel["calib-model-selection"]:::done
        conformal["conformal-prediction"]:::done
        glicko["glicko2-ratings"]:::done
        permodel["per-model-tracker"]:::done
        venn["venn-abers"]:::done
        rwc["regime-weighted-conformal"]:::done
        lascal["lascal-label-shift"]:::done
        uncdecomp["uncertainty-decomposition"]:::todo
    end

    subgraph ENS["Ensemble (10)"]
        deepens["deep-ensemble"]:::done
        dirichlet["dirichlet-stacking"]:::done
        signalens["signal-ensemble"]:::done
        cbstack["catboost-stacking"]:::done
        stackens["stacking-ensemble"]:::superseded
        tabpfn["tabpfn-ensemble"]:::done
        tft["tft-crypto"]:::done
        txlexpert["transformer-xl"]:::todo
        multitask["multi-task-domain"]:::todo
        distill["model-distillation"]:::todo
    end

    subgraph REG["Regime (2)"]
        regime["regime-moe"]:::done
        crosscorr["cross-asset-corr-regime"]:::todo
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

    subgraph EXE["Execution (28)"]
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
        vwaptwap["vwap-twap"]:::todo
        almgren["almgren-chriss"]:::todo
        mmv2["market-making-v2"]:::todo
        smartroute["smart-order-routing"]:::todo
        adaptagg["adaptive-aggression"]:::todo
        latencyarb["latency-arb"]:::todo
        advmm["adverse-sel-mm"]:::todo
        execml["execution-ml"]:::todo
        fillprob["fill-probability"]:::todo
        latexec["latency-execution"]:::todo
        posttca["post-trade-tca"]:::todo
    end

    subgraph STRAT["Strategy (2)"]
        meanrev["mean-reversion"]:::done
        regimetactics["regime-tactics"]:::todo
    end

    subgraph MON["Monitoring (3)"]
        alphadecay["alpha-decay-monitor"]:::done
        pnlattrib["pnl-attribution"]:::todo
        dataqual["data-quality"]:::todo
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

    subgraph BT["Backtesting (3)"]
        cpcv["cpcv-backtest"]:::done
        tailgan["tail-gan"]:::done
        multibt["multi-domain-backtest"]:::todo
    end

    subgraph DL["Deep Learning (15)"]
        foundation["foundation-model"]:::todo
        mamba["mamba-ssm"]:::todo
        patchtst["patch-tst"]:::todo
        itrans["itransformer"]:::todo
        gnn["graph-neural"]:::todo
        wavenet["wavenet-crypto"]:::todo
        tftv2["tft-v2"]:::todo
        diffusion["diffusion-forecast"]:::todo
        kan["kan-predictor"]:::todo
        selfsup["self-supervised"]:::todo
        tempcontr["temporal-contrastive"]:::todo
        attnfs["attention-feature-sel"]:::todo
        neuralcal["neural-calibration"]:::todo
        neuralens["neural-ensemble-wt"]:::todo
        neuralreg["neural-regime"]:::todo
    end

    subgraph MICRO["Microstructure (14)"]
        kylel["kyle-lambda"]:::todo
        amihud["amihud-illiquidity"]:::todo
        rollsp["roll-spread"]:::todo
        pinmod["pin-model"]:::todo
        lobshape["lob-shape"]:::todo
        hawkes["hawkes-arrival"]:::todo
        queuepos["queue-position"]:::todo
        pricedisc["price-discovery"]:::todo
        realized["realized-measures"]:::todo
        spreaddecomp["spread-decomp"]:::todo
        tickimbal["tick-imbalance"]:::todo
        tradeinfo["trade-info"]:::todo
        flashcrash["flash-crash"]:::todo
        vpinv2["vpin-v2"]:::todo
    end

    subgraph LLM["LLM Signals (12)"]
        claudev2["claude-signal-v2"]:::todo
        newssent["news-sentiment"]:::todo
        fomcmin["fomc-minutes"]:::todo
        eventextr["event-extraction"]:::todo
        narrative["narrative-regime"]:::todo
        socialsent["social-sentiment"]:::todo
        contractund["contract-understanding"]:::todo
        onchainllm["onchain-llm"]:::todo
        ragresearch["rag-research"]:::todo
        anomalyexp["anomaly-explanation"]:::todo
        embedsim["embedding-similarity"]:::todo
        mmchart["multimodal-chart"]:::todo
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
    amihud -->|blocks| rollsp
    regime -->|blocks| crosscorr

    classDef done fill:#2d6a4f,stroke:#1b4332,color:#d8f3dc
    classDef todo fill:#9a3412,stroke:#7c2d12,color:#fed7aa
    classDef superseded fill:#6b7280,stroke:#4b5563,color:#d1d5db
```

### Pipeline Flow

How the 16 research categories connect through the production trading pipeline:

```mermaid
graph LR
    FE["Feature Eng\n12 items"]:::cat --> FS["Feature Sel\n5 items"]:::cat
    DL["Deep Learning\n15 items"]:::cat --> ENS
    LLM["LLM Signals\n12 items"]:::cat --> FS
    FS --> CAL["Calibration\n9 items"]:::cat
    CAL --> ENS["Ensemble\n10 items"]:::cat
    REG["Regime\n2 items"]:::cat --> ENS
    ENS --> SIZ["Sizing\n7 items"]:::cat
    PORT["Portfolio\n3 items"]:::cat --> SIZ
    SIZ --> EXE["Execution\n28 items"]:::cat
    MON["Monitoring\n3 items"]:::cat --> EXE
    EXE --> RISK["Risk\n8 items"]:::cat
    DRIFT["Drift\n5 items"]:::cat --> RISK
    MICRO["Microstructure\n14 items"]:::cat --> EXE
    RISK --> TRADE(("Trade\nExecuted")):::endpoint
    BT["Backtesting\n3 items"]:::cat -.->|validates| ENS
    STRAT["Strategy\n2 items"]:::cat --> EXE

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

    subgraph p1_p3_chains ["P1-P3 Chains"]
        SB["sequential-bootstrap\n(E5)"]:::done --> SUW["sample-uniqueness\n(E5)"]:::done
        CVAR["evt-cvar\n(C10)"]:::done --> DPOT["dynamic-pot-evt\n(H2)"]:::done
        BCAL["beta-calibration\n(B5)"]:::done --> LASC["lascal-label-shift\n(G7)"]:::done
        BL["black-litterman\n(D2)"]:::done --> COV["covariance-denoising\n(H6)"]:::done
    end

    subgraph p5_chains ["P5 Chains"]
        BL2["black-litterman\n(D2)"]:::done --> DPR["dynamic-portfolio\nrebalancing"]:::todo
        RK["regime-kelly\n(E1)"]:::done --> RET["regime-execution\ntactics"]:::todo
        AM["amihud-illiquidity"]:::todo --> RS["roll-spread"]:::todo
        RM["regime-moe\n(E4)"]:::done --> CACR["cross-asset-corr\nregime"]:::todo
    end

    classDef done fill:#2d6a4f,stroke:#1b4332,color:#d8f3dc
    classDef todo fill:#9a3412,stroke:#7c2d12,color:#fed7aa
    classDef superseded fill:#6b7280,stroke:#4b5563,color:#d1d5db
```

### Category Distribution

```mermaid
pie title Research Items by Category
    "Execution" : 28
    "Deep Learning" : 15
    "Microstructure" : 14
    "Feature Engineering" : 12
    "LLM Signals" : 12
    "Ensemble" : 10
    "Calibration" : 9
    "Risk" : 8
    "Sizing" : 7
    "Drift" : 5
    "Feature Selection" : 5
    "Backtesting" : 3
    "Portfolio" : 3
    "Monitoring" : 3
    "Strategy" : 2
    "Regime" : 2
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
    CRYPTO["Crypto\n137 items"]:::domain
    NFL["NFL\n51 items"]:::domain
    MLB["MLB\n44 items"]:::domain
    NHL["NHL\n43 items"]:::domain
    ECON["Economics\n32 items"]:::domain
    WEATHER["Weather\n6 items"]:::domain

    CAL["Calibration"]:::cat
    ENS["Ensemble"]:::cat
    SIZ["Sizing"]:::cat
    EXE["Execution"]:::cat
    RISK["Risk"]:::cat
    DRI["Drift"]:::cat
    FS["Feature Sel"]:::cat
    FE["Feature Eng"]:::cat
    BT["Backtesting"]:::cat
    DL["Deep Learning"]:::cat
    MICRO["Microstructure"]:::cat
    LLM["LLM Signals"]:::cat

    CAL --- CRYPTO & NFL & MLB & NHL
    ENS --- CRYPTO & NFL
    SIZ --- CRYPTO & NFL
    EXE --- CRYPTO & NFL
    RISK --- CRYPTO & NFL & MLB & NHL & ECON
    DRI --- CRYPTO & NFL & MLB & NHL & ECON
    FS --- CRYPTO & NFL & MLB & NHL
    FE --- CRYPTO & NFL & MLB & NHL
    BT --- CRYPTO & NFL & MLB & NHL
    DL --- CRYPTO
    MICRO --- CRYPTO
    LLM --- CRYPTO & ECON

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
| causal-inference | x | | | | | |
| feature-store | x | | | | | |
| synthetic-data-augmentation | x | | | | | |
| **Feature Selection** | | | | | | |
| boruta-shap | x | x | x | x | | |
| target-permutation | x | x | x | x | | |
| active-learning-query | x | x | x | x | | |
| rfe-stability-selection | x | x | x | x | | |
| online-feature-selection | x | | | | | |
| **Calibration** | | | | | | |
| beta-calibration | x | x | x | x | | |
| calibration-model-selection | x | x | x | x | | |
| conformal-prediction | x | x | | | | |
| glicko2-ratings | | x | x | x | | |
| per-model-tracker | x | x | x | x | x | |
| venn-abers | x | x | | | | |
| regime-weighted-conformal | x | | | | | |
| lascal-label-shift | x | x | x | x | x | |
| uncertainty-decomposition | x | | | | | |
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
| model-distillation | x | | | | | |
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
| almgren-chriss | x | | | | | |
| market-making-v2 | x | | | | | |
| smart-order-routing | x | | | | | |
| adaptive-aggression | x | | | | | |
| cross-exchange-latency-arb | x | | | | | |
| adverse-selection-aware-mm | x | | | | | |
| execution-ml | x | | | | | |
| fill-probability | x | | | | | |
| latency-aware-execution | x | | | | | |
| post-trade-tca | x | | | | | |
| **Strategy** | | | | | | |
| mean-reversion-strategy | x | | | | | |
| regime-execution-tactics | x | | | | | |
| **Monitoring** | | | | | | |
| alpha-decay-monitor | x | x | x | x | x | |
| live-pnl-attribution | x | x | x | x | x | x |
| data-quality-monitoring | x | | | | | |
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
| multi-domain-backtest | x | | | | | |
| **Regime** | | | | | | |
| regime-moe | x | | | | | |
| cross-asset-correlation-regime | x | | | | | |
| **Deep Learning** | | | | | | |
| foundation-model-finetune | x | | | | | |
| mamba-ssm | x | | | | | |
| patch-tst | x | | | | | |
| itransformer | x | | | | | |
| graph-neural-market | x | | | | | |
| wavenet-crypto | x | | | | | |
| tft-v2 | x | | | | | |
| diffusion-forecasting | x | | | | | |
| kan-predictor | x | | | | | |
| self-supervised-pretraining | x | | | | | |
| temporal-contrastive | x | | | | | |
| attention-feature-selection | x | | | | | |
| neural-calibration | x | | | | | |
| neural-ensemble-weighting | x | | | | | |
| neural-regime-detector | x | | | | | |
| **Microstructure** | | | | | | |
| kyle-lambda | x | | | | | |
| amihud-illiquidity | x | | | | | |
| roll-spread | x | | | | | |
| pin-model | x | | | | | |
| lob-shape-features | x | | | | | |
| hawkes-arrival | x | | | | | |
| queue-position-model | x | | | | | |
| price-discovery-share | x | | | | | |
| realized-measures | x | | | | | |
| spread-decomposition | x | | | | | |
| tick-imbalance-bars | x | | | | | |
| trade-informativeness | x | | | | | |
| flash-crash-detector | x | | | | | |
| vpin-v2 | x | | | | | |
| **LLM Signals** | | | | | | |
| claude-signal-v2 | x | | | | | |
| news-sentiment-llm | x | | | | | |
| fomc-minutes-analysis | x | | | | x | |
| event-extraction | x | | | | | |
| narrative-regime | x | | | | | |
| social-sentiment-llm | x | | | | | |
| contract-understanding | x | | | | | |
| onchain-llm-analysis | x | | | | | |
| rag-research-assistant | x | | | | | |
| anomaly-explanation | x | | | | | |
| embedding-similarity | x | | | | | |
| multimodal-chart | x | | | | | |

**Coverage by domain**: Crypto (137), NFL (51), MLB (44), NHL (43), Economics (32), Weather (6)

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

### Feature Engineering (12 items, 8 implemented / 4 proposed)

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
| causal-inference | **proposed** | -- | PC/FCI algorithms for causal discovery in feature graphs |
| feature-store | **proposed** | -- | Centralized feature store with versioning and lineage |
| market-microstructure-features | **proposed** | Kyle 1985, Amihud 2002 | Kyle lambda, Amihud illiquidity, Roll spread estimator |
| synthetic-data-augmentation | **proposed** | -- | VAE/normalizing flow augmentation beyond TailGAN |

### Calibration (9 items, 8 implemented / 1 proposed)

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
| uncertainty-decomposition | **proposed** | -- | Epistemic vs aleatoric uncertainty decomposition |

### Ensemble (10 items, 6 implemented / 1 superseded / 3 proposed)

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
| model-distillation | **proposed** | -- | Knowledge distillation from ensemble to single model |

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

### Execution (28 items, 16 implemented / 12 proposed)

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
| almgren-chriss | **proposed** | Almgren & Chriss 2001 | Optimal execution scheduling with impact minimization |
| market-making-v2 | **proposed** | Avellaneda & Stoikov 2008 | Avellaneda-Stoikov optimal market making |
| smart-order-routing | **proposed** | -- | Multi-exchange smart order routing |
| adaptive-aggression | **proposed** | -- | Dynamic aggression scaling based on edge magnitude |
| cross-exchange-latency-arb | **proposed** | -- | Sub-second cross-exchange divergence detection |
| adverse-selection-aware-mm | **proposed** | Glosten & Milgrom 1985 | Adverse selection detection in market making |
| execution-ml | **proposed** | -- | ML-based execution strategy selection |
| fill-probability | **proposed** | -- | Fill probability estimation from order book state |
| latency-aware-execution | **proposed** | -- | Latency measurement and compensation |
| post-trade-tca | **proposed** | Perold 1988 | Automated post-trade transaction cost analysis |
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

### Feature Selection (5 items, 2 implemented / 3 proposed)

Pruning features to those with genuine predictive signal.

| Item | Status | Paper | Key Idea |
|------|--------|-------|----------|
| boruta-shap | impl | Keany 2020 | Shadow features + SHAP/gain importance |
| target-permutation | impl | Various 2025 | P-value via permuted-target null distribution |
| active-learning-query | **proposed** | Settles 2009 | Uncertainty sampling for contract prioritization |
| rfe-stability-selection | **proposed** | Meinshausen & Buhlmann 2010 | Recursive elimination with stability selection |
| online-feature-selection | **proposed** | -- | Online streaming feature selection with drift awareness |

### Portfolio (3 items, 1 implemented / 2 proposed)

Cross-domain capital allocation optimization.

| Item | Status | Paper | Key Idea |
|------|--------|-------|----------|
| covariance-denoising | impl | De Prado 2020 | Marcenko-Pastur RMT denoising of 6x6 domain covariance |
| correlation-shock-stress | **proposed** | Embrechts et al. 1997 | Copula-based correlated tail event stress testing |
| dynamic-portfolio-rebalancing | **proposed** | DeMiguel et al. 2009 | Time-varying allocation via rolling Sharpe + correlation |

### Monitoring (3 items, 1 implemented / 2 proposed)

Tracking signal quality and alpha persistence over time.

| Item | Status | Paper | Key Idea |
|------|--------|-------|----------|
| alpha-decay-monitor | impl | Narang 2013 | Signal half-life via autocorrelation at multiple lags |
| live-pnl-attribution | **proposed** | Grinold & Kahn 1999 | Decompose P&L into edge + cost + timing + slippage |
| data-quality-monitoring | **proposed** | -- | Automated data quality monitoring pipeline |

### Backtesting (3 items, 2 implemented / 1 proposed)

Validating that observed alpha is real, not overfit.

| Item | Status | Paper | Key Idea |
|------|--------|-------|----------|
| cpcv-backtest | impl | Various 2024 | CPCV + PBO + Deflated Sharpe (De Prado) |
| tail-gan | impl | Cont et al. 2023 | WGAN-GP tail-risk training augmentation (I2) |
| multi-domain-backtest | **proposed** | -- | Portfolio-level multi-domain backtesting framework |

### Regime (2 items, 1 implemented / 1 proposed)

Adapting model behavior to market regimes.

| Item | Status | Paper | Key Idea |
|------|--------|-------|----------|
| regime-moe | impl | Various 2025 | Mixture of Experts with HMM gating |
| cross-asset-correlation-regime | **proposed** | -- | Dynamic cross-asset correlation regime detection |

### Strategy (2 items, 1 implemented / 1 proposed)

Standalone trading strategies beyond directional.

| Item | Status | Paper | Key Idea |
|------|--------|-------|----------|
| mean-reversion-strategy | impl | -- | Bollinger-band Z-score mean-reversion with velocity filter |
| regime-execution-tactics | **proposed** | Ang & Timmermann 2012 | HMM regime-gated entry/exit/sizing multipliers |

### Deep Learning (15 items, all proposed)

Neural network architectures for time-series forecasting and feature learning. All items target the crypto domain as initial integration point.

| Item | Status | Paper | Key Idea |
|------|--------|-------|----------|
| foundation-model-finetune | **proposed** | Das et al. 2024 | Fine-tune TimesFM/Chronos foundation models on crypto |
| mamba-ssm | **proposed** | Gu & Dao 2024 | Selective state space model with linear-time scaling |
| patch-tst | **proposed** | Nie et al. 2023 | Channel-independent time series transformer with patching |
| itransformer | **proposed** | Liu et al. 2024 | Inverted attention: attention over features, not time |
| graph-neural-market | **proposed** | Wu et al. 2020 | GNN for cross-asset dependency graph modeling |
| wavenet-crypto | **proposed** | van den Oord et al. 2016 | Dilated causal convolutions for multi-scale patterns |
| tft-v2 | **proposed** | Lim et al. 2021 | Multi-horizon + variable selection upgrade to TFT |
| diffusion-forecasting | **proposed** | Rasul et al. 2021 | TimeGrad denoising diffusion probabilistic forecasting |
| kan-predictor | **proposed** | Liu et al. 2024 | Kolmogorov-Arnold networks with learnable activation |
| self-supervised-pretraining | **proposed** | He et al. 2022 | Masked autoencoder pre-training on unlabeled OHLCV |
| temporal-contrastive | **proposed** | Yue et al. 2022 | TS2Vec contrastive learning for time series representations |
| attention-feature-selection | **proposed** | Arik & Pfister 2021 | TabNet sparse attention for interpretable feature importance |
| neural-calibration | **proposed** | Guo et al. 2017 | Temperature scaling + focal loss for neural calibration |
| neural-ensemble-weighting | **proposed** | Jacobs et al. 1991 | MLP-learned stacker weights replacing Dirichlet |
| neural-regime-detector | **proposed** | Nystrup et al. 2020 | LSTM encoder with soft regime assignment |

### Microstructure (14 items, all proposed)

Market microstructure analysis: order flow, price impact, spread decomposition, and informed trading detection. All items target crypto domain.

| Item | Status | Paper | Key Idea |
|------|--------|-------|----------|
| kyle-lambda | **proposed** | Kyle 1985 | Price impact regression coefficient from trade data |
| amihud-illiquidity | **proposed** | Amihud 2002 | Daily |return|/volume illiquidity ratio |
| roll-spread | **proposed** | Roll 1984 | Implied bid-ask spread from autocovariance of returns |
| pin-model | **proposed** | Easley et al. 1996 | MLE estimation of probability of informed trading |
| lob-shape-features | **proposed** | Cont et al. 2014 | L2 order book depth profile and slope features |
| hawkes-arrival | **proposed** | Bacry et al. 2015 | Self-exciting point process for order arrival clustering |
| queue-position-model | **proposed** | Cont & De Larrard 2013 | Markov model for queue position estimation |
| price-discovery-share | **proposed** | Hasbrouck 1995 | Kalshi vs Polymarket information share decomposition |
| realized-measures | **proposed** | Barndorff-Nielsen et al. 2008 | Realized kernels, bipower variation, jump detection |
| spread-decomposition | **proposed** | Huang & Stoll 1997 | Adverse selection + inventory + order processing components |
| tick-imbalance-bars | **proposed** | De Prado 2018 | Tick imbalance bars extending AFML dollar bars |
| trade-informativeness | **proposed** | Lee & Ready 1991 | Buy/sell classification via tick test + quote test |
| flash-crash-detector | **proposed** | Easley et al. 2011 | Microstructure signatures preceding flash crashes |
| vpin-v2 | **proposed** | Abad & Yague 2012 | Enhanced VPIN with bulk volume classification |

### LLM Signals (12 items, all proposed)

Large language model integration for sentiment analysis, event extraction, and alternative data processing. Primarily targets crypto domain with cross-over to economics.

| Item | Status | Paper | Key Idea |
|------|--------|-------|----------|
| claude-signal-v2 | **proposed** | Wei et al. 2022 | Structured CoT with tool use for market analysis |
| news-sentiment-llm | **proposed** | Yang et al. 2023 | FinBERT/FinGPT fine-tuned on crypto news sentiment |
| fomc-minutes-analysis | **proposed** | Hansen & McMahon 2016 | Hawkish-dovish scoring of FOMC minutes/transcripts |
| event-extraction | **proposed** | Du & Cardie 2020 | Structured event extraction from crypto news feeds |
| narrative-regime | **proposed** | Shiller 2019 | LLM-detected narrative regimes (risk-on/off, regulatory) |
| social-sentiment-llm | **proposed** | Kraaijeveld & De Smedt 2020 | Reddit/Twitter crypto sentiment classification |
| contract-understanding | **proposed** | Niszczota & Abbas 2023 | LLM parsing of Polymarket contract descriptions |
| onchain-llm-analysis | **proposed** | Yu et al. 2023 | LLM interpretation of on-chain transaction patterns |
| rag-research-assistant | **proposed** | Lewis et al. 2020 | RAG over crypto whitepapers for fundamental analysis |
| anomaly-explanation | **proposed** | Brown et al. 2020 | Natural language explanations for detected anomalies |
| embedding-similarity | **proposed** | Reimers & Gurevych 2019 | Sentence embeddings for contract similarity clustering |
| multimodal-chart | **proposed** | Liu et al. 2023 | Vision model chart pattern recognition via VLM |

## Registry Status

Of 138 total items: 65 implemented (47%), 72 proposed (52%), 1 superseded (stacking-ensemble, replaced by CatBoostMetaStacker + RegimeMOEStacker + DirichletStacker).

The 72 P5 proposed items introduce 3 entirely new categories (Deep Learning, Microstructure, LLM Signals) and expand 11 existing categories. Deep Learning (15 items) adds neural architectures from foundation models to state space models. Microstructure (14 items) covers order flow analysis from Kyle's lambda to Hawkes processes. LLM Signals (12 items) brings NLP-driven alternative data from sentiment to narrative regime detection. The remaining 31 proposed items deepen execution (12), feature engineering (4), feature selection (3), ensemble (3), monitoring (2), portfolio (2), and 5 single-item expansions across regime, calibration, risk, strategy, and backtesting.

## Academic References

90+ unique papers underpin the registry. Key foundational works:

- **De Prado AFML**: Ch.2 (dollar bars), Ch.4 (sequential bootstrap, uniqueness), Ch.5 (frac diff), Ch.17 (CUSUM), Ch.18 (entropy)
- **Kelly Sizing**: Meister 2024 (bounded Kelly), Baker & McHale 2013 (shrinkage), Black & Litterman 1992 (allocation), Sun & Zou 2025 (Wasserstein DRO)
- **Calibration**: Kull et al. 2017 (beta calibration), Vovk & Petej 2014 (Venn-ABERS), Glickman 2013 (Glicko-2)
- **Ensemble**: Lakshminarayanan 2017 (deep ensemble), Wolpert 1992 (stacking), Prokhorenkova 2018 (CatBoost), Dai et al. 2019 (Transformer-XL), Caruana 1997 (multi-task)
- **Execution**: Stoikov 2018 (microprice), De Prado 2018 (meta-labeling), Li et al. 2010 (LinUCB), Harris 2003 (adverse selection), Bertsimas & Lo 1998 (VWAP/TWAP), Almgren & Chriss 2001 (optimal execution), Avellaneda & Stoikov 2008 (market making), Glosten & Milgrom 1985 (adverse selection MM)
- **Risk**: Easley et al. 2012 (VPIN), Taleb 1997 (gamma), McNeil & Frey 2000 (EVT), McNeil et al. 2005 (tail dependence), Embrechts et al. 1997 (extremal events)
- **Microstructure**: Lehalle & Laruelle 2014 (propagator model, VPIN), Bacidore et al. 2003 (implementation shortfall, slippage), Kyle 1985 (lambda), Amihud 2002 (illiquidity), Roll 1984 (implied spread), Easley et al. 1996 (PIN), Cont et al. 2014 (LOB), Hasbrouck 1995 (information share), Huang & Stoll 1997 (spread decomposition), Lee & Ready 1991 (trade classification), Barndorff-Nielsen et al. 2008 (realized kernels), Bacry et al. 2015 (Hawkes)
- **Deep Learning**: Gu & Dao 2024 (Mamba), Nie et al. 2023 (PatchTST), Liu et al. 2024 (iTransformer, KAN), Das et al. 2024 (TimesFM), van den Oord et al. 2016 (WaveNet), Rasul et al. 2021 (TimeGrad), Yue et al. 2022 (TS2Vec), Arik & Pfister 2021 (TabNet), Nystrup et al. 2020 (neural regime)
- **LLM Signals**: Wei et al. 2022 (chain-of-thought), Yang et al. 2023 (FinGPT), Hansen & McMahon 2016 (FOMC text), Shiller 2019 (narrative economics), Lewis et al. 2020 (RAG), Reimers & Gurevych 2019 (sentence-BERT), Kraaijeveld & De Smedt 2020 (crypto Twitter)
- **Portfolio**: Grinold & Kahn 1999 (P&L attribution), DeMiguel et al. 2009 (rebalancing), Ang & Timmermann 2012 (regime changes)
- **Risk/Drift**: Bifet & Gavalda 2007 (ADWIN), Various 2024 (EVT-GPD)
- **Feature Selection**: Settles 2009 (active learning), Meinshausen & Buhlmann 2010 (stability selection)
- **Validation**: Various 2024 (CPCV + PBO), Walsh & Joshi 2024 (Brier model selection)

Paper notes are in `research/papers/<item-id>.md`.

## CLI Access

```bash
sibyl research list                            # All items with status
sibyl research list --phase p5                 # P5 proposed items only
sibyl research categories                      # Category summary table
sibyl research show <item-id>                  # Full details + dependencies
sibyl research roadmap                         # Priority-grouped view
sibyl research status <item-id> <new-status>   # Update lifecycle
sibyl research benchmark <item-id> brier=0.18  # Record evaluation results
```
