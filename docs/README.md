# Docs

Documentation and planning artifacts for Sibyl.

## Top-level

| Path | Purpose |
|------|---------|
| `KEY_CLASSES.md` | Full class catalog with descriptions (extracted from CLAUDE.md) |
| `SESSION_LOG.md` | Implementation history and per-session changelog |
| `READING_LIST.md` | Curated reading list (papers, books, references) |
| `dx_strategy_ipc_contract.md` | IPC contract between Python and OCaml DX engine |

## Subdirectories

| Path | Purpose |
|------|---------|
| `adr/` | Architecture Decision Records (ADRs 001-003) |
| `api/` | Generated API specs (e.g. `portal_openapi.yaml`) |
| `audits/` | Code audits, expert panel reports, dashboard audits (date-prefixed) |
| `decisions/` | Dated investigation notes and validation decisions |
| `festina/` | Festina operating-mode design notes |
| `openclaw/` | OpenClaw integration notes |
| `plans/` | Session design + implementation plans (date-prefixed) |
| `references/` | Long-form reference text (e.g. strategy text dumps) |
| `research/` | Design docs for in-flight research initiatives |
| `runbooks/` | Operational runbooks (Polymarket, Deribit, JupyterHub, R, GPU, Cloudflare, Slack) |

## Documentation Map

```
  Repository Root
  ├── README.md              Project overview, architecture, CLI usage
  ├── CLAUDE.md              Module map, key classes, domain plugin guide, stats
  ├── RUNBOOK.md             Top-level production runbook
  │
  ├── docs/
  │   ├── KEY_CLASSES.md     Full class catalog
  │   ├── SESSION_LOG.md     Per-session changelog
  │   ├── adr/               Architecture Decision Records
  │   ├── audits/            Code audits + dashboard audits
  │   ├── plans/             Archived design + implementation plans
  │   ├── runbooks/          Per-service runbooks
  │   └── decisions/         Dated investigation notes
  │
  ├── research/README.md     Research registry index
  ├── models/README.md       Model registry index
  ├── deploy/README.md       Systemd + bootstrap infra
  ├── configs/README.md      Paper trading profiles
  ├── tests/README.md        Test organization
  └── scripts/README.md      Diagnostic + wallet utility scripts
```
