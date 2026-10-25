# Changelog

All notable changes to Sibyl since the v0.2.0 baseline. Sibyl is a private,
closed-source prediction-market and equity trading system; SemVer here tracks
**operational stability** (production hardening, autonomous-operation guarantees)
rather than public API contracts.

Format inspired by [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
Categories: **Added** / **Changed** / **Deprecated** / **Removed** / **Fixed**
/ **Security** / **Hardening** / **Infrastructure** / **Models**.

The v0.2.0 and v0.3.0 entries are backfilled from the GitHub release notes
(`gh release view v0.2.0` / `gh release view v0.3.0`) so this file is the
single source of truth going forward.

---

## [Unreleased]

**Theme:** v1.1.1 is the weather release. ADR-026 set the v1.1 bar (accepted 2026-07-24).
Its Amendment 2026-09-17 redefined v1.1 on reality contact: four preconditions, R1–R4,
tie a domain's measurements to the venue's own record of what settled, and the nine
M-criteria count only on a domain that passes all four. Its Amendment 2026-09-26
(accepted 2026-09-27) ships the v1.1 line per anchored domain: **weather is v1.1.1, and
no v1.1.0 is cut** (`docs/RELEASE.md`).

This section covers everything merged since v1.0.0 (2026-06-15). It was curated on
2026-10-06 against `8ab5591ee`; PRs merged after that add their own entries. Every entry
cites the PRs it rests on.

### Release definition (ADR-026)

- **ADR-026, the v1.1 readiness bar**, with a `--v11` mode for the release check (#1388).
  Accepted 2026-07-24 (#1457), with its §Re-deferrals table as the disposition record for
  what v1.0 pushed to v1.1.
- **Amendment 2026-09-17: v1.1 is redefined on reality contact** (#2278, which also adds
  ADR-031 and a note to ADR-006). M1–M9 are demoted from criteria to consequences, and an
  M-verdict over a domain that has not passed R1–R4 is VOID, never a FAIL:
  - **R1**, an independent record of the venue's determination;
  - **R2**, settled-outcome provenance;
  - **R3**, account reconciliation;
  - **R4**, every settlement-rule branch driven through the scorer.
- **Amendment 2026-09-23: R2 is redefined** (#2317). Once weather copies the venue's
  verdict into `outcome` (#2313), "our outcome agrees with the determination" is true by
  construction. R2 becomes four sub-criteria over the 30 days before the look: R2a (every
  inherited outcome has a capture behind it and equals it), R2b (no fully settled event
  has more than one YES), R2c (every derived outcome agrees, tolerance zero) and R2d (the
  scored observation equals the venue's published scalar). R2d gates the metrics built on
  the scalar, not R2: without it they are VOID. The queries are
  `docs/adr/026-r2-weather.sql`.
- **Amendment 2026-09-26: the v1.1 line ships per anchored domain, and v1.1.1 is weather**
  (#2391; accepted 2026-09-27). The operator rebound v1.1 to weather; the per-criterion
  rulings are the operator's or tau's (the PM session), as the amendment attributes each.
  - The M-criteria bound to options and mlb are rebound to weather, since neither of those
    domains can anchor. Weather anchors only when R1–R4 all pass.
  - **M1:** the newest bar-v3 weekly run judged at least one family θ (`judged.method`
    `maxstat` or `bonferroni`). A family θ active for two or more completed eligible runs
    with zero scored rounds FAILs, even if later retired.
  - **M2:** the family matrix covers K/K digests, judged by `maxstat`, on at least 10
    paired events. **M3:** the run's K equals the registry's family trial count, at least
    12.
  - **M4** (operator: no serving): a bar-v3 auto-promotion confirmed at the first archived
    look-1 record, DRIFT-checked. RSI S3 serving is not required.
  - **M5:** the release domain only. Every ledger-level check folds; only the scalar-basis
    `crps` series' series-level checks are left out while that metric is VOID.
  - **M6:** the release is 1.1.1. **M9:** the amendment's own status line must read
    Accepted and quote the operator.
  - **R3 for a paper-only domain:** leg (b), positions on finalized markets, and the
    all-history cash identity. Leg (a), the venue's statement, is a named NOT APPLICABLE
    limit, re-armed by a live book.
  - **Five named relaxations**, each with its decider and restore condition: R3 leg (a) for
    paper; M4 without serving; M5 without the `crps` series; M5 narrowed to the release
    domain; M2's floor at 10 paired events.
  - **Anti-rot:** a later v1.1.x cut re-verifies R1–R4 and M5 on every domain an earlier
    v1.1.x shipped on.
  - Open for the operator: whether a fix-only release after v1.1.1 takes the next patch
    number. The `docs/ROADMAP.md` v1.1 exit is restated to match.
- **Erratum 2026-09-30: the venue's settled-market history is archived, not erased**
  (#2421, in ADR-026 and ADR-031). A settled Kalshi market eventually answers 404 on the
  live endpoint, but `/trade-api/v2/historical/markets` still serves its final state;
  `docs/VENUE_FACTS.md` and `docs/adr/evidence/2026-09-30-kalshi-archive.md` record what
  was fetched. No criterion's text changes. The operator accepted the correction on
  2026-10-06 ("Yes, accept both"), together with low-volume lookups of the archive from
  gmk when a live market page has vanished. Both ADRs' errata record the acceptance, and
  the policy is recorded on issue #2420.

### Release tooling: `just release-check-v11`

- **R1–R4 are scored before M1–M9** (#2327). One row per criterion per domain, then an
  `ANCHOR` row (R1–R4 PASS on at least one domain), then M1–M9 as consequences: an
  M-criterion bound to an unanchored domain reads VOID and holds the verdict at NOT READY.
  R1 reads determination coverage from `check_determination_agreement.py`; R2 runs
  `docs/adr/026-r2-weather.sql` exactly as committed, read-only on production.
  `sync_release_gate.py` now treats the scorecard's VERDICT line as a ceiling on the
  Release Ladder board, and a table line it cannot parse caps the board at SKIP.
- **v1.1.1 is scored on weather** (#2415). One release table (`V11_RELEASES`), pinned to
  the ADR's binding table; `--release` picks a release. M1–M3 read weather through one
  read-only gmk probe (`scripts/check_v111_weather.py`, run from HEAD's blob), which reads
  a `family_run` record each weekly bar-v3 run now archives. The released bindings
  (`M1/options`, `M2/options`, `M4/mlb`) print uncounted and no longer run.
- **M4 reads weather** (#2435). The same probe finds a gate-made bar-v3 promotion
  (`paired_gate_pass`, written by `auto:tournament`), its trial frozen at the flip with
  metric `weather_event_brier_look1`, and its first archived look-1 record reading
  `pass_superiority`, recomputed from the ledger by `weather_live_comparison`. A mismatch is
  DRIFT, a FAIL and never a re-decision.
- **R3/weather has an instrument**, `scripts/check_r3.py` (#2441). It grades the two paper
  weather books on leg (b) per settle over 30 days, positions held on markets the venue
  has finalized, and the all-history cash identity. The floor is at least 60 reconciled
  settles on at least 7 UTC dates; a market not yet final counts neither way until
  `VENUE_SETTLEMENT_BOUND` (10 days after the target day), then FAILs. The scorecard runs
  the copy deployed on gmk, read-only, and reads NOT INSTRUMENTED until it is deployed
  there.
- **R4/weather is derived from the R4 fixture registry** (#2454), not a hard-coded string.
  `scripts/check_r4.py` reads the R4 files' `EXPECTED_XFAILS` from HEAD's blobs by AST and
  reads FAIL naming each unhandled branch and its issue, PASS at zero, and NOT
  INSTRUMENTED only if the registry is absent; anything it cannot read is a FAIL. The
  branches it named were fixed by B3 #2462, B4 #2449, B6 #2469, B8 #2460 and B9 #2471;
  `scripts/check_r4.py --ref 8ab5591ee` reads PASS. Every other domain keeps a NOT
  INSTRUMENTED R4 row.
- **R2d no longer errors on prose in the venue's scalar** (#2482). The venue has written
  text into `expiration_value`, and one such capture errored R2d's whole statement, which
  left R2 unmeasured and the R2/weather row FAIL. R2d now casts the value only when it is
  a number, and counts the rest.
- Scorecard reliability: C10 reads the drift checker's JSON report, so a checker that
  could not run is SKIP, never drift (#2377); M4 reports "no MLB model in production" as
  FAIL, not an ssh SKIP (#2342); the nightly gate sync runs the scorecard locally on gmk,
  and an unreachable host names its cause (#2431); `sync_release_gate.py` talks to `gh api
  graphql` (#1645).
- Six ADR-026 accrual clocks in the 9am digest (#1620), and a GitHub Projects +
  Milestones dev dashboard (#1622).

### The weather RSI loop and its gates

- **The tournament is scored on the venue's verdict** (#2321), not on our settler's
  `validator_outcomes.jsonl`, where 797 of 1,752 weather rows with a `yes_prob` disagreed
  with Kalshi. It scores by **event**, not by leg (RSI PR-3a, #2334): a daily-high ladder
  is one outcome, so the DSR's `n_observations` counts events.
- **One pre-registered promotion bar** (RSI PR-2, #2331). `PromotionBar` is frozen and
  digested; one 0.02 margin feeds the lead streak, the soft flag and the strict gate, and
  an unscored challenger is INSUFFICIENT, not FAIL.
- **A challenger is an executable, replayable transform** of the `weather_baseline`
  cohort's pre-settlement records (RSI PR-4, #2343): p′ = σ(a·logit(p_inc) +
  b·logit(mid_yes)), forward-only, named by a digest of its family, θ and code. The
  baseline cohort itself is recorded unselected, with its two-sided quote (#2014).
- **The committed challenger family** (RSI PR-5, #2344): `--register-weather-family`
  registers exactly `FAMILY_THETAS_V1` (12 θ, bound by a sha) idempotently, and the
  weather deflation counts every θ ever tried. Family θ are exempt from auto-prune (#2352)
  and from the keep-5 experimental trim (#2467).
- **The paired, event-level promotion gate, bar v3** (RSI PR-3b, #2372): a per-round
  family-corrected lower bound (studentized max-statistic over one joint event bootstrap,
  Bonferroni over K as the fail-closed fallback), a spaced streak over disjoint event
  sets, and an evidence floor. The round record is order-independent (#2381), the
  archived verdict records the round G2 judged, pass or fail (#2383), a re-run is judged
  on its latest record and `round_at` is stored as UTC (#2386).
- **The live gate confirms a promoted θ at look-1** (RSI S2′, #2379), on cohort cells
  recorded strictly after the trial's frozen flip; a dry run's look-1 says it is one
  (#2388). Under `live_gate_mode = "mandatory"`, no live verdict means no promotion, for
  every domain (#2329).
- **Promotion to shadow is experimental-only and frozen while a look is in flight**
  (RSI S3-pre, #2410): every passer is withheld while the shadow tier holds a θ, and a
  read that raises withholds. Migration 072 adds an append-only look-1 decision store and
  conditional registry transitions, and the weather flip is transactional (RSI S3a-1,
  #2428). The single-look canary acts on the first durable look-1 decision, moving a θ
  shadow → `paper_active`, with no automatic production write (RSI S3a-2a, #2452). A
  repeated infrastructure failure at a flip pages instead of hiding as INSUFFICIENT
  (#2448).
- **Round hygiene:** a weekly round with no bar to judge against refuses and names the
  baseline to seed (#2439); weather refuses ticket mode, so only the weekly `--all-active`
  round touches its state (#2423); a pre-cutoff pass takes a leg only if its quote was
  observed before the forecast cutoff (#2440), and the legs already written with a
  post-cutoff quote are quarantined (#2438).
- **The weather-round straddle tripwire** (#2451): `sibyl doctor run --probe
  weather_straddle` (read-only, also in the daily digest) finds events whose legs settle
  on both sides of a Monday round's `as_of`, which would cost the older round. A
  `sibyl-weather-straddle.timer` runs it before each round and pages with the hours left.
- **The weather books:** the ensemble book runs its own forecast sweep (#2356), its four
  NO-trading children emit a side-relative `model_prob` and stamp P(YES) (#2412), and it
  no longer runs `tail_harvester`, which priced the ticker letter (#2468).
- **Weather v4 research**, kept off the v3 loop: a series-keyed table of the venue's
  settlement stations, pinned to its own rules text and the NWS station records, with a
  daily venue-rules reality check (#2453); a Kalshi-free forward capture runs on gmk as a
  daily user timer and writes no table (#2472).

### Reality contact: the venue's verdict, captured and settled on (ADR-031)

- **ADR-031: assert against reality, not only against ourselves** (#2278). The
  `sibyl.reality` package records the venue's own determination in `venue_determination`,
  independently of the parser that priced the contract, and
  `scripts/check_determination_agreement.py` compares our outcome with it. Its
  independence from the settle path is an allowlist AST check plus a runtime tripwire
  (#2425).
- **The ticker letter never encoded direction.** Weather reads its contract geometry from
  the venue (`strike_type`, `floor_strike`, `cap_strike`; agreement 48% → 85%, #2289),
  the scoring population was corrected to the venue's verdict (2,551 rows corrected, 2,447
  quarantined, #2291), and the settler settles on the venue's determination (#2313); the
  old settler was wrong about 46% of the time, not "about 5%" (#2320). Crypto refuses a
  ticker letter as a direction (#2297), prices a `between` band as the mass inside it
  (#2306), and flags a ladder whose mass does not sum to one (#2308).
- **The venue's scalar:** `expiration_value` is captured (#2296) and pinned as opaque venue
  text, with the bytes that break a naive parse archived (#2310).
- **Capture until final, and keep asking:** a market is asked about until the venue
  finalizes it (#2326); a held position is asked about too (#2351); a late verdict is
  asked for up to the venue's settlement bound (#2449); a finalized market is asked again
  so a post-settlement change is seen (#2460); on a live 404 the capture asks the venue's
  archive of settled markets, and records which endpoint answered (#2433).
- **Settlement-rule branches (R4):** every enumerated branch is driven through the scorer
  on the venue's own committed bytes (#2429). A "last fair price" settle is booked at the
  venue's price (migration 073, #2462); a market under the venue's outcome review is never
  settled or labelled on its pre-review verdict (#2469); each capture keeps the station and
  source text its market names, and a daily check reads them back (migration 074, #2471).
- **The settle path and the ledger:** a position settled on the venue's verdict records
  `settle_reason` (#2355); a position settle may upgrade another book's observe-only sweep
  settle (#2360); identity recovery is scoped to the settling book's own model (#2367);
  each book persists its signal registry (#2369, #2408) and its settlement retry file
  (#2430) to its own file. An operator script can quarantine the 26 rows the ensemble book
  borrowed (#2387), and the weather paper books are restated on the venue's verdict
  with their bankrolls re-seeded (#2400).
- **`prob_convention`:** every `alpha_event_ledger` row declares which event
  `predicted_prob` is a probability of (migration 071, #2330), provable history is
  backfilled by an operator tool (#2340), and directional exits stamp their P(YES) and
  report a side-relative `model_prob` (#2426).
- **`realized_value`:** MLB and NFL fill it from the box score (#2281), and the NFL book is
  scored on a timer (#2305).
- **Civil days (ADR-029):** a civil day must name its calendar, with a CI ratchet
  (#2149); weather settles on the station-local day (#2134) and its readers stop deriving
  the day from UTC (#2246); MLB `game_date` is the game's local day (#2159); the daily-loss
  budget resets on each book's own civil day (#2163); every `OnCalendar` names its zone
  (#2129, #2245); the time-basis tests also run under a UTC clock (#2188).

### Exchanges and Kalshi

- **Kalshi:** the determination capture asks the archive endpoint
  (`/trade-api/v2/historical/markets`) when a live market page answers 404 (#2433); NFL
  scans `KXNFLGAME` (#2000) and translates Kalshi team codes for the kickoff lookup
  (#2004); KXGDP settlement and the release-date ticker form (#1380); weather city codes
  and the series list (#1379); `KXMLBGAME` start time resolved as UTC from ET (#1343);
  crypto evening events keep their day across ET→UTC (#1355); a record-only NFL
  player-props ladder observer (#2013).
- **New adapters:** Tradier, equities and options (#1192); Ironbeam, CME futures
  execution without a daemon (#1160); Public.com options data for the CSP executor
  (#1157).
- **Exchange tests against the vendor's contract:** `MockTransport` fails closed on an
  unmatched route (#1901); captured Alpaca fixtures and contract tests (#1903); a typed
  broker seam with a conformance bridge (#1917); Alpaca quote-feed outages are loud
  (#1094).

### Data and capture

- Crypto: order-book capture moved from Bybit to Kraken after a US geo-block (#1195,
  #1197), with restart-safe trade dedup (#1233); real Kalshi quotes for the paper book
  (#1194); LLM signal snapshots persisted for challenger training (#1425, #1428); a
  CryptoCompare rate-limit tripwire (#1442).
- Basis harvest: the CF Benchmarks RTI page parse (#1780), the futures quote path's tick
  (#1383), and a contemporaneous BRR tracking gate (#1806).
- Odds: an MLB historical opening-odds backfill (#1299); NFL odds drop the unused `h2h`
  market (#1258); The Odds API free tier is paced to last the month (#1038).
- MLB Statcast ingests real whiff/chase/sprint values (#1042) and fails closed on schema
  drift (#1166). Weather observations fall back to the IEM archive when aged (#1390).
- Equities: the SIP re-ingest (#1644); the FMP fundamentals look-ahead leak is closed
  (#1213).
- A data-layer audit (131 findings) and its remediation (#1635); a producer census in CI
  catches a consumer whose only producer cannot reach its domain (#2037).
- Economics: the FRED macro fallback fetches and closes in one event loop and never logs
  the key (#2354); `@production` is resolved before the model sees it (#2409).

### Measurement, promotion and the research loop (ADR-021)

- **ADR-021, the measurement-first flywheel** (#1106): the "autonomous learning flywheel"
  is relabelled honestly (#1107); Hermes procedural-memory self-improvement is
  quarantined (#1109); the deterministic under-used-feature sweep is off by default
  (#1110); the DSR/overfitting gate is fail-closed (#1113).
- **The alpha event ledger** with a provenance mint (#1115), unified per-model series and
  a paired challenger-vs-incumbent read path (#1125, #1126), a live-settled confirmation
  gate (#1127), an operator verdict surface (#1128), observe-only measurement-health
  invariants (#1134, #1138), signal settlement for every settler-resolvable domain
  (#1158), a quarantine flag that keeps contaminated rows out of measurement (migration
  052, #1338), and scoring moved off the settlement bus (#1598).
- **Promotion:** an autonomous sports promotion gate (#1049); a `paper_active` registry
  status with confirm and demotion edges (#1406, #1415); ADR-025's look-1 market-baseline
  check, forward gate and min-incumbent window (#1362, #1374); the promotion gate fired its
  first verdict (#1756); a regime-keyed `research_verdicts` archive (#1992, #1993, #1994).
- **Rebaselines:** NFL (ADR-024, #1265), MLB and NHL (ADR-025, #1298) and equities
  (ADR-028, #1644: the deployed v7 artifact's rank IC is 0.0474, and challengers face the
  gate bar 0.0563 / IR 1.88). ADR-023 adds the fast-domain honesty layer (#1225); ADR-027
  sets the satellite mandate, alpha over capital preservation (#1585).
- **The RSI two-arm experiment lane:** the harness (#1769) and its preregistered
  amendments A2–A9, among them A6's frozen derivation pipeline (#1928), A7's instrument
  (signed in #1941, built from P-A7-1, #1943, to P-A7-7b, #1957), A8's re-gate instrument
  (#1991) and A9's C4 calibration (#2093, #2097, #2120, #2133).
- **Honest ADR-005 §5 gate:** "≥5 diverse DL experts" now requires the cohort's mean
  pairwise prediction correlation below `SIBYL_ADR005_DIVERSITY_MAX_CORR` (default 0.95),
  fail-closed, for all three §5 consumers (#972). The live v17 cohort measured 0.987, so
  the gate holds.

### Equities

- **Integrity block:** the walk-forward split purges overlapping labels at its seams
  (#954), and a val_cal→test purge that cannot clean the calibration set raises
  `PurgeInfeasibleError` instead of returning the leaky set (#2242); no recorded v7/v8
  metric changes, because cross-sectional presets fit no calibration map. The tournament's
  DSR uses the effective number of independent rounds (#959). Its trial count was made
  cumulative (#961), then replaced by the capped concurrent count, with the cumulative
  counter kept for reporting (#1142). Per-ticker sample-uniqueness weights are opt-in
  (#958).
- **Challenger generation:** `feature_additions` challengers train on demand (#964); the
  synthesizer proposes catalog-grounded, computable features (#965); the anomaly arm
  emits computable challengers (#968); pointwise formula-expression features ship behind
  `SIBYL_EQUITIES_FORMULA_CHALLENGERS=1` (#970); auto-promotion stamps a complete evidence
  trail (#1395).
- **Data correctness:** returns pair with the same session's market return (#2115); FF5
  residualization names its basis and no longer silently skips every row (#2201); the
  Festina decision price is the most recently completed session's close, not the one
  before (#2164), and the 1,816 rows written on the earlier close are quarantined (#2184);
  a draw records the feature-code regime that computed it (#2160); the equities gate binds
  to the recipe (#2086); the revalidation gate invokes a command that exists, its
  thresholds are restated on the ADR-028 basis, and a run that never happened reads
  BROKEN, not HALT (#2091).

### Derivatives and risk

- **`Heston.fourier_price` returns `None` for some deep-ITM calls** that used to return a
  number (#2211). The no-arbitrage envelope refuses any price outside the static bounds,
  and far from the money the 32-node Gauss-Laguerre quadrature was pricing below
  discounted intrinsic. The refusal is non-monotonic in strike, so a strike sweep can see
  intermittent `None`. Callers already handle `option`, but a quote may now be absent.
  #2303 corrects ten wrong nodes in that table, which shrinks the region without
  eliminating it.
- Numerical audits: contract units in accounting and hedging (#2210), volatility-surface
  math (#2212), tail-risk formulas and execution-volume math (#2209).
- Risk: the CVaR gate's VaR inverts the POT survival with n/k, not k/n (#2307); the
  boot-time desync guard no longer rebases the drawdown high-water mark down (#2254); a
  tripped kill switch stops orders, never observation (#2392); FeatureHealth no longer
  counts NaN/inf as healthy (#1209); dx risk fractions are fractions (#1863); the copy book
  runs with a risk ladder or stops (#2186); sleeves have an aggregate open-risk cap
  (#1891).
- dx-paper: the startup pre-flight can clear the latch it minted (#2199); the unit suite
  no longer overwrites the live Festina IPC (#2255); the CSP loop folds into a Python
  executor (ADR-022, #1150).

### Ops, monitoring and CI

- **`sibyl doctor`** (#1609), its scheduled health probes (#1996), the `sibyl doctor state`
  live-state oracle injected at session start (#2171), and an empty-but-successful
  `systemctl show` read as UNMEASURED (#2200).
- **Incidents:** a PG-backed incident core, GitHub-issue projection and Slack actions,
  flag-gated (#1467, #1475, #1528), and two issue floods closed: signature coalescing
  (#1544) and set membership in the signature (#2247).
- **Fleet:** 86 units moved to `User=sibyl` (#2127); an external dead-man's switch (#1378);
  an `OnFailure` alert template (#1377); a live config may not have a twin (#2075), and one
  checkpoint file has one owner (#2407); the econ-mm and weather-fx paper loops ping their
  watchdog (#2424).
- **CI:** the non-domains test job runs as 3 shards balanced by measured duration (#2458);
  the uv lock gate is no longer vacuous (#1833); a preregistration collision check
  (#2119); an out-of-band runner census (#2074); the disk probe measures Docker (#2192).
- **Agent context:** `CLAUDE.md` is a pointer file (ADR-030, #2168), with enforcement hooks
  and a generated module map (#2169).
- **Dashboard:** the Pulse design system across the portal, from Wave 0 (#1266) to Wave 3
  (#1295), and an honesty remediation that reports real capital (#1397).
- **Backup and DR:** a weekly encrypted DB backup to GitHub Release assets (#1259); the
  restore drill's false pass fixed (#1321); the offsite seed verified (#1325).

### Security and dependencies

- Secrets: the expert panel's Gemini key travels in a header, never a URL (#2364); six live
  credential values redacted (#1570); secret-leak hardening (#1464).
- CVE floors and bumps: urllib3 2.8.0 (#2442), soupsieve 2.9.0 (#2288), h2 4.4.1 (#1733),
  cryptography 50.0.0 (#1694), pillow, setuptools and torch (#1455).

### Fixed (other domains)

- NFL spread sign (PR pending): the backtest added nflverse `games.spread_close`
  (positive = home favored) to the margin, which is the sportsbook rule, so Game Outcome
  v2's 2025 regular season read 73.9% against the spread instead of 48.3% (131-140-1).
  Every NFL ATS, edge and Kelly figure the backtest computed before the fix is void (the
  autopilot's walk-forward discarded them, and the CLI that prints them had never run).
  Spreads are now
  graded through `domains/nfl/spread_convention.py`, pinned to real games, and a push is
  no longer a loss. `scripts/check_spread_sign_convention.py` rejects, in NFL code, the
  spellings of the sportsbook rule that have shipped and their reversed and comparison
  forms, in pre-commit, `just pre-push` and CI. The backtest checks every test season's
  lines against the moneyline favorite before the first fold trains and refuses the run
  if one disagrees, and a test season without completed games no longer aborts the run.
  The bundled `game_outcome_v2` is marked do-not-deploy.
- NFL CLI (PR pending): `sibyl backtest nfl` and `sibyl calibrate nfl` never ran. Both
  were added on 2026-02-21 importing `sibyl.domains.nfl.database`, which never existed, so
  each failed with ModuleNotFoundError (the 2026-04-11 CLI split only moved them). Both now
  import `sibyl.domains.nfl.db` and build the database from the environment.
- NFL news (PR pending): an article is stored under a (season, week) only if it was
  published by that week's last kickoff, and `backfill` no longer files articles published
  after the season's last regular-season kickoff under week 1. devdb01 held 66 rows stamped
  2024 week 1 that were published in February 2026. This changes what
  `sibyl-ingest-news.timer` (`--backfill`, every 2 h) writes: in season, articles from a
  week's last kickoff to about Wednesday 00:00 UTC go to the next week, and from the last
  regular-season kickoff until 1 September or the next season's schedule load, whichever
  is later, it stores nothing. From 1 September until that schedule loads, that refuses
  pre-season articles the old code filed under the new season's week 1. The NFL training jobs read `semantic_news`, so their
  `sem_*` inputs change with it. The window bounds the week, not each team's game;
  per-game look-ahead stays open until `semantic_features` reads as of kickoff.
- Crypto: the trained feature vector keeps the ET expiry hour the parser resolved (#2243);
  the IV percent-vs-fraction bug (#1217).
- Economics: a Fed "hold" must come from the Fed, not the publication lag (#2162), and
  FOMC features are served as training computed them (#2152).
- Sports: MLB and NHL leakage removed (#1279, #1286); NHL's Oct–Dec season label (#1275);
  NFL market features use opening lines only (#1248) and calibration is the final
  transform (#1252); NFL season and week come from the schedule (#2147); the sports cohort
  shadow daemons produce again (#2350).
- Memory: a `TTLCache` leak of about 11 GB per process (#1586), and a 2.34 GB decisions
  ledger no longer loaded per daemon (#1607).
- Tests may not write production: ambient mutating SQL and ledger writes are refused under
  pytest (#1568, #1580), and the autopilot audit trail stays out of the checkout under test
  (#2335).

### Removed

- The stale `equities_v8c` soak/canary units (#966).
- Weather: the unwired straddle strategy (#2045) and the retired `paper_weather_v2.toml`
  (#2407).
- The v17 crypto shadow cohort (#1422) and three dud R strategies (#1450).
- Dune's root `_build` tree, untracked (#2311).

---

## [1.0.0] — 2026-06-15

**Theme:** v0.4.0's 7-domain autonomous platform → GA-grade operations.
The 30-day production soak ran on gmk while the release machinery became
mechanical (`just release-check` runs all 12 ADR-006 gates), the learning
flywheel started actually spinning per-domain (settlement pollers fueling
binary tournaments), the derivatives layer grew its Phase-3 D0 hedging
substrate (Intent-Ack wire contract, canonical book, net-Greeks caps),
dashboards switched to money-truth sources, and the autonomous dev loop
(TODOS → dispatch → PR → safe-path auto-merge) took over routine work.

**674 commits, 3,313 files changed, +188K / −274K lines** across ~3.5 weeks
(v0.4.0 2026-05-16 → cut).

### By the numbers

| | v0.4.0 | v1.0.0 | Δ |
|---|---|---|---|
| Domains | 7 | 7 | — |
| Exchanges | 6 | 6 | — |
| Python source files | 946 | 1,075 | +129 |
| OCaml lib+test files | 199 | 225 | +26 |
| R files | 39 | 43 | +4 |
| Source LOC | ~302K | ~347K | +45K |
| Unit tests collected | 19,902 | 22,516 | +2,614 |
| Integration tests | 613 | 613+ | — |
| Alembic migrations | 19 | 36 | +17 |
| Deploy systemd units | 294 | 407 (224 system / 183 user) | +113 |
| ADRs | 5 | 15 | +10 |
| Models in registry | 99 (JSON) | 148 (PG is SoT, ADR-011) | +49 |
| Research items | 407 | ~408 | +1 |
| DL experts (ADR-005 §5 count gate) | 0 | 5 (v17 cohort) | +5 |

### Added — GA release machinery (ADR-006)

- **`just release-check`** (#816). `scripts/verify_release_criteria.sh`
  runs all twelve C-criteria verification checks and prints a
  PASS/FAIL/WARN/SKIP scorecard; gmk-side halves ssh-wrap and SKIP when
  unreachable (never fake-PASS). ADR-006 C2/C3/C4/C6/C7 verification
  cells de-drifted to mechanically checkable forms.
- **Env backup split — postmortem P1-5 closed** (#817). Borg archives a
  0600 root:root mirror (`/etc/sibyl/env.backup-only`, refreshed
  sync-on-backup) and excludes the runtime `/etc/sibyl/env` (0640
  root:sibyl) whose chmod caused the 2026-05-13 102-unit outage.
  Restore runbooks gained the recreate-runtime-copy step.
- **GA gate de-drift.** Created the `incident-p0`/`incident-p1`/`P1-C`
  labels that C4/C5 query — they were absent, so those gates passed
  vacuously. C5's mtime-based check → filing-date + incident-issue query.
- **`/api/portal/v1_release_clock`** — C4 halt-streak + C5 soak-day
  dashboard card; the release-check script reads it for the C4 gate.

### Added — Flywheel actually spinning (WS-FLY + ADR-005 wiring)

- **Continuous-PnL strategy tournament** (#793). `StrategyTournament`
  (PSR/DSR-scored) + `MtmAnomalySubscriber` + MTM producer — futures/
  commodity strategies and hedgers (CVaR-reduction-vs-baseline) now
  compete like binary-domain challengers.
- **Per-domain settlement poller** (#812). `settlements.jsonl` →
  `validator_outcomes` per domain; fixed the 0-rounds gap that left 6/7
  binary tournaments starved (economics ic=None → 0.4327 with n_obs=44
  in prod on deploy day).
- **Real settlement stats in the ADR-005 §5 gate** (#805) and
  **insufficient_rounds vs below_brier_threshold** distinction in the
  stacker gate (#807) — the autonomy gates now evaluate real data and
  HOLD for the right reasons.
- **Atomic calendar-roll PairedExecutor** (#794) + **N-book orchestrator
  sleeves with per-sleeve PnL attribution** (#795).
- **Autonomous dev loop** (#626/#728/#731/#742). TODOS.md `(auto-dev)`
  tags → PG dispatch queue (SKIP LOCKED) → rate-limit-resilient headless
  claude → `just pre-push` → PR → safe-path auto-merge; event-driven
  listener + idle-time reconcile that reruns CI flakes and escalates
  genuine failures.

### Added — Derivatives: futures Phase 1 + options Phase 3 D0 (ADR-003/ADR-012)

- **Futures domain plugin Phase 1** (#791/#792). CME contract parser +
  multiplier-aware notional caps; MESM26 ledger-contamination containment.
- **Commodity/FX TSMOM paper sleeve** (#776, Workstream B) and **5
  dormant weather strategies wired + forecast feeder** (#786, Workstream C).
- **Phase 3 WS-D D0 hedging substrate** (#796–#802): canonical position
  Book Manager (one writer, atomic+monotonic, Greeks-derived-on-read) +
  IPC fault-injection gate; `OptionIntent`/`OptionAck` wire contract with
  byte-for-byte OCaml↔Python parity; `OptionExecutionEngine` Intent-Ack
  consumer (idempotency/TTL/stale-spot/risk gates, never-silent acks);
  `MultiLegOptionLimitChecker` net-Greeks cap per `leg_group_id`;
  Greeks-aware stress gate (IV-spike/smile-rotation/term-shift/corr-break
  + hedging-efficiency, the deep-hedger D4 prerequisite).
- **Deep-hedger cross-domain glue** (ADR-012): fail-closed deploy gate —
  evaluated honestly and currently HOLDing (NN −9.8% CVaR vs analytical
  baseline; no production weights ship until the gate passes).

### Added — Registries, ledger, observability

- **ADR-011 registry → PG cutover.** gmk runs
  `SIBYL_REGISTRY_BACKEND=pg`; PG is the source of truth,
  `models/registry.json` is gitignored and regenerated via
  `sibyl model export-json`; 148 models + 405 research items backfilled;
  live-order path is `model_dir`-pinned (registry-independent).
- **ADR-013 mark-to-market paper ledger** hardening: residual ledger
  emitters (#782), boot-time shadow self-heal (#780), drifted-shadow-log
  reseed tool (#772), `reconcile_on_boot` folds the real book id (#781).
- **Sentry error reporting with secret scrubbing** (#814). DSN-gated
  no-op, lazy-import fail-soft init from `configure_logging()`, recursive
  case-insensitive scrubber with a Sibyl-specific secret deny-list.
- **Unified dashboard NAV** (#659) + **money-truth fixes**: equities
  books read the value ledger, not the $0 residual (#811); positions page,
  mark_cents MTM, PublicReconciler (#586–#595).
- **OpenClaw operator skills** (#774/#775) — recs/perf/research/models/
  greeks, auto-discovered, read-only, Telegram-shaped.

### Added — Models (v17 DL cohort + autopilot backtesters)

- **Crypto v17 DL cohort** — TFT, Mamba (SequenceNormalizer fix #598),
  iTransformer, KAN, WaveNet → `count_dl_experts` 0→5, opening the
  ADR-005 §5 COUNT gate (281/5 passes); skill gates still hold (correct).
- **NHL/MLB/economics autopilot backtesters** (#726, F11) — real
  walk-forward backtesters in the retrain loop (was NO_BASELINE);
  shared `backtesting/winprob.py`; `_load_data` fails loudly for
  PG-backed domains.
- **MLB real-data retrain** (#765) — root cause was `train_mlb.R`
  hardcoding the dev DB; real posterior promoted (blend 0.4).

### Changed

- **ADR renumber (2026-06-02):** resolved two number collisions — deep-hedger
  unfreeze `ADR-006 → ADR-012`, canonical paper ledger `ADR-009 → ADR-013`.
  `ADR-006` now unambiguously = v1.0 GA Readiness, `ADR-009` = cross-language
  differential testing. Added `docs/adr/README.md` (index + numbering convention).
- `pyproject.toml` → `0.4.1-dev` — restores the `docs/RELEASE.md` §6 next-`-dev`
  invariant between releases.
- **Equities shadow rotation:** `equities_v8c` demoted;
  `equities_v8_use_meta_features` promoted to `shadow_production`
  (IC=0.158, IR=1.221, PBO=0.0). v8 stacked levers
  (residualize+rank-normalize+meta, all three) empirically degrade vs v7
  (−21% rank_ic) — forensic at `data/equities_v8_levers_forensic.md`;
  defaults stay False.
- **Tournament IC metric** (#567/#818): `score_round_for_challenger`
  reports the trainer's sector-neutral/vol-adjusted rank_ic (v7≈0.139
  scale) instead of raw-return Spearman (≈0.02 scale); soak rows carry
  `metric` provenance and consumers never average the two scales.

### Fixed

- **Kill-switch `trigger_reason` lost across restarts** (#806). The
  checkpoint round-trip dropped it → `reconciliation_escalation`
  auto-clear (#668) was dead after any restart → halts latched (the 19h
  NHL/Weather episode, see Hardening). Reason now persists; recon
  latches self-clear again.
- **Equities v7 served 28% of its feature importance as NaN** —
  `gkx_*` block computed only at train time; shared
  `compute_gkx_features` + one `build_feature_row` assembler for
  trainer/scorer/Festina (#548/#559/#560).
- **v8c soak pipeline rot (E1-OP-2)** — the soak expected directional
  fills that equities never produces; rewritten to offline walk-forward
  IC with absolute-skill canary gates (#534/#538).
- **Crypto scalar-bracket mis-spec** — Kalshi crypto events are a
  mutually-exclusive partition (tails + between-brackets), not
  independent thresholds; remediation + cohort flywheel (#621/#648/#654).
- **Reconciliation**: retired the obsolete `equities_alpaca` target +
  hardened the escalation guard (escalation_exempt both directions,
  balance_clean, `_broker_leg` staleness) (#813); flat $1 balance
  tolerance → equity-relative (#584).
- **CI test-gating gap** (#743) — the matrix silently dropped ~524 tests
  (`tests/unit/dispatch` et al.); self-correcting ignore-list lint added;
  `SIBYL_DEVICE=cpu` kills the GPU flake class.
- **Weather sigma non-finite ensemble guard** (#778); **R-worker CI
  trilogy** (#759/#763/#767); **integration gate on a real psycopg2
  connect** (#769); **per-module timeout(120) for Rscript/torch import
  flakes** (#629).
- **Equities retrain pushed model dirs to `origin/main` from prod** (#938)
  — the Phase-4 `auto_commit` `git push`ed the model dir after a successful
  train+promote and died exit-128, ticketing the digest; dropped the call
  (PG is the registry SoT, ADR-011). Same PR raised the MLB retrain
  `TimeoutStartSec` 30m→2h (feature extraction overran). NFL retrain
  offseason empty-val-split clamp (#934); copy-trade silent IPC-sync
  failure now logged (#935). Autodev follow-ups: all post-training
  bookkeeping non-fatal (#941), MLB extraction journal heartbeat (#942),
  train triage-doc + seasonal-clamp regression test (#943).

### Security

- **pip-audit in CI** (#752) — `--no-emit-project` (the nightly was
  false-green); immediately caught the idna CVE.
- **Safe-merge guardrail** (#754) — `just safe-merge` gates `gh pr merge`
  on green required checks (branch protection is tier-gated on private
  repos; this is the client-side mitigation).
- **ChatOps file-credential leak class closed** (#678 follow-ups) +
  XSS structural linter for infra-JS sinks.
- **Sentry secret scrubbing** (#814) — exchange/LLM/DB secret names
  redacted from events including exception stack-frame locals.

### Hardening — soak-window anomalies (C5 honesty record)

The 30-day C5 window (2026-05-16 → cut) had **zero P0/P1 incidents**
(no postmortems filed, no incident-labeled issues). Two paper-side
anomalies occurred and are recorded here deliberately — both were
diagnosed, fixed, and judged non-incidents (no capital at risk, no
production outage); documenting them keeps the soak record honest:

- **19h reconciliation-escalation latch (2026-06-05→06).** NHL/Weather
  paper traders halted on a `reconciliation_escalation` false positive
  and stayed latched because the kill-switch checkpoint round-trip
  dropped `trigger_reason`, killing the #668 auto-clear across restarts.
  Root cause fixed in #806, deployed 2026-06-06; trading resumed.
  Paper-only; the trap class now has a regression test.
- **MESM26 paper-ledger contamination.** Futures shadow-accounting drift
  from a contaminated MESM26 leg; contained in #792 (excluded residual,
  ledger soak green). Shadow accounting only — no money at risk; not
  related to the recon halts above.
- **Service-failure-digest over-ticketing spiral (2026-06-13/14).** A flood
  of OPS_TICKETs (#1734→#1787) traced to gmk running stale digest code
  (deploy lag outran the daily oneshot), not new failures. The digest now
  judges oneshots by `Result` not age, synthesizes honest Result-based +
  cross-scope-phantom cause_hints, and skips not-found phantoms
  (#917/#919/#920/#927/#932/#933/#936); post-deploy the entire
  false-positive class drained (digest would-ticket=0). Operator hygiene
  only — no capital at risk, no production outage.

Carried from the 2026-05-25 snapshot: halt-panel PG join (P0-A),
ibgateway `Restart=always` (P0-B), stat-card.js delta escape XSS (P0-C),
v8c canary absolute venv python (#358), `SIBYL_DATA_DIR` lazy resolution
(#364), deploy-aware watchdog flap suppression (#779).

### Infrastructure

- **8-runner gh-actions pool** (`gmk-nucbox-{1..8}`) with per-runner
  `OPAMROOT`/`OPAMTMP`; multi-runner cache keys scoped by `runner.name`.
- **Post-merge stale-daemon auto-restart** on gmk
  (`scripts/restart_stale_daemons.sh`, staggered, soak-safe) — persistent
  daemons no longer run stale code after `git pull`.
- **Parallel-session worktree discipline** — primary checkout is
  git-read-only via PreToolUse guard; per-session worktrees with
  pre-commit/pre-push guards; Rule 0 (can't remove the worktree you're
  in, #733/#737); native fast pre-push ruff gate.
- **Borg external backup layer** on `/mnt/sibyl-external` (916 GB ext4,
  `nofail` automount) + per-arch transient systemd units for v17 cohort
  training (`MemoryMax=30G`).
- **~94 dependency bumps** rolled up via dependabot (semver-major held:
  pandas 3.x blocked by river's `<3` pin).
- **No-prefix worktree git commits** (#944) — the PreToolUse guard resolves
  the git command's *effective* worktree (`git -C <path>` / `cd <path> &&`)
  so worktree commits run without a `SIBYL_ALLOW_MAIN_GIT=` prefix while the
  primary checkout stays read-only (41/41 guard regression tests); also
  closed a latent hole where a `-C <path>` token let `git -C <main> commit`
  slip the block. `block-sed` hook relaxed to in-place-only;
  `new-claude-session.sh` defaults to `origin/main` + fetch. Local launchd
  post-cut gmk-deploy job (gated on the `v1.0.0` tag).

### Documentation

- **20 directory READMEs** (#803/#810) + threshold-based Project
  Organization policy (READMEs only for subsystems, not leaf dirs);
  root README/CLAUDE.md refresh; `migrations/` + `tools/` READMEs.
- **KEY_CLASSES.md + module map** post-merge syncs for hedging/flywheel
  (#808); models registry README + cleanup policy refresh (#804).
- **Runbooks**: ADR-011 registry-PG cutover, ADR-013 MtM ledger,
  unit-drift cleanup, cross-domain priors, restore-from-backup env-split
  step (#817).
- **ADR-017** (options strategy taxonomy — amends ADR-002 §1: market-making
  + naked-long-vol-into-events stay retired; equity-option overlays +
  defined-risk relative-value vol become paper-soak-gated) + **ADR-018**
  (volatility strategy suite roadmap) (#939); ADR index refreshed.

### Deferred to v1.1

Per ADR-006 §C2/C3, every box still open in `TODOS.md` at the cut is a
documented 1.1 commitment. Headliners: PPO RL execution agent + deep
hedger NN production weights (fail-closed gates hold until skill
thresholds pass), `MIN_PROMOTE_IC` re-pin on the adjusted scale (≥8
adjusted rounds), `portal_routes.py` split continuation, branch
protection via GitHub Pro (C8 waiver strike), xlang exotic-pricer parity
extensions (ADR-010), Festina producer roadmap decision (D17),
earnings-aware equity-option overlay (ADR-018 P1, #940 drafted), the
`models/` runtime-artifact untrack (423 tracked files — the gitignore-drift
behind #938), and the volatility-strategy soaks (ADR-018 P2–P4: VRP,
dispersion, gamma-scalp).

---

## [0.4.0] — 2026-05-16

**Theme:** 6-domain paper-trading system → 7-domain autonomous trading
platform with Festina equity-investing as canonical production strategy,
multi-domain fanout, OCaml derivatives engine, and full production
hardening after the 2026-05-13 multi-domain outage.

**1,915 commits, 12,236 files changed, +1.7M / -252K lines** across ~3 months.

### By the numbers

| | v0.3.0 | v0.4.0 | Δ |
|---|---|---|---|
| Domains | 6 | 7 (+Equities) | +1 |
| Exchanges | 2 (Kalshi, Polymarket) | 6 (+Alpaca, Kraken, IBKR, Public.com) | +4 |
| Python source files | 227 | 946 | +719 |
| OCaml lib+test files | 0 | 199 | +199 |
| R / SQL / Stan files | 39 / 3 / 5 | 39 / 7 / 6 | +0 / +4 / +1 |
| Source LOC | ~61K | ~302K | +241K |
| Test LOC | ~60K | ~301K | +241K |
| Unit tests collected | 4,081 | 19,902 | +15,821 |
| Integration tests | 58 | 613 | +555 |
| Risk layers | 6 | 7 (+PredictionQualityGate) | +1 |
| Alembic migrations | 7 | 19 | +12 |
| Deploy systemd units | 8 | 294 | +286 |
| ADRs | 1 | 5 | +4 |
| Models in registry | 8 | 99 | +91 |
| Audit-trail event types | 0 | 9 | +9 |
| Trained production models | 2 | 7 | +5 |
| Research items | 38 | 407 | +369 |

### Added — Equities (7th domain) + Festina operating mode (ADR-002)

The canonical production strategy as of v0.4.0:

- **Equities v7** — LightGBM LambdaRank cross-sectional ranker, 252-day horizon, 97/497 features, **Rank IC=0.139, IR=1.056**. Frozen for production; `LiveTrader(mode='production')` reads only v7.
- **Festina operating mode** (ADR-002) — Weekly Tuesday cadence, conviction composite over 6 weighted signal sources (accumulation 0.37, dark pool 0.16, analyst 0.16, options flow 0.13, fundamentals 0.13, insider 0.12), shadow portfolio for execution-alpha measurement, HOLD/WATCH/TRIM/EXIT interactive gate. Implementation: `src/sibyl/trading/festina/` subpackage with ConvictionComposite, ConvictionAllocator (SLSQP), plan_orders, FestinaRunRepository, FestinaShadowPortfolio.
- **Equities v8c shadow soak** — 102 features, IC=0.112, IR=1.106, 4-week paper validation against v7 (since 2026-04-23). Cannot auto-promote to live; requires operator `/promote_from_shadow` + full 6-metric gate.
- **20 UW API endpoints + 19 FMP endpoints** wired (institutional, ETF, insider, dark pool, options flow, analyst signals)
- **ValuePortfolioBuilder** + walk-forward backtester + factor-timing + ownership-signal modules
- **Claude LLM analyst** integration

### Added — Multi-domain fanout (ADR-004)

All 7 domains run autonomous paper-trading flywheels. Per-domain promotion gradient: paper → shadow is autonomous, shadow → live requires operator approval + 4-week soak + 100+ settlement events + manual reconciliation.

### Added — Autonomous learning loop (ADR-005)

Settlement events drive: settlement → anomaly → research_queue → tournament → leaderboard → auto-promote-to-shadow, all without daily operator supervision. Only live capital allocation requires `/promote_from_shadow`.

- `SettlementBus` → `PgEventBus` (PG-persisted, LISTEN/NOTIFY cross-process delivery, 200-event startup replay)
- `AnomalyToTicketSubscriber` — turns settlement losses / drift / flash-crash / alpha decay into research_queue tickets
- `EquityTournament` with walk-forward IC scoring
- `weekly_lessons_synthesis` (Sun 12:00 UTC) — auto-enqueues HYPOTHESIS tickets
- `LessonsStore` — cross-side mac↔gmk knowledge store (migration 011)

### Added — Futures overlay (ADR-003)

ES/MES on IBKR with TSMOM + beta overlay, phased rollout. `PortfolioOrchestrator` allocates at `futures_share=0.30` default alongside Festina at `equity_share=0.70`.

### Added — Exchanges (Alpaca, Kraken, IBKR, Public.com)

- **Alpaca** — API key auth, REST client, fractional shares, paper mode, options chain/snapshot/order
- **Kraken** — HMAC-SHA512 nonce auth, public/private rate limiting
- **IBKR** — Socket auth to IB Gateway, equities/CME futures/ForecastEx, bare-metal IB Gateway 10.45 + IBC 3.23.0 on gmk under Xvfb, IbkrConnectivityMonitor with GREEN/YELLOW/RED hysteresis
- **Public.com** — Primary brokerage, commission-free, SDK-wrapped via `publicdotcom-py`, equities/options/crypto/ETF/bonds

### Added — OCaml DX engine

199 files, 1,131 tests across 82 suites. Derivatives pricing + Greeks + edge harvesting + execution algorithms; runs alongside Python via file-based IPC at `/tmp/sibyl-dx/`.

- **Pricing**: Black-Scholes, SVI, SABR, Heston, Rough Heston
- **Strategies**: delta hedge, deep hedger (Bühler et al. 2019 NN policy + analytical fallback), vol arb, Avellaneda-Stoikov market maker, edge harvester (IPC-fed contract edges), arb executor (cross-exchange Kalshi↔Polymarket), copy trader (Polymarket wallet mimicry)
- **Exchange**: Deribit REST+WS+HMAC, Alpaca REST, Kalshi REST, Polymarket CLOB REST
- **Risk hierarchy**: Kill Switch → VPIN → LiquidityGate → Greeks Risk → Position Limits → DataQualityGate → CVaRGate → MarginGate
- **Flash crash**: Composite CUSUM+VPIN+spread blow-out detector, auto-trips kill switch with 600s cooldown
- **Regime**: Two-axis (direction × volatility) state, 3×3 multiplier adapter, IPC-primary with native fallback

### Added — ChatOps × Portal integration

- **chat_actions** PG-backed action queue (5 kinds × 5 statuses, atomic SQL guard)
- 5 Telegram approval flows (HALT/STATUS/GATE/PROMOTE/TRADE)
- voice/photo intake → research_queue
- Playwright scrapers
- 8-endpoint portal under `/api/portal/chatops/*`
- Bloomberg-density `chatops.html` (4-pane, /ws/live live updates)
- Migration 010: PG LISTEN/NOTIFY for cross-process state-change fan-out
- **OpenClaw**: Telegram bot @sibyl_gmk_bot routes to claude CLI (Max plan)

### Added — Risk hierarchy expansions

6 → 7 layers: PredictionQualityGate sits as a pre-signal quality chokepoint (data freshness, feature completeness, dead zone, expert health). Plus `should_trade` fail-closed, kill switch vol scaling + velocity trigger + sibyl_events persistence, settlement bus retry + cross-process trace_id, IPC staleness hardening, scale-factor caps, group Kelly hard cap, order-gateway circuit breakers, heartbeat dead-man's switch.

### Added — 9-type audit trail + trace_id propagation

- `AuditTrail` — Append-only `data/audit/trading_audit.jsonl`, fsync per write, 9 event types (SIGNAL, RISK_CHECK, ORDER_SENT, ORDER_FILL, ORDER_REJECTED, SETTLEMENT, KILL_SWITCH, OPERATOR_OVERRIDE, MARKET_SNAPSHOT), all wired into LiveTrader
- Trace-ID propagation: LiveTrader binds UUID per poll cycle → re-binds on fill callback → structlog `merge_contextvars` → TradeLogger auto-injects → `PgEventBus._serialize_settlement` carries trace_id through PG seam (closes audit R-P1-1)
- `LogQueryEngine` — DuckDB `read_json_auto()` over JSONL, predicate pushdown, `sibyl logs trace <id>` CLI

### Added — Production infrastructure

- **gmk NucBox** deployment: 294 deploy units (215 system + 79 user)
- **IBKR Gateway** end-to-end: bare-metal IB Gateway 10.45 + IBC 3.23.0 under Xvfb (no Sway needed); IbkrConnectivityMonitor with 60s TCP+ib_async+accounts probe + webhook + dashboard card
- **8-runner gh-runner pool** for self-hosted CI
- **Borgbackup** to TrueNAS via Tailscale (Tier 4 hardening)
- **Cloudflare Tunnel** for sibyl.oldham.io dashboard access
- **Ops dashboard** at port 8271 with two-layer Bearer+X-API-Key auth, 13 section pages, 21+ `/api/*` endpoints
- **Structured webhooks** — 8 event types
- **Daily reconciliation** at 6 AM ET
- **5-domain Bayesian experts** (R/Stan integration)

### Hardening — 2026-05-13 multi-domain outage RCA

Unattended kernel-upgrade reboot exposed 3 latent fragilities (env-file 0640→0600 perm regression, missing claude/node binaries, ibgateway clean-exit bypassing Restart=on-failure). Postmortem at `docs/postmortems/2026-05-13-multi-domain-outage.md` with 14 action items P0-P2. 6 new integration test files act as executable audit:

- `tests/integration/dashboard/test_endpoint_smoke.py`
- `tests/integration/data/test_heartbeat_writer_coverage.py`
- `tests/integration/risk/test_kill_switch_recovery.py`
- `tests/integration/broker/test_ibkr_probe_states.py`
- `tests/integration/settlement/test_settlement_stream_health.py`
- `tests/integration/ops/test_env_file_readable.py`

### Hardening — 2026-05-14 dashboard re-audit + 12 follow-up PRs

8-workstream multi-agent audit at `docs/audits/2026-05-14/`. 12 PRs closing P0/P1 items in 12 hours:

- **#87** audit deliverable; **#89 / #92 / #93** halt panel `sibyl_events` join cascade (fixed the "4 latched halts, reason=auto_halt, halted_at=null" production symptom); **#90** ibgateway Restart=always; **#94** alpha-decay time-bomb test fix; **#98** OCaml opam metadata (CI red-on-every-PR for 1+ week → green); **#101 / #102** audit cleanup + IBKR test API-drift rewrite; **#103** TODOS session entry; **#108 / #109 / #111** repo security (dep CVE bumps, Actions SHA pins, gitleaks); **#123** reconciler positions refresh (P1-C — the actual cause of daily halt re-trips since 2026-05-11)

### Security

- 5 HIGH dependabot advisories closed: urllib3 2.7.0, python-multipart 0.0.28, mako 1.3.12
- GitHub Actions SHA-pinned (21 `uses:` lines across 3 workflows)
- gitleaks pre-commit hook + CI gate (replacement for GHAS-gated secret scanning push protection)
- Settings: `delete_branch_on_merge=true`, squash-only merging

### Models — Equities v7 production + 4 candidates

- **Crypto v16b** (53 ft, 84.49% acc, 0.934 AUC)
- **NFL v3** (418 ft, 61.8% acc)
- **Equities v7** (97 ft, IC=0.139, IR=1.056, LightGBM LambdaRank 252d) — canonical production
- **Equities v8c shadow** (102 ft, IC=0.112, 4-week soak since 2026-04-23)
- **Economics Bayesian v3** (15 ft, Rhat 1.004)
- **MLB v1, NHL v1** (+ NHLFuturesModel for Cup/conference/division via Elo + 10k MC bracket)
- **Weather v2** (bias-corrected GFS, 42 features, 31 ensemble members)

99 total registry: 6 prod / 1 shadow / 4 candidate / 37 experimental / 51 deprecated. Retention policy at `models/CLEANUP_POLICY.md`.

### Documentation

- 5 ADRs (001 exception discipline, 002 Festina, 003 futures overlay, 004 multi-domain fanout, 005 autonomous learning)
- 2 audit deliverables (`docs/audits/2026-05-02/`, `docs/audits/2026-05-14/`)
- 1 outage postmortem (`docs/postmortems/2026-05-13-multi-domain-outage.md`)
- `TODOS.md` — append-only operator-visible todo list
- `docs/RELEASE.md` — release process (this release's process)
- `CHANGELOG.md` — this file
- `~/.claude/plans/vast-sniffing-hickey.md` — 0.3 → 0.4 → 1.0 path

### Deferred to v1.0 or later

Per the v1.0 acceptance criteria in `~/.claude/plans/vast-sniffing-hickey.md`:

- P0-C `settings.html` stored-XSS sweep (likely fleet-wide via `StatCard.render`)
- P1-5 `/etc/sibyl/env` split into env.secrets + env.config
- P1-8 ibgateway pre-IB-protocol-exit timer (PR #90's `Restart=always` covers the crash path only)
- ADR-006 v1.0 GA readiness criteria document
- Branch protection on `main` (requires GitHub Pro, operator decision)
- OpenAPI spec drift fix (8 routes missing from `docs/api/portal_openapi.yaml`)
- Soak window: 30+ days on gmk without P0/P1 incident

### Operator follow-ups (gmk)

- `ssh gmk; claude login` to refresh OAuth (unblocks `sibyl-daily-digest.service`)
- `borg init` on gmk (unblocks `sibyl-borg-backup.service`)

---

## [0.3.0] — 2026-02-23

**Theme:** 2-domain prototype → 6-domain production-grade trading system.
111 commits, 479 files changed, ~88K lines added.

### By the numbers

| | v0.2.0 | v0.3.0 | Δ |
|---|---|---|---|
| Domains | 2 (NFL, Crypto) | 6 (+Economics, MLB, NHL, Weather) | +4 |
| Source files | ~80 | 227 | +147 |
| Source LOC | ~25.9K | ~61K | +35K |
| Unit tests | 1,259 | 4,081 | +2,822 |
| Risk layers | 3 | 6 | +3 |
| Strategies | 5 | 8 + ensemble | +3 |
| Trained models | 2 | 8 (2 prod) | +6 |

### Added — Domains
- **Economics** — Rule-based model using 17 FRED features. Threshold-based logic; no ML required.
- **MLB** — 6 PostgreSQL tables, MLB Stats API + Statcast ingestion, 6 sub-feature extractors (~80 features), XGBoost win/spread/total models with Platt calibration.
- **NHL** — 5 PostgreSQL tables, NHL Stats API ingestion, 7 sub-feature extractors, XGBoost win/puck_line/total, Elo ratings.
- **Weather** — Bias-corrected GFS forecasts for KXHIGH/KXLOW/KXSNOW contracts. Open-Meteo + NWS, per-city/season bias correction.

### Models — Crypto evolution v2 → v6
Crypto model iterations to production at v6 (36 features, 80.8% acc, 0.893 AUC). Microstructure features (IBS, skewness, SMA cross), 5-seed diverse ensemble (XGBoost + LightGBM + CatBoost), 3-param beta calibration, DirichletStacker (ML + BS + options-implied), MetaLabeler profitability gate. Feature pipeline grew 28 → 80 features (36 surviving prune).

### Added — Online learning system
End-to-end settlement-driven loop:
- `SettlementBus` — pub/sub for settlement events with 6 subscribers
- `BayesianCalibrationTracker` — per-decile Beta posteriors
- `CalibrationDriftDetector` — ADWIN-based drift monitor
- `DriftGate` — risk layer scales positions 0.5× on calibration drift
- `PerModelTracker` — per-domain accuracy, Brier, P&L with Beta posteriors
- `BayesianRefitTrigger` — recommends model retrain when accuracy degrades
- `DirichletStacker` — online responsibility-weighted ML + BS expert combination
- `AdaptiveConformalPredictor` — online α adjustment for prediction intervals

### Added — Risk
3 → 6 layer hierarchy: KillSwitch + PositionLimits + LiquidityGate + FeatureHealth + CVaRGate + DriftGate.

### Infrastructure
8 systemd units, post-receive hook, bootstrap script, PG tuning. Git-push-to-deploy via `git push prod main` with smoke test + atomic symlink swap.

---

## [0.2.0] — 2026-02-15

**Theme:** First multi-domain release. NFL + Crypto paper-trading prototype.

### Added — Domains
- **NFL** — XGBoost game-level model (62.9% win accuracy, 0.691 AUC), Elo+Monte Carlo futures model. 19 PostgreSQL tables, 8 sub-feature extractors (418 features).
- **Crypto** — Black-Scholes digital option baseline + XGBoost ML model. 28-feature extractor, Binance OHLCV pipeline (parquet-backed).

### Added — Trading infrastructure
- **Exchanges**: Kalshi (RSA-PSS auth) + Polymarket (HMAC-SHA256 auth) — live clients + paper client.
- **Strategies**: Directional, Market Maker, Hybrid, Arbitrage, Stat Arb — domain-agnostic via DomainRegistry routing.
- **Risk**: Kill switch, drawdown monitor, position limits, feature health checks (3 layers).
- **Execution**: Paper trading with PaperPriceFeed, reconciliation, price feed.

### Quality
- 1,259 unit tests + 45 integration tests (all passing)
- mypy: 0 errors, ruff: 0 errors
- ~25.9K LOC source, ~20.4K LOC tests
