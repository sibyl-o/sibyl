# Sports settlement routing and venue finality

Base: `37690b4d2` (#2255 temporary IPC test isolation). Bounded change to factory
sports settlement closures and their shared Kalshi result reader. No database
migration, historical row rewrite, live settlement, network probe, trade or
process restart is part of this work.

## Findings and behavior

The previous helper called `get_contract`, whose parsed dataclass drops venue
status and settlement timestamps, and accepted any yes/no result. NHL dropped
puck lines and totals and never fell back when the dated game row was absent,
rescheduled or unfinished. NFL dropped spreads/totals; its capped fallback
selected the same first 50 sorted IDs every pass while those remained pending.
MLB's fallback had no bound.

The shared helper now calls the actual `KalshiClient.get_market` listing path.
It requires the exact requested ticker, `status=finalized`, a yes/no result and a
valid timezone-aware settlement timestamp no later than now. An explicitly
nonbinary market type is refused. If a settlement payout is supplied, finite
Decimal comparison must agree with the result (YES=1 dollar; NO=0 dollars).
Contradictory, scalar, refund-like or malformed evidence remains unresolved.
Only `ContractNotFoundError` enters the separate `gone` set; transport errors
never become evidence the market is absent.

The primary source is Kalshi's [official OpenAPI schema](https://docs.kalshi.com/openapi.yaml)
(downloaded for this audit on 2026-09-17 by the coordinating agent), alongside
[Get Market](https://docs.kalshi.com/api-reference/market/get-market). Its lifecycle
includes determined/disputed/amended before finalized; payout can be populated
at determination, whereas settlement timestamp describes completed settlement.
The local source artifact is `/private/tmp/kalshi-openapi-20260917.yaml`. The schema
is not copied into the repository.

Sports routing preserves existing DB moneyline rules and season-futures policy
(NFL waits for its recorded Super Bowl final, NHL queries its recognized futures,
MLB futures remain unsupported). NHL stale moneylines and parsed puck lines/totals
can resolve through official final results. Narrow dated NFL/NHL/MLB
`SPREAD`/`TOTAL` aliases can use the same path after a valid game date plus the
two-day lookup grace on the explicit Kalshi Eastern calendar. This avoids
querying a game one civil day early near UTC midnight. The alias parser identifies lookup eligibility;
it does not derive the payout or claim the external market exists. Exact returned
ticker and finality still supply that evidence.

Already parsed dateless NFL/MLB spread/total contracts may enter the bounded venue
lookup directly. No game date is invented and no score spread is reconstructed.
Malformed or unrelated ticker families remain outside this routing contract.
Recognized unresolved IDs, including those awaiting grace/finality or sitting
outside this pass's query budget, return explicit `SettlementBatch.pending` so a
forecast sweep does not count them as unresolvable misses. Returned settlement IDs
are filtered to this call's requested batch.

Each closure has its own sorted-ID cursor and fetches at most 50 venue markets per
pass. Advancing past the last selected ID prevents a permanently pending prefix
from starving later IDs. The cursor is in memory, not restart durable. A process
that continually restarts before advancing can still delay later items; no
cross-process fairness claim is made.

## Verification

The initial run produced 32 failures/8 passes. One new wrong-ticker fixture had a
keyword collision; after correcting it, the original helper was independently
re-executed against that fixture and reproduced the actual false acceptance
(`/private/tmp/sports-wrongticker-red.log`). The other red cases covered premature
results, timestamp/payout rejection, dropped routing, foreign result IDs,
explicit pending, and existing NFL first-50 starvation.

Tests patch only the official client's transport and auth factory, exercising the
real listing parser and settler closures without credentials, network or a real
DB. More than 100 contracts per sport verify the query cap and reachability after
three passes while the first 50 remain determined. Focused tests also cover
stale/rescheduled NHL rows, unchanged moneyline/futures behavior, dateless price
contracts, invalid/future dates, and genuine 404 versus transport errors.

Exact frozen checks and full gate evidence follow below.

## Limits

This does not replace existing score-based moneyline policy with venue-only
settlement, migrate already settled rows, add scalar/refund accounting, or add
new MLB futures policy. A missing/malformed venue timestamp is deliberately held
for future proof. DB query exceptions retain pending work; they do not imply a
venue outcome. Existing crypto point-spot fallback after an unresolved shared
helper result remains separate code and is not made authoritative by this change.
The factory's optional subscriber manifests and durable callback side effects
belong to separate draft slices.

## Final local gate

`just pre-push` exited **0** with `BASE_REF=37690b4d`, the shared project venv,
worktree-first PYTHONPATH, offline dependency resolution and the local SDK/linker
environment. Raw log: `/private/tmp/sports-settlement-prepush-final.log`.

- Ruff and format checks passed repository-wide; mypy passed the changed factory.
- Scoped CLI suite: **844 passed, 1 skipped** in 20.07 seconds, including the final
  Eastern-day boundary regression. Earlier focused sports/helper suite:
  **120 passed** in 1.91 seconds (`/private/tmp/sports-settlement-focused-final.log`).
- Config, civil-day/timezone, migration safety, wiring, documentation, drift and
  remaining static checks passed; session/hook guards **88 passed**.
- OCaml build and test gate passed. Linker emitted existing stale Homebrew search
  path warnings while resolving libraries through the supplied valid paths.

The first gate attempts caught a long comment and the new unnamed civil-day
conversion. Both were repaired before the final complete gate; the cutoff now
uses `Basis.KALSHI_ET` consistently for all three sports lookup paths.
Independent source review remains required before draft publication by root.
