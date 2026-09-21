# PR #2274 (managed tracker effects) — panel review, 5 legs, effort=high

Legs: grok, gemini, glm, kimi, deepseek — all five answered.
Verdict: the `apply()` transaction is sound; **the identity scheme around it is wrong in two
opposite directions**, and the journal can lose events outright.

## CRITICAL — the operation identity double-counts AND undercounts (4 legs, independently)

`event_key` = sha256 over `[scope, channel, domain, contract_id, prediction_id, model_id,
model_version, opened_at]`, and the `operations` PK additionally includes `target`.

**Double-counts**, because identity is too FINE:
- `channel` is in the hash. The same settlement delivered on `settlement` and on `measurement`
  is two operations for one owner -> the reducer runs twice (DeepSeek, GLM, Kimi).
- `target` is in the PK. A hostname/config/rename change to the target string makes the whole
  24h replay window miss `operations` and re-apply (GLM). Two targets for one channel does the
  same without any crash (Kimi).
- Identity drift between the local-publish path and the PG-replay path: `opened_at` tz-aware vs
  naive, `Z` vs `+00:00`, `prediction_id` populated live but NULL for legacy rows. Different
  JSON -> different sha256 -> `prior is None` -> the digest-conflict check never fires because
  it only runs on a key HIT (Grok, Kimi).

**Undercounts**, because identity is too COARSE:
- It omits `settled_at`, which the bus contract explicitly names
  ("subscribers that count events should dedupe by contract_id + settled_at"). Two settlements of
  the same contract at different times collapse to one key; `admit()` compares only five payload
  fields, none of them `settled_at`; `INSERT OR IGNORE` then returns rowcount 0, no delivery rows
  are written, and the second settlement is **silently dropped** (DeepSeek).
- DeepSeek's scale argument: 554 settled rows over 125 distinct contracts means multiple
  settlements per contract is the NORM here, not an edge case. Kimi reached the same conclusion
  independently from the same number.

## CRITICAL — `admit()` commits the event before the deliveries, with no transaction (Grok, Gemini)

`admit()` has no `BEGIN IMMEDIATE`. `INSERT OR IGNORE INTO events` autocommits; the
`INSERT INTO deliveries` is gated on `if inserted:`. Kill the process between them and on retry
`inserted == 0`, so **delivery rows are never created and never retried** — applied zero times,
no error, `PublicationReceipt` already returned success on the first call. After 24h it also ages
out of PG replay.

Same gate silently starves a target added after an event was journaled (Gemini, GLM, Kimi).

## HIGH — the ownership claim does not protect the thing it names (all legs)

`ownership_lock` is taken only inside `register_owner` and released immediately; `apply()` never
takes it, and the legacy `save()` — unchanged by this PR — takes no lock at all. `fcntl.flock` is
advisory, so a non-participating legacy writer clobbers the file the claim supposedly owns.
Kimi adds: no `UNIQUE(legacy_path)` on `owners`, so two owners can claim the same file.

## HIGH — `admit()`'s conflict check omits `prob_yes` (Grok, GLM, Kimi)

It compares `outcome`, `realized_pnl_cents`, `realized_value`, `weather_target`,
`realized_source`. A redelivery carrying a CORRECTED probability has the same key, passes the
check, and `INSERT OR IGNORE` keeps the original — so `brier_sum` is computed from the stale
probability permanently. **The field that feeds the accuracy metric is the one not guarded.**

## HIGH — a refused operation leaves no trace (Kimi)

In `classified` mode a genuinely new settlement raises `BaselineRequired`, the `with conn:` block
rolls back, and **no row anywhere records the refusal**. The bus's at-least-once contract is
already satisfied by the invocation, so the only recovery is the 24h replay window. Miss it and
the event is permanently uncounted, with no error, no row, no metric.

## HIGH — digest pre-check can deadlock classified mode forever (Kimi)

The payload-conflict check runs BEFORE the classification check. If baseline tooling seeds
`operations` with `digest=NULL`, then `None != context.payload_digest` is True in Python ->
`ValueError("canonical effect operation payload conflict")` on every classified op, forever.

## (e) The installation that never claims — unanimous

It keeps every legacy defect: non-atomic `path.write_text`, last-writer-wins across books, and a
truncated JSON losing the seen-set so the next 24h replay re-counts everything. **This PR adds no
warning, no metric, no status output, no marker.** Every leg reached the same place: the operator
finds out by accident, or by reconciling against the ledger by hand.

GLM's extra: the legacy key `contract_id|settled_at` means simultaneous settlements of multiple
predictions on one contract have likely been collapsing all along — so the baseline imports a
pre-existing undercount and the new store reproduces it forever. Nothing reconciles against the
ledger anywhere in this design.

## REFUTED — Gemini's CRITICAL "ownership_lock is missing @contextmanager"

False. `@contextmanager` is at line 44 and `from contextlib import contextmanager` at line 15.

**This was MY payload error, not Gemini's misreading.** The excerpt I sent was cut with a `sed`
range starting at the `def` line, which removed the decorator. An excerpt beginning at `def` is
already wrong for Python. Second instance today of a payload-construction error manufacturing a
finding (the first was describing a README row instead of quoting it, on #2256).

## What the legs agreed is SOUND

The `apply()` transaction shape: one `BEGIN IMMEDIATE`, state update and operation record in a
single commit, digest check ordered before the applied check so conflicting redeliveries fail
closed. `register_owner`'s INSERT-OR-IGNORE-then-verify is a clean idempotent claim. Building
`event_key` from prediction identity rather than publication time is the right call for checkpoint
replays — the problem is the other fields it carries and the one it drops.
