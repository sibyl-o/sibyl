# Research Registry Summary

High-level overview of Sibyl's ML research registry: 408 tracked items across 22 categories (342 implemented, 65 proposed, 1 superseded), backed by academic papers and mapped to specific code targets.

## File Architecture

The registry migrated from a single `registry.json` to per-category files under `research/categories/` with `research/index.json` as the manifest:

```
research/
  index.json                  # Category → filename manifest
  categories/
    backtesting.json          # 5 items
    calibration.json          # 12 items
    deep_learning.json        # 22 items
    drift.json                # 5 items
    ensemble.json             # 15 items
    equities.json             # 41 items
    execution.json            # 41 items
    feature_engineering.json  # 33 items
    feature_selection.json    # 7 items
    infrastructure.json       # 7 items
    llm_signals.json          # 14 items
    microstructure.json       # 19 items
    monitoring.json           # 7 items
    options.json              # 46 items
    portfolio.json            # 6 items
    regime.json               # 4 items
    risk.json                 # 10 items
    sizing.json               # 8 items
    sports.json               # 24 items
    strategy.json             # 11 items
    value_investing.json      # 50 items
    weather.json              # 21 items
  benchmarks/                 # Evaluation results
  papers/                     # Paper notes per item
```

## Status at a Glance

```
  342 Implemented ████████████████████████████████████████  84%
   65 Proposed    ██████░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░  16%
    1 Superseded  ░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░   0%
  ─────────────────────────────────────────────────────────
  408 Total Items   across 22 categories, 5 priority phases
```

## How It All Fits Together

The 22 research categories map onto the production trading pipeline. Each category addresses a different layer of the system:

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
  │ P2: ADVANCED INFERENCE (18 items)                 ALL IMPLEMENTED   │
  │─────────────────────────────────────────────────────────────────────│
  │ venn-abers           pca-drift-detection        glicko2-ratings     │
  │ bayesian-kelly       microprice                 per-model-tracker   │
  │ dirichlet-stacking   conformal-prediction       evt-cvar            │
  │ cpcv-backtest        autoencoder-drift          catboost-stacking   │
  │ black-litterman      event-driven-calendar      mean-reversion-     │
  │ price-history-tracker settlement-rules-engine   websocket-streaming │
  └─────────────────────────────────────────────────────────────────────┘
                                   │
                                   ▼
  ┌─────────────────────────────────────────────────────────────────────┐
  │ P3: EXTENDED CAPABILITIES (30 items)       29 impl / 1 superseded    │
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
  │   coinmetrics-network-health  cryptoquant-exchange-flows            │
  │   crypto-sentiment-pipeline                                        │
  │ SUPERSEDED:                                                         │
  │   stacking-ensemble                                                 │
  └─────────────────────────────────────────────────────────────────────┘
                                   │
                                   ▼
  ┌─────────────────────────────────────────────────────────────────────┐
  │ P4: FRONTIER RESEARCH (12 items)                    ALL IMPLEMENTED │
  │─────────────────────────────────────────────────────────────────────│
  │   meta-labeling          contextual-bandits    entropy-features     │
  │   implementation-shortfall propagator-impact   ppo-strategy-tuning  │
  │   tft-crypto             cusum-structural-break                     │
  │   contract-lifecycle     crypto-seasonality    settlement-risk      │
  │   variance-ratio-test                                               │
  └─────────────────────────────────────────────────────────────────────┘
                                  │
                                  ▼
  ┌─────────────────────────────────────────────────────────────────────┐
  │ P5: NEXT-GEN RESEARCH (72 items)             47 impl / 25 proposed │
  │─────────────────────────────────────────────────────────────────────│
  │                                                                     │
  │ IMPLEMENTED (47 items):                                             │
  │   DEEP LEARNING: foundation-model-finetune, mamba-ssm, patch-tst,  │
  │     itransformer, neural-calibration, neural-regime-detector,       │
  │     kan-predictor                                                   │
  │   MICROSTRUCTURE: kyle-lambda, amihud-illiquidity, roll-spread,    │
  │     pin-model, lob-shape-features, queue-position-model,           │
  │     price-discovery-share, realized-measures, spread-decomposition,│
  │     tick-imbalance-bars, trade-informativeness, flash-crash-        │
  │     detector, vpin-v2                                               │
  │   LLM SIGNALS: claude-signal-v2, news-sentiment-llm, fomc-minutes-│
  │     analysis, narrative-regime, anomaly-explanation, embedding-     │
  │     similarity                                                      │
  │   EXECUTION: almgren-chriss, market-making-v2, smart-order-routing,│
  │     adaptive-aggression, adverse-selection-aware-mm, fill-          │
  │     probability, latency-aware-execution, post-trade-tca,          │
  │     slippage-attribution, vwap-twap-execution                      │
  │   FEATURE SELECTION: online-feature-selection, rfe-stability-       │
  │     selection                                                       │
  │   PORTFOLIO: correlation-shock-stress, dynamic-portfolio-rebalance │
  │   MONITORING: data-quality-monitoring, live-pnl-attribution        │
  │   REGIME: cross-asset-correlation-regime                            │
  │   CALIBRATION: uncertainty-decomposition                            │
  │   RISK: tail-dependence-monitoring                                  │
  │   STRATEGY: regime-execution-tactics                                │
  │   BACKTESTING: multi-domain-backtest                                │
  │                                                                     │
  │ PROPOSED (27 items):                                                │
  │   DEEP LEARNING: graph-neural-market, wavenet-crypto, tft-v2,      │
  │     diffusion-forecasting, kan-predictor, self-supervised-          │
  │     pretraining, temporal-contrastive, attention-feature-selection, │
  │     neural-ensemble-weighting                                       │
  │   MICROSTRUCTURE: hawkes-arrival                                    │
  │   LLM SIGNALS: event-extraction, social-sentiment-llm, contract-   │
  │     understanding, onchain-llm-analysis, rag-research-assistant,   │
  │     multimodal-chart                                                │
  │   EXECUTION: cross-exchange-latency-arb, execution-ml              │
  │   FEATURE ENG: causal-inference, feature-store, market-            │
  │     microstructure-features, synthetic-data-augmentation            │
  │   FEATURE SELECTION: active-learning-query, rfe-stability-selection│
  │   ENSEMBLE: model-distillation, multi-task-domain-learning,        │
  │     transformer-xl-expert                                           │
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

*Frozen historical snapshot (193-item-era registry, retained for lineage) — current counts live in File Architecture above (408 items / 22 categories).*

All 193 items grouped by category, with dependency edges and status coloring. Green = implemented, orange = proposed.

```mermaid
graph TB
    subgraph FE["Feature Engineering (17)"]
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
        coinmetrics["coinmetrics-network-health"]:::done
        cryptoquant["cryptoquant-exchange-flows"]:::done
        lifecycle["contract-lifecycle-model"]:::done
        seasonality["crypto-seasonality"]:::done
        varratio["variance-ratio-test"]:::done
    end

    subgraph FS["Feature Selection (5)"]
        boruta["boruta-shap"]:::done
        targetperm["target-permutation"]:::done
        activelearn["active-learning"]:::todo
        rfestab["rfe-stability"]:::todo
        onlinefs["online-feature-selection"]:::done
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
        uncdecomp["uncertainty-decomposition"]:::done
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
        crosscorr["cross-asset-corr-regime"]:::done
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
        corrshock["correlation-shock"]:::done
        dynrebal["dynamic-rebalancing"]:::done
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
        slippage["slippage-attribution"]:::done
        vwaptwap["vwap-twap"]:::done
        almgren["almgren-chriss"]:::done
        mmv2["market-making-v2"]:::done
        smartroute["smart-order-routing"]:::done
        adaptagg["adaptive-aggression"]:::done
        latencyarb["latency-arb"]:::todo
        advmm["adverse-sel-mm"]:::done
        execml["execution-ml"]:::todo
        fillprob["fill-probability"]:::done
        latexec["latency-execution"]:::done
        posttca["post-trade-tca"]:::done
    end

    subgraph STRAT["Strategy (2)"]
        meanrev["mean-reversion"]:::done
        regimetactics["regime-tactics"]:::done
    end

    subgraph MON["Monitoring (3)"]
        alphadecay["alpha-decay-monitor"]:::done
        pnlattrib["pnl-attribution"]:::done
        dataqual["data-quality"]:::done
    end

    subgraph RISK["Risk (8)"]
        liq["liquidity-scoring"]:::done
        fh["feature-health"]:::done
        cvar["evt-cvar"]:::done
        ddpred["drawdown-prediction"]:::done
        vpin["vpin-toxicity"]:::done
        expgamma["expiry-gamma"]:::done
        dynpot["dynamic-pot-evt"]:::done
        taildep["tail-dependence"]:::done
        settlrisk["settlement-risk"]:::done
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
        multibt["multi-domain-backtest"]:::done
    end

    subgraph DL["Deep Learning (15)"]
        foundation["foundation-model"]:::done
        mamba["mamba-ssm"]:::done
        patchtst["patch-tst"]:::done
        itrans["itransformer"]:::done
        gnn["graph-neural"]:::todo
        wavenet["wavenet-crypto"]:::todo
        tftv2["tft-v2"]:::todo
        diffusion["diffusion-forecast"]:::todo
        kan["kan-predictor"]:::todo
        selfsup["self-supervised"]:::todo
        tempcontr["temporal-contrastive"]:::todo
        attnfs["attention-feature-sel"]:::todo
        neuralcal["neural-calibration"]:::done
        neuralens["neural-ensemble-wt"]:::todo
        neuralreg["neural-regime"]:::done
    end

    subgraph MICRO["Microstructure (14)"]
        kylel["kyle-lambda"]:::done
        amihud["amihud-illiquidity"]:::done
        rollsp["roll-spread"]:::done
        pinmod["pin-model"]:::done
        lobshape["lob-shape"]:::done
        hawkes["hawkes-arrival"]:::todo
        queuepos["queue-position"]:::done
        pricedisc["price-discovery"]:::done
        realized["realized-measures"]:::done
        spreaddecomp["spread-decomp"]:::done
        tickimbal["tick-imbalance"]:::done
        tradeinfo["trade-info"]:::done
        flashcrash["flash-crash"]:::done
        vpinv2["vpin-v2"]:::done
    end

    subgraph LLM["LLM Signals (12)"]
        claudev2["claude-signal-v2"]:::done
        newssent["news-sentiment"]:::done
        fomcmin["fomc-minutes"]:::done
        eventextr["event-extraction"]:::todo
        narrative["narrative-regime"]:::done
        socialsent["social-sentiment"]:::todo
        contractund["contract-understanding"]:::todo
        onchainllm["onchain-llm"]:::todo
        ragresearch["rag-research"]:::todo
        anomalyexp["anomaly-explanation"]:::done
        embedsim["embedding-similarity"]:::done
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

*Frozen historical snapshot (193-item-era registry, retained for lineage) — current counts live in File Architecture above (408 items / 22 categories).*

How the 16 research categories connect through the production trading pipeline:

```mermaid
graph LR
    FE["Feature Eng\n17 items"]:::cat --> FS["Feature Sel\n5 items"]:::cat
    DL["Deep Learning\n15 items"]:::cat --> ENS
    LLM["LLM Signals\n12 items"]:::cat --> FS
    FS --> CAL["Calibration\n9 items"]:::cat
    CAL --> ENS["Ensemble\n10 items"]:::cat
    REG["Regime\n2 items"]:::cat --> ENS
    ENS --> SIZ["Sizing\n7 items"]:::cat
    PORT["Portfolio\n3 items"]:::cat --> SIZ
    SIZ --> EXE["Execution\n28 items"]:::cat
    MON["Monitoring\n3 items"]:::cat --> EXE
    EXE --> RISK["Risk\n9 items"]:::cat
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
        BL2["black-litterman\n(D2)"]:::done --> DPR["dynamic-portfolio\nrebalancing"]:::done
        RK["regime-kelly\n(E1)"]:::done --> RET["regime-execution\ntactics\n(N1)"]:::done
        AM["amihud-illiquidity\n(M1)"]:::done --> RS["roll-spread\n(M1)"]:::done
        RM["regime-moe\n(E4)"]:::done --> CACR["cross-asset-corr\nregime\n(N2)"]:::done
    end

    classDef done fill:#2d6a4f,stroke:#1b4332,color:#d8f3dc
    classDef todo fill:#9a3412,stroke:#7c2d12,color:#fed7aa
    classDef superseded fill:#6b7280,stroke:#4b5563,color:#d1d5db
```

### Category Distribution

*Frozen historical snapshot (193-item-era registry, retained for lineage) — current counts live in File Architecture above (408 items / 22 categories).*

```mermaid
pie title Research Items by Category
    "Execution" : 28
    "Deep Learning" : 15
    "Microstructure" : 14
    "Feature Engineering" : 17
    "LLM Signals" : 12
    "Ensemble" : 10
    "Calibration" : 9
    "Risk" : 9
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

    section I/L/M/N/O/P-Series
    cusum-features (I1)            :done, 25, 26
    tail-gan (I2)                  :done, 25, 26
    tft-crypto (I3)                :done, 26, 27
    ppo-strategy (I4)              :done, 26, 27
    microstructure 3x (L1)         :done, 27, 28
    neural-cal + almgren (L2)      :done, 27, 28
    7 observability items (L3)     :done, 28, 29
    tail-dep + rebal (L6)          :done, 28, 29
    15 cherry-picks (M1)           :done, 29, 30
    regime-tactics + 3 (N1-N2)     :done, 30, 31
    7 research items (O1)          :done, 31, 32
    mamba (O2)                     :done, 31, 32
    chronos + neural-reg (P8)      :done, 32, 33
    iTransformer + LLM + backtest (P1) :done, 33, 34
```

### Domain Coverage Graph

*Frozen historical snapshot (193-item-era registry, retained for lineage) — current counts live in File Architecture above (408 items / 22 categories).*

Which domains each category primarily serves:

```mermaid
graph LR
    CRYPTO["Crypto\n143 items"]:::domain
    NFL["NFL\n52 items"]:::domain
    MLB["MLB\n45 items"]:::domain
    NHL["NHL\n44 items"]:::domain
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

**Coverage by domain**: Crypto (143), NFL (52), MLB (45), NHL (44), Economics (32), Weather (6)

## Implementation Timeline

*Frozen historical snapshot (193-item-era registry, retained for lineage) — current counts live in File Architecture above (408 items / 22 categories).*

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
  L1         kyle-lambda, amihud-illiquidity, roll-spread   3
  L2         neural-calibration, almgren-chriss              2
  L3         uncertainty-decomposition, latency-aware-       7
             execution, post-trade-tca, slippage-
             attribution, data-quality-monitoring,
             live-pnl-attribution, patch-tst
  L6         tail-dependence-monitoring, correlation-        3
             shock-stress, dynamic-portfolio-rebalancing
  M1         coinmetrics-network-health, cryptoquant-       15
             exchange-flows, contract-lifecycle-model,
             crypto-seasonality-features, variance-ratio,
             pin-model, lob-shape-features, price-
             discovery-share, spread-decomposition,
             tick-imbalance-bars, trade-informativeness,
             adaptive-aggression, vwap-twap-execution,
             market-making-v2, settlement-risk-model
  N1         regime-execution-tactics, realized-measures,    3
             fill-probability
  N2         cross-asset-correlation-regime, anomaly-        4
             explanation, embedding-similarity, vpin-v2
  O1         fomc-minutes-analysis, news-sentiment-llm,      5
             flash-crash-detector, online-feature-
             selection, queue-position-model,
             adverse-selection-aware-mm, smart-order-
             routing
  O2         mamba-ssm                                       1
  P8         foundation-model-finetune, neural-regime-       2
             detector
  P1         itransformer, claude-signal-v2, narrative-      4
             regime, multi-domain-backtest
  ───────────────────────────────────────────────────────────────
  Total                                                     116
```

## Category Summaries

*Frozen historical snapshot (193-item-era registry, retained for lineage) — current counts live in File Architecture above (408 items / 22 categories).*

### Feature Engineering (17 items, 13 implemented / 4 proposed)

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
| coinmetrics-network-health | impl | -- | CoinMetrics API: active addresses, NVT, MVRV (5 features, M1) |
| cryptoquant-exchange-flows | impl | -- | CryptoQuant API: exchange flows, whale ratio, stablecoin flows (5 features, M1) |
| contract-lifecycle-model | impl | -- | 4-stage contract lifecycle (inception→active→settlement→expired, M1) |
| crypto-seasonality-features | impl | -- | Month/DOW sin-cos, DOW return z-score, hour sin (6 features, M1) |
| variance-ratio-test | impl | Lo & MacKinlay 1988 | Lo-MacKinlay VR test for market efficiency (M1) |

### Calibration (9 items, all implemented)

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
| uncertainty-decomposition | impl | -- | Epistemic vs aleatoric uncertainty decomposition (L3) |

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

### Execution (28 items, 26 implemented / 2 proposed)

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
| almgren-chriss | impl | Almgren & Chriss 2001 | Optimal execution scheduling with impact minimization (L2) |
| market-making-v2 | impl | Avellaneda & Stoikov 2008 | Avellaneda-Stoikov optimal market making (M1) |
| smart-order-routing | impl | -- | Multi-exchange smart order routing (O1) |
| adaptive-aggression | impl | -- | Dynamic aggression scaling based on edge magnitude (M1) |
| cross-exchange-latency-arb | **proposed** | -- | Sub-second cross-exchange divergence detection |
| adverse-selection-aware-mm | impl | Glosten & Milgrom 1985 | Adverse selection detection in market making (O1) |
| execution-ml | **proposed** | -- | ML-based execution strategy selection |
| fill-probability | impl | -- | Fill probability estimation from order book state (N1) |
| latency-aware-execution | impl | -- | Latency measurement and compensation (L3) |
| post-trade-tca | impl | Perold 1988 | Automated post-trade transaction cost analysis (L3) |
| slippage-attribution | impl | Bacidore et al. 2003 | Expected vs realized fill price decomposition (L3) |
| vwap-twap-execution | impl | Bertsimas & Lo 1998 | Volume/time-weighted execution algorithms (M1) |

### Risk (9 items, all implemented)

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
| tail-dependence-monitoring | impl | McNeil et al. 2005 | Copula-based upper/lower tail dependence index (L6) |
| settlement-risk-model | impl | -- | Proximity/oracle/timing/convergence risk scoring (M1) |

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

### Feature Selection (5 items, 3 implemented / 2 proposed)

Pruning features to those with genuine predictive signal.

| Item | Status | Paper | Key Idea |
|------|--------|-------|----------|
| boruta-shap | impl | Keany 2020 | Shadow features + SHAP/gain importance |
| target-permutation | impl | Various 2025 | P-value via permuted-target null distribution |
| active-learning-query | **proposed** | Settles 2009 | Uncertainty sampling for contract prioritization |
| rfe-stability-selection | **proposed** | Meinshausen & Buhlmann 2010 | Recursive elimination with stability selection |
| online-feature-selection | impl | -- | ADWIN per-feature importance drift detection (O1) |

### Portfolio (3 items, all implemented)

Cross-domain capital allocation optimization.

| Item | Status | Paper | Key Idea |
|------|--------|-------|----------|
| covariance-denoising | impl | De Prado 2020 | Marcenko-Pastur RMT denoising of 6x6 domain covariance |
| correlation-shock-stress | impl | Embrechts et al. 1997 | Copula-based correlated tail event stress testing (L6) |
| dynamic-portfolio-rebalancing | impl | DeMiguel et al. 2009 | Sharpe/correlation-triggered cross-domain rebalancing (L6) |

### Monitoring (3 items, all implemented)

Tracking signal quality and alpha persistence over time.

| Item | Status | Paper | Key Idea |
|------|--------|-------|----------|
| alpha-decay-monitor | impl | Narang 2013 | Signal half-life via autocorrelation at multiple lags |
| live-pnl-attribution | impl | Grinold & Kahn 1999 | Strategy-level P&L decomposition (edge/timing/execution, L3) |
| data-quality-monitoring | impl | -- | Parquet staleness/completeness/anomaly/NaN checks (L3) |

### Backtesting (3 items, all implemented)

Validating that observed alpha is real, not overfit.

| Item | Status | Paper | Key Idea |
|------|--------|-------|----------|
| cpcv-backtest | impl | Various 2024 | CPCV + PBO + Deflated Sharpe (De Prado) |
| tail-gan | impl | Cont et al. 2023 | WGAN-GP tail-risk training augmentation (I2) |
| multi-domain-backtest | impl | -- | Portfolio-level multi-domain backtesting framework (P1) |

### Regime (2 items, all implemented)

Adapting model behavior to market regimes.

| Item | Status | Paper | Key Idea |
|------|--------|-------|----------|
| regime-moe | impl | Various 2025 | Mixture of Experts with HMM gating |
| cross-asset-correlation-regime | impl | -- | 3-state HMM on cross-asset |rho| (N2) |

### Strategy (2 items, all implemented)

Standalone trading strategies beyond directional.

| Item | Status | Paper | Key Idea |
|------|--------|-------|----------|
| mean-reversion-strategy | impl | -- | Bollinger-band Z-score mean-reversion with velocity filter |
| regime-execution-tactics | impl | Ang & Timmermann 2012 | HMM regime-gated min_edge/Kelly multiplicative scaling (N1) |

### Deep Learning (15 items, 6 implemented / 9 proposed)

Neural network architectures for time-series forecasting and feature learning. All items target the crypto domain as initial integration point.

| Item | Status | Paper | Key Idea |
|------|--------|-------|----------|
| foundation-model-finetune | impl | Das et al. 2024 | ChronosLite tokenized-OHLCV transformer (P8) |
| mamba-ssm | impl | Gu & Dao 2024 | Selective SSM DirichletStacker expert (O2) |
| patch-tst | impl | Nie et al. 2023 | Channel-independent transformer expert (O2) |
| itransformer | impl | Liu et al. 2024 | Inverted attention: attention over features, not time (P1) |
| graph-neural-market | **proposed** | Wu et al. 2020 | GNN for cross-asset dependency graph modeling |
| wavenet-crypto | **proposed** | van den Oord et al. 2016 | Dilated causal convolutions for multi-scale patterns |
| tft-v2 | **proposed** | Lim et al. 2021 | Multi-horizon + variable selection upgrade to TFT |
| diffusion-forecasting | **proposed** | Rasul et al. 2021 | TimeGrad denoising diffusion probabilistic forecasting |
| kan-predictor | **proposed** | Liu et al. 2024 | Kolmogorov-Arnold networks with learnable activation |
| self-supervised-pretraining | **proposed** | He et al. 2022 | Masked autoencoder pre-training on unlabeled OHLCV |
| temporal-contrastive | **proposed** | Yue et al. 2022 | TS2Vec contrastive learning for time series representations |
| attention-feature-selection | **proposed** | Arik & Pfister 2021 | TabNet sparse attention for interpretable feature importance |
| neural-calibration | impl | Guo et al. 2017 | Temperature scaling + focal loss for neural calibration (L2) |
| neural-ensemble-weighting | **proposed** | Jacobs et al. 1991 | MLP-learned stacker weights replacing Dirichlet |
| neural-regime-detector | impl | Nystrup et al. 2020 | LSTM encoder with soft regime assignment via HMM distillation (P8) |

### Microstructure (14 items, 13 implemented / 1 proposed)

Market microstructure analysis: order flow, price impact, spread decomposition, and informed trading detection. All items target crypto domain.

| Item | Status | Paper | Key Idea |
|------|--------|-------|----------|
| kyle-lambda | impl | Kyle 1985 | Rolling OLS price impact estimator (L1) |
| amihud-illiquidity | impl | Amihud 2002 | Daily |return|/volume illiquidity ratio (L1) |
| roll-spread | impl | Roll 1984 | Implied bid-ask spread from autocovariance of returns (L1) |
| pin-model | impl | Easley et al. 1996 | MLE estimation of probability of informed trading (M1) |
| lob-shape-features | impl | Cont et al. 2014 | L2 order book depth imbalance + slope features (M1) |
| hawkes-arrival | **proposed** | Bacry et al. 2015 | Self-exciting point process for order arrival clustering |
| queue-position-model | impl | Cont & De Larrard 2013 | Book depth queue estimation (O1) |
| price-discovery-share | impl | Hasbrouck 1995 | Kalshi vs Polymarket information share decomposition (M1) |
| realized-measures | impl | Barndorff-Nielsen et al. 2008 | Realized kernels, bipower variation, jump detection (N1) |
| spread-decomposition | impl | Huang & Stoll 1997 | Huang-Stoll 3-way spread decomposition (M1) |
| tick-imbalance-bars | impl | De Prado 2018 | Tick imbalance bars extending AFML dollar bars (M1) |
| trade-informativeness | impl | Lee & Ready 1991 | Lee-Ready buy/sell classification (M1) |
| flash-crash-detector | impl | Easley et al. 2011 | Composite CUSUM+VPIN+spread detector (O1) |
| vpin-v2 | impl | Abad & Yague 2012 | Enhanced VPIN with BVC classification (N1) |

### LLM Signals (12 items, 6 implemented / 6 proposed)

Large language model integration for sentiment analysis, event extraction, and alternative data processing. Primarily targets crypto domain with cross-over to economics.

| Item | Status | Paper | Key Idea |
|------|--------|-------|----------|
| claude-signal-v2 | impl | Wei et al. 2022 | Structured CoT with tool use for market analysis (P1) |
| news-sentiment-llm | impl | Yang et al. 2023 | CryptoCompare headline keyword scoring (O1) |
| fomc-minutes-analysis | impl | Hansen & McMahon 2016 | Keyword hawkish-dovish scoring of FOMC minutes (O1) |
| event-extraction | **proposed** | Du & Cardie 2020 | Structured event extraction from crypto news feeds |
| narrative-regime | impl | Shiller 2019 | LLM-detected narrative regimes (risk-on/off, regulatory) (P1) |
| social-sentiment-llm | **proposed** | Kraaijeveld & De Smedt 2020 | Reddit/Twitter crypto sentiment classification |
| contract-understanding | **proposed** | Niszczota & Abbas 2023 | LLM parsing of Polymarket contract descriptions |
| onchain-llm-analysis | **proposed** | Yu et al. 2023 | LLM interpretation of on-chain transaction patterns |
| rag-research-assistant | **proposed** | Lewis et al. 2020 | RAG over crypto whitepapers for fundamental analysis |
| anomaly-explanation | impl | Brown et al. 2020 | Template+LLM natural language anomaly explanations (N2) |
| embedding-similarity | impl | Reimers & Gurevych 2019 | TF-IDF+transformer contract similarity matching (N2) |
| multimodal-chart | **proposed** | Liu et al. 2023 | Vision model chart pattern recognition via VLM |

## Registry Status

Of 408 total items: 342 implemented (84%), 65 proposed (16%), 1 superseded (stacking-ensemble, replaced by CatBoostMetaStacker + RegimeMOEStacker + DirichletStacker).

Per-section counts verified against `research/categories/*.json` as of Q1 session sync, 2026-02-27.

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
