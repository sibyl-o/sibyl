# Runtime receipt and active-book follow-up

Base: serving-identity draft `e6d16f76434bfdade0543cbe6dc77cbdb40363e9`.
Code/local-test change only. No deployed inventories, receipts, restarts, training,
orders or promotion are represented by these results.

## Reproductions and correction

- Real LiveTrader start wrote no book receipt; PID-only pause acknowledgments
  could not distinguish two books in one process, process reuse, or an absent
  required book. The first lifecycle regressions failed at the absent receipt.
- New inventory regressions covered missing declared books, legacy CLI daemons,
  reused PID/boot, stale/future/stopped/malformed receipts, duplicate ownership,
  partial cancellation, superseded revisions, absent declarations and unknown
  paper entrypoints. Each was exercised against a real temporary filesystem and
  Linux proc fixture; no deployed proof was synthesized.
- The reader requires a separately declared expected cohort, checks actual Linux
  process identity and command/cgroup inventory, and refuses incomplete proof.
  Per-book control observations are independently fresh and revision-bound.
- LiveTrader writes at start, on a 15-second task independent of trading cadence,
  and before shutdown can fail. Concurrent poll/task cancellation observations
  are serialized. The reader is consumed by SupervisorWatcher and Architect.
- NFL's actual DomainRegistry lazy-load path now loads a finite private artifact
  snapshot. Tests deserialize real zero-tree XGBoost artifacts and a real beta
  calibrator. Replacing source weights/calibration during loading leaves the
  loaded predictions, calibration and exact-byte hashes tied to the snapshot.
  Unknown files, unsupported classes, fallbacks, preload and failed optional
  inputs refuse complete artifact coverage. No fit/train calls are used.
- Factory captures the NFL requested model identity with the same registry read
  used for its path. Artifact confirmation additionally needs a declared expected
  content hash and every required active book to match. A registry label, current
  disk hash or accepted restart remains insufficient.

## Evidence

Focused command (project Python, isolated pinned DuckDB):

```sh
PYTHONPATH=src:/private/tmp/sibyl-audit-duckdb \
 /Users/dro/rice/sibyl/.venv/bin/python -m pytest \
 tests/unit/supervisor tests/unit/architect \
 tests/unit/domains/test_runtime_artifacts.py tests/unit/domains/test_registry.py \
 tests/unit/execution/test_live_trader.py tests/unit/execution/test_supervisory_pause.py \
 tests/unit/cli/test_factory.py tests/unit/cli/test_factory_model_dir.py \
 -q -o addopts= --disable-socket --allow-unix-socket
```

Initial focused run: **757 passed**, three inherited AsyncMock reconciliation
warnings. Subsequent malformed-model-declaration and unsupported-paper-cgroup
regressions each failed before correction; receipt suite now **20 passed**.
Full pre-push and independent review are recorded below after completion.

## Explicit limits / next adapter slice

The scope is one Linux host's declared `sibyl run` books. Other hosts are not
certified; unsupported relevant paper processes make this host's report
incomplete. No expected-books declaration is installed by this PR. The default
relative control path must be replaced by the same absolute environment setting
when producers/consumers use different working directories.

Inventory/confirmation is point-in-time and cannot fence a process started after
the census. It covers tracked cancellation, not untracked venue orders or an
already in-flight submission. Receipts are trusted local telemetry, not adversary
resistant attestation. Stale/missing telemetry yields unknown proof rather than
changing risk/trading behavior.

Complete artifact coverage initially applies to NFL only. MLB/NHL sibling
Bayesian inputs, crypto's expert trees and other domain-specific loaders need
dedicated adapters; they report incomplete evidence now. Existing ledger model
attribution still has a separate registry lookup and is not certified by this
runtime proof. Neither observed PnL nor economic performance is claimed.

## Effective configuration coverage

`config_sha256` identifies declared input only (`config_identity_scope` is
`declared_input`). Factory sidecars and later strategy/risk overrides can change
running behavior without changing that hash. `serving[domain].artifact_confirmed`
reports only complete inventory plus matching loaded artifact evidence. The
stronger `confirmed` and `configuration_confirmed` remain false with
`effective_configuration_unattested`, even when every artifact matches. Effective
strategy/risk configuration adapters and revision-bound override acknowledgments
remain required follow-up work; this slice does not certify those settings.

## Independent review correction (2026-09-17)

Review of `c1d11d7b2c60f270b8f2097a2e51e7f1f1277288` found P1: the
input digest was incorrectly described as effective configuration. A regression
using the real ConfigAdjuster and factory reproduces declared edge 5, running
edge 19, and unchanged input digest. Before correction the reader returned
`confirmed=True`; afterward it preserves artifact-only evidence and refuses the
stronger claim explicitly. Six targeted cases failed before correction; all
43 receipt/lifecycle/artifact tests pass afterward. The effective-settings and
override-acknowledgment gap remains **OPEN**, not closed by this narrowing.

Fresh `just pre-push` after the review correction exited **0** on 2026-09-17.
Evidence: `/private/tmp/sibyl-runtime-prepush-review-fix-20260917.log`.
Ruff and mypy (7 source files) passed; Python: **13,398 passed / 354 skipped**
parallel, **12 passed / 20 skipped** serial. Repository drift/config/doc gates
and the OCaml build/test leg passed. Test-generated untracked runtime files were
excluded from the commit. Parent owns final exact-commit re-review and draft PR.
