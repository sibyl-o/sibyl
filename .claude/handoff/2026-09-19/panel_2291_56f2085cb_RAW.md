# Panel round 5 — PR #2291 @ head `56f2085cb`

Payload: BOTH files COMPLETE (script 557 lines + suite 724 lines, 19 functions → 25 cases).
Asked: A guard residual window / `probe.close()` correctness · B is the shared `_RELEASE_WHERE`
invariant now vacuous · C name a mutation surviving all 25 (12 already-killed ones listed as
off-limits) · D prose that outruns the code · E is the `--capture-missing` exemption right.

**Verdicts: 4 MERGEABLE (Gemini, DeepSeek, Kimi, Mistral) · 3 HOLD (OpenAI, Grok, GLM) · 0 BLOCK.**
Round 4 was 3 BLOCK / 3 HOLD / 1 MERGEABLE, so this is a real shift.

> NOTE ON FIDELITY: round 5's result arrived inline rather than as a tool-results file, so this
> is a structured transcription of every finding with its citation and severity, not a byte-for-byte
> dump. Verdict lines and the "line I rely on" for each leg are verbatim.

---

## Convergence table (the thing to act on)

| # | finding | legs | verified by me |
|---|---|---|---|
| 1 | Exit-0 docstring false: `not_finalized` disagreement exits 0 | GLM(block), Grok, OpenAI, Kimi | YES — the `not_finalized` branch `continue`s, never enters `pending` |
| 2 | `ORDER BY fetched_at DESC` → `ASC` survives all 25 | OpenAI, GLM, Kimi | YES — `Seed.determination` hardcodes `SETTLED_AT` for every seed |
| 3 | Suite writes permanent `KXTEST` rows to append-only `venue_determination`; "harmless" overclaims | OpenAI, Grok, DeepSeek, GLM, Kimi | YES |
| 3b | …and `_vet`'s comment "which this SUITE writes even though the script does not" is FALSE — `_capture_missing` → `DeterminationStore.record_many` writes it | DeepSeek | YES |
| 4 | Module docstring still lists `venue_result IN ('yes','no')` as the `is_usable` replica — republishing the bug the file itself narrates | Gemini, Grok, DeepSeek | YES |
| 5 | `if not rows: return 1` → `return 0` survives all 25 | DeepSeek, GLM, Kimi | YES — every test seeds ≥1 settled row |
| 6 | The contradictory-correction `continue` is unpinned (`continue`→`pass` survives) | Grok | YES — that test asserts only quarantine + exit 2, never `outcome`/`settle_reason` |
| 7 | `_BINARY_VERDICT` mutations survive: drop `lower()` (lone `YES` invisible) / add `'void'` | Grok, Kimi | YES — no seed uses a lone `YES` or a usable non-binary verdict |
| 8 | `--capture-missing` dry-run needs NO network — the E exemption is half wrong | OpenAI, Grok, DeepSeek, GLM, Kimi | YES — `if not args.apply:` runs `_UNCAPTURED_SQL` only |
| 9 | `_QUARANTINE_REASON` "latest captured lookup" — `_PROVEN_GONE_SQL` has no recency | OpenAI, GLM, Kimi | YES — plain `EXISTS(... 404)` |
| 10 | `_run` docstring "nothing in this process runs in it" literally false (`probe.close()`, `_mod()`) | Kimi | YES |
| 11 | `_QUARANTINE_SQL` drop `AND NOT COALESCE(quarantined, FALSE)` survives (redundant vs `_PROVEN_GONE_SQL`) | Gemini | YES, low value |
| 12 | `rowcount != 1` → `rowcount < 1` survives | Mistral | YES, needs non-unique prediction_id |

---

## A — the guard (6 of 7 say the residual window is NOT real)

**Gemini / Grok / DeepSeek / GLM / Kimi / Mistral:** the window between the probe's `from_env()`
and `main()`'s contains only `probe.close()` and `_mod()`; nothing mutates `os.environ`; no thread
or other process can. `probe.close()` in `finally` is correct — `_vet` refuses via
`Skipped`/`Failed`, which are `BaseException`-family, so `except Exception` would miss them but
`finally` does not. Closing the probe's pool cannot affect `main()`'s: each `SibylDatabase` lazily
builds its own `ThreadedConnectionPool`, `close()` → `closeall()` is instance-scoped.

GLM adds the sharpest defence: the emptiness check *connects through* the vetted config, so a
tunnel to a populated ledger is refused regardless of what the fixture once proved. Kimi notes the
`production-host` param refuses *before* `_vet`'s first query, so `close()` there runs on a probe
whose pool was never built — that tolerance is now load-bearing and unpinned.

**OpenAI dissents (HOLD):** "test line 318 calls `main()` only after the vetted database has been
closed, so the mass-write path uses a second, unvetted pool." Wants `main(db=...)` injection or a
patched `from_env()`. Also raises TOCTOU on the *endpoint* (tunnel restart, container rebind,
changed dotenv) which no config re-read can close.

The real residual all legs agree on is **not** the ledger but `venue_determination`: an SSH tunnel
to a remote, migrated, weather-empty `*_test` passes all three conditions, and the suite then
inserts permanent fabricated `KXTEST` venue evidence (`venue='kalshi'`, invented `venue_result`,
`source_url='https://example.invalid'`) into the one table the script treats as authoritative —
undeletable by the ADR-031 trigger.

## B — the invariant is NOT vacuous (7 of 7)

Unanimous: sharing `_RELEASE_WHERE` was right, and round 4's "sharing destroys the drift detector"
leg loses. Kimi's adjudication is the sharpest: *"The two-hand-copy design did not detect drift; it
WAS the drift, and the alarm it provided was undiagnosable… Two copies give you a screaming alarm
that cannot distinguish 'release query wrong' from 'invariant wrong' from 'database genuinely
stuck.' That is not a diagnostic; it is a second place to be wrong."* The drift-alarm function moved
to the test suite, where it fires before merge rather than during an operator run.

What the post-commit re-read still catches that the pre-transaction SELECT cannot:
1. a capture daemon committing a usable binary verdict mid-run (the live production case);
2. a trigger re-quarantining after the UPDATE;
3. a skipped id in a committed transaction;
4. **GLM's best point** — value-level write errors the cardinality pins are blind to: mutate
   `_UNQUARANTINE_SQL_APPLY` to `SET quarantined = TRUE` and rowcount is still 1, all three pins
   pass, and only the invariant turns that into exit 1.

OpenAI's prose correction: script lines 250-251 claim sharing makes divergence "unwritable" — it
prevents drift *inside the shared fragment*; either wrapper can still add a predicate.

## C — surviving mutations (per leg)

- **Gemini:** `_QUARANTINE_SQL` → drop `AND NOT COALESCE(quarantined, FALSE)`. Survives because
  `_PROVEN_GONE_SQL` already mandates it, so rowcount stays 1.
- **OpenAI / GLM / Kimi:** `ORDER BY d.requested_ticker, d.fetched_at DESC` → `ASC`. Every seed
  hardcodes `fetched_at=SETTLED_AT`. Production harm: a ticker with an early `trading` capture and
  a later `finalized` one has the stale row win, the finalized gate declines it, and the row is
  silently bucketed `not_finalized:trading` and never corrected — exit 0.
- **Grok:** the `continue` after `counts["contradictory_excluded"] += 1` → `pass`. Exit 2 is
  unchanged (`contradictory` still non-empty) and release is unchanged (`_RELEASE_WHERE` keeps its
  `NOT EXISTS`). `test_contradictory_determinations_resolve_nothing` never reads `outcome` or
  `settle_reason`; seeded `outcome=True` with same-timestamp yes+no means `already_agrees` saves it
  if DISTINCT ON picks `yes`, and nothing asserts if it picks `no`.
- **Grok:** `_BINARY_VERDICT` → drop `lower()`. The retry test seeds `yes,yes,YES`; the two
  lowercase rows still match. A ticker whose ONLY capture is `YES` becomes invisible.
- **Kimi:** `_BINARY_VERDICT` → add `'void'`. A `'void'` capture is usable, so every row on that
  ticker is "corrected" to NO and stamped `settle_reason='venue_determination'`.
- **Grok:** drop `AND NOT COALESCE(l.is_backtest, FALSE)` from `_PROVEN_GONE_SQL` — the backtest
  canary case never passes `--quarantine-proven-gone`, so that query never runs there.
- **DeepSeek / GLM / Kimi:** `if not rows: return 1` → `return 0`.
- **GLM:** `return 2 if (pending or contradictory)` → `return 2 if contradictory` — no test asserts
  a dry-run exit code.
- **Mistral:** `if cur.rowcount != 1:` → `< 1`.

## D — prose that outruns the code

1. **Module docstring "WHAT EVIDENCE IS ALLOWED"** still lists `venue_result IN ('yes','no')` as
   part of the `is_usable` replica. `_USABLE` has no such clause — it moved to `_BINARY_VERDICT` —
   and the comment 40 lines below narrates that exact folding as a previous bug. *(Gemini, Grok,
   DeepSeek)*
2. **Exit code 0** = "the ledger agrees with every usable determination" — false; a usable, binary,
   non-finalized disagreement exits 0, and `test_a_capture_the_venue_has_not_finalized_does_not_correct`
   is the counterexample. *(GLM's blocker, Grok, OpenAI, Kimi)*
3. **`_QUARANTINE_REASON` "latest captured lookup"** — no recency in `_PROVEN_GONE_SQL`. *(OpenAI,
   GLM, Kimi)*
4. **Test module docstring "admitted and harmless"** contradicts `_vet`'s own docstring 60 lines
   later. *(GLM, Kimi, Grok, OpenAI)*
5. **`_vet` comment "which this SUITE writes even though the script does not"** — the script DOES
   write `venue_determination` via `--capture-missing --apply`. *(DeepSeek)*
6. **`_run` "nothing in this process runs in it"** — `probe.close()` and `_mod()` do. *(Kimi)*
7. **"A row is also UN-quarantined once a usable determination arrives"** — also needs binary,
   non-contradictory, owned reason, settled non-backtest. *(Grok, OpenAI)*
8. **`--quarantine-proven-gone` help** — the flag also runs `_RESTATE_REASON_SQL`. *(Grok)*
9. **`_USABLE` "mirrors is_usable EXACTLY"** — `fetch_error IS NULL` vs `is None` diverge on `''`.
   *(GLM; Kimi checked and calls it equivalent for a text column — legs disagree.)*
10. **Gemini:** test line 447's "the run report claims were 'correctly untouched'" — the script
    prints no such phrase.
11. **DeepSeek:** `test_a_capture_the_venue_has_not_finalized_does_not_correct`'s own docstring says
    "the only overrides pass `venue_status=""` with `venue_result=None`" — that test itself now uses
    `venue_status="trading"` with `venue_result="yes"`.

## E — the `--capture-missing` exemption is half wrong (5 legs)

Accepted for `_capture_missing` / `fetch_determinations` (real network). **Rejected for
`_UNCAPTURED_SQL` and the dry-run branch**, which run zero network: `if not args.apply:` is just
`len(db.fetch_all(_UNCAPTURED_SQL, ...))`. Dropping the 404 `NOT EXISTS` — "the loop this script
exists to break" per `_capture_missing`'s own docstring — survives all 25 today.

## Verdicts, verbatim

- **Gemini — MERGEABLE.** "Relies on: Test line 304 (`probe = SibylDatabase.from_env()`), properly
  decoupling the test's safety validation from the application's runtime connection."
- **OpenAI — HOLD.** "test line 318 calls `main()` only after the vetted database has been closed,
  so the mass-write path uses a second, unvetted pool."
- **Grok — HOLD.** "on the unpinned `continue` that excludes contradictory tickers from correction.
  Round 4 blocked the same pattern on the finalized gate."
- **DeepSeek — MERGEABLE.** "`_run` (test line 293) builds the target the same way `main()` will and
  vets that freshly built object before closing it."
- **GLM — HOLD.** "the script's exit-code docstring — `0  ran; the ledger agrees with every usable
  determination` — which test line 394's own scenario proves false." Lists three small edits to clear.
- **Kimi — MERGEABLE.** "test line 313, `probe = SibylDatabase.from_env()` … every destructive write
  sits behind that gate and three `rowcount != 1` raises."
- **Mistral — MERGEABLE.** "`_run` line 293 builds and vets a fresh `SibylDatabase.from_env()`."
