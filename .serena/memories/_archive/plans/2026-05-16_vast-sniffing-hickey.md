# Path from v0.3.0 → v1.0.0 — Release Plan 2026-05-15

## Context

User asks: "current release is at 0.3. what do we need to do to get to 1.0 check gh"

### Where we actually are

| Source | Version | Notes |
|---|---|---|
| `pyproject.toml` | **0.1.0** | **STALE** — never bumped past initial |
| Latest git tag | `v0.3.0` | 2026-02-23 |
| Latest GH release | `v0.3.0` | 2026-02-23 |
| HEAD commit (`1f3ac4b0`) | unreleased | **1,910 commits since v0.3.0** (~3 months) |
| Open milestones | 0 | No formal 1.0 milestone exists |
| `CHANGELOG.md` | does not exist | |
| `docs/ROADMAP.md` | does not exist | |
| Release tooling | does not exist | No `scripts/release*` |

### Scope of unreleased work since v0.3.0

v0.3.0 release notes describe a 2 → 6 domain expansion in 8 days (+35K LOC, +2,822 tests). The work from v0.3.0 → HEAD is **larger than the v0.2.0 → v0.3.0 jump**:

- **7th domain (Equities)** — full LightGBM ranker, IC=0.139, IR=1.056, 97-feature pipeline, Festina operating mode (ADR-002)
- **4 new exchanges** (was Kalshi + Polymarket): Alpaca, Kraken, IBKR, Public.com
- **OCaml DX engine** (199 files, 1,131 tests, deep hedger, Avellaneda-Stoikov MM, edge harvester, vol arb, regime adapter, flash-crash detector)
- **Autonomous learning loop** (ADR-005): settlement → anomaly → tournament → shadow-promote
- **Multi-domain fanout** (ADR-004): all 7 domains run autonomous paper-trading flywheels
- **Futures overlay** (ADR-003): ES/MES on IBKR with TSMOM
- **Lessons flywheel + ChatOps × Portal integration** — 4-pane Bloomberg dashboard, 8 portal endpoints, PG LISTEN/NOTIFY substrate, Telegram bot
- **Production infra**: 292 systemd units on gmk, IBKR Gateway end-to-end, monitoring stack, audit-trail (9 event types), trace_id propagation, integration test backbone
- **Hardening**: 2026-05-13 multi-domain outage RCA + recovery, repo security tightening, gitleaks gate, SHA-pinned Actions, halt-panel split-brain fix (today's session — P1-C closed by PR #123)

### Intended outcome

A concrete release path that:
1. Fixes the `pyproject.toml = 0.1.0` lie
2. Cuts an interim **v0.4.0** release to capture the v0.3 → HEAD scope under a stable tag (not "trust HEAD on main")
3. Defines what 1.0 requires (no existing criteria — has to be written)
4. Soaks v0.4.0 on production until criteria are met
5. Cuts **v1.0.0** GA release

---

## What v1.0.0 should mean for Sibyl

Sibyl is closed-source private trading software with no public API surface, so v1.0 SemVer "public API stability" doesn't literally apply. The right meaning of 1.0 here is **"production-grade autonomous operation for ≥30 days without operator intervention beyond the documented exception paths"**.

### Proposed 1.0 acceptance criteria

| # | Criterion | How to verify |
|---|---|---|
| **C1** | `pyproject.toml` version matches the latest git tag | `grep ^version pyproject.toml` matches `git describe --tags --abbrev=0` |
| **C2** | All P0 audit items closed (`docs/audits/2026-05-14/00-summary.md`) | P0-A halt panel ✅ done (#89/#92/#93); P0-B ibgateway Restart=always ✅ done (#90); P0-C settings.html stored-XSS ⏳ open |
| **C3** | Postmortem P1-items closed or explicitly deferred to a 1.1 milestone | P1-5 env split, P1-6 re-trip loop ⏳ pending verification (#123), P1-8 ibgateway daily-restart timer |
| **C4** | 4 latched halts cleared on production AND not recurring | Today's PR #123 verifies at 01:09 UTC; need 7 consecutive clean days before 1.0 |
| **C5** | gmk runs ≥30 days without P0 or P1 incident | journalctl audit + no postmortem files added |
| **C6** | `CHANGELOG.md` exists and tracks v0.4.0 + v1.0.0 entries | `ls CHANGELOG.md` |
| **C7** | ADR-006 "v1.0 GA readiness criteria" written and signed off | `ls docs/adr/006-*.md` |
| **C8** | Branch protection enforces signed commits on `main` | Requires GitHub Pro ($4/mo) → rulesets — operator decision item from TODOS.md |
| **C9** | Release tooling exists | `scripts/release.sh` OR `.github/workflows/release.yml` |
| **C10** | OpenAPI spec covers all live dashboard routes (no drift) | `scripts/check_portal_api_drift.py` exits 0 |
| **C11** | All `tests/integration/*` pass on devdb01 | `uv run pytest tests/integration/` |
| **C12** | Production runs Equities v7 + Festina + futures overlay + ≥1 paper-trading domain promoted to shadow_production | dashboard `/api/portal/halts/active` 0 + `/api/portal/risk-gates` all 7 layers ok |

C2/C3 are gates. C4/C5 require soak time. C6/C7/C9 are documentation deliverables. C8 is a $4 decision. C10/C11/C12 are test/health gates.

---

## Recommended path: 0.3 → 0.4 → 1.0 (not 0.3 → 1.0)

**Why not jump direct**: 1,910 commits of unreleased change is too much surface to introduce under a 1.0 tag without an interim stable point that operators can revert to. v0.4.0 is the "everything since v0.3.0 + audit-hardened" stable cut. v1.0.0 then becomes "v0.4.0 + soak-proven + 1.0-criteria items closed."

### Phase A — Versioning hygiene (1 PR, ~30 min)

**Goal**: stop the pyproject.toml lie.

| File | Change |
|---|---|
| `pyproject.toml` | `version = "0.1.0"` → `version = "0.4.0-dev"` |
| `CHANGELOG.md` (NEW) | Initialize with skeleton: `## [Unreleased]` + entries for v0.3.0 / v0.2.0 backfilled from existing GH release notes |
| `docs/RELEASE.md` (NEW) | Document the release process: bump version → CHANGELOG → tag → gh release create. Cite this plan. |

Verification: `python -c 'import sibyl; print(sibyl.__version__)'` matches pyproject.

### Phase B — Cut v0.4.0 release (2-3 PRs, ~1 day)

**Goal**: tag the v0.3 → HEAD work under a stable release.

| PR | What |
|---|---|
| B1 | Bump `version = "0.4.0"` in pyproject.toml + finalize `CHANGELOG.md` with v0.4.0 entry. Categories: Domains added, Exchanges added, Risk hierarchy expansions, Online learning loop, ChatOps × Portal, OCaml DX, Production infra, Hardening (2026-05-13 outage + recovery), Audit closure (2026-05-14). Backfill stats: `git log v0.3.0..HEAD --shortstat \| awk` for file/insertion counts. |
| B2 | `scripts/release.sh` — automated `bump version → CHANGELOG → git tag → gh release create --notes-file CHANGELOG.md`. Idempotent. |
| B3 (optional) | `.github/workflows/release.yml` — auto-build wheel on tag push, attach to GH release |

After B1 merges: `git tag v0.4.0 && git push origin v0.4.0 && gh release create v0.4.0 --notes-file CHANGELOG.md`.

Verification: `gh release view v0.4.0` shows the release. `pyproject.toml`, `CHANGELOG.md`, and `git describe` all agree.

### Phase C — Soak window for 1.0 (passive, 30-60 days)

**Goal**: prove v0.4.0 is stable enough for 1.0.

What runs during soak:
- gmk runs v0.4.0 in production as-is
- Daily audit-trail rotation continues
- Weekly Festina cycle executes against Alpaca paper
- Autonomous learning loop drives settlement → anomaly → tournament → shadow-promote
- No P0/P1 incidents → soak counter increments
- Any P0 incident → fix → minor release (v0.4.1, v0.4.2…) → soak counter resets

What to watch:
- `journalctl --user --failed | wc -l` should stay near 0
- `/api/portal/halts/active` should stay at 0 active halts (today's PR #123 verifies the fix)
- `/api/portal/risk-gates` 7 layers stay ok
- Auto-promote events land cleanly in `sibyl_events` (channel='auto_promote')
- Dependabot HIGH alerts stay at 0

### Phase D — Close remaining 1.0 blockers (5-7 PRs)

**Goal**: clear the C2/C3/C7/C8/C9/C10 acceptance criteria.

| Blocker | PR | Effort |
|---|---|---|
| **C2 — P0-C settings.html stored-XSS** (likely fleet-wide via `StatCard.render`) | Single PR escaping `delta` in `static/portal/components/stat-card.js` + sweep all `StatCard.render` callers across 13 pages | Medium — needs caller inventory |
| **C3 — P1-5 env split** (`/etc/sibyl/env.secrets` vs `/etc/sibyl/env.config`) | Split file + update 71+ systemd units' `EnvironmentFile=` references + add `scripts/check_env_perms.sh` boot validator | Large — infra change |
| **C3 — P1-8 ibgateway daily-restart timer** | New `sibyl-ibgateway-pre-restart.timer` @ 03:14 UTC + handler stops services before IB protocol exit | Small |
| **C7 — ADR-006 v1.0 GA readiness criteria** | New `docs/adr/006-v1.0-ga-readiness.md` capturing the criteria from this plan + sign-off space | Documentation |
| **C8 — GitHub Pro + branch protection** | Operator decision ($4/mo) → rulesets configuration → required signed commits + required CI for `main` + force-push protection | Operator |
| **C9 — Release tooling** | Already in Phase B (B2/B3) | Done in B |
| **C10 — OpenAPI spec drift** | Update `docs/api/portal_openapi.yaml` for the 8 missing routes (audit W3 finding) + add `scripts/check_portal_api_drift.py` to CI | Medium |

### Phase E — Cut v1.0.0 GA (1-2 PRs)

**Goal**: tag the release.

| PR | What |
|---|---|
| E1 | Bump `version = "1.0.0"` + `CHANGELOG.md` v1.0.0 entry summarizing the v0.4 → v1.0 delta (mostly fixes/criteria-closure) + bump test/file stats in CLAUDE.md, project.yml, project_overview.md (re-run `/sync`) |
| E2 | Update `README.md` lead paragraph to reflect "v1.0 — production GA" instead of "early development" if applicable |

After E1 merges: tag, gh release create, announce.

Verification: All C1-C12 pass. `pyproject.toml = 1.0.0`. Production stable.

---

## Critical files referenced

| File | Purpose | Phase |
|---|---|---|
| `pyproject.toml` | version field (currently 0.1.0, STALE) | A, B, E |
| `CHANGELOG.md` | NEW — track unreleased + per-version entries | A onwards |
| `docs/RELEASE.md` | NEW — release process documentation | A |
| `docs/adr/006-v1.0-ga-readiness.md` | NEW — formal 1.0 criteria | D |
| `scripts/release.sh` | NEW — automated release pipeline | B |
| `.github/workflows/release.yml` | NEW (optional) — CI release | B |
| `docs/api/portal_openapi.yaml` | Fix the 8-route drift | D |
| `docs/audits/2026-05-14/00-summary.md` | P0/P1 list — the gating items for C2/C3 | D |
| `TODOS.md` | Open operator decisions including GitHub Pro upgrade | D |
| `docs/SESSION_LOG.md` | Append v0.4.0 + v1.0.0 entries | B, E |

## Existing functions/utilities to reuse

- `gh release create` for GH release authoring (already used for v0.2/v0.3)
- `gh release view <tag>` for verification
- `git log v0.3.0..HEAD --shortstat` for CHANGELOG content generation (mirrors how v0.3.0 release notes were authored)
- `uv run pytest tests/integration/` for C11 gate
- `scripts/check_portal_api_drift.py` (mentioned in audits) for C10 gate — need to verify the script exists and works
- The audit deliverable at `docs/audits/2026-05-14/00-summary.md` is already the gap matrix for C2/C3

## Verification (end-to-end)

1. **Phase A done when**: `grep ^version pyproject.toml` → `0.4.0-dev`; `ls CHANGELOG.md` exists.
2. **Phase B done when**: `gh release view v0.4.0` returns a release; `git describe --tags` returns `v0.4.0`; `pyproject.toml` → `0.4.0`.
3. **Phase C done when**: 30+ consecutive days without P0/P1 incident on gmk (check via `journalctl --since "30 days ago" | grep -c ERROR` baseline; verify halt-panel stays empty).
4. **Phase D done when**: All C1-C12 acceptance criteria pass. Run a final audit (`/sync` + manual verify each criterion against this plan's table).
5. **Phase E done when**: `gh release view v1.0.0` returns a release; release announcement drafted.

## Out of scope for this plan

- Major new features (new domain, new exchange). 1.0 is about stability, not feature delivery.
- v8c → live promotion (per ADR-002 §1's microstructure argument, retail options market-taking remains retired)
- Public API documentation (no public API)
- PyPI publish (private repo, no public package)
- Marketing / external announcement
