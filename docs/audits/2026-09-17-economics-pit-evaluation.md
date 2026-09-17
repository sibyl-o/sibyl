# Economics historical input and comparison audit

## Confirmed before repair

The autopilot's economics branch constructed each model but evaluated curated
Fed/GDP/payrolls events with shared/default macro inputs. It did not prove an
artifact training cutoff or common out-of-sample cohort. Its no-production path
could promote an unevaluated economics candidate directly. The monthly CPI R
trainer used macro inputs separate from Python serving extraction.

## Implemented scope

- Retain bounded official FRED responses with an explicit daily real-time vintage,
  request identity, raw bytes/hash and actual capture timestamp. Refuse conflicting
  captures, pagination, unsupported units, future observations and malformed values.
- For original monthly CPI, use the previous New York date's FRED vintage, the
  preceding original CPI release, and the real serving feature extractor.
- The R preparation helper calls that Python extractor, exports the cutoff, last
  training release, release hashes and complete training-input digest. Python
  EconomicsBayesianExpert save/load preserves them.
- Autopilot freezes one declared CPI holdout and private per-event contexts before
  either contender runs. It requires a loaded compatible CPI posterior, reproduces
  the declared training inputs, checks trained_through < fit_before < first holdout
  decision, and requires identical cohort/input hashes. No rule/default fallback
  qualifies. Economics bootstrap without production is refused.

## Explicit inputs

Set SIBYL_ECONOMICS_EVALUATION_PLAN to a JSON file (paths relative to that file):

```json
{
  "version": "cpi_pit_holdout_v1",
  "original_releases": "original-releases.json",
  "vintage_dir": "vintages",
  "holdout_periods": [[2025, 7], [2025, 8]],
  "thresholds": [0.1, 0.2, 0.3]
}
```

No sample above is a registered scientific protocol. Choose and freeze the cohort
before comparing candidates; this change does not enforce external preregistration.
The original release archive must contain preceding releases and the training
periods declared by both artifacts. Required FRED vintages must already exist.

Explicit archive commands (not executed against the upstream service here):

```sh
python -m sibyl.domains.economics.data.vintage_archive capture \
  --series T10YIE --vintage 2025-08-11 --archive /path/to/vintages
python -m sibyl.domains.economics.data.vintage_archive import \
  --series T10YIE --vintage 2025-08-11 --archive /path/to/vintages \
  --response /path/to/raw-response.json --captured-at 2026-09-17T12:00:00Z
```

Capture reads FRED_API_KEY from the environment; the archive excludes it. Import
requires the actual response capture timestamp. A later capture of an old upstream
vintage is allowed and never represented as a contemporaneous historical capture.

## Verification

The initial seven regressions failed: missing evaluation helper and the old
no-plan dispatcher returning metrics. After repair, 897 bounded economics and
retrain-loop tests passed, including real original-release parsing, retained FRED
responses, serving extraction, posterior loading/prediction, immutable common
inputs, actual run_once and registry refusal paths, and the R data-preparation
helper (no Stan training). Six source files passed mypy; changed Python files
passed Ruff and formatting. Raw logs are /private/tmp/economics-evaluation-red.log,
/private/tmp/economics-bounded-final.log and /private/tmp/economics-mypy-final.log.
Full repository gate is deferred to isolated composition with #2255's test IPC
seal; this older base must not run the broad suite.

## Remaining limits

- This is finite original-monthly-CPI predictive evaluation. Fed/GDP/payrolls and
  other target families do not gain point-in-time evaluation from this change.
- Cutoff verification binds declared training metadata to reproduced retained
  inputs; it cannot prove when a training process ran or exclude dishonest metadata.
- Input hashes are local evidence, not signed upstream attestations. FRED's daily
  vintage resolution is handled conservatively, not upgraded to intraday evidence.
- Market prices remain simulated 50-cent midpoints without execution costs; no
  executable historical PnL or profitability claim follows from these scores.
- No archive population, model training, registry promotion, live settings change
  or deployment was performed. Legacy artifacts remain ineligible until genuinely
  retrained with these inputs. The existing generic economics training schedule
  is not configured here to generate these CPI-specific artifacts; explicit R
  training flags are required. Production readiness remains open.
