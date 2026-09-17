# IPC heartbeat diagnostics plan

Base: `dddb59a2856aac858ce5a1864a1a283af6a879be` (#2272).

## Contract

Read-only diagnostics use the canonical DX timestamp parser and freshness rule:
finite positive TTL, timezone-aware timestamp, and `0 <= age < TTL`. They never
construct DXBridge (its constructor creates/chmods/cleans IPC files). A bounded
regular-file snapshot provides explicit per-role fresh/stale/future/invalid/missing
observations. These remain aggregate DX/Python role observations, not proof of a
particular required owner or book.

- Shell alert keeps its 240s threshold, cooldown and 0/42/1 exit contract.
- Runtime audit keeps missing-file off-host info and stale/invalid warning policy.
- Dashboard retains its 60s threshold and file/category API. It reports both role
  observations; an observed stale/invalid role cannot be hidden by fresh file mtime.
  A missing peer is displayed as missing, without inventing a both-peers-required
  policy. If neither peer is valid evidence, the present heartbeat is unhealthy.
- No trading/warning policy changes, heartbeat writers, deployment or live alerts.

## Work

- [x] Reproduce future/naive/config/malformed and stale-peer/fresh-mtime defects.
- [x] Add read-only helper and wire shell/runtime/dashboard diagnostics.
- [x] Prove parity against actual DXBridge on temporary paths; test actual shell
  with notification stub, both role orderings, timestamp boundaries and no writes.
- [x] Run focused hermetic regression/style/type checks, document evidence and
  limits, freeze for independent review. Parent performs composed full gate.

Freeze verification: 243 passed, 1 skipped; scoped mypy, Ruff/format, docs coverage and diff checks pass. Independent review and composed full gate remain pending.
