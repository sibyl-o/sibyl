# PR #2276 (IPC heartbeat diagnostics) — panel review, 5 legs, effort=medium

## REFUTED — the unanimous CRITICAL ("main() always exits 0, so alerting is dead")

All five legs raised this as CRITICAL or HIGH. It is **wrong**, and the error is mine: the payload
contained the Python module but not the shell that consumes it, while the question asked what a
shell consumer loses. They had to speculate.

Verified from the PR's own `scripts/sibyl_alert_ipc_stale.sh`:

```bash
SIBYL_STATUS=$(... python3 -m sibyl.monitoring.ipc_heartbeat "$HEARTBEAT" "$STALE_S")
case "$SIBYL_STATUS" in
    fresh*) exit 0 ;;
    missing*) KEY="missing" ;;
    stale*) KEY="stale" ;;
    *)      KEY="parse" ;;
esac
```

The shell consumes **stdout**, never `$?`. Only `fresh*` exits 0. `missing`, `stale`, and a
catch-all `*` — which captures the new `future` and `invalid` tokens — all reach the alert path.
That is fail-CLOSED, and the catch-all is the right design: a token the shell does not recognise
still alerts.

`sys.exit` genuinely is absent from the module (grep: 0 occurrences of `sys.exit` or `import sys`)
— the legs read that correctly. The false step was inferring the consumer's contract from it.

## STANDS — `main()` drops `dx_last_seen`, so a dead DX peer is invisible (all 5 legs)

Verified against both files: `main()` reads only `peers["sibyl_last_seen"]`, and the shell `case`s
on that single line. So DX liveness never reaches the cron alert at all.

> **Kimi:** The old failure: fresh file mtime hid a stale peer. The new failure: a fresh
> `sibyl_last_seen` hides a stale/missing `dx_last_seen`.

That is the PR's own defect reproduced one level down, which makes it the finding most worth
acting on. DeepSeek gave the worked case: `dx` stale at ~599s, `sibyl` fresh at ~0s, output
`fresh`, exit 0.

## STANDS — top-level `state: "ok"` describes the FILE, not the peers (GLM, DeepSeek, Kimi)

A well-formed file whose peers are both 30 days old returns `{"state": "ok", ...}`. The ops
dashboard is migrating **from** an mtime-derived aggregate stale flag, so the natural port is
`snapshot["state"]` — which would report healthy for a fully dead system. The shell is unaffected
(it reads peers), but the dashboard consumer is exactly the one at risk.

Suggested: rename to `file_state`, or add an explicit rollup so a consumer cannot invent the wrong
aggregate.

## STANDS — `correlation_id` is validated and then discarded (GLM, Kimi) — VERIFIED

One occurrence in the whole module, inside the type-check comprehension at line 70. Never read,
never emitted. It is the only field that could tie a heartbeat to a writer, and it is checked and
thrown away.

## STANDS — no writer identity, in a directory with a known foreign-writer incident (all 5 legs)

`O_NOFOLLOW` + `lstat`/`fstat` defeat symlink games; nothing binds the timestamps to a process.
The proof-of-concept already happened in this repo this week: CI test processes were writing into
`/tmp/sibyl-dx/`, including bumping `heartbeat.json`. A dead production peer plus any other writer
on that path reports `fresh`.

The module deliberately never constructs DXBridge (correctly — the constructor does chmod and
stale-file cleanup, and a separate fix now raises on the production dir), which also means the one
guard that would catch a foreign writer does not exist on this read path.

Cheapest mitigations named: compare `info.st_uid` against the expected daemon uid (the `lstat` is
already there), or emit `correlation_id` so the dashboard can show *who* is keeping the peer alive.

## STANDS (LOW/MEDIUM) — worth noting, not blocking

- `stream.read(65537)` → `stream.read()` is a mutation no fixture would catch; the `len > 65536`
  check still raises afterwards, so tests stay green while the memory bound is gone (Kimi).
- `lstat` result is never reconciled with the opened fd (`os.path.samestat`), so a
  regular-file→regular-file swap passes both checks (Kimi, Grok).
- Clock skew has no tolerance band: a live peer on a fast-forwarded monitor reads `stale`; at
  `age≈0` a peer flaps between `future` and `fresh` (Gemini, GLM, Kimi).
- A torn in-place write reads as `invalid`; worth one bounded retry, or mandating tmp+rename on
  the writer (GLM).

## What the legs agreed is SOUND

`0 <= age < TTL` with `future` distinct from `fresh`; TTL validation rejecting bool/NaN/non-finite;
required timezone-awareness; bounded read; `O_CLOEXEC|O_NOFOLLOW` with the `fstat` recheck and
`closefd=False` + `finally: os.close`; no mkdir/chmod/write side effects; and never constructing
DXBridge. Grok: "a careful **parser**" — the per-timestamp math is right; the risk is at the
consumer seam.

## The meta-finding, for the operator

This is the **fourth** payload-construction error of the day, and they share one shape: I send what
CHANGED, not what it TALKS TO. #2206 sent a hunk instead of the function; #2256 described a README
row instead of quoting it; #2274 cut a decorator by starting the excerpt at `def`; #2276 sent a
module without its consumer. Each produced a confident false finding from multiple legs.
The rule is not "send whole functions" — it is **send the artifact and its boundary**.
