# Brain control follow-up

Successor to draft #2214; no production operations or historical rewrites.

## Corrected contracts

- Cross-domain correlation now compares simple NAV returns over exactly matching
  start/end timestamps. Invalid/nonpositive NAV, duplicate timestamps, fewer
  than three paired returns and constant series produce unknown evidence.
  Different calendars no longer correlate by array position. The result is a
  diagnostic NAV-return correlation, not cash-flow-adjusted portfolio skill.
- Kill-switch agreement no longer pretends to be market-regime agreement.
  Market-regime alignment is null until a comparable input contract exists.
- New DuckDB history uses `cross_domain_nav_return_corr`; historical
  `cross_domain_corr` equity-level values are retained and excluded from current
  averages. No existing measurements are relabeled or rewritten.
- Architect confirmation-required actions are refused by the autonomous entry
  point. An LLM payload cannot approve itself. Unknown dry-run actions and
  missing adjustment inputs fail; rebalance refuses without its missing owned
  portfolio/return-history input. Retrain requests use `locked_state`.
- Architect and emergency watcher pause producers write domain-specific,
  revisioned requests. LiveTrader reads them before exchange submissions,
  including batch/individual retries and maker requotes, and cancels tracked
  resting orders at its next poll. A per-process acknowledgment distinguishes
  application from pending cancellation. Malformed control state blocks that
  domain. Resume never clears an independent risk kill switch.
- Default transport directory is `data/domain_controls`. Set the SAME absolute
  `SIBYL_SUPERVISOR_CONTROL_DIR` for producers and traders using different working
  directories. `LiveTraderConfig.supervisor_control_dir` permits explicit
  construction overrides. A request write is not fleet-wide confirmation;
  acknowledgments identify a PID, revision and observation time.
- Generic supervisor validation cannot directly replace production anymore.
  Sports candidates pass through `auto_promote_domain`, including its incumbent
  floor/window and serving-restart behavior. Other domains remain staged on this
  supervisor path. Equities v7 is never replaced by this generic accuracy test.
  A registry promotion is reported separately from restart outcome, with
  `serving_confirmed=False` until actual loaded-model evidence exists.
- Each training attempt writes to a unique artifact directory and each staged
  candidate gets a unique model identity, preventing later training from
  overwriting an earlier candidate or a promoted directory. SIGUSR1 is no longer
  used as a model-weight reload mechanism.

## Evidence and limits

New regressions first reproduced disjoint-calendar correlation 1.0, opposite
returns reported as +0.9685, healthy kill switches reported as perfect regime
agreement, ignored confirmation settings, accepted invalid actions, cross-domain
global pause writes, retry/requote bypasses, false cancellation acknowledgments,
and promotion of unsupported candidates. Real executor/filesystem/registry and
DuckDB paths are tested with exchange/system process ports isolated.

The DuckDB dependency was installed at its repository-pinned version 1.5.3 in a
temporary test directory; the project environment was not modified.

Remaining limits: no authoritative active-book inventory; acknowledgments do
not prove all fleet processes applied a request or discover untracked venue
orders. An already in-flight order can race a pause, so cancellation and normal
reconciliation remain necessary. Existing parameter adjustments still use the
legacy override/reload path. The optional four-level autonomy evaluator remains
unwired; the README now says so. Runtime/model identity confirmation and full
scoped durable PG delivery remain separate follow-ups. NAV series lack explicit
capital-flow/restart cohort metadata. No fresh model training or live economic
performance is claimed.

## Verification

Run from this worktree, selecting its source and the isolated DuckDB package:

```sh
PYTHONPATH="$PWD/src:/private/tmp/sibyl-audit-duckdb" \
 /Users/dro/rice/sibyl/.venv/bin/python -m pytest \
 tests/unit/architect tests/unit/supervisor \
 tests/unit/execution/test_supervisory_pause.py \
 tests/unit/execution/test_trade_executor.py \
 tests/unit/execution/test_live_trader.py \
 -q -o addopts= --disable-socket --allow-unix-socket
```

Focused validation: **657 passed, 3 pre-existing AsyncMock reconciliation warnings**.
Independent review disposition will be recorded in the draft description after review. The inherited NFL `season_week.py` documentation omission is corrected with
the same README inventory entry used by the sports successor.

Independent review found the CLI still expected the old deployed status. Three
new regressions reproduced dropped staging/promotion explanations; the CLI now
renders candidate identity, gate reason, restart outcome and explicit loaded
model confirmation. The initial full pre-push passed 2,635 package tests and all
repository checks after selecting the project Python (system Python 3.9 cannot
import datetime.UTC used by hook tests). No source workaround or bypass was used.
