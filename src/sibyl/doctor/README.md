# `sibyl/doctor/` — read-only interrogation of the live system

Answers "what is actually true right now?" cheaply enough that you check instead of guess.

| File | Purpose |
|------|---------|
| `probe.py` | The contract: `Finding` (measured vs inferred), `Severity`, `SkipProbe`, `run_probes`. |
| `probes/units.py` | Systemd unit memory versus declared cap; flags uncapped daemons. |
| `probes/capacity.py` | Data files that outgrew what their consumer was designed for. |
| `probes/ledger.py` | `alpha_event_ledger` measurement integrity — side skew, placeholders, freshness. |
| `probes/parity.py` | Python-vs-OCaml parity of the shared risk/pricing artifacts. |
| `probes/weather_straddle.py` | **The weather-round straddle tripwire** (`WeatherStraddleProbe`, #2436): an event scored in two weekly rounds costs the older one (the paired gate's F1 skips it). It asks with the round's own code: CRITICAL (avoidable) = the events the round's loader (`weather_fitness.load_weather_fitness_rows`, passes 1-3 and the venue verdicts) would score, with the round's own window, at an as_of it can draw (both ends of the as_of window and every instant between where its answer can change) that still have open legs; WARN = events a RECORDED round holds that are scored again or still open (locked), a key two of one challenger's recorded rounds hold, one of them the round it wrote last (lost, paged until that challenger writes again), read per challenger from the weather state file over every retained round (F1's input, over-approximated), and an unknown timer last trigger (answered by the calendar, never an OK); ERROR = the state file unreadable, or none of its paired records parses (a labelled ledger inference is a diagnostic); NOTE = partial events the round would not score (pending), an earlier loss, and a round timer with no next elapse. The as_of window is the calendar's Mon 02:30 local + the timer's delay + 5 min. The probe refuses (a skip) inside it, while the round's service runs, when the timer's last trigger shows this week's round has not fired, and with that trigger unknown outside the 12 h before the next round. The timer's current draw (`list-timers -o json`) is shown, not trusted. Every read runs in ONE `SET TRANSACTION READ ONLY` transaction with a statement timeout. Feeds no gate. Carried by `sibyl-weather-straddle.timer` through `scripts/weather_straddle_check.py`, which pages. |
| `probes/venue_rules.py` | **Reality contact with the venue** (weather v4 R4, ADR-031): re-reads every open leg's `rules_primary` and each series' `settlement_sources` over public, unauthenticated, paced GETs (about 57 requests, about 70 s), and reports CRITICAL on any drift from `domains/weather/venue_rules_snapshot.json`: a station code, the source, the city phrase, the rules' WORDING with the day and strike masked (`maximum` to `average`, fahrenheit to celsius), unreadable text, changed settlement sources, or a series absent from the listing or newly opened. Settlement sources are compared for EVERY snapshot series in the listing, open or not, and a leg's strike text is checked against its own strike fields (`rules_strike_mismatch`). Every collection is walked cursor by cursor to its end. A snapshot series listed with nothing open is WARN (`no_open_market`), and every market that closed strictly after the snapshot is still compared. **Watched:** every daily series in the "Climate and Weather" category whose ticker contains `HIGH`; **blind spot:** a daily-maximum series filed elsewhere or named without `HIGH`. A response it cannot trust (a malformed collection, a listing smaller than the snapshot, a failed retry, a run past its 1200 s deadline) is ERROR, never drift, and a drift already seen is kept. It is the only network probe; it runs last in `all_probes()`. |
| `probes/venue_rules.py` (`VenueRulesCapturedProbe`) | **The captured half** (#2397, R4 B9), database only: migration 074 keeps each capture's `rules_primary`; this reads back every CLEAN capture (fetch ok, ticker echoed; open markets included) of each weather ticker captured in the last 7 days, and reads each text as a contract IDENTITY (`rules_identity`: station and climate code, the WHOLE source phrase, metric, strike, unit; every wording the venue has used, both eras). One market over time: CRITICAL `rules_changed_in_market` naming the moved term; CRITICAL `rules_changed_identity_unknown` for an unknown wording beside another text (never called a moved station); WARN `rules_text_varied_in_market` for any other change. Against the station table, for markets on or after the snapshot's UTC day and captures fetched at or after its read: CRITICAL `captured_terms_differ` (the climate code; a source phrase not equal to the row's; a metric or unit other than the snapshot text's) / `captured_unparseable_rules`. Every market: CRITICAL `rules_day_not_ticker_day` for a text naming another day than its ticker. Typography is spelling in both halves (case, curly quotes, a zero-width space, a spaced or en-dashed strike). Coverage: WARN, never OK, when nothing was checked. Findings carry their texts, bounded (500 chars each, 20 per kind and series, 60 per finding). A market's WARN lasts while it is re-captured, about 6-7 weeks at most, and can come and go. ERROR, never OK: a database, query or missing-column error; a clean capture with no rules text INSIDE the window after its series' first one that had it; a window with no clean capture, or none carrying rules; a table series' ticker with no readable day. ADR-031 as behaviour: its predicate and parses are its own, and a test runs it with the audited parser and store poisoned (importing the station table loads the weather parser via the package `__init__`; it is never called). Not a settle or gate input. Runs under the pager with `--no-alert` (`sibyl-venue-rules-captured.timer`, daily 06:10 ET) for a baseline week: a finding exits 42 (a unit success; read the journal), a broken run exits 1. |
| `probes/positions_vs_broker.py` | **Reality contact with the brokers** (`PositionsVsBrokerProbe`, #2508, ADR-031): per broker account (Public, Alpaca), ONE positions fetch through the reconciler's own `fetch_snapshot`, compared with the ledger's open rows: the broker's raw position count against what the int parse kept (a dropped sub-share holding is named in `dropped_by_parse`), ids only in the ledger or only at the broker and quantity mismatches (exact), and the value, side-signed (a short leg is negative, #2509): the net sums and the sum of the absolute per-id gaps must each fit 2% of the broker's GROSS value, at least 100c, for marks up to one reconcile old (ids past it are named in `value_mismatch`). Per Alpaca account (#2509 M3, redesigned in round 3): the identity, the signed ledger value plus what the ledger by design cannot hold (`untracked`: a sub-share holding it never writes, the remainder a kept holding's int quantity rounds away) against the sum of every holding's own `market_value` from the same positions fetch, in Alpaca's OWN sign, never re-signed by our side parse, within the same 2% of the broker's GROSS market value (`compare_equity`; no cash or equity enter it, so a move between the reads cannot open it; a holding whose sign disagrees with its parsed side is named; a holding without a market value makes it blind, ERROR on `live:` and WARN otherwise; an account whose positions read failed is ERROR); from ONE `GET /v2/account` read, its equity less cash against that same sum (`compare_reads`, WARN at most on any account, "the broker's two reads disagree", never suppressing the identity; a failed account read is ERROR "account value and cash row not checked"), and the stored cash row against the read's cash (`compare_cash_row`, WARN at most on any account: a row at most two reconciles old may differ by up to 0.5% of the equity, an older one or one of unknown age by 100c). CRITICAL on a `live:` account, WARN otherwise; rows unpriced on both sides are ERROR on `live:` and WARN otherwise, and are named in a mismatch's headline; a sub-share holding with NO ledger row and nothing else wrong is WARN "not tracked (by design)" (the reconciler never writes a dropped holding), not a daily CRITICAL; a position listed at quantity 0 is not a holding (`listed_at_zero`); an account whose reconciler cannot be built, or whose broker or ledger cannot be read, is that account's ERROR finding, named by its account label, and the others are still checked; absent credentials are a named NOTE. Runs in the daily digest (`sibyl-doctor-digest.timer`). |
| `probes/state.py` | **The live-state ORACLE** (`StateProbe`): the five gmk-resident fact classes with no repo home — `SIBYL_*` flag PRESENCE (never values; secret-named flags omitted and counted) with source (`/etc/sibyl/env` vs each running unit's `/proc/<pid>/environ`), every `sibyl-*` service/timer in BOTH scopes (enabled/active/last-fire; both-scope twins flagged), production model + `dl_expert` count per domain, per-domain ledger rows/settled/unsettled (zero-row domains listed — a `GROUP BY` cannot see them), and the calendar (civil day in UTC/NY/Chicago, next NFL kickoff, next FOMC, the two weekly-retrain timers). Facts, not verdicts: its only non-OK severity is `ERROR` = a section it could not read, rendered as `UNMEASURABLE`, never an empty table. Deliberately NOT in `all_probes()` — its surface is `sibyl doctor state`. |
| `state_brief.py` | Renders `StateProbe` findings as the ≤8 KB injectable brief: per-section byte budgets (truncates with a count and says so), sorted keys, a per-section observation stamp, and a `sha256=` footer computed over the CONTENT with every timestamp excluded — a value change moves it, a re-observation does not. `parse_stamp` is mirrored by a regex in `tools/mcp-expert-panel/server.py` (standalone tool, no sibyl import). |
| `../../../scripts/session_start_state.sh` | SessionStart-hook candidate (operator wires it): runs `sibyl doctor state --brief` under a hard timeout (locally, or on `SIBYL_STATE_HOST` over ssh in the daemons' own env); on any failure prints exactly one `LIVE STATE: unavailable (…) — gmk facts are UNVERIFIED this session` line. Always exit 0, never over 8 KB. |
| `digest.py` | Renders a day's probe results for an operator (#1996). Guards against SILENCE, not just failure: `worst_severity` of NOTHING is `ERROR`, and a probe that did not report is NAMED as missing — an empty run must never render like a clean one. |
| `../../../scripts/doctor_probe_alert.py` | **The generic pager**: runs ONE probe (`--probe <name>`) and pages a human through `WebhookNotifier` (event `doctor_probe`, a tracked incident) on a WARN or CRITICAL finding, or when the check did not happen. Exit 0 clean / 42 found and paged / 1 broken (a crash, a skip, no findings, an ERROR finding, an unknown probe, or an undelivered page). "Paged" is read from the notifier's own `stats` (`total_sent`, or `total_deduped` for a repeat already sent), never from `notify_sync`'s return value, which is True when the notifier is disabled or has no destination. `--no-alert` prints without paging. Use it for a probe whose finding must reach someone: the digest pages no one, and its worst-of exit lets one broken probe mask another's CRITICAL. First user: `sibyl-venue-rules.timer` (daily, 05:40 ET) on `venue_rules`; second: `sibyl-venue-rules-captured.timer` (daily, 06:10 ET) on `venue_rules_captured`, with `--no-alert` for its baseline week (a broken run still exits 1). |
| `../../../scripts/doctor_digest.py` | Runs the digest on a timer and maps severity onto the house exit contract: OK/NOTE → 0, WARN/CRITICAL → 42 (detected), ERROR → 1 (broken). |
| `../cli/doctor_cli.py` | `sibyl doctor list` / `sibyl doctor run [--probe X] [--json]` (verdicts; exit pages on CRITICAL/ERROR) and `sibyl doctor state [--brief\|--json] [--section X]` (facts; exit 0 whenever the read completed, 1 only if the probe crashed). |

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
