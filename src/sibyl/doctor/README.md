# `sibyl/doctor/` — read-only interrogation of the live system

Answers "what is actually true right now?" cheaply enough that you check instead of guess.

| File | Purpose |
|------|---------|
| `probe.py` | The contract: `Finding` (measured vs inferred), `Severity`, `SkipProbe`, `run_probes`. |
| `probes/units.py` | Systemd unit memory versus declared cap; flags uncapped daemons. |
| `probes/capacity.py` | Data files that outgrew what their consumer was designed for. |
| `probes/ledger.py` | `alpha_event_ledger` measurement integrity — side skew, placeholders, freshness. |
| `digest.py` | Renders a day's probe results for an operator (#1996). Guards against SILENCE, not just failure: `worst_severity` of NOTHING is `ERROR`, and a probe that did not report is NAMED as missing — an empty run must never render like a clean one. |
| `../../../scripts/doctor_digest.py` | Runs the digest on a timer and maps severity onto the house exit contract: OK/NOTE → 0, WARN/CRITICAL → 42 (detected), ERROR → 1 (broken). |
| `../cli/doctor_cli.py` | `sibyl doctor list` / `sibyl doctor run [--probe X] [--json]`. |

## Why this exists

Sibyl has extensive **generative** machinery and almost no **interrogative** machinery.
That asymmetry has a measurable cost. Root-causing the 2026-07-31 memory incident required
hand-building five throwaway instruments — a gdb-injected gc census, a tracemalloc trap, an
smaps reader, a ledger polarity recompute, a flake-rate harness. Each took ~20 minutes to
write; none survived the session. Most of the elapsed time went to plausible intuitions
that a 30-second check would have killed:

| intuition | true in general | true here |
|---|---|---|
| 13 GB Python process → numpy/pandas | usually | 2 arrays, 0.00 GB |
| append-only file → it is growing | usually | mtime 7 days stale |
| a cache staleness guard → it works | usually | broken by construction |

A system that cannot be asked questions cheaply cannot be learned from — by an operator or
by the flywheel. Each probe here is a question that previously required building a tool.

## The one design rule

`Finding.measured` is **required** and holds the RAW values with units in the key name
(`rss_bytes`, `uptime_seconds`). Anything derived goes in `inferred`, rendered under a
different label.

A probe therefore *cannot* report `3.5 GB/hour` without also showing the RSS and the uptime
it divided. That specific mistake — an average reported as a rate — sent the 2026-07-31
investigation down a wrong path for an hour. The constructor raises on an empty `measured`,
so the discipline is mechanical rather than aspirational.

**A good explanation is a starting condition. The stopping condition is a measurement.**

## Operative rules

- **Read-only, always.** Doctor runs during incidents on possibly-unhealthy boxes. No
  writes, no restarts, no state-changing subprocess. A diagnostic that mutates is worse
  than none.
- **`SkipProbe` is not a pass.** "No systemd here" is a fact about where you are running,
  not a clean bill of health. Skipped renders distinctly from "no findings" — silently
  returning nothing is how a dead detector looks (see `feedback_detector_fired_nobody_read`).
- **One probe's failure must not deny you the others.** `run_probes` isolates each; during
  an incident the probe nearest the problem is the one most likely to crash.
- **Bounded queries only.** `ledger` runs against a >1M-row table: `GROUP BY` aggregates,
  never row selects. `capacity` stats files, never reads them.
- **Exit codes are meaningful** so this can gate a cron job: `0` = nothing above NOTE,
  `1` = a WARN, `2` = a CRITICAL.

## Adding a probe

Implement the `Probe` protocol, put it in `probes/`, register it in `PROBES` in
`__init__.py`. The module docstring must name a **real incident it would have caught** — if
you cannot, the probe is speculative and belongs in a task, not here. Tests must pass on a
machine with no systemd and no database; a test that only passes on gmk is not a test.

## See also

- `src/sibyl/auditing/` — checks the REPO and config for drift. Doctor asks the RUNNING
  system. Different questions, deliberately separate.
- `src/sibyl/monitoring/measurement_health.py` — ADR-021 invariants over
  `model_performance_series`, continuously; doctor is on-demand and broader.
