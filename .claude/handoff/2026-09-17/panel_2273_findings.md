# PR #2273 (runtime reload receipts) — panel review, 5 legs, effort=medium

Adjudicated against the source at the PR head, not relayed.

## CONFIRMED CRITICAL — a malformed numeric field disables the emergency stop (GLM, Kimi)

`reload_overrides` line numbering at the head:

```
150:    try:
164:        _validate_numeric(numeric)          <-- raises on a bad cap/edge
181:        if overrides.get("kill_switch_active") is True:   <-- never reached
200:    except Exception as exc:  report.update(status="rejected", ...)
```

A sidecar payload of `{"kelly_fraction_cap": 5.0, "kill_switch_active": true}` fails
`not 0 < cap <= 1` at line 164, jumps to line 200, and **the kill switch is never triggered**.
The receipt says `rejected`; trading continues; the stop request appears in neither `applied` nor
`unapplied`.

> **GLM:** A poison-pill field (stale config, typo, hostile input to the FIFO) permanently
> disables the emergency stop path... the one mutation that must never be skipped didn't happen.

> **Kimi:** The one control whose failure is existential is sequenced behind the controls it
> exists to protect against.

**Fix both legs converge on:** hoist the `kill_switch_active is True` block to the top of the
function, in its own try/except, before parsing or validating anything else.

Note the PR *did* add a bool type-guard for the stop request at line 165 — but that line is also
after 164, so it inherits the same hostage problem.

## CONFIRMED HIGH — `except Exception` spans the mutation, so "rejected" can be half-applied

The `setattr` loop over `targets` (lines 175-177) is inside the try that ends at 200. An exception
after some leaves are written — or, in `reload_toml`, between the two attribute assignments —
yields `status="rejected"` over a runtime that HAS changed. `report.update(status=...)` overwrites
only the status; `applied` is not cleared.

In `reload_toml` specifically: `trader._config.poll_interval_seconds = interval` executes, then a
raise on the `_sibyl_config` write or `_reload_count += 1` reports `rejected` while the live poll
interval has already moved — and plants stored-vs-runtime drift that corrupts the NEXT reload's
diff basis.

`error=type(exc).__name__` records only `"ValueError"`, which covers at least five distinct causes
in this file (bad edge, bad cap, null value, non-regular file, >64KiB) and, being a superclass of
`TOMLDecodeError`, a parse failure too. One string, five remediations.

## CONFIRMED HIGH — the receipt records that a write executed, never that the runtime reads it

`report["applied"][field] = interval` is unconditional after the two assignments; the only
read-back anywhere in the diff is `kill.is_triggered`.

> **Kimi's mutation (d), and it is the sharpest point in either review:** delete the line
> `trader._config.poll_interval_seconds = interval`. Every receipt-focused assertion stays green,
> because `report["applied"][field] = interval` is unconditional. **That resurrects the exact
> production defect this PR exists to fix, and no test built around these receipts detects it.**

## REFUTED — a field appearing in both `applied` and `unapplied` (DeepSeek, Grok)

They are `if`/`else` branches (178 vs 180), mutually exclusive. And `applied.update(values)` runs
AFTER the `setattr` loop, not from the request dict — so "applied is written from the request, not
from live objects" is also wrong as stated. What survives is the weaker, true form above: the
write executed, but nothing reads it back.

## REFUTED — `*_pct` fractions applied raw (Gemini HIGH, Kimi CRITICAL)

`numeric_keys = {"min_edge_cents", "kelly_fraction_cap"}` is a **closed set of two**, and line 167
routes every other key to `unapplied`. No `*_pct` field can reach a `setattr` through this path,
so `max_position_pct: 30` cannot produce 30x exposure here. The general point — that a per-key
bounds table should exist before anyone widens `numeric_keys` — is worth keeping as a guard
against a future change.

## STANDS, minor

- `values = {key: numeric.get(key, getattr(baseline, key)) for key in numeric_keys}` means
  `applied` reports BOTH keys even when the operator changed only one — it lists baseline values
  as applied. Honest about the write, misleading about the request.
- `restart_required` is diffed from the STORED config (`_changed_fields(trader._sibyl_config,
  requested)`), which is the witness this PR exists because it lied. Only `poll_interval_seconds`
  gets a live cross-check (GLM).
- A failed kill trigger lands in `unapplied` and yields `status="partial"` — the same bucket as a
  minor numeric not landing. And `monitor_disabled` is evaluated first, so it can mask a failed
  stop entirely (DeepSeek, Kimi).
- Stacked on #2258 and 21 commits behind main, in exactly the wiring (which config object the loop
  reads) that the receipt's truthfulness depends on. Rebase before concluding review.

## SOUND

`_read_snapshot` — `lstat`, `O_NOFOLLOW|O_NONBLOCK|O_CLOEXEC`, post-open `fstat` recheck, 64 KiB
bound via a 65537 probe, `FileNotFoundError` alone meaning cleared. The bool exclusions
(`isinstance(interval, bool)`, `type(edge) is int`) are correct. Restart-required fields leave the
declared value untouched, which is the PR's central good idea. The engage-only kill asymmetry is
the right direction — it just needs to run first.
