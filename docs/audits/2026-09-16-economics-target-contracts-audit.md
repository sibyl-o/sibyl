# Economics target-contract corrections — 2026-09-16

## Scope and disposition

Successor to [the environment audit](2026-09-15-pipeline-environment-audit.md),
based on `a2b47911120e978723e5504d576c60a486207653` (draft #2217), on
`codex/economics-target-contracts-2026-09-16`. This work closes the documented
monthly-CPI/Fed target mismatches and startup-only macro snapshot behavior.
It establishes explicit supported targets and refuses incompatible evidence;
it does not establish new model skill or activate a replacement artifact.

Only economics source/tests/docs, economics trainer sources, the granted
factory macro/settler hunks and `MacroDataProvider`'s optional series inventory
changed. The NFL README receives the sports workstream's exact missing
`season_week.py` inventory entry to clear the inherited documentation gate.
No NFL implementation changes are included. Weather and shared execution
changes belong to the other workstreams.

The [tracked design](../superpowers/specs/2026-09-16-economics-target-contracts-design.md)
and [implementation plan](../superpowers/plans/2026-09-16-economics-target-contracts.md)
record the contract, boundaries and tests. Initial upstream inspection found no
intervening economics/factory change; root owns final integration with newer main
and publishing stacked draft PRs.

## Authoritative targets

| Target | Source and exact meaning |
|---|---|
| `us_cpi_u_sa_mom_pct_reported_1dp_v1` | [Kalshi CPI terms](https://kalshi-public-docs.s3.amazonaws.com/contract_terms/CPI.pdf): original headline CPI-U, seasonally adjusted, one-month change as reported to one decimal, strictly greater than strike. A reported 0.3 does **not** satisfy above 0.3. |
| `us_fomc_target_range_change_bps_v1` | [Kalshi Fed decision terms](https://kalshi-public-docs.s3.amazonaws.com/contract_terms/FEDDECISION.pdf): announced FOMC target-range change, not effective DFF. [September 2026 market](https://kalshi.com/markets/kxfeddecision/fed-meeting/kxfeddecision-26sep) separates H0, H25, H26, C25 and C26. |

The [July 2025 BLS original release](https://www.bls.gov/news.release/archives/cpi_08122025.htm)
reports monthly +0.2 and annual +2.7, a concrete unit counterexample. The
[BLS archive index](https://www.bls.gov/bls/news-release/cpi.htm) identifies dated
original releases; revised FRED index levels are a separate dataset. The
[September 2024 FOMC statement](https://www.federalreserve.gov/newsevents/pressreleases/monetary20240918a.htm)
announces a 50bp reduction while describing a dissent for 25bp: the dissent
must not become the decision. A [CFTC contract filing](https://www.cftc.gov/sites/default/files/filings/orgrules/24/10/rules1029247792.pdf)
includes the signed CPI strike `KXCPI-24NOV-T-0.1`.

## Wiring and evidence

Line references are relative to this worktree's final source.

| Stage | Current path | Correction / boundary |
|---|---|---|
| Parser and outcome algebra | `domains/economics/parser.py:167`; `targets.py:20`, `:33`, `:51`, `:59` | Explicit target IDs, signed CPI T strikes, strict reported-value comparison, rounded-value CDF cutoff, five exact/tail Fed categories. Unsupported shapes carry a refusal marker. |
| Artifact selection and serving | `domains/economics/model.py:502`; `bayesian_expert.py:225`, `:667`, `:778` | CPI requires distributional CPI output, exact target and original-BLS provenance. Legacy/global binary CPI/Fed artifacts and load failures refuse. Target/provenance/hash/vintage metadata round-trips. |
| Monthly feature availability | `domains/economics/features.py:726`; `plugin.py:139` | Monthly nowcast/consensus must match target, reference period and an observed time no later than prediction. Prior is exactly the previous original BLS release, published by prediction time. YoY values cannot enter monthly pricing. |
| Fed quote agreement | `data/fedwatch_fetcher.py:85`; `model.py:592` | Retain event identity and exact/tail buckets. Only complete finite same-event vectors blend with the normalized rule partition. Missing, crossed, duplicate or mixed-event buckets cannot fabricate an exact-category distribution. |
| Original observations | `data/official_releases.py:118`, `:171`, `:215` | Official URL/date/period/headline/seasonal-basis checks, publication time and raw-body digest. Corrected/ambiguous/missing data returns unknown. Success cache is process-local and immutable; misses retry after five minutes. |
| Settlement | `cli/factory.py:4689`, `:4873` | CPI and Fed use the same target/predicate as prediction. Original source absence stays pending; revised CPI/DFF proxies are not used. One observation lookup per event per batch. Failures do not discard unrelated settlements. |
| Macro context | `cli/factory.py:4065`; `domains/shared/macro_provider.py:87`, `:98` | Attach the same directory and series inventory used at startup. Each context asks the TTL provider for a snapshot, also supplied to nowcasts. Empty startup can recover; an explicit injected snapshot stays supported. |
| Online posterior learning | `bayesian_update_subscriber.py:83`; `bayesian_expert.py:503` | Both boundaries refuse CPI/Fed binary observations and all explicitly target-specific experts. No persistence/count mutation occurs; a realized scalar alone is insufficient without source lineage and release-level deduplication. |
| Backtest evidence | `backtest.py:169`, `:292`, `:356` | No implicit fabricated CPI history. Validated original records create strict monthly labels at pre-publication prediction times. Fed examples use the complete modern partition. Refused/failed forecasts create no evidence; legitimate 50% forecasts remain scoreable. |
| Training/export | `bayesian/train_economics_cpi.R:43`, `:116`, `:163`; `bayesian/export_posterior_cpi.R:119`; `bayesian/cpi_original_releases.R` | Mandatory original-release input validated by Python; response and exact previous-month lag use reported monthly values. Exports distinguish label provenance from revised FRED feature vintages. Synthetic output is incompatible with serving. |

The corrected targets flow through the existing signal/risk and ledger paths;
no ledger schema, model promotion, historical rescoring or shared execution
policy changes are made here. Explicit zero-confidence refusals reach the
existing prediction-quality boundary. The legacy FEDCOMBO research helper
remains private; public `predict_full` abstains for that unsupported family.

## Reproduced failures and bounded fixes

1. **CPI monthly contracts received annual forecasts.** With YoY 3.0 and monthly
   0.1, the baseline returned 0.98 for a July CPI strike of 0.3. Monthly features,
   explicit artifact compatibility and strict one-decimal payout geometry now
   agree. Annual features retain their old meaning for annual contracts.
2. **Fed suffixes were not category quantities.** H25/H26 parsed as hold with
   625/650bp; five separate prices summed to 2.05. H0=0, H25=+25, H26=>+25,
   C25=-25 and C26=<-25 now share a normalized distribution and settlement algebra.
3. **Proxy history could become false original outcomes.** Revised CPIAUCSL and
   DFF changed the economic quantity/vintage. CPI/Fed settlement now requires
   supported original official release evidence; missing evidence stays pending.
4. **Legacy learning could reintroduce the old target.** Global/per-indicator
   binary outcomes could update incompatible posteriors. Both subscriber and
   expert now refuse these updates, including events carrying an unverified
   `realized_value`. Existing YES/NO probability-space tests remain exercised on
   the unchanged GDP update path.
5. **Refresh stopped at startup.** Plugin-held macro dictionaries outlived the
   provider TTL. Temporary-parquet tests prove updated series and empty-startup
   recovery reach both context and nowcast input after expiry.
6. **Evaluation/training could claim evidence from the wrong series.** CPI event
   generation without original records now returns no events. Training requires
   source bodies/identity/digests and the monthly target, while revised covariates
   are explicitly labeled. Exceptions/refusals no longer become neutral forecasts.

## Red/green and final verification

The tests were introduced before their respective production changes:

| Regression group | Observed red state | Green coverage |
|---|---|---|
| Target/parser contract | 27 failed, 1 passed | Real parser, signed/strict CPI, all Fed outcomes form a partition |
| Original source provider | 25 failed | Original monthly vs annual, Fed dissent, mismatch/malformed/transport/cache cases |
| Real settlement factory | 10 failed, 1 passed | Strict equality, contradictory proxies, missing truth, duplicate-event lookup, partial failures |
| Exact prediction | 16 failed, 3 passed | Real model/parser, typed vs legacy artifacts, target round-trip, monthly vs annual, Fed partition |
| FedWatch categories | 7 failed | Full same-event vector, invalid/incomplete/mixed quotes |
| Monthly context | 2 plugin failures; 10 feature checks already passed | Source time/period/target checks, prior release, annual input exclusion |
| Macro refresh | 3 failed | Real parquet TTL refresh, startup recovery and extended series inventory |
| Original evaluation/training | 14 Python failures and 2 R data-test failures | Original labels, pre-release times, source-body revalidation, exact lag and required source argument |
| Online update refusal | 10 failed | Both update entrypoints, target-specific and legacy experts, no save/count changes |
| Final inspection regressions | 3 failed | Seasonal basis must belong to the headline; valid 50% forecasts remain scoreable |

Final expanded command, run from the successor worktree:

```bash
PYTHONPATH=/private/tmp/sibyl-pipeline-economics-20260916/src \
/Users/dro/rice/sibyl/.venv/bin/python -m pytest \
  tests/unit/domains/economics \
  tests/unit/domains/shared/test_macro_provider.py \
  tests/unit/cli/test_economics_monthly_settlement.py \
  tests/unit/cli/test_economics_official_settlement.py \
  tests/unit/cli/test_fed_decision_settler_waits_for_data.py \
  tests/unit/cli/test_economics_macro_refresh.py \
  tests/unit/cli/test_factory_economics_macro.py \
  tests/unit/cli/test_economics_paper_pricing.py \
  tests/unit/learning/test_economics_refit_trigger.py \
  tests/unit/autopilot/test_retrain_loop.py \
  -o addopts='' --disable-socket --allow-unix-socket -q --tb=short
```

**980 passed in 6.92s**, 58 existing warnings (50 constant-series NumPy warnings,
8 blocked optional-network attempts). R data preparation ran with installed
R/jsonlite, `--vanilla`, renv autoload disabled and the shared Python interpreter;
no Stan fit ran. The R tests explicitly skip on hosts without Rscript rather
than silently reporting runtime coverage.

Also passed:

- Full `ruff check src/ tests/` and `ruff format --check src/ tests/` (3308 files).
- `scripts/check_civil_day_basis.py`: no new unnamed civil-date derivations.
- `scripts/check_day_basis_declared.py`: all 20 repository DX configurations
  declare their expected bases; existing off-repo record remains unchanged.
- `scripts/audit_docs_coverage.py --check` and `git diff --check` against the base.

## Independent review follow-up

Root review E1 found that datetime equality admitted an offset-equivalent
publication value but the loader discarded the parser's canonical UTC record.
Exporting +14:00 let R's UTC-date cutoff use the release day. Two regressions
failed before the fix: normalized Python output and actual R preparation with
+14:00 input. The loader now retains the validated canonical record. Both pass,
including the exact expected prior-day dates in R; the expanded suite result
above includes this follow-up.

The full pre-push suite then exposed a grouping regression: unsupported CPI
shapes lost their known release period and escaped the scalar exposure group.
Three new failing tests locked known CPI/Fed period identity while keeping
`target_error`, absent pricing geometry and serving refusal. The parser now
retains only those structural fields; shared grouping behavior is unchanged.
The existing signed-Fed-scalar test now supplies original-release evidence
instead of a DFF proxy. Three additional failing tests showed that a legacy
CPI/Fed expert could accept an update when the caller omitted the indicator;
its own indicator now also blocks that path. The combined economics, scalar
grouping and full factory suite passed **902 tests** after these corrections.
Type-checker findings were resolved with explicit helper return types and
validated period/optional-value narrowing.

Full `just pre-push`, with `BASE_REF=a2b47911120e978723e5504d576c60a486207653`,
passed Ruff, mypy (14 source files), pytest (**2548 passed, 101 skipped**),
lock/config/portal/civil/wiring/docs/generated-map/workflow/session gates.
The complete gate subsequently exited **0** on source checkpoint
`a7f8b97923ba670d634ab85569df6e91f3245ba5`, including OCaml build/test and
90 session-guard cases. Python again passed 2548 tests with 101 skips (17.26s).

The OCaml environment needed the existing CLT SDK and stable Homebrew library
paths; no source or dependency changes were necessary. The first runtime run
passed 116 Alcotest suites (1535 cases) and failed only `sd_notify`'s Unix socket
bind with sandbox EPERM. The approved unsandboxed gate rerun passed that entire
three-case suite; Dune reused the previously successful same-source suites.
No OCaml test was skipped to obtain the successful gate.

The gate used the shared virtualenv, `UV_NO_SYNC=1`, a temporary UV cache,
`UV_PROJECT_ENVIRONMENT=/Users/dro/rice/sibyl/.venv`, the worktree `PYTHONPATH`,
CLT `DEVELOPER_DIR`, and:

```bash
SDKROOT=/Library/Developer/CommandLineTools/SDKs/MacOSX.sdk
LIBRARY_PATH=$SDKROOT/usr/lib:/opt/homebrew/opt/openssl@3/lib:/opt/homebrew/opt/libffi/lib
C_INCLUDE_PATH=$SDKROOT/usr/include
BASE_REF=a2b47911120e978723e5504d576c60a486207653
```

Runtime receipt: `/private/tmp/sibyl-prepush-economics-successor-final-20260916.log`.
This final receipt changes documentation only after the verified source checkpoint.

## Activation limits and remaining gaps

- Existing CPI/Fed artifacts are incompatible. No replacement was fitted,
  registered, promoted or deployed. Review of these code changes does not
  authorize relabeling a legacy posterior. New compatible artifacts still need
  data, evaluation and the existing promotion procedure.
- Original CPI **labels and lag values** are corrected. Other FRED covariates
  still use revised historical files. Exports declare
  `revised_fred_history_not_original_release_vintages`; this is not a fully
  point-in-time backtest or an out-of-sample skill claim.
- Backtest-generated/default prices across families are simulated. CPI's 50-cent
  default is independent of the answer but is not a historical market quote;
  simulated PnL cannot establish executable strategy returns.
- No automatic monthly Cleveland or monthly FMP adapter is enabled without a
  verified response contract. Typed monthly inputs are supported; automatic
  prior CPI comes from the original BLS release. Existing annual adapters keep
  their annual semantics.
- The official parsers intentionally support a narrow, validated ordinary-release
  format. Corrections, delayed releases, no-publication contingencies and cancelled
  meetings remain unknown. The provider has no persistent immutable archive or
  migration protocol; its successful cache is process-local.
- Live settlement currently carries only contract ID, outcome and scalar through
  `SettlementBatch` into the existing event/ledger path. Provider source URL, raw
  HTML and content hash are not durably persisted there. The validated offline
  training dataset preserves those fields separately; it does not repair live
  settlement lineage. Durable source retention requires a coordinated wire and
  storage migration, outside the granted economics hunks.
- The bus does not yet carry verified original scalar release lineage plus
  release-level deduplication. CPI/Fed online learning stays disabled until that
  protocol exists. Binary bracket outcomes cannot substitute for scalar truth.
- Legacy paper generation still emits bare CPI IDs, now refused. It must receive
  actual venue strikes before generating usable monthly contracts. Unsupported
  geometry is not guessed. FEDCOMBO pricing/settlement remains unsupported.
- Macro refresh re-reads local files; it does not guarantee fresh upstream
  ingestion, release-vintage features or a new general freshness policy.
- GDP, payrolls, annual rate-cut count and annual-CPI proxies retain their earlier
  limitations. This change does not expand those families or repair historical
  ledger/scoreboard evidence.
- Verification is offline with controlled transport fixtures. Official pages
  informed the source format; there was no production-host request, order, model
  training, promotion, deployment or historical evidence rewrite.
