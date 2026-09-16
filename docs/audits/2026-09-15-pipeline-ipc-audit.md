# IPC, settlement, and measurement wiring audit — 2026-09-15

## Scope and evidence

Audited `origin/main` at `4213fe4cde18738060cc66292bddfc8ff9658751` in the isolated
`codex/pipeline-ipc-audit-2026-09-15` worktree. This report covers Python/OCaml file
IPC, synchronous R/DX RPC, settlement delivery, alpha-ledger identity, scoreboard
consumers, and the event edges into research. Core factory/architect behavior and
domain model correctness are separate audit workstreams. Line references below
refer to this branch after its fixes; search the named symbol if adjacent edits
move a line.

Evidence is source tracing, failing regressions followed by passing tests, real
local subprocess/pipe tests, the actual locally built OCaml IPC suite, and local
R/OCaml kernel smoke tests. Database tests use injected fake databases. No gmk
service, live broker, production database, or running fleet state was inspected
or changed. A systemd unit in the repository establishes intended deployment,
not evidence that a daemon is enabled or fresh. Serena tools were unavailable in
this session; scoped source and reference searches were used.

The four bounded fixes below repair connected behavior without activating dormant
consumers or changing risk-reset policy. Pricing-model mathematics from draft
PRs #2209–#2212 are outside this change.

## Producer → payload → consumer matrix

| Path | Concrete production/serialization/consumption evidence | Status and boundary |
|---|---|---|
| Traded settlement → learning | `execution/live_trader.py:4826` publishes `SettlementEvent`; `learning/settlement_bus.py:51` defines identity, side, outcome, costs and trace fields; `cli/factory.py:99` subscribes tracker, `:114` ledger, `:135` scoreboard, `:284` drift and `:310` anomaly handler. | Connected local path. Subscribers run in registration order; ledger precedes scoreboard. A subscriber exception is isolated, but fail-soft subscribers can swallow their own failures. |
| Signal/shadow prediction → measured settlement | `LiveTrader._record_alpha_prediction` calls ledger recording; `execution/shadow_forecaster.py:388` and `:594` record the shadow's explicit model identity. LiveTrader's signal sweep (`:5074`) and crypto sweep (`:5324`) backfill ledger rows first, then publish measurement events (`:5094`, `:5353`) per model/version. | Connected, separate measurement channel. `cli/factory.py:140` subscribes scoreboard to it. `AlphaEventLedger.on_settlement` (`learning/alpha_event_ledger.py:915`) deliberately excludes crypto paper-book settlement; its dedicated sweep is the forecast settler. |
| Local settlement → PG event → remote process | `learning/pg_event_bus.py:251` delivers locally then persists; `:802` serializes and `:874` deserializes optional identity, side-known, quantity, cost, trace, bracket and realized-value fields. Migration `003_registries_and_state.py:295` defines insert notification. `_on_notify` (`:653`) fetches the persisted row and dispatches. | Publishing is wired. Receiving is only started by `monitoring/ops_dashboard.py:2608`; `LiveTrader.start/stop` (`:1760/:1791`) never start/stop the wrapper. Measurement is explicitly local-only (`pg_event_bus.py:241`). Do not infer a bidirectional trader bus from imports. |
| Ledger → model quality series | `learning/alpha_event_ledger.py:793` records a prediction with minted ID and model/version; `_mark_settled` (`:1041`) updates an existing row. `monitoring/scoreboard.py:2067` dispatches scoring; binary, crypto RPS and weather CRPS handlers query identity-specific ledger rows and upsert `model_performance_series`, then append the domain sidecar. | Connected. Factory uses deferred scoring (`cli/factory.py:129`); full model/version event dedup is fixed here. Money-only or identity-free events cannot manufacture provenance. |
| Settlement → ADWIN → risk/research | `learning/drift_detector.py:51` consumes the bus; factory `:3297–3302` gives the same detector to `risk/drift_gate.py`. Gate `:89` scales risk and `:138` enqueues a `RETRAIN` ticket. | Connected and regression-tested through serialization → bus → actual detector → gate. Side normalization fixed here prevents a YES-to-NO mix shift from halving size and requesting a spurious retrain. |
| Settlement/anomaly → research ticket | `learning/anomaly_to_ticket.py:149` converts settlement to payload; `:158` routes it through `anomaly_router`; `:195` attempts enqueue; `:393` calls `ResearchQueue.enqueue`. Successful enqueue then records daily dedup/rate state (`:196`). | Connected local path. Queue-write failures are logged and return normally; bus retries do not see them. PG and JSON dedup are best-effort check-then-write, not a transaction with queue insertion. Global `set_pg_event_bus` (`pg_event_bus.py:949`) has no production caller, so singleton anomaly mirroring is dormant. |
| Trade log → validator outcomes | `learning/settlement_outcome_projector.py:243` reads active/rotated JSONL, builds rows at `:155`, appends outcomes, and persists a per-contract checkpoint. `scripts/settle_binary_outcomes.py:73` invokes it; `sibyl-settle-outcomes@.service` schedules the script. | Separate connected replay path. The projector can fall back to a production model ID (`:145`) and does not carry full version identity; legacy rows are weaker evidence than ledger-backed model/version comparisons. Append-before-checkpoint is not exactly-once across a crash. |
| Aged forecast → reconciliation | `learning/settlement_reconciler.py:493` constructs `SettlementReconciler`; `scripts/run_settlement_reconciler.py:43` calls it; repository user service executes `--execute`. | Connected backstop: cache → bounded authoritative API attempt → quarantine only checked missing contracts. No guessed price-derived outcome. It backfills the ledger; it is not a durable replay log for every downstream subscriber. |
| Scanner edge → DX strategy | `scripts/edge_scanner_service.py:402` calls `DXBridge.write_edges`, then heartbeat. OCaml `trading/edge_harvester.ml:93` reads the typed queue in `on_tick`, checks `generated_at_epoch` freshness (`:102`), minimum edge and positions. | Concrete file IPC producer and consumer. Local bridge/contract tests establish encoding behavior, not service liveness. |
| ML signal/regime → DX | `DXBridge.write_signals` (`ipc/bridge.py:270`) has no production caller. OCaml `Signal_consumer.consume` is invoked by `trading/trader.ml:687`. Crypto `_predict_ml` can call `write_regime`, but requires `model._dx_bridge`; factory only assigns `trader._dx_bridge` (`cli/factory.py:2979`). | Consumer exists, normal ML producer edge is unconnected at base HEAD. `domains/equities/options_signals.py:263` has another signals writer with a different shape, but no runtime call site was found. The core workstream documents this gap; no activation is planned in this audit. |
| Options request/Intent-Ack → execution | Python `OptionsOrderProxy` polls `order_request.json` (`execution/options_proxy.py:184`), executes, writes response and clears the request. No corresponding OCaml writer was found in `ocaml/lib` or `ocaml/bin`; matches are schema declarations and comments. New `OptionExecutionEngine` and OCaml `Bridge.write_option_intent/read_option_ack` (`:187/:193`) have definitions/tests only. | Consumer/protocol implementation is not an established live producer→consumer route. Do not claim the new Intent-Ack protections cover fleet orders. |
| Canonical book → option risk ports | `ipc/book_state.py` implements one-writer atomic/monotonic book state; `scripts/seed_book.py:42` is the concrete `BookWriter` invocation. `execution/option_intent_ports.py` can read it. | Synthetic seed/scaffold. No live broker-sync `BookWriter` or runtime Intent-Ack engine construction found. |
| Python request → R/DX reply | `ipc/r_bridge.py:143` and `ocaml/kernel.py:311` serialize `{id,method,params}` under a request lock. R `_shared/r_worker.R:239` and OCaml `bin/main.ml` serve dispatch echo ID in result/error. `ipc/json_rpc.py:12` reads the response. Actual R callers include EVT (`risk/tail_risk.py`), stress copula, volatility tracker and stat-arb. | Connected stdio RPC; DX also supports configured Unix socket with private-process fallback. Reply correlation and whole-response deadlines fixed here. Existing runtime fallback semantics remain. |

## Confirmed fixes and reproduced failure modes

### 1. Restart cleanup could erase a risk halt

Both `DXBridge` construction and OCaml `Bridge.create` run stale-file cleanup.
Previously an owned JSON file older than 300 seconds was eligible, including
`halt.json`. A Python restart deleted a Python-owned risk halt; an OCaml restart
deleted a DX-owned halt before the trader could read it.

`src/sibyl/ipc/bridge.py` and `ocaml/lib/ipc/bridge.ml` now exempt `halt.json` from
age-based cleanup. The real filesystem regressions age both a halt and an ordinary
owned message, restart the bridge, verify only the ordinary message is removed,
and verify explicit halt clearing still works. Python initially failed with
`read_halt() is None`; OCaml initially failed with “restart cleared the risk halt.”

This is distinct from the checkpoint restore/reset policy in `ocaml/bin/main.ml`.
Open PR #2199 (`claude/dxlatch-2026-09-12`, startup pre-flight latch issue) is adjacent
work and must be reviewed for overlap before merging either change. This patch
does not change restore or explicit-clear behavior.

### 2. Side-relative probability contaminated three active consumers

`SettlementEvent.predicted_prob` is confidence in the chosen side, while `outcome`
is the YES outcome. A correct NO trade with confidence 0.9 and outcome false must
contribute error 0.1. `CalibrationDriftDetector`, `CalibrationDriftAutoRefit`, and
`LessonsSettlementWriteback` instead contributed 0.9.

All three now use the existing `SettlementEvent.prob_yes` normalization. Unknown
side is skipped for drift/refit and recorded with `prediction_error=None` in a
money lesson. The wire field remains side-relative.

Regressions first failed for a calibrated NO-only sample, unknown-side events,
and a switch from 100 correct YES predictions to 100 equally correct NO
predictions. Real ADWIN reported drift at event 128 before the fix. The full
serialization/bus/gate regression initially returned scale 0.5, and now returns
1.0 without a RETRAIN ticket.

Consumer sweep also found raw probability use in dormant/experimental
`monitoring/model_performance.py` and unconstructed `learning/trade_reviewer.py`;
these were not activated or silently redefined. The economics Bayesian subscriber
was referred to the economics audit owner. Equities streaming residual semantics
use a separate return-oriented contract and were not changed blindly.

### 3. RPC could block past timeout or accept another request's reply

Both clients selected a readable descriptor and then called blocking `readline`.
A worker sending only `{` could hold the request beyond its timeout. R activation
chatter also moved later reads outside the deadline. Neither client validated the
reply ID. Controlled subprocesses reproduced a 0.05-second request completing
after approximately 0.27 seconds and accepting `request_id + 100`.

New shared `ipc/json_rpc.py` uses a single monotonic deadline for all response
bytes and permitted R banner lines, reads currently available descriptor bytes,
requires a JSON object and exact integer request ID, and raises a transport
failure otherwise. Clients tear down the unusable process/connection before
retrying. R now reaps killed workers, matching DX behavior. Matched handler
errors retain the healthy worker.

Regressions use real pipes and subprocesses: partial line, R chatter stall,
mismatched ID, valid banner plus reply in one read, worker replacement after
timeout/mismatch, and preservation on handler error. Timeout is per response
attempt; configured retries and process startup are not a single end-to-end
request deadline. Write-side backpressure remains outside the read deadline.

### 4. Deduplication suppressed valid measurement work

`ScoreboardSubscriber._scored_events` used only the event ticker. Once the
incumbent's crypto partition or weather ladder was scored, the same event for a
shadow model or another version was silently skipped despite identity-specific
ledger rows and series. It now keys on `(domain, model_id, model_version, event_id)`.
The two regressions populate three identities for one event and require three
independent series; each previously persisted only the first identity.

Separately, ledger and scoreboard settlement `_seen` sets were updated before
database availability or successful persistence. A transient database failure
then made the same event ineligible for retry in the process. They now mark the
event seen only after successful work. Regressions cover both unavailable DB and
write exceptions, recovery, replay success, and a subsequent true duplicate.
These fixes preserve retry eligibility; they do not invent a durable retry driver
for fail-soft subscribers or deferred worker failures.

## Open risks and activation requirements

1. **PG receiving needs a scoped lifecycle/replay design.** The trader does not
   start the wrapper. Simply enabling it would replay a global 24-hour stream,
   capped at 200 events (`pg_event_bus.py:525–578`), into learning subscribers
   that are not uniformly idempotent or model/domain scoped. `PerModelTracker`
   deduplicates, but calibration, drift and correlation counters do not all do so.
   Listener startup precedes replay, creating an overlap race. Establish an
   allowed event scope, durable event identity/cursor, and subscriber idempotency
   before activating remote delivery on each trader.
2. **PG recovery does not recover all delivery edges.** Initial constructor
   connection failure does not schedule reconnect, and `_persist_event` returns
   early while unavailable. Reconnect after a later publish failure reconnects
   the publisher only; `_PgListener.run` keeps polling a broken reader and there
   is no reconnect cursor to recover its gap. PG outages can lose persisted
   events while local delivery succeeds. No outbox is implemented.
3. **Local retry persistence is not startup replay.** `SettlementBus` persists
   failed subscriber records, but no production caller invokes `replay_events`
   (`settlement_bus.py:571`). That API returns events without the failed-subscriber
   identity, clears the stored file, and would need careful targeted redelivery.
   The first new publish can overwrite old persisted failures. Retry callbacks
   also run under the bus's nonreentrant lock (`:284/:429`); a callback reentering
   bus statistics/publish can deadlock. No active callback triggering that case
   was established here, so this is a source-level hazard, not a live incident.
4. **Deferred measurement can still be lost.** The scoreboard queue is bounded
   (10,000), drops with logging on overflow, and is not crash durable. A failed
   computation is fail-soft. Natural-key upserts make recomputation safe, but
   backfilled ledger rows still need a later trigger or explicit rescore. Fallback
   settlement dedup without `prediction_id` also lacks model/version in its key;
   current forecast sweeps carry the ledger prediction ID. Activation of legacy
   producers must either supply that ID or strengthen the fallback contract.
5. **Risk halt restore behavior remains separate.** `ocaml/bin/main.ml:1122–1133`
   resets restored killed state and clears the halt on paper startup without
   checking that the reason is graceful shutdown. `trading/trader.ml:442` ignores
   halt read errors. Neither is changed by exempting halt files from stale cleanup.
   Coordinate with #2199 rather than adopting an unreviewed risk-reset policy.
6. **File atomicity is not queue or multiwriter safety.** Python uses unique
   temporary files; OCaml uses a fixed `.tmp` path. Both share filenames and
   heartbeat is read-modify-write without a cross-process lock. Multiple same-side
   writers can overwrite/coalesce updates. The signal consumer's timestamp gate
   is process-local, has no absolute startup TTL, and matches underlying rather
   than full instrument (`ocaml/lib/trading/signal_consumer.ml:36/:66`). These
   invariants must be addressed before connecting additional signal writers.
7. **Dormant option safeguards require execution integration.** Intent-Ack
   terminal dedup checks then executes then records; a crash/concurrent submission
   gap remains without an atomic claim or broker idempotency. Canonical book
   freshness cannot represent broker truth until a real writer is connected.
   Existing schema compatibility checks are warnings, not an execution gate.
8. **Research enqueue is not a guaranteed delivery acknowledgment.** Subscriber
   handlers log queue failures and return; the bus cannot retry a swallowed
   failure. `DriftGate` marks an episode alerted even if queue access/enqueue
   fails (`risk/drift_gate.py:89–90`). PG dedup's separate check and record permit
   races across processes. These need a delivery policy/outbox design, not an
   incidental reconnect switch.

## Verification

All new defect regressions were observed failing before their production fixes.
The targeted post-fix suite covers file IPC, contract round-trips, RPC transport,
local/PG bus semantics, ledger, projector, drift/gate, auto-refit, lessons, and
binary/crypto/weather/deferred scoreboard behavior. No production deployment or
live financial result is claimed.

| Check | Result |
|---|---|
| Combined Python suite below | **411 passed, 7 skipped**, 221.82 seconds |
| Actual OCaml `test_ipc_bridge.exe` | **39 passed** |
| RPC subprocess + R bridge + actual DX stdio/socket suite | **34 passed, 3 skipped**, 14.98 seconds |
| Ruff lint + format over all 20 changed/new Python files | **Passed** |
| `git diff --check` | **Passed** |
| Generated stats and module map (`sync_stats.py`, `gen_module_map.py`) | **Refreshed and checks passed**; module map includes staged `ipc/json_rpc.py` |
| Documentation coverage (`audit_docs_coverage.py --check`) | **Existing baseline failure:** only `domains/nfl/season_week.py` is undocumented; unrelated to this branch |

From this worktree (the existing main-checkout virtualenv supplies dependencies
only; `PYTHONPATH` selects this worktree's source):

```sh
PYTHONPATH=/private/tmp/sibyl-pipeline-ipc-20260915/src \
  /Users/dro/rice/sibyl/.venv/bin/python -m pytest \
  tests/unit/ipc/test_bridge.py \
  tests/unit/ipc/test_bridge_integration.py \
  tests/unit/ipc/test_book_state.py \
  tests/unit/ipc/test_option_intent.py \
  tests/unit/ipc/test_correlation_id_roundtrip.py \
  tests/unit/ipc/test_json_rpc_transport.py \
  tests/unit/ipc/test_r_bridge.py \
  tests/unit/learning/test_settlement_bus.py \
  tests/unit/learning/test_pg_event_bus.py \
  tests/unit/learning/test_alpha_event_ledger.py \
  tests/unit/learning/test_settlement_outcome_projector.py \
  tests/unit/learning/test_drift_detector.py \
  tests/unit/learning/test_lessons_settlement_writeback.py \
  tests/unit/monitoring/test_calibration_drift_alerting.py \
  tests/unit/monitoring/test_scoreboard.py \
  tests/unit/monitoring/test_scoreboard_deferred.py \
  tests/unit/monitoring/test_scoreboard_crypto_subscriber.py \
  tests/unit/monitoring/test_scoreboard_crps_subscriber.py \
  tests/unit/risk/test_drift_gate.py -o addopts='' -q

PYTHONPATH=/private/tmp/sibyl-pipeline-ipc-20260915/src \
  /Users/dro/rice/sibyl/.venv/bin/python -m pytest \
  tests/unit/ipc/test_json_rpc_transport.py \
  tests/unit/ipc/test_r_bridge.py \
  tests/unit/trading/hedging/test_dx_kernel.py -o addopts='' -q
```

From `ocaml/`:

```sh
DEVELOPER_DIR=/Library/Developer/CommandLineTools \
  LIBRARY_PATH=/opt/homebrew/opt/openssl@3/lib:/opt/homebrew/opt/libffi/lib \
  dune build bin/main.exe
DEVELOPER_DIR=/Library/Developer/CommandLineTools \
  LIBRARY_PATH=/opt/homebrew/opt/openssl@3/lib:/opt/homebrew/opt/libffi/lib \
  dune exec test/test_ipc_bridge.exe
```

`DEVELOPER_DIR` avoids the machine's unaccepted full-Xcode license; `LIBRARY_PATH`
resolves stale local opam Cellar library paths. The real DX Unix-socket tests first
failed because the sandbox denied `bind` with `EPERM`; the identical suite then
passed with approved sandbox escalation. This was a local test-environment
restriction, not a production transport failure. Two new tests are parametrized
over R/DX but skip the DX branch because only R permits activation banners.
