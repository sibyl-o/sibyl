# OCaml ML-signal admission audit

Base e3716e553bd9c297eabccd62796c6be7182cc269. Local code capability audit only.
The optional general signal consumer remains disabled by default. No deployed
configuration, running engine, producer health or live-order behavior is inferred.

## Before

The actual consumer admitted a year-2000 signal on startup, mapped a perpetual
signal to the first dated future sharing its underlying, and advanced its global
watermark even for rejected/unsubscribed records. Covered_call_strategy read the
same queue directly without signal freshness validation. Real tempfile tests
produced five consumer failures and one covered-call failure; logs:
/private/tmp/ipc-signals-red-consumer.log and /private/tmp/ipc-signals-red-covered.log.

## After

Both Bridge.read_signals callers use shared Signal_admission. Every envelope and
signal requires an explicitly zoned timestamp, age in [0,max_age_s], and signal
time no later than envelope time. Side must be BUY/SELL; confidence must be finite
and in [0,1]. Malformed evidence produces no admitted signals, including startup.

General consumer uses exact instrument_to_string matching and only the final
-PERPETUAL -> -PERP alias. It rejects multiple distinct matching subscriptions,
including exchange collisions, binary collisions and lossy option strike strings.
A lone fractional-dollar option is also refused because the current canonical
formatter discards its fractional strike. Binary identifiers remain literal even
when their contract ID ends in PERPETUAL; the alias applies only to perpetual futures.
Identical duplicated subscriptions remain unambiguous. Covered call uses its exact
equity ticker lookup against options market data; no underlying-prefix expansion.
Only admitted matching records advance the batch watermark, after the entire
batch is filtered so equal-timestamp signals for different instruments survive.

## Configuration

```toml
[signal_consumer]
enabled = false
max_age_s = 300.0
default_quantity = 1
max_quantity = 10
```

max_age_s must be finite and positive; quantities must be integers satisfying
0 < default_quantity <= max_quantity. Explicit invalid values fail configuration
load. Constructors independently validate programmatic settings. The 300-second
default follows the existing Bridge startup-cleanup window and allows five of the
covered-call branch's configured 60-second ticks. Those defaults are source facts,
not proof of a running producer's cadence.

**The shared TTL applies to covered-call even when enabled=false.** A slow or
once-daily publisher must intentionally configure a suitable finite TTL or publish
fresh eligible signals; this change does not silently treat old snapshots as fresh.
No shipped enable flags or deployment configs are changed.

## Verification and limits

Actual temporary-file consumer and covered-call on_tick tests cover stale,
malformed, future and timezone-free stamps, envelope ordering, exact TTL boundary,
finite confidence, rejected-record watermark poisoning, duplicate timestamp
batches, canonical contracts and exchange ambiguity. Covered-call tests include
fresh accepted signals and a nondefault90-second TTL. Config tests cover custom
and default TTL with consumer disabled plus invalid numeric inputs. Quantity
conversion stays bounded even at the largest representable configured integer.

The watermark remains in memory and ack still clears a shared queue; this is not
an exactly-once signal/order delivery protocol. Covered-call tracking still starts
on fills, not on signal admission. Separate options-market-data freshness, market
feed ownership, shared publication/heartbeat races, dormant Python options-writer
schema compatibility, and deployed producer cadence remain open audit items.

Final verification: focused rebuilt binaries passed17consumer,9covered-call and
16configuration tests. Full `BASE_REF=e3716e553 just pre-push` exited0; log
/private/tmp/ipc-signals-prepush-final-20260917.log. It ran OCaml build/tests and
repository static checks; Python changed-test/type-check selectors skipped this
OCaml-only delta. Earlier gate's fixture compile error (local Time_float open
shadowing a timestamp string with its now function) was corrected before the final
rebuild; earlier stale-binary output is not evidence for the final TTL cases.
