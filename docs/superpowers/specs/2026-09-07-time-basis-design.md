# Time basis: a civil day must name its calendar

**Date:** 2026-09-07
**Status:** design, pending operator review
**Scope:** a shared civil-day contract + lint (T0), the four dated defect fixes (T1),
producer liveness on expected-active days (T2), and the retrain-coupled and
already-written-row work that follows (T3–T5).
**Related:** issues #2105–#2111, #2117, #2125, #2128; PRs #2129 (merged), #2134,
#2115, #2145; ADR-029 (to be written by T0).

---

## 1. The defect class

A civil day is a function of two things — an instant and a calendar. Python's
`date` carries the result and discards the calendar. So `datetime.now(UTC).date()`
and `datetime.now(ET).date()` both produce a `date`, they compare equal with `==`,
and nothing at the type level, the lint level, or the review level notices that
they answer different questions.

A 12-agent cross-domain audit on 2026-09-05 filed ten issues. Its headline finding:

> none of the confirmed seams is a precision failure — every one is a *basis*
> mismatch (which calendar, whose clock, which day)

A follow-up inventory of the whole tree (2026-09-07) found the same shape well
beyond those ten:

| finding | count |
|---|---|
| business-day function definitions, weekend-only, none holiday-aware, across 5 files | 6 |
| host-local `date.today()` call sites, across 22 modules | 25 |
| PG sites doing `::date` / `CURRENT_DATE` with no `AT TIME ZONE` | 8 |
| private, unshared "today in ET" helpers, 1–3 callers each | 4 |
| shared civil-day helper importable across subsystems | **0** |
| lint rules covering timezone or date basis, Python side | **0** |

Two consequences are already load-bearing in production code:

* `live_trader.py` compares an ET ticker date against a UTC `::date` and absorbs
  the difference with `BETWEEN %s::date - 1 AND %s::date + 1`. The comment says
  why: *"a late kickoff rolls into the next UTC day."* The padding is a workaround
  for a basis mismatch the code knows about and cannot express.
* `autopilot/live_secondary.py` does the same for NHL.

The padding is the tell. Where a basis mismatch is *known*, the codebase widens a
window until the mismatch stops mattering. Where it is unknown, it silently
produces a wrong answer.

### "Today" is currently three different days, depending on who you ask

Measured on gmk and in CI, 2026-09-07:

| ask | answer | mechanism |
|---|---|---|
| Python, via `date.today()` | **America/New_York** | the host zone; `timedatectl` reports `America/New_York` |
| Postgres, via `::date` / `CURRENT_DATE` | **UTC** | `SHOW TimeZone` returns `UTC` in the container |
| CI, via `date.today()` | **UTC** | no `TZ` is set in any workflow; GitHub Linux runners default to UTC |

So a single process asking "what day is it" gets one answer from Python and a
different one from its own database, for 4–5 hours out of every 24. That is not
a hypothetical: `live_trader.py:5751` compares a Python-derived ET ticker date
against a Postgres `::date` and pads the comparison with `BETWEEN %s::date - 1
AND %s::date + 1`. The padding is not defensive coding — it is the exact width of
the UTC-versus-ET gap, applied because the code cannot say which day it means.

The CI row has its own consequence. Six test files call `date.today()`, so they
evaluate on ET locally and UTC in CI. Between 19:00 and 24:00 Eastern those are
different dates, which makes those tests host-dependent every evening. A test
that passes in both places may be passing for two different reasons.

### Why this is P0 rather than P2

The audit ranked findings by **direction**, and this class is asymmetric:

> a **silencing** error (a live period reported as quiet, a real exposure
> reported as absent) ranks far above a **noise** error, because silencing is
> indistinguishable from a healthy system and noise is not.

Every confirmed instance silences. A truncated weather day cannot record a storm.
A UTC-dated settle asks for a session that does not exist and writes nothing. A
week-1 feature set reports a Week-17 team as having played no games. And the
system's own defense — measurement — is built on the same broken primitive:
producer liveness anchors its window on `datetime.now(UTC).date()` while the
producer it measures runs an ET session.

---

## 2. The contract (ADR-029)

### R1 — Instants are UTC

Storage (`TIMESTAMPTZ`), transport (ISO-8601 with offset), and in-memory
`datetime` are UTC or offset-aware. A naive `datetime` is a bug. This is already
close to true; the ADR states it so R2 has something to stand on.

### R2 — Every civil day names its calendar, at the point of decision

There is no default and there is no ambient one. `civil_day(instant, tz)` is the
only supported way to turn an instant into a `date`. Bare `date.today()` and
`.date()` on an aware datetime become lint failures in `src/` and `scripts/`.

### R3 — The calendar is chosen by the subject of the decision

Not by the host, not by what is convenient, not by what the storage layer uses.

| the decision is about | calendar |
|---|---|
| a Kalshi contract, an NYSE session, a US equity-option expiry, a US sports game day | `America/New_York` |
| a CME settle or pit boundary | `America/Chicago` |
| a weather station's settlement day | that station's own zone (`weather/station_tz.py`) |
| a venue that publishes on UTC (Bybit funding, on-chain) | `UTC` |
| an internal accounting window with no venue (LLM budget, log rotation) | `UTC`, declared as a choice |

ET is the default for US-venue decisions because the venues that actually settle
this system's contracts — Kalshi, NYSE, OCC, the US sports leagues — all key on
it. This is **not** "ET everywhere": the table is the rule, and three of its five
rows are not ET.

---

## 3. The module

### `src/sibyl/temporal/civil.py`

```python
ET = ZoneInfo("America/New_York")
CT = ZoneInfo("America/Chicago")

def civil_day(instant: datetime, tz: tzinfo) -> date:
    """The calendar day `instant` falls on, in `tz`. Raises on a naive instant."""

def today(tz: tzinfo, *, now: datetime | None = None) -> date:
    """Today's civil day in `tz`. `now` is the injectable clock seam."""

def day_bounds(day: date, tz: tzinfo) -> tuple[datetime, datetime]:
    """[start, end) as UTC instants. DST-correct — a spring-forward day is 23h
    long and a fall-back day 25h, resolved through tzdata, never a fixed offset."""

def day_has_closed(day, tz, *, now, margin=timedelta(0)) -> bool | None:
    """True / False / None. Generalizes weather's `local_day_has_closed`:
    None means the instrument cannot answer, and a caller must not collapse it
    into False."""
```

`day_bounds` is what replaces the two hardcoded `_NY_MIDNIGHT_UTC_HOUR = 4`
constants in `positions/nav.py` and `ops_dashboard.py`, which are correct in EDT
and an hour wrong in EST.

### `src/sibyl/temporal/bdays.py`

```python
class DayCount(Enum):
    WEEKDAY = "weekday"   # Mon–Fri; market holidays NOT modelled
    NYSE    = "nyse"      # festina.nyse_calendar.is_trading_day

def business_days_between(a: date, b: date, *, count: DayCount) -> int
def minus_business_days(d: date, n: int, *, count: DayCount) -> date
```

`count` is a required keyword with no default. The six existing definitions
(`monitoring/{accrual_health,incident_digest×2,measurement_health}.py`,
`trading/sleeves/{producer,returns_writer}.py`) all mean `WEEKDAY`; forcing them
to say so is the point, because it makes visible that liveness over a Labor Day
week counts a market holiday as a business day. Whether any of them should become
`NYSE` is a per-call-site question this design does not pre-answer. Note that
`returns_writer`'s copy takes ISO **strings**, not `date` — a seventh signature
variant for the same idea, and the string form is where an unstated basis rides
in.

### Where it lives

`src/sibyl/temporal/` exists only on the unmerged branch of PR #2145. That branch
is now rebased onto main, mergeable, and its replay is clean, so **T0 depends on
#2145 merging first**. If the operator prefers not to merge it yet, the fallback
is `src/sibyl/civil.py` at top level and a later move; the coupling is one import
line.

---

## 4. The type question, and what this design does *not* do

Should `civil_day` return a bare `date`, or a `CivilDay` that carries its basis
and refuses cross-basis comparison?

**For the carrying type:** it makes the bug unrepresentable — the move CLAUDE.md
already blesses for `BinaryPortfolio` / `EventId`, where a double-sided bet on one
event cannot be constructed. The `± 1 day` padding in `live_trader.py` and
`live_secondary.py` is precisely the code a type would have prevented.

**Against:** `date` flows through psycopg2, pandas, JSON and roughly 1,300 files.
A carrying type needs unwrapping at every boundary, and the unwrap is exactly
where the basis gets dropped again — so it buys less than it appears to, at a
very large diff.

**Decision: bare `date`, enforced at the call site by lint, with one exception.**
The ledger / liveness session-day key — where the mixing is currently papered over
with `± 1 day` — gets a `SessionDay = NewType("SessionDay", date)` so a
UTC-derived date cannot be passed where an ET session day is required. mypy
catches it statically at zero runtime cost. Escalate further only if a cross-basis
bug recurs somewhere the lint cannot see.

---

## 5. The lint

Three layers. T0 ships the first two; the third already exists.

1. **ruff `DTZ`** (flake8-datetimez). Catches naive `datetime.now()`,
   `datetime.utcnow()`, `date.today()`, naive `fromtimestamp`. Current config is
   `select = ["E","F","I","W","UP","BLE"]` — no `DTZ`.
2. **`scripts/check_civil_day_basis.py`** — an **AST** check, not a regex, because
   a bare regex invents matches (the timer lint's own first run flagged
   `NaN/anomaly`, `STOP/GO` and `I/O` as IANA zones). It flags `.date()` called on
   the result of `datetime.now(...)` or `.astimezone(...)`, and inside SQL string
   literals, `::date` / `CURRENT_DATE` with no `AT TIME ZONE` in the same
   statement.
3. **`scripts/check_timer_timezones.py`** — the deploy-side twin, merged in #2129.
   The ADR names both so they are understood as one gate with two halves.

### The allowlist is predicates with expiry

Each entry is `(site, reason, until)` and is **re-validated on every run**: a site
that no longer triggers is `STALE` and fails the gate. A reason string cannot fail,
so a plausible sentence must not be able to bless a real defect forever — the same
correction applied to the temporal replay harness's `KNOWN_RESIDUALS` in #2145.

---

## 6. What T0 does and does not change

T0 ships the contract, the two modules, the lint, and an allowlist pinning
today's state. **It does not rewrite the 25 host-local sites.** Each later PR
removes the allowlist entries in its own area, so the ratchet is visible and T0
stays reviewable.

**One deliberate exception.** The six `date.today()` sites that select **option
expiries** — `csp_executor/alpaca_ports.py:86`, `csp_executor/public_ports.py:128`,
`exchanges/ibkr/client.py:760`, `trading/pead_options.py:126`,
`monitoring/options_position_tracker.py:55`,
`domains/equities/options_signals.py:137` — are *accidentally correct* today because
gmk's host zone is ET, which is the right basis for OCC expiries. T0 changes them
to an explicit `today(ET)`: identical behavior on gmk, but no longer contingent on
the host, and no longer a landmine if the host zone changes or the code runs on
the Mac. An accident that is load-bearing should be named before something moves
underneath it.

---

## 6b. The taxonomy that decides what can ship alone

A basis defect in a **model feature** falls into one of three cases, and the case
— not the deadline — decides whether the fix can ship by itself. Verified per
issue, not assumed.

| case | training | serving | fixing serving alone | instances |
|---|---|---|---|---|
| **A. Serve-only** | correct | wrong | **Safe.** The fix makes serving *match* what the model learned. | #2110 NFL week — `trainer.py:145` passes `int(row["week"])`, the real week from `games`; only the live path coerces to `week or 1`. |
| **B. Train/serve consistent** | wrong | wrong the *same* way | **Unsafe.** The model learned the corrupted column and is served the corrupted column, so correcting serving alone *creates* a skew. Needs a retrain. | #2105 gkx (PR #2115 says so in its own body), #2109 crypto expiry, #2108 FF5 |
| **C. Train/serve divergent** | wrong one way | wrong a *different* way | **Unsafe, and worse than B.** The model learned relationship A and is served relationship B. Correcting serving to match training is right only if training's convention is itself right — which must be established, not assumed. | #2111 FOMC |

Case B is why no skew monitor ever fired on the equities defect: train/serve
*consistency* is exactly what those monitors check, and consistent corruption
passes.

Case C is the FOMC situation and it is the one to be careful about. Training uses
R `Date` objects compared **inclusively**, so the meeting day yields 0 for the
whole civil day. Serving uses UTC instants compared **strictly**, so the feature
saturates to its 30-day cap the moment the statement lands. Two different
conventions, both reaching a deployed posterior that lists `days_to_fomc` and
`is_fomc_week` among its features. Making serving inclusive aligns it with
training — but a third question sits underneath: whether whole-civil-day
granularity is the right convention for this feature at all, given the market
reprices within minutes of the release.

**What this means for the Sep 16 deadline.** The `fomc` lane must not simply flip
`>` to `>=` and ship. The minimum honest deliverable before Sep 16 is: establish
which 2026 calendar is correct; decide whether serving should adopt training's
convention or both should move; and if the latter, say plainly that the fix lands
after a retrain and that the Sep 16 meeting will be served on the current, wrong
convention. Shipping a half-fix into a live book against a deadline converts a
silencing defect into a skew defect.

## 7. T1 — the four fixes with dates on them

Each is its own worktree, its own PR, panel-reviewed, TDD from the issue's named
input. Each rebases onto T0 before merge and drops its allowlist entries.

| lane | issue | deadline | why that date | the fix |
|---|---|---|---|---|
| `fomc` | #2111 | **Sep 16** | next FOMC statement; the economics paper book is live | Inclusive comparison, and one calendar shared by training and serving. The R table and `calendar.py` currently disagree about *which days are meetings*, so this is two defects, not one. |
| `nflweek` | #2110 | **Sep 17** | Week 2 opens; the NFL book is live and placing Week-1 orders now | `week or 1` → resolve the week from the ticker's ET date; fail **closed** when unresolvable, matching the legacy path that already does. |
| `mtmdate` | #2107 | none | #2129 already moved the timer to `16:45 America/Chicago`, which accidentally lands the UTC date on the right day | `settlement_date` from the CT session day, not `now(UTC).date()`. Still wrong today on any `Persistent=` catch-up that fires after 00:00Z. |
| `wxgate` | #2106 | built | PR #2134 is complete and green | Panel-review and merge. |

The NFL deadline is real and narrow: `week or 1` is *correct* during Week 1 and
wrong from Week 2 on, so the defect activates on Sep 17 whether or not anyone
touches it.

---

## 8. T2 — task #14, producer liveness on expected-active days

The existing check (`measurement_health.evaluate_producer_liveness`) asks "did the
mark move and were there orders in the last 5 business days?" It cannot tell a
dead producer from a correctly idle one, which is the same gap the temporal layer
was built to close.

After T0 and #2145:

* an **ACTIVE** day with zero mark-delta and zero orders counts toward dead;
* a **QUIET** day does not count, and the reason is recorded;
* an **UNKNOWN** day makes the verdict **unmeasurable** — never `ok`;
* the window is `DayCount.NYSE` for equity-session producers, anchored on
  `today(ET)` rather than `now(UTC).date()`.

The same input feeds `incident_digest`'s dead-producer clock, preserving the
`DEAD_PRODUCER_WINDOW_BDAYS == _DEAD_PRODUCER_BDAYS` equality that is currently
pinned by test rather than by import. TODOS PROD-1 (liveness as an admission
gate) and PROD-2 (attested NAV rows) remain follow-ons, unchanged by this design.

---

## 9. T3–T5 — sequenced after, not in this spec's scope to schedule

* **T3, retrain-coupled.** #2105 (via the built PR #2115), #2109 crypto expiry,
  #2108 FF5 index. All three are train/serve **consistent** corruption: the model
  learned the wrong column and is served the wrong column, so correcting serve
  alone *creates* a skew. #2115's own body says so. These ship with a retrain, and
  #2105 additionally invalidates v7's reported Rank IC and the 0.0563 gate bar,
  which is ADR-028-shaped work.
* **T4, rows already written.** #2125's ~171 materially wrong weather rows, plus
  the separate non-idempotent-settlement defect where one station-day carries two
  different `realized_value`s.
* **T5, operator calls.** #2128 (festina-execute CT vs ET), the kill switch's UTC
  daily-loss day that resets at 20:00 ET mid-slate, the `+4h` NAV offset, and the
  six cron routines whose ET comments hold only in summer.

---

## 10. Testing

* **The module:** both DST transitions (a 23-hour and a 25-hour day), Phoenix
  (no DST), naive input raising, `day_bounds` round-trip, `day_has_closed`
  returning three distinct values that the test asserts are not collapsed.
* **The lint:** its own allowlist expiry and `STALE` re-validation; the
  false-positive classes — a `::date` that *does* carry `AT TIME ZONE`, a
  `.date()` on an already-civil value.
* **Each T1 fix:** the issue's named input as a failing test written first, then
  mutation-tested — break the fix the way the test names it and confirm *that*
  test reddens.
* **A repo-level test** that `DayCount` has no default and that the four old
  business-day copies are gone.

## 11. Risks

**The lint is noisy on first run.** Mitigated by the allowlist pinning current
state: the gate starts green and only new violations fail. The ratchet is the
deliverable, not a clean first run.

**T0 blocks on #2145 merging.** Fallback stated in §3.

**A basis change can move a schedule.** T0 changes no `OnCalendar` and no firing
time. Where a fix would move one (#2128), it is T5 and an operator call.

**"Fix everything to ET" would be a regression.** CME settle is Central, weather
is station-local, Bybit funding is UTC. §2 R3 is the rule precisely because the
single-zone version is wrong.

---

## 12. Verified facts this design rests on

Measured 2026-09-07 against `origin/main`, not quoted from the issues.

| claim | measured |
|---|---|
| `ruff` selects no `DTZ` | `select = ["E", "F", "I", "W", "UP", "BLE"]` |
| business-day definitions | 6, across 5 files; one takes ISO **strings** |
| `date.today()` call sites in `src/` | 25, across 22 modules |
| hardcoded `+4h` "ET" day boundaries | 2 (`positions/nav.py`, `monitoring/ops_dashboard.py`) |
| `days_to_fomc` / `is_fomc_week` in the **deployed** posterior | both present in `models/economics_bayesian_v3/bayesian/posterior.json` |
| the R and Python FOMC calendars disagree | 2026 only: R has `05-06` and `12-16`; Python has `04-29` and `12-09`. 2025 agrees exactly. |
| `src/sibyl/temporal/` on main | absent — it exists only on PR #2145's branch |
| PR #2145 state | rebased onto main 2026-09-07, `MERGEABLE`, replay 6 clean |

### Two consequences of the last two rows

**The next FOMC is 2026-09-16 and both calendars agree on it.** So the date
disagreement is *not* what bites on Sep 16 — the strict `>` saturation is. The
serving feature flips from 0 to its 30-day cap at 18:00 UTC (2pm ET, the statement
release) and holds 30 for the rest of the civil day, telling the model the meeting
is a month away during the six most information-rich hours of the quarter.

**Which 2026 calendar is right is an open question this design does not answer.**
One of the two is wrong and is in use. The `fomc` lane must settle it against the
Federal Reserve's published schedule before changing either file; picking the
Python one because it is the serving path would be assuming the answer.
