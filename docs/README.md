# Docs

Documentation and planning artifacts for Sibyl.

## Contents

| Path | Purpose |
|------|---------|
| `POLYMARKET_SETUP.md` | Production deployment guide for Polymarket integration (credentials, wallet, config) |
| `plans/` | Session design and implementation plans (archived) |

### Plans Archive

Historical design documents from major implementation sessions:

| Plan | Session | Scope |
|------|---------|-------|
| `2026-02-13-nfl-module-design.md` | S1 | NFL domain plugin architecture |
| `2026-02-13-nfl-module-implementation.md` | S1 | NFL module implementation details |
| `2026-02-20-mlb-domain-design.md` | S33 | MLB domain plugin architecture |
| `2026-02-20-mlb-domain-implementation.md` | S33 | MLB module implementation details |
| `2026-02-20-bayesian-learning-b1-design.md` | B1 | Online learning system design |
| `2026-02-20-bayesian-learning-b1-implementation.md` | B1 | SettlementBus + calibration tracker |

## Documentation Map

Primary documentation lives across multiple locations in the repository:

```
  Repository Root
  ├── README.md              Project overview, architecture, CLI usage
  ├── CLAUDE.md              Module map, key classes, domain plugin guide, stats
  │
  ├── docs/
  │   ├── POLYMARKET_SETUP.md    Polymarket credential + wallet setup
  │   └── plans/                 Archived design documents
  │
  ├── research/
  │   └── README.md          Research registry: 66 ML items, category maps, Mermaid graphs
  │
  ├── models/
  │   └── README.md          Model registry: version lineage, metrics, feature importance
  │
  ├── deploy/
  │   └── README.md          Deploy infra: bootstrap, systemd, PG tuning, rollback
  │
  ├── configs/
  │   └── README.md          Paper trading profiles and TOML schema
  │
  ├── tests/
  │   └── README.md          Test organization, running tests, fixtures
  │
  └── scripts/
      └── README.md          Diagnostic and wallet utility scripts
```
