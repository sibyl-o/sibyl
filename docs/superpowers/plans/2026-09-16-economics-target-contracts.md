# Economics target contracts implementation plan

> For agentic workers: use `superpowers:executing-plans` task by task. The user
> has authorized inline execution and independent final review; no deployment
> or publishing is delegated to this workstream.

**Goal:** Make CPI and Fed prediction, artifact, settlement, and evaluation
targets explicit and consistent, and refresh the economics macro snapshot.

**Architecture:** Economics-owned target definitions and validated original
release records provide the contract shared by existing modules. Incompatible
legacy inputs abstain. Factory edits are confined to granted economics hunks.

**Tech stack:** Existing Python/pandas/httpx, JSON artifacts, R trainer sources,
pytest and the shared virtualenv. No dependencies added.

**Spec:** `docs/superpowers/specs/2026-09-16-economics-target-contracts-design.md`

## Global constraints

- Start from `a2b47911120e978723e5504d576c60a486207653` in this successor worktree.
- No model training, promotion, deployment, or historical evidence rewrite.
- Preserve existing YoY features for their existing YoY consumers.
- No proxy is accepted as an original official settlement observation.
- Root owns push/PR. Commit messages have no coauthor or AI attribution trailer.
- Interpreter: `/Users/dro/rice/sibyl/.venv/bin/python`; set `PYTHONPATH` to this
  worktree's `src`. Offline pytest uses `--disable-socket --allow-unix-socket`.

## Task 1 — Target metadata and predicates

Files: create `src/sibyl/domains/economics/targets.py`; modify `parser.py`;
create `tests/unit/domains/economics/test_target_contracts.py`.

Interface: `fed_decision_matches(category: str, delta_bps: int) -> bool`,
`cpi_matches(threshold: float, reported_mom: float) -> bool`, and shared target IDs.

- [ ] Add real-parser assertions for H0/H25/H26/C25/C26 and signed CPI T strikes.
- [ ] Prove the supported Fed outcomes form one partition on moves -100..100
  in 25bp steps; prove CPI 0.3 does not settle an above-0.3 contract YES.
- [ ] Run the new module and observe wrong baseline metadata/comparisons.
- [ ] Add the shared definitions and carry them in parser metadata. Reject
  legacy/unsupported shapes without pretending their target is compatible.
- [ ] Run parser/target tests and commit the independently testable contract.

Representative regression:

```python
meta = EconomicsContractParser().parse("KXFEDDECISION-26SEP-H25")
assert meta.extra["action"] == "hike"
assert meta.extra["basis_points"] == 25
assert meta.extra["comparison"] == "equal"
assert not cpi_matches(0.3, 0.3)
```

## Task 2 — Official observation provider and settlement

Files: create `data/official_releases.py` and its tests; modify only
`cli/factory.py::_make_economics_settler` and economics settlement tests.

Interface: immutable CPI/Fed release records with target ID, reference period,
published time, source URL and digest; provider lookups return a record or None.

- [ ] Add original BLS headline fixtures for increase, decrease, unchanged;
  wrong-year/month, annual-only, revised/corrected, and malformed cases reject.
- [ ] Add exact-date Federal Reserve statement fixtures for hold/25/50bp moves;
  a dissenting proposal and an incorrect meeting page must not become the move.
- [ ] Add real settler tests: source value vs contradictory FRED proxy,
  strict equality, missing original release, partial transport failure, and
  one shared source lookup per repeated event.
- [ ] Observe failing tests, then implement validated providers and cache rules.
- [ ] Wire provider observations into only CPI/Fed settlement; retain pending
  semantics and leave other contract families unchanged.
- [ ] Run provider/settler modules and the two civil-basis scripts; commit.

Representative regression:

```python
release = CPIRelease(
    year=2025, month=7, value=0.2,
    published_at=datetime(2025, 8, 12, 12, 30, tzinfo=UTC),
    source_url="https://www.bls.gov/news.release/archives/cpi_08122025.htm",
    content_sha256="0" * 64,
)
result = settle({"KXCPI-25JUL-T0.2"})
assert result == [("KXCPI-25JUL-T0.2", False, 0.2)]
assert missing_original_release.pending == frozenset({"KXCPI-25JUL-T0.2"})
```

## Task 3 — Prediction units, artifact compatibility and FedWatch

Files: `model.py`, `distribution_model.py`, `features.py`, `bayesian_expert.py`,
`data/nowcast_fetcher.py`, `data/consensus_fetcher.py`, `data/fedwatch_fetcher.py`,
`plugin.py`, and corresponding unit tests.

- [ ] Add incompatible real posterior fixtures and save/load target round-trips.
- [ ] Add MoM-vs-YoY counterexamples using a real model and parser, including
  negative CPI changes, exact reported thresholds, and no monthly inputs.
- [ ] Add Fed same-meeting partition tests and invalid/missing bucket cases.
- [ ] Observe failures, then isolate named monthly inputs and target-gate legacy
  experts. Retain YoY input meanings for annual CPI contracts.
- [ ] Use reported-value cutoff geometry for monthly probability pricing;
  normalize Fed rule category weights and blend only complete same-meeting data.
- [ ] Run all economics prediction/data tests and commit.

Representative regression:

```python
prediction = model.predict_full("KXCPI-26JUL-T0.3", meta, **context)
assert prediction["confidence"] == 0.0  # legacy YoY artifact selected
assert prediction["refusal_reason"] == "incompatible_target_artifact"
assert sum(fed_category_probabilities.values()) == pytest.approx(1.0)
```

## Task 4 — Original-release training and evaluation inputs

Files: `backtest.py`, `bayesian/train_economics_cpi.R`,
`bayesian/export_posterior_cpi.R`, any small economics-owned R data helper,
and corresponding Python/R input tests.

- [ ] Add explicit original-release event tests and prove default revised/YoY
  history cannot create CPI evaluation rows. Refused predictions produce no row.
- [ ] Add a base-R data-preparation smoke test with original monthly observations;
  assert target values and lag features, without loading/fitting Stan.
- [ ] Observe failures; require original-release input in CPI training and stamp
  the new target/provenance only after input validation. Synthetic output stays
  incompatible with serving.
- [ ] Replace old Fed C1/C2 examples with modern category predicates and exclude
  neutral fallback evidence from failed predictions.
- [ ] Run backtest and R data-helper tests and commit.

## Task 5 — Macro refresh and final verification

Files: `plugin.py`, only `cli/factory.py::_wire_economics_macro`, macro/plugin
tests, economics README, and a successor audit report.

- [ ] Add a real temporary-parquet provider test: startup data changes, TTL
  expires, and the next context/nowcast sees the new shared snapshot.
- [ ] Observe failure; attach the provider and read its cached snapshot at each
  context boundary. Retain explicit injected snapshots for isolated callers.
- [ ] Run all economics unit tests and affected CLI/settlement modules.
- [ ] Run Ruff lint/format, civil-day basis and declared-basis gates, and diff
  whitespace checks. Report unavailable runtime coverage separately.
- [ ] Update the tracked spec/plan and audit with exact tests, limitations,
  source links and change ownership; commit and request independent review.

## Plan review

Target units, exact/tail predicates, incompatible-artifact behavior, original
release source validation, historical inputs and refresh each have a testable
task. No task starts with production code; each starts with a reachable failing
regression.
