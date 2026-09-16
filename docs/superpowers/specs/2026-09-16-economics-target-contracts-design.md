# Economics target contracts

## Scope and authorization

The user authorized completing the remaining economics audit gaps as reviewable
draft changes. This successor starts at `a2b47911120e978723e5504d576c60a486207653`
(draft #2217). At initial inspection GitHub reported main `6e68988b542b45ba86508c3dc58ce1889c325325`;
its economics/factory paths have no changes since the original audit base.
No training, model promotion, deployment, or historical evidence rewrite is part
of this work. The root owns publishing and shared integration. Economics-only
factory macro/settler hunks are explicitly delegated; weather hunks belong to
the weather workstream.

## Evidence and target definitions

The reviewed implementation emits 0.98 for July CPI above 0.3 when supplied
YoY 3.0 and MoM 0.1. H25/H26 both parse as holds with 625/650 basis points and
both receive 0.60; C25/C26 both receive 0.125. The five prices sum to 2.05.

The [Kalshi CPI terms](https://kalshi-public-docs.s3.amazonaws.com/contract_terms/CPI.pdf)
specify headline CPI-U, seasonally adjusted, monthly percentage change reported
to one decimal. The payout comparison is strict; revisions after expiration do
not replace the observation. Therefore revised CPIAUCSL levels cannot establish
an original settlement value. The [Fed decision terms](https://kalshi-public-docs.s3.amazonaws.com/contract_terms/FEDDECISION.pdf)
refer to the FOMC target-range decision, not an inferred effective-rate move.
The [September market](https://kalshi.com/markets/kxfeddecision/fed-meeting/kxfeddecision-26sep)
distinguishes exact 25-basis-point hikes from larger hikes and holds.

Two versioned target IDs are shared by parsing, artifact checks, and evidence:

- `us_cpi_u_sa_mom_pct_reported_1dp_v1`: signed reported monthly headline change.
- `us_fomc_target_range_change_bps_v1`: signed announced target-range move.

CPI threshold contracts support explicit `T` signed numeric strikes. Legacy
YoY, unspecified comparisons, and unverified `B` geometry are not relabeled.
Fed's supported partition is H0 (0), H25 (+25), H26 (>+25), C25 (-25), C26 (<-25).
Old C1/C2/I forms and unsupported categories remain unpriceable.

## Design

### 1. Shared target definitions

`domains/economics/targets.py` owns target IDs, Fed category predicates, and CPI
strict-threshold evaluation. Parsing carries target identity, reference period,
and exact/tail distinction. Model and backtest consume the same predicates.
The parser preserves domain recognition for unsupported input while marking it
unusable; prediction returns zero confidence rather than a plausible default.

### 2. CPI prediction and artifact compatibility

Existing YoY features retain their meaning for `CPI_MAX_YOY`. Monthly pricing
uses explicitly named MoM estimates/priors. Only target/period/time-qualified monthly nowcast and consensus objects populate
separate fields; no unverified Cleveland monthly or FMP adapter is enabled.
The original prior BLS release supplies the automatic monthly lag. Generic or
YoY estimates cannot be used as a monthly mean. With no finite monthly input,
the rule model abstains. Continuous forecast distributions use the midpoint
between adjacent one-decimal reported outcomes for strict-threshold pricing.

Per-indicator CPI artifacts declare the exact target and original-release
training provenance. Missing/mismatched declarations produce a visible,
zero-confidence refusal. Metadata round-trips through save/load. A legacy
global binary posterior cannot be blended into a CPI threshold or Fed category.
No on-disk legacy artifact is relabeled or modified.

### 3. Fed probabilities

Existing rule scores become weights on the supported five-category partition;
they are normalized together. The existing lower weight for a larger move is
retained as a heuristic, with no claim of new model validation. FedWatch retains
the meeting identity and each exact/tail bucket. A full valid distribution for
the same meeting may be blended; aggregate any-cut probabilities and another
meeting's quotes cannot price an exact category. Legacy global Bayesian
opinions do not override this contract.

### 4. Original official observations

An economics-owned provider reads BLS archived CPI releases and exact-date
Federal Reserve statements. It accepts a finite one-decimal headline monthly
CPI value only when the report's period, release date, and official source URL
match. It accepts a Fed move only from an unambiguous Committee decision clause
in the exact meeting statement. Missing pages, unknown language, corrected or
conflicting content, wrong periods, and absent source evidence return unknown.

The provider caches validated evidence with source URL, publication time, target
ID, and raw-content digest. It never updates an existing accepted original
record with a conflicting value. Failures are briefly cached to bound retries.
The settler consumes these observations; absent truth is pending and is not
replaced by revised FRED CPI or a DFF proxy. Rate-cut-count/DFF and other
economics contract families are outside this bounded replacement.

### 5. Training and backtesting

CPI training requires original-release records with matching provenance; it
does not create a new target declaration over the old revised YoY series.
Original reported monthly values are the response and prior reported monthly
values are the lag feature. R synthetic smoke output is labeled synthetic and
cannot become a compatible serving artifact. No fitting is run in this task.

CPI backtest event construction takes explicit original-release observations;
without them it emits no CPI evaluation rows. It uses strict threshold outcomes
and a prediction time before publication. Fed examples emit the modern
five-category partition. Refused/failed predictions are skipped, not converted into neutral synthetic
evidence; a valid even-odds forecast remains scoreable. Revised FRED covariates
are explicitly stamped, even though CPI labels are original releases. Generated
prices/default 50-cent assumptions across families are simulated, not historical
executable market prices.

Binary settlement events cannot update CPI/Fed posteriors: they lack original
scalar source provenance and release-level deduplication. The subscriber and
expert both refuse these updates; implementing a scalar update protocol is
separate work.

### 6. Macro refresh

The factory attaches a `MacroDataProvider` configured with the same data directory
as startup ingestion. The plugin reads it through its existing TTL on prediction
context creation and passes the same refreshed snapshot to optional nowcast
fallbacks. Explicit test/backtest macro snapshots remain injectable. Provider
failure does not disguise an old snapshot as a successful new read.

## Acceptance and limits

Tests must demonstrate the original failures before fixes, use real parsers and
prediction/settlement entrypoints, and exercise both compatible and rejected
artifact paths. Official-source parsers use offline fixtures with known periods;
transport failures and mismatches stay pending. Host deployment and live APIs
are not used to prove unit behavior. Both civil-date gates must stay green;
no baseline waiver is allowed.

The corrected code establishes target compatibility, not profitability. No
calibration claim is made for the heuristic CPI/Fed baseline. Missing historic
original-release records, unknown contract geometry, unimplemented no-release
contingencies, and cancelled FOMC meetings remain unknown until authoritative
evidence supports them. Previously stored predictions/outcomes are not rescored.
