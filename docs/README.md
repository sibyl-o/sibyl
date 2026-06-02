# Docs

Documentation and planning artifacts for Sibyl.

## Top-level

| Path | Purpose |
|------|---------|
| `KEY_CLASSES.md` | Full class catalog with descriptions (extracted from CLAUDE.md) |
| `SESSION_LOG.md` | Implementation history and per-session changelog |
| `READING_LIST.md` | Curated reading list (papers, books, references) |
| `dx_strategy_ipc_contract.md` | IPC contract between Python and OCaml DX engine |
| `CI_GATES.md` | CI gate reference (lint/type/test/config/OpenAPI gates) |
| `OPERATOR_ACTIONS.md` | Operator-only action catalog (manual sign-offs, promotions) |
| `DEV_SETUP.md` | First-time Mac dev environment setup |
| `RELEASE.md` | Release process + versioning |
| `SECRETS.md` | Secrets / credential management reference |
| `parallel-sessions.md` | Parallel Claude-session worktree workflow + postmortem |
| `CI_GATES.md` | CI gate reference (lint/type/test/config/OpenAPI gates) |
| `OPERATOR_ACTIONS.md` | Operator-only action catalog (manual sign-offs, promotions) |
| `DEV_SETUP.md` | First-time Mac dev environment setup |
| `RELEASE.md` | Release process + versioning |
| `SECRETS.md` | Secrets / credential management reference |
| `parallel-sessions.md` | Parallel Claude-session worktree workflow + postmortem |

## Subdirectories

| Path | Purpose |
|------|---------|
| `adr/` | Architecture Decision Records (ADRs 001-013; index + numbering convention in `adr/README.md`) |
| `api/` | Generated API specs (e.g. `portal_openapi.yaml`) |
| `audit/` | Audit-framework outputs / findings |
| `audits/` | Code audits, expert panel reports, dashboard audits (date-prefixed) |
| `decisions/` | Dated investigation notes and validation decisions |
| `festina/` | Festina operating-mode design notes |
| `openclaw/` | OpenClaw integration notes |
| `patches/` | Standalone patch artifacts / handoff diffs |
| `plans/` | Session design + implementation plans (date-prefixed) |
| `postmortems/` | Incident postmortems (date-prefixed) |
| `references/` | Long-form reference text (e.g. strategy text dumps) |
| `research/` | Design docs for in-flight research initiatives |
| `runbooks/` | Operational runbooks (Polymarket, Deribit, JupyterHub, R, GPU, Cloudflare, Slack) |
| `scoping/` | Scoping notes for prospective work |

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
