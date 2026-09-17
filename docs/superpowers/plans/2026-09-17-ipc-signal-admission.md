# IPC signal admission repair

Base: e3716e553bd9c297eabccd62796c6be7182cc269. Draft-only; no deployed engine,
live IPC, exchange, restart or enabled-config changes.

Accepted bounded design:
1. Reproduce startup ancient/malformed/future acceptance, unrelated watermark
   poisoning and underlying-only instrument mismatch through the real consumer.
   Reproduce the second raw reader via covered-call strategy on_tick.
2. Share admission in the OCaml IPC library: explicitly zoned timestamps, finite
   confidence in [0,1], valid side, both envelope and signal aged 0..max_age_s,
   signal timestamp no later than envelope. Reject malformed evidence.
3. Exact canonical instrument comparison, final PERPETUAL/PERP alias only, reject
   ambiguous distinct subscribed instruments including same symbol on exchanges.
   Covered call retains exact equity ticker/market-data lookup.
4. Keep batch-start watermark semantics for same-timestamp multi-instrument batches;
   only admitted matching signals advance it. No exactly-once execution claim.
5. Strict finite-positive [signal_consumer].max_age_s (default300s) is shared with
   covered-call regardless of optional general-consumer enabled flag. The default
   matches existing Bridge cleanup's300s window/five configured60s option ticks;
   these are code defaults, not deployed cadence evidence. Validate quantities.
6. Real tempfile tests, bounded OCaml tests, full just pre-push with inherited2255
   Python IPC isolation seal, exact-head independent review before draft publication.

Open outside this slice: heartbeat ownership/multiwriter publication, dormant
OptionsSignalGenerator schema, durable signal/order acknowledgments, deployed
configuration and compatibility with slow research signal publishers.

Completed: shared admission wired to both readers, configuration and canonical
identity fixes implemented. Exact-identity self-review also retained literal
binary PERPETUAL suffixes and refused lone fractional-dollar option strikes that
the legacy formatter loses. Final focused rebuild passed42tests; full pre-push
exited0 at /private/tmp/ipc-signals-prepush-final-20260917.log. Freeze for root's
independent exact-head review; no publication/deployment performed here.
