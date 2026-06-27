# Enforce-gate checklist

**Audience:** anyone adding or flipping on a risk gate / kill-switch / halt.

This is the standing discipline distilled from the 2026-06-27 gate-hardening batch
(#1078 feature-starvation, #1080-A data-quality halt, #1079 drift→retrain) and the
4-model expert-panel review. Sibyl is **99% paper**, and its #1 historical failure is a
**dormant book** (a strategy silently placing 0 orders) that **starves the retrain
flywheel**. A fail-closed gate that false-trips *is* that failure. So every new gate must
prove it can't dormant-book the soak before it's allowed to block.

## The rule

A gate may not hard-reject signals until it has passed an **observe soak** with a measured
near-zero false-positive rate. Until then it runs in **observe / shadow** mode.

## Checklist (all must hold before merge)

1. **Default OFF / opt-in.** The enforce flag defaults `False`, matching
   `enforce_vpin_gate` / `enforce_flash_crash` / `enforce_data_quality_halt` /
   `enforce_feature_starvation`. A new fail-closed gate defaulting `True` is an automatic
   block.
2. **Observe-first + a shadow counter.** While OFF, record a per-domain
   *would-have-blocked* metric (e.g. `FeatureStarvationCounter.record_would_block`,
   `active_halts()`) and surface it on the dashboard. This is how the operator measures the
   false-positive rate. The shadow path must be **fail-soft** — wrap it so a counter fault
   can never bubble up and fail the signal *closed*.
3. **Mandatory soak duration + sunset.** State an explicit observe window (weeks) and the
   flip criteria (e.g. "0 false-positive would-blocks over N weeks"). "Observe-first"
   without a deadline either never flips or flips under pressure.
4. **Per-domain (+ per-env) scoping.** Scope the gate to `signal.domain` (and a
   paper/live namespace). A single unscoped key that blocks every domain is the
   cross-domain-detonator anti-pattern (#1080's original bug). One domain's data fault must
   never halt another domain.
5. **TTL + auto-clear watchdog for any latching halt.** A file/DB halt must carry an
   `expires_at` so a missed clear-run can't hang the book indefinitely. The reader
   auto-expires it. Refresh-while-degraded gives latch-with-cooldown without re-trigger spam.
6. **Alert on set, not on every read.** Log/alert **once** when a halt is set (the writer's
   newly-vs-refresh return). The per-signal reader path logs at `DEBUG` only — never
   `WARNING` on the hot path (it floods logs).
7. **Never block the control plane.** A data/quality gate gates **signal approval only** —
   never `sibyl run` / `sibyl train` / settlement ingestion / queue consumers / diagnostics.
   Those are the *recovery* tools; blocking them disables your own fix path.
8. **Operator override.** Provide an env escape (`SIBYL_DATA_QUALITY_OVERRIDE`,
   `SIBYL_RISK_OVERRIDE`, `SIBYL_RETRAIN_CONSUMER`) so an operator can force-clear / bypass
   during an incident.
9. **Fail-soft + LOUD, never fail-closed-silent.** On a read/parse error, fail **open**
   (don't block) but log at `WARNING`/`ERROR` with `exc_info`. For a data-quality signal
   (not an account stop), failing closed is what produces the dormant book. Use **atomic
   writes** (`os.replace`) so a reader never trips on a partial file.
10. **Validated config, not `getattr`.** Add the enforce flag as a real typed field on the
    config dataclass — never `getattr(config, "enforce_x", False)` against a missing
    attribute (that was #1078's dead-gate bug; a config typo must fail loud at startup, not
    silently disable the gate).
11. **A test that exercises the REAL gate.** Not a mock of the thing that would fail. Cover:
    blocks-when-enforced, observe-records-but-doesn't-block, config-absent/default-OFF, the
    scoped-domain isolation, and the TTL/self-heal. (#1079's bug was a test that mocked the
    queue so the kind validation never ran — false-green.)

## Reference implementations

- Observe-first opt-in gate + shadow counter: `risk/risk_manager.py` feature-starvation gate
  + `monitoring/feature_starvation.py::record_would_block` (#1078).
- Scoped, TTL'd, control-plane-safe halt: `risk/data_quality_halt.py` + the
  `_check_kill_switch` reader (#1080-A).
- Default-OFF observe consumer + un-mocked test: `research/retrain_consumer.py` (#1079).

## See also

- `docs/adr/002-festina-operating-discipline.md` (PROMOTE asymmetry: paper→shadow autonomous,
  shadow→live gated).
- `reference_wiring_audit_guard.md` (the "built it, forgot to wire it" guard).
