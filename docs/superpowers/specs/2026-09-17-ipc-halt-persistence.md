# IPC halt persistence

Base: concurrent #2255 at37690b4d2; preserve #2199's reason-owned Alpaca
startup-position recovery. This change covers halt safety only.

Existing corrupt/unreadable halt files must block new trading before strategy
execution. Missing halt remains distinct and does not create a stop. A restored
risk trip must survive both graceful shutdown checkpointing and simulation paper
startup. Startup cannot unlink a global halt whose book owner it cannot prove.

Preserve original trip cause when already killed. No production IPC, engine
restart or deployment. Signal TTL/identity/schema and heartbeat/writer ownership
remain separate open findings in the raw IPC audit.

Validation uses actual PaperTrader cycles, actual temporary halt files, and
shutdown→disk checkpoint→risk restore→cycle. Maintain #2199 preflight regressions.
