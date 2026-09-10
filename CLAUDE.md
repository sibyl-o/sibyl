# CLAUDE.md — Sibyl: Prediction Market Trading System

> Cut to pointers + rules-that-must-fire on 2026-09-09 (was 332 lines / 75 KB). Everything
> removed lives in `docs/OPERATING_CONTEXT.md` and `docs/MODULE_MAP.md` as byte-identical extracts
> of the old file (the five deliberate post-extraction edits are footer-declared there) — read on
> demand, never auto-loaded. Rationale: `.claude/handoff/2026-09-09/proposal_bootstrap_out_of_dev_hell.md`.

## Serena

At the start of every session: `mcp__plugin_serena_serena__activate_project` with `project="sibyl"`.
Use `find_symbol` / `get_symbols_overview` / `find_referencing_symbols` to navigate the source tree instead of grepping whole files.

## What this is (honest framing)

A domain-agnostic prediction-market trading system, 7 domains (NFL, Crypto, Economics, MLB, NHL, Weather, Equities), one client per venue under `src/sibyl/exchanges/`, 99% paper. **Equities v7** (LightGBM LambdaRank) under the Festina operating mode is canonical production. Per **ADR-021** the settlement→anomaly→tournament→shadow loop is a *research-generation + challenger-evaluation system*, not a value-producing flywheel — it earns **$0 by construction** (actuation and measurement halves incomplete). No domain is live-routed; shadow→live requires operator sign-off. Strategic direction, ADR pointers, revisit triggers: `docs/OPERATING_CONTEXT.md` §Strategic Direction.

## Where things are

| Need | Read |
|---|---|
| Which package does what (one row per `src/sibyl/*`) | `docs/MODULE_MAP.md` (interim hand copy; becoming generated) |
| Class catalog | `docs/KEY_CLASSES.md` |
| Strategic direction, equities version policy, stats prose, OCaml engine, DB notes, dependencies, dev setup, subagent + parallel-session detail, doc-sync list | `docs/OPERATING_CONTEXT.md` |
| Per-venue env vars + auth quirks | `.claude/rules/exchanges.md` (auto-loads on `src/sibyl/exchanges/**`, `markets/**`) |
| Dashboard knobs | `src/sibyl/monitoring/CLAUDE.md` (auto-loads under `monitoring/`) |
| Adding a domain plugin | the `add-domain-plugin` skill |
| OCaml derivatives engine | `ocaml/README.md` |
| systemd fleet (count is the generated Stats line below) | `deploy/README.md` |
| Live gmk state (flags, units, registry, ledger, calendar) | **No repo file carries these.** Today: `ssh gmk systemctl show -p …`, `sibyl model list`, SQL against the docker `sibyl-db-1`, `sudo cat /etc/sibyl/env` (presence, never values). Planned single oracle: `sibyl doctor state` **[UNVERIFIED — being built on `claude/doctor-state-2026-09-09`, not on `main`; do not cite it until it merges]** |

## Fact ownership — four classes, one owner each

- **Intended** state: config + source control (`configs/*.toml`, `deploy/`, `/etc/sibyl/env` on gmk). Read the file's bytes; a call graph, a filename or a directory grep is not the file.
- **Observed** state: a timestamped `systemctl show -p …`, `sibyl model list`, SQL, or existing `sibyl doctor …` probe result, quoted. Never a doc, never a memory.
- **Historical** state: immutable logs (`docs/SESSION_LOG.md`, `WORKLOG.md`, PG append-only tables, git).
- **Derived** views: generated files (`docs/MODULE_MAP.md`, the Stats anchors below) stamped with generator + SHA. A generated artifact is a view, never a new authority.

## Provenance or flag — no third state

Every assertion of the form *"X is merged / closed / enabled / = N / verified"* either quotes the tool output it rests on **in the same message** or carries the tag `[UNVERIFIED]`. Eight of twelve wrong claims in the 2026-09-08 forensic had the correcting fact already on screen; the model re-derived from a cheaper proxy. A panel majority is a prior, not a source. Measured record: `.claude/handoff/2026-09-09/transcript_forensics_12_claims.md`.

## Enforced orderings and fail-closed gates (contracts, not inheritance)

- `RiskManager.check_signal()` runs a FIXED 6-layer ladder — KillSwitch → PositionLimits → LiquidityGate → FeatureHealth → CVaRGate → DriftGate (optional VPIN + futures Margin sub-layers between PositionLimits and Liquidity). Reordering or skipping is a bug; the OCaml twin makes it a compile error (`gated.ml`).
- `PredictionQualityGate.check()` is the pre-signal chokepoint (data freshness, feature completeness, dead zone, expert health) and runs BEFORE the ladder.
- **Deep hedger (ADR-012): no production weights ship until its fail-closed deploy gate passes** (`trading/hedging/hedger_gate`); `SIBYL_DEEP_HEDGER_BYPASS_GATE=1` is for offline experiments only.

## Prices and units

All money in **cents** (1-99 = implied probability). No floats for money.
**Risk `*_pct` fields are FRACTIONS** (`0.03`, not `3.0`) — both Python and OCaml multiply raw. Guarded by `scripts/check_risk_pct_units.py` (an allowlist, not a name pattern), in `just pre-push` + CI.

## Kalshi correlated-bet trap

Binary contests list TWO contracts; `NO on A` ≡ `YES on B`. Never recommend both. Dedupe by `event_ticker`, keep the highest-edge side. Crypto/weather scalar brackets are a mutually-exclusive partition: one exposure unit, not i.i.d. Kelly. New order paths build a `BinaryPortfolio` (`exchanges/kalshi/dedup.py`) — it makes the double bet unrepresentable. Scanners deliberately emit both sides. Rule file: `.claude/rules/kalshi-betting.md`; dedup architecture: `docs/OPERATING_CONTEXT.md`.

## Equities model policy (the part that must not be simplified)

v7 is frozen production. **Challengers are compared against the GATE BAR 0.0563 / IR 1.88**, never against v7's reported 0.0474 / 1.331 — the gate is deliberately harder than the incumbent. Every equities metric computed before 2026-08-04 is invalidated (ADR-028). The registry's `shadow_production` row is a VOID label (artifact lost). v8 levers stay default-False pending retest, not as a conclusion. **Do not evaluate the legacy 0.08 rolling-IC revisit trigger on the ADR-028 basis** — 0.0474 sits below it, so it would call normal performance decay; restatement is an ADR-028 follow-up. Detail: `docs/OPERATING_CONTEXT.md` §Equities.

## Tests

```bash
uv run pytest tests/ -q                          # unit (integration deselected by addopts)
uv run pytest tests/ -o "addopts=" -q            # all (needs the dev DB)
uv run pytest -m integration -v                  # integration only
uv run pytest tests/unit/risk/ -o "addopts=" -q  # one subsystem
```

## Git, sessions, pushing

- **One git worktree per session; the primary checkout is git-read-only** (PreToolUse guard). Helpers: `sibyl <tag>` alias, `scripts/new-claude-session.sh <tag>`, `scripts/end-claude-session.sh <tag> [--pr]`. Use `git -C <literal-worktree-path> …`. Escape vars are per-command, never exported. Detail: `docs/parallel-sessions.md`.
- Simple commit messages; **no AI attribution headers**. Multi-line or backtick bodies go through a file (`-F` / `--body-file`) — inline backticks become command substitution.
- Run `gh pr create` from inside the worktree (or `--head`). After every push, verify with `gh api repos/<owner>/<repo>/git/ref/heads/<branch>` — a push piped into `tail` has masked a hung push.
- `just pre-push` before every push (local CI mirror, ~2 min). The `pre-push` git hook runs the fast ruff subset; CI runs everything. Known Mac false-positive: `test_rsi_a9_c4.py` patches Linux-only `os.sched_getaffinity`.
- Panel-review every PR against the head SHA that will merge; persist raw legs to a file before adjudicating; the panel inherits the prompt's premise, so hand it the oracle output, not your reading of it.

## Deploy gotchas (non-obvious, fleet-wide)

- gmk pulls with plain `git pull`; persistent daemons import `sibyl` once — a bare pull leaves them on stale code. The post-merge hook runs `scripts/restart_stale_daemons.sh`; `deploy-local.sh` when `uv.lock` changed. **Assert HEAD == expected SHA before any `cp`/restart.**
- User-scope units: `scripts/sync_user_units.sh`; system-scope: `sudo cp` + `daemon-reload`. `systemctl show -p ExecStart` is what runs — `systemctl cat` is not. Config-file twins exist (`paper-mlb.toml` vs `paper_mlb.toml`); only ExecStart says which is live.
- gmk PG is the docker container `sibyl-db-1`, not host postgres. Registry backend is `pg` (ADR-011); `models/registry.json` is gitignored and regenerated — `sibyl model list` is the read.

## Dependencies — the two facts `pyproject.toml` will not tell you

torch comes from the `pytorch-rocm` index on linux; **several DL modules still carry a private `_get_device()`** beside `learning/device.py` (`rg -l 'def _get_device' src/sibyl/` lists them), so a device-policy change is one edit per hit plus `device.py`. **XGBoost GPU silently falls back to CPU on AMD/ROCm.**

## Stats (GENERATED anchors — `just stats-fix`, never hand-edit)

- `deploy/`: 498 systemd units (237 system + 261 user), post-receive hook, 3 bootstraps. See `deploy/README.md`.

- ~1335 Python src + 85 R (r_strategies/, 37 discoverable + 3 retired + shared helper) + 7 SQL + 6 Stan + 249 OCaml + 498 deploy units, ~463K LOC src, 65 alembic migrations

## Documentation sync

Keep current when code changes: `CLAUDE.md` itself (pointers + rules only), `docs/MODULE_MAP.md` (generated once its generator lands), `docs/superpowers/plans/` (the LIVE implementation plans — Serena's `plans/` is the archived legacy), `docs/OPERATING_CONTEXT.md`, `docs/KEY_CLASSES.md`, `docs/SESSION_LOG.md`, `WORKLOG.md` + `TODOS.md`, `MEMORY.md` (auto-memory index; offload cold detail, never `@import`), Serena core memories, `README.md`, `models/README.md` (against `sibyl model list`), `research/README.md`, `.serena/project.yml`, the threshold-based directory READMEs. The full list with per-target rules: `docs/OPERATING_CONTEXT.md` §Documentation Sync. Stats anchors and `r_strategies/README.md` roster tables are generated. A `Stop` hook reminds you; `/sync` audits.

## Memory discipline

The auto-memory directory holds one lesson per file; a lesson that already exists gets a section, not a sibling (a PreToolUse write-gate enforces signature dedup). After a compaction, `MEMORY.md` is re-injected by hook — the harness's "file state is current" after an Edit is FALSE for a file whose Read was evicted; Read before Edit.
