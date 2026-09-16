# Brain control correctness implementation plan

> Execute with systematic debugging and test-driven development; independently
> review the finished diff before publication.

**Goal:** Repair the remaining supervisory measurement and control contracts.
**Architecture:** Keep domain controls separate from risk halts; share writer and
consumer types, preserve timestamp evidence, and report requested/applied state.
**Tech stack:** Python, atomic JSON files, pytest, existing registry and systemd ports.
**Spec:** `docs/superpowers/specs/2026-09-16-brain-control-correctness.md`.

## Tasks

- [x] In `tests/unit/architect/test_cross_domain_contract.py`, reproduce false
  correlation from disjoint calendars and false regime alignment from healthy
  kill switches. In `architect/cross_domain.py`, preserve timestamps and compute
  paired interval returns. Update old tests to the explicit missing-evidence contract.
- [x] In `tests/unit/architect/test_actions.py`, reproduce ignored confirmation,
  dry-run acceptance of unknown actions, and false success after handler errors.
  Repair `architect/actions.py`; use `supervisor/state.py::locked_state` for refits.
- [x] Add `supervisor/domain_control.py` with validated domain requests, atomic
  writes and per-process acknowledgments. Test writer/read/restart behavior using
  temporary directories, then connect Architect and watcher producers to
  LiveTrader and TradeExecutor consumers. Cover cancel/requote/retry boundaries.
- [x] Reproduce supervisor promotion without the domain gate and ineffective
  SIGUSR1 reload. Route supported promotion through existing gates and preserve
  staging for domains lacking a valid promotion contract. Record restart request
  separately from registry changes; never claim loaded-model confirmation.
- [ ] Run focused and complete architect/supervisor/executor tests, lint, typing,
  docs generation and pre-push checks. Record remaining limitations in an audit
  report and create a reviewed draft PR without coauthors.
