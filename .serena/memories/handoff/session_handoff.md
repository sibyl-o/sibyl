# Session handoff — 2026-08-21→23 (worktree pure-enchanting-pnueli, the A7 arc + re-adjudication №1)

## Arc summary (three days)

**A6 criteria lane closed TERMINAL → A7 instrument-lane amendment designed, signed, FULLY implemented, and pre-freeze re-adjudicated — 20 PRs merged (#1935, #1940–#1957, #1963 sync, #1967), panel rounds 9–27, every round adjudicated vs source both directions.** Main at `75d56b16` (+ #1968 docs close-out pending merge).

1. **A6 TERMINAL** (08-21): 0 collection passes/3,840 (~88% dups). Sealed corpus `1786bbce…` at gmk:data/research/rsi_run4/attempt2/.
2. **A7 amendment** (`docs/preregistration/DRAFT-2026-08-21-instrument-lane-amendment-a7.md`, IN FORCE): S = min over 11 legs of mean signed log-score delta (bits/event); PASS = S > bar_M (f-referenced (1−α)-quantile, α_pass=0.10); 5-token channel; three streams f/a_own/a_null; per-block worlds; deploy-lane gate untouched. Operator signed 08-21 12:12 EDT.
3. **Implementation**: eleven `a7_*.py` modules + 3 scripts (`rsi_a7_collect.py` driver with 27-file freeze tables 15+12 incl. claude_cli.py, CI freeze-ratchet `TestDriverFreezeTables`; `rsi_derive_criteria_a7.py`; `rsi_a7_prelaunch_artifacts.py --workers N`). ~180 A7 tests, 362 package tests green.
4. **Re-adjudication №1** (08-23, operator "yes go" 13:39 EDT, #1967): the §2.1 gate fired on the first 23 h production sweep (`ridge_regime`: τ=1.0 binding ~98% + no robust 0.0 witness) and was adjudicated a RULES defect — Ruling 1: over-binding cap scoped by `overbinding_exempt_legs=("1.0",)` (raw incumbent binds structurally under gate-null worlds; share still published); Ruling 2: decision anchors = bucket edges (−0.10, −0.01) single-sourced from A7_CONSTANTS, 0.0 demoted to published diagnostic (it was the round-21 over-correction: E[S]<0 strictly under the null). Sweep parallelized (serial==parallel frozen-dataclass equality pinned). Amendment doc gained the "PRE-FREEZE RE-ADJUDICATION №1" section. **Golden check (Kimi round 26): new rules applied to the OLD artifact's raw measurements → `satisfiable` — the re-run is expected to confirm, freeze waits on that confirmation.**

## RESOLVED before close (17:15–17:40 EDT — the re-run landed while wrapping)

- Re-run completed ~3 h at 12 workers: **sweep `satisfiable`, bundle `ok: True`, pre-launch gates GREEN.**
- **True golden equality VERIFIED** (`golden_equality.py`): every raw measurement identical to the 23 h serial artifact (`9956f4b4…`) — all per-leg stats, witness shares, S max/UB/slack, quantiles; only rule-derived fields moved (verdict, blocked, over-binding, bar family). Bundle's five gate artifacts byte-identical; only the emitting script's provenance hash changed (`--workers`).
- **§5.3 FREEZE RECORD generated and merged** into `docs/preregistration/DRAFT-2026-08-21-instrument-lane-amendment-a7.md` (machine-derived: 27 table hashes re-verified, artifact shas + verdicts, golden-equality attestation, launch command). gmk pulled.
- All tooling + BOTH artifact generations preserved at `/Users/dro/rice/sibyl/.claude/handoff/2026-08-23/` (gen_freeze_record.py, golden_check.py, golden_equality.py, sweep_artifact_{23h,rerun}.json, prelaunch_bundle_{23h,rerun}.json).

## NEXT SESSION — ONE step, and it is the OPERATOR'S

**LAUNCH = OPERATOR CHECKPOINT. Zero calibration calls until dro signs.** The command is in the freeze record (systemd-run --user --unit=sibyl-a7-collect + EnvironmentFile=/etc/sibyl/env + SIBYL_CLAUDE_CLI_BIN=/home/sibyl/.local/bin/claude + PATH — the 08-20 lesson). Collection: 1,920 calls/round ≈ 3.6 h, min 3 / cap 6 rounds → seal → BarCertificate → run-4 pre-registration. After seal: relax the CI freeze ratchet at amendment closeout.

## Standing cautions

- **CI freeze ratchet:** ANY edit to the 27 frozen files (incl. `claude_cli.py`!) reddens `TestDriverFreezeTables` until tables + freeze record are deliberately re-issued. Relax at amendment closeout. Current a7_sweep.py hash in the driver: `78410e3b…` (post-#1967).
- `SUPERSESSION_RULING_REF` is BLANK in the driver — derivation-surface drift across launches refuses until an amendment ruling is recorded.
- Carried non-A7: producer five-green-sessions arc (task #10; streak 3 at 08-20, Mon 08-24 earliest); Wave-3b §9 amendment #2 files Mon 08-24 (task #12); MIN_CREDIT_CENTS starvation operator call.
- Session hygiene done at close: 22 merged local branches deleted (rsi/a7-* ×17, rsi/c1-* ×5, chore/sync-2026-08-22); remotes were already auto-pruned. Stale NON-session worktrees remain (agent-* ×7 from 08-14..16 sessions + sibyl-agent-fleet from 08-23) — not touched, flagged to operator.
- Panel ops: dump RAW legs to scratchpad BEFORE adjudicating (rounds 20–27 all persisted); `gh run watch <id> --exit-status`, never `pr checks --watch`; token-URL pushes don't update origin-tracking refs.
