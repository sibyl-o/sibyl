# Serving identity and restart receipt follow-up

Base: brain draft #2229, commit `4aa10c33097bec9b9392f081f18e49b8cadecffe`.
Scope: code and local tests only; no production actions or promotion-policy change.

## Reproduced failures

1. `ModelLoader._resolve_dir` silently selected `crypto/xgb` or `xgb` when
   `crypto_v99/xgb` was missing. The returned handle copied the requested `v99`,
   and the real server/client `list_models` response called it loaded.
2. Manifest domain, name and version were ignored. An artifact from another
   identity could replace the current loaded handle without any rejection.
3. Unversioned loads returned an empty version even when a manifest identified
   the artifact. No resolved artifact directory was available to distinguish a
   loaded object from a symlink target or mutable disk artifact that changed later.
4. `systemctl try-restart` returning zero appended to `restarted`, including the
   documented stopped-unit no-op. This was request acceptance, not evidence of a
   restarted process or of a promoted model being served.

## Bounded design and implementation

- Explicit versions only resolve their versioned directory. Missing versions
  fail; unversioned requests retain the existing unversioned search order.
- Resolve the directory before framework loading. Validate a present manifest's
  domain/name and nonempty version, including equality with an explicit request.
  Capture its version and resolved path in the successfully loaded handle.
- Without a manifest, preserve local loading but report an unknown empty version.
  Neither a request nor a directory name establishes artifact version identity.
- Server/client model-list responses read the loaded handle. Disk replacement,
  symlink retargeting and failed reloads do not relabel the old in-memory model.
- Restart receipts separately list `accepted_requests`. Keep the compatibility
  `restarted` field empty and report `serving_confirmed=False`, including the
  fail-soft exception boundary. No new host actions or restart probes are added.

## Verification

Baseline: **46 passed**. The new regressions produced **12 expected failures**
before implementation. Focused serving and restart suites: **58 passed**.

```sh
PYTHONPATH=src /Users/dro/rice/sibyl/.venv/bin/python -m pytest \
 tests/unit/serving tests/unit/autopilot/test_serving_restart.py \
 -q -o addopts= --disable-socket --allow-unix-socket
```

Tests exercise real filesystem artifacts/manifests, loader resolution, handle
replacement, server responses and the in-process client. Only framework
deserialization and host-command ports are replaced; no training or service
operations run. Cases cover both fallback paths, absent manifests, mismatched
domain/name/version, failed reloads, and disk/symlink replacement.

Full `just pre-push` passed against the base above: **650 package tests**, mypy
on all three changed source files, repository/config/documentation checks,
**90 session-guard checks**, and OCaml build/tests. The first run reached OCaml
but the sandbox denied the existing `sd_notify` test's local Unix socket bind
(`EPERM`); the identical gate passed with local socket access. No source
workaround, check bypass, deployment, or production operation was used.

## Remaining limits

The gRPC serving path remains a deferred scaffold; no network RPC or serving
daemon is activated. Path/version evidence is local manifest-backed provenance,
not a hash of the loaded model bytes or protection against concurrent artifact
rewrites. Production paper daemons still have no authoritative model-identity
probe. Supervisor `serving_confirmed` therefore remains false; registry state,
request acceptance and process liveness never establish loaded-model confirmation.
