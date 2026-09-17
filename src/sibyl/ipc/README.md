# IPC Bridges

Inter-process glue between the Python trading core and the two out-of-process
engines Sibyl talks to: the compiled **OCaml Sibyl-DX** derivatives engine and a
warm **R statistical service**. Both bridges live here because they share the
same contract — Python keeps a pure-Python/NumPy fallback and degrades gracefully
when the other process is absent (the *no-runtime-dependency* guarantee).

| File | Bridge | Transport | Counterparty |
|------|--------|-----------|--------------|
| `bridge.py` | `DXBridge` | file-based, `/tmp/sibyl-dx/*.json` | OCaml Sibyl-DX (`ocaml/`) |
| `message.py` | typed message dataclasses + `*_from_json` parsers | (wire format) | mirrors OCaml `lib/ipc/message.ml` |
| `schema_versions.py` | startup version compatibility check | reads `schema_versions.json` | mirrors OCaml `lib/ipc/schema_versions.ml` |
| `festina_artifacts.py` | read-only accessors for OCaml-written Festina artifacts | file reads | OCaml `festina-write` CLI |
| `r_bridge.py` | `RBridge` | warm `Rscript` worker, newline-JSON-RPC over stdio | `src/sibyl/domains/_shared/r_worker.R` |

> **Related but separate:** the *synchronous call* path to OCaml — issue a
> request and block for a return value — is `src/sibyl/ocaml/` (`DxKernel`,
> ADR-007). `DXBridge` here is fire-and-forget file IPC: it cannot return a
> value, but it is the right tool for the trading loop. See that package's
> README for the comparison.

---

## `DXBridge` — file-based IPC to OCaml Sibyl-DX

OCaml owns the production derivatives math (pricing, Greeks, delta/deep hedging,
vol arb, market making, execution); Python owns ML signals, domain logic, and
order execution. They run as two long-lived processes and exchange state through
JSON files in a shared base directory — `IPC_BASE_DIR`, default `/tmp/sibyl-dx/`
(a tmpfs, so writes never hit disk). The Python side mirrors OCaml's
`lib/ipc/bridge.ml`.

### Protocol files

Each file has a single writer and one or more readers. `source: "sibyl"`
(Python) vs `source: "dx"` (OCaml) tags the producer.

| File | Writer → Reader | Purpose |
|------|-----------------|---------|
| `signals.json` | Python → OCaml | ML prediction signals (`SignalQueue`). |
| `positions.json` | OCaml → Python | Current derivative positions (`PositionLedger`). |
| `halt.json` | either → both | Halt sentinel — stops both systems. |
| `heartbeat.json` | both (own field) | `sibyl_last_seen` / `dx_last_seen` liveness. |
| `regime.json` | Python → OCaml | HMM regime state for the OCaml regime router. |
| `vol_regime.json` | OCaml → Python | High-freq vol-regime state. |
| `vol_arb_status.json` | OCaml → Python | SVI-fitter vol-arb z-scores. |
| `pnl_attribution.json` | OCaml → Python | Greeks-decomposed P&L (theta/directional/vol). |
| `contract_edges.json` | Python → OCaml | Scanner edges for the OCaml `EdgeHarvester`. |
| `arb_opportunities.json` | Python → OCaml | Cross-exchange arb opportunities. |
| `order_request.json` | OCaml → Python | Options order proxy — OCaml asks Python to execute. |
| `order_response.json` | Python → OCaml | Execution result for an `order_request`. |
| `greeks_request.json` | Python → OCaml | Greeks computation request. |
| `greeks_response.json` | OCaml → Python | Greeks result. |
| `festina_conviction.json` | Python → OCaml | Festina HOLD/WATCH set for OCaml strategy gating (ADR-002). |
| `options_market_data.json` | Python → OCaml | Per-ticker options context for OCaml strategies. |
| `options_chain.json` | Python → OCaml | Options chain snapshot. |
| `earnings_calendar.json` | Python → OCaml | Upcoming earnings dates. |
| `leader_signals.json` | Python → OCaml | Copy-trade leader signals (Polymarket wallet mimicry). |
| `portfolio_greeks.json` | OCaml → Python | Book-level Greeks from the OCaml coordinator. |
| `schema_versions.json` | OCaml → Python | Canonical message-type versions (see below). |
| `{vol_term,vrp,stress_headroom,es_stress_headroom}.json` | OCaml → Python | Festina source artifacts (see `festina_artifacts.py`). |

### Guarantees

- **Atomic writes.** `_atomic_write` writes to a temp file then `os.rename` —
  readers never observe a half-written file. `fsync` is skipped on `/tmp`
  (tmpfs is in-memory, so fsync is a no-op syscall).
- **Tolerant reads.** A missing file returns `None`; corrupt JSON raises (callers
  treat `None` as "OCaml hasn't published yet"). The `read_*` helpers for the
  newer message types (`portfolio_greeks`, `options_chain`, …) go through
  `_safe_read_json`, which returns `None` on both missing *and* corrupt.
- **Directory hardening.** On init `DXBridge` refuses a symlinked `base_dir`,
  refuses a directory owned by another uid, and tightens the mode to `0700`.
- **Stale-file cleanup.** On init `cleanup_stale()` removes `*.json` older than
  `max_age_s` (default 300s) so a restart doesn't re-process old order requests
  — but only files we are the *confirmed* owner of (`source == "sibyl"`).
  Files written by OCaml, or whose JSON can't be read, are preserved
  (conservative: never delete another producer's unconsumed message).

### Schema versioning (`schema_versions.py`)

When OCaml adds/removes/renames a field in `message.ml` it bumps the version in
`schema_versions.ml` and publishes it in `schema_versions.json`. Python keeps the
matching `EXPECTED_VERSIONS` map; `check_compatibility()` is a best-effort startup
check that logs a warning per `mismatch`/`missing`/`unknown` message type (and can
`fail_on_mismatch=True`). A missing file is normal during startup. Most fields are
added as optional (`correlation_id`, `asset_class`), so older payloads still parse
cleanly.

### Usage

```python
from sibyl.ipc import DXBridge, MLSignal

bridge = DXBridge()                         # default /tmp/sibyl-dx, hardened on init
bridge.write_signals([MLSignal(...)])       # Python → OCaml
positions = bridge.read_positions()         # OCaml → Python, None if absent
if not bridge.check_dx_alive():             # heartbeat freshness guard
    ...                                     # OCaml side is down → degrade
```

`festina_artifacts.py` offers pure-function readers (`read_stress_headroom`,
`read_stress_soak_comparison`, …) for the OCaml-written Festina artifacts —
deliberately *not* via `DXBridge`, so a dashboard request path doesn't trigger
the init-time chmod/cleanup side effects.

---

## `RBridge` — warm R statistical service (ADR-008)

R has battle-tested implementations of statistics Python's ecosystem covers less
well (EVT tail risk via `evd::fpot`, GARCH via `rugarch`, copulas, cointegration).
`RBridge` spawns **one** long-lived `Rscript` worker
(`src/sibyl/domains/_shared/r_worker.R`) and speaks newline-delimited JSON-RPC
over its stdio — symmetric with the OCaml `DxKernel`. This pays R's ~2-3s
`library()` startup **once** instead of per call, so R stats are callable from a
warm session rather than a fire-and-forget subprocess.

### Properties

- **Thread-safe.** Requests are lock-serialized over the single stdio channel.
- **Self-healing.** On a transport failure the worker is killed and re-spawned,
  up to `restart_limit` attempts. A handler-level error (R ran but returned an
  error payload) is surfaced as `RWorkerError` *without* restarting.
- **Fail-soft.** Raises `RWorkerUnavailable` (no `Rscript` / no worker script)
  or `RWorkerError`, so every caller keeps a pure-Python fallback — the
  no-runtime-R guarantee. There is a parity test (`tests/unit/risk/
  test_evt_scipy_parity.py`) asserting R `fpot` ≈ scipy `genpareto` on identical
  losses so the fallback can't silently diverge.
- **renv-aware.** Invokes `Rscript <worker>` so the project `.Rprofile` activates
  renv (where `evd`/`jsonlite` are pinned). Pass `vanilla=True` (or
  `SIBYL_RWORKER_VANILLA=1`) to bypass renv in a dev checkout where it isn't
  restored.

### JSON-RPC methods

Wire: `{"id", "method", "params"}` → `{"id", "result"}` / `{"id", "error"}`.

| Method | Helper | Returns |
|--------|--------|---------|
| `ping` | `ping()` | liveness echo |
| `fit_evt` | `fit_evt(losses, ...)` | GPD shape/scale/threshold, VaR/CVaR, shape CI (`evd::fpot`) |
| `fit_garch` | `fit_garch(returns)` | GARCH(1,1) `omega`/`alpha`/`beta` + log-likelihood (`rugarch`) |
| `fit_copula` | `fit_copula(returns_matrix)` | Student-t copula `nu` (tail heaviness) |
| `fit_cointegration` | `fit_cointegration(s1, s2)` | Engle-Granger hedge ratio + ADF stat (`urca`) |

### Environment

| Variable | Effect |
|----------|--------|
| `SIBYL_RSCRIPT_BIN` | Path to the `Rscript` executable (else resolved on `PATH`). |
| `SIBYL_RWORKER_VANILLA` | Truthy → pass `--vanilla`, bypass renv. |

### Usage

```python
from sibyl.ipc.r_bridge import get_rbridge

rbridge = get_rbridge()                      # process-wide singleton, or None if R absent
if rbridge is not None:
    evt = rbridge.fit_evt(losses, quantile=0.95)
else:
    evt = _scipy_genpareto_fallback(losses)  # caller's no-R fallback
```

`get_rbridge()` is the fail-soft counterpart to `sibyl.ocaml.get_kernel()`: it
returns `None` when R or the worker is unavailable and remembers that, so callers
don't pay the spawn/resolve cost on every call. Every R-stats caller (CVaR EVT,
GARCH vol, stat-arb cointegration) passes `rbridge=get_rbridge()` and treats
`None` as "use the fallback".

---

## References

- `docs/adr/008-r-statistical-service.md` — warm R worker rationale.
- `docs/adr/007-ocaml-quant-kernel-transport.md` — synchronous OCaml kernel (the
  call-and-return complement to this file IPC).
- `src/sibyl/ocaml/README.md` — `DxKernel` / `call_ocaml`.
- OCaml side: `ocaml/lib/ipc/{bridge,message,schema_versions}.ml`.
</content>
</invoke>

### Shared heartbeat lock and meaning

Both runtime writers serialize the complete `heartbeat.json` update using native
`flock` on stable `.heartbeat.lock` (fresh descriptor per operation, bounded 250 ms
contention, no unlocked fallback). Do not unlink the lock during cleanup or lock
the atomically replaced JSON inode itself. Both runtimes must use the protocol;
old loaded daemons are not made safe by a repository update alone.

`check_dx_alive` / `check_sibyl_alive` reject invalid TTLs, timestamps without a
zone, and future timestamps. These checks mean aggregate role liveness, not health
of a required book or producer. Full evidence and remaining direct-monitor gaps:
[heartbeat audit](../../../docs/audits/2026-09-17-ipc-heartbeat-serialization.md).
