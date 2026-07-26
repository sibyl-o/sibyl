# Sweep-Only GitHub-Issue Creation Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Close the ingress-vs-sweep concurrent-create race (the last gate before `SIBYL_INCIDENTS_GITHUB=1`) by making the sweep's `run_reconcile` the sole call site in the system that can ever create a new GitHub issue.

**Architecture:** Add one fail-closed parameter, `allow_create: bool = False`, to `ensure_issue()`. The live alert path (`GitHubProjector`) already omits this parameter in both its call sites, so it gets the new safe default automatically — zero change needed there. `run_reconcile()`'s create/adopt phase is the one caller updated to pass `allow_create=True` explicitly.

**Tech Stack:** Python 3.13, pytest, `unittest.mock`/`pytest.MonkeyPatch` (no real gh CLI, no real PG — matches existing test conventions in this module).

## Global Constraints

- **Fail-closed default:** `ensure_issue`'s new `allow_create` parameter defaults to `False`. Only `run_reconcile`'s call passes `True`, and it must be passed **explicitly** — never rely on a default of `True` anywhere.
- **Zero change to `GitHubProjector`** (`incident_projector_github.py`'s `GitHubProjector` class): its `open` and `recurrence` branches already omit the `allow_create` kwarg entirely — do not add it there. If you find yourself editing `GitHubProjector`, stop — that is out of scope for this plan.
- **The gate must sit after the D4 section, before the `# ── CREATE ──` comment** in `ensure_issue` — return-existing, adopt-by-marker, and D4-reopen all run unconditionally regardless of `allow_create`. Only the final creation block (title/body/labels construction, `client.create_issue`, `store.set_gh_issue_number`) becomes unreachable when `allow_create=False`.
- **No migration, no new store method, no new deploy unit** — this is a pure application-code change to two existing files plus their test files.
- Spec: `docs/superpowers/specs/2026-07-26-incident-sweep-only-create-design.md`.

---

## Task 1: `ensure_issue()` fail-closed `allow_create` gate

**Files:**
- Modify: `src/sibyl/monitoring/incident_projector_github.py` (the `ensure_issue` function, lines 48-119 as of this plan's writing)
- Modify: `tests/unit/monitoring/test_incident_ensure.py`
- Modify: `tests/unit/monitoring/test_incident_projector_github.py`

**Interfaces:**
- Consumes: nothing new — this task only adds a parameter to an existing function.
- Produces: `ensure_issue(client, store, incident_id, *, open_issues=None, redactor=redact, allow_create: bool = False) -> int | None`. Task 2 depends on this exact signature and default.

The current `ensure_issue` (verbatim, for reference — do not paste this into the diff, it's shown so you can locate the exact insertion point):

```python
def ensure_issue(
    client: _GitHubClientLike,
    store: _IncidentStoreLike,
    incident_id: int,
    *,
    open_issues: list[dict[str, Any]] | None = None,
    redactor: Any = redact,
) -> int | None:
    """Idempotently ensure a GitHub issue exists for ``incident_id``.

    Order: return-existing -> adopt-by-marker -> D4 (reopen-first on
    auto_resolved / relates-to on operator_resolved) -> create. Best-effort:
    failures during reopen/create are caught and result in ``None`` (leaving
    ``gh_issue_number`` NULL so the next call retries — dedup-safe via the
    adopt-by-marker step).
    """
    inc = store.get(incident_id)
    if inc is None:
        return None
    if inc["gh_issue_number"] is not None:
        return int(inc["gh_issue_number"])

    signature_hash = inc["signature_hash"]
    marker = f"<!-- sig:{signature_hash} -->"

    # ── ADOPT: heal a create-succeeded-but-store-failed orphan ──────────
    issues = open_issues if open_issues is not None else client.list_open_incident_issues()
    for issue in issues:
        if marker in (issue.get("body") or ""):
            number = int(issue["number"])
            store.set_gh_issue_number(incident_id, number)
            return number

    # ── D4: route recurrence of a previously-closed signature ───────────
    relates: int | None = None
    prior = store.most_recent_closed(signature_hash)
    if prior is not None and prior["gh_issue_number"] is not None:
        prior_number = int(prior["gh_issue_number"])
        if prior["close_reason"] == "auto_resolved":
            try:
                client.reopen(prior_number, "Recurred after auto-resolve.")
            except GitHubError:
                logger.warning(
                    "ensure_issue: reopen of #%s failed, falling through to create",
                    prior_number,
                    exc_info=True,
                )
            else:
                store.set_gh_issue_number(incident_id, prior_number)
                store.increment_reopen_count(incident_id)
                return prior_number
        elif prior["close_reason"] == "operator_resolved":
            relates = prior_number

    # ── CREATE ────────────────────────────────────────────────────────
    sev = inc["severity"]
    domain = inc["domain"]
    title = redactor(f"[{sev}] {inc['signature_debug']}")[:200]
    body = redactor(_issue_body_context(inc)) + "\n\n" + marker
    if relates is not None:
        body = f"Relates to #{relates}\n\n" + body
    labels = ["incident", f"sev/{sev}"] + ([f"domain/{domain}"] if domain else [])

    try:
        number = client.create_issue(title, body, labels)
    except GitHubError:
        logger.warning(
            "ensure_issue: create_issue failed for incident %s", incident_id, exc_info=True
        )
        return None
    store.set_gh_issue_number(incident_id, number)
    return number
```

- [ ] **Step 1: Write the failing tests in `test_incident_ensure.py`**

Two changes to this file:

**(1a) Add `allow_create=True` to the 8 existing tests that reach the CREATE block.** These currently call `ensure_issue(client, store, 1)` (or similar) with no `allow_create` argument; once the default flips to `False`, they'll stop reaching `create_issue` and fail their own assertions unless updated. Apply these exact edits (find-and-replace within each test function — do not touch any other test):

In `test_ensure_issue_d4_reopen_failure_falls_through_to_create` (currently at line 125):
```python
    result = ensure_issue(client, store, 1)
```
→
```python
    result = ensure_issue(client, store, 1, allow_create=True)
```

In `test_ensure_issue_d4_operator_resolved_creates_new_issue_with_relates` (currently at line 143): same substitution — `ensure_issue(client, store, 1)` → `ensure_issue(client, store, 1, allow_create=True)`.

In `test_ensure_issue_plain_create_stamps_labels_and_number` (currently at line 160): same substitution.

In `test_ensure_issue_plain_create_no_domain_label_when_domain_none` (currently at line 175): the call is `ensure_issue(client, store, 1)` (return value not captured) → `ensure_issue(client, store, 1, allow_create=True)`.

In `test_ensure_issue_body_marker_intact` (currently at line 188): same substitution.

In `test_ensure_issue_create_failure_returns_none` (currently at line 218): `result = ensure_issue(client, store, 1)` → `result = ensure_issue(client, store, 1, allow_create=True)`.

In `test_ensure_issue_uses_injected_redactor` (currently at line 236): `ensure_issue(client, store, 1, redactor=fake_redactor)` → `ensure_issue(client, store, 1, redactor=fake_redactor, allow_create=True)`.

In `test_ensure_issue_auto_resolved_with_null_issue_number_falls_through_to_create` (currently at line 268): `result = ensure_issue(client, store, 1)` → `result = ensure_issue(client, store, 1, allow_create=True)`.

**Do NOT add `allow_create=True` to any other test in this file** — `test_ensure_issue_returns_existing_number_without_create`, `test_ensure_issue_adopts_existing_issue_by_marker`, `test_ensure_issue_adopt_calls_list_open_incident_issues_when_not_passed`, `test_ensure_issue_d4_auto_resolved_reopens_prior_issue`, `test_ensure_issue_returns_none_when_incident_missing`, and `test_ensure_issue_reopen_comment_mentions_recurrence` never reach the create block and must keep testing the **default** (`allow_create` omitted) to prove the default is genuinely safe.

**(1b) Add two new tests** at the end of the file, before the `if __name__ == "__main__":` line:

```python
# ── (k) allow_create=False gates create, ungated paths still work ───────


def test_ensure_issue_default_blocks_create_when_no_candidate() -> None:
    """The new default (allow_create omitted, i.e. False): no existing
    number, no adopt candidate, no D4 candidate -> None, create_issue never
    called. This is the live path's new baseline behavior."""
    store = _store()
    client = _client()

    result = ensure_issue(client, store, 1)

    assert result is None
    client.create_issue.assert_not_called()
    store.set_gh_issue_number.assert_not_called()


def test_ensure_issue_default_blocks_operator_resolved_relates_create() -> None:
    """allow_create=False (default) + an operator_resolved prior: the
    Relates-to issue needs a create, which is gated off -> None. No mutation
    of any kind — repeating this call must be side-effect-free (see next
    test)."""
    store = _store(
        most_recent_closed={"id": 0, "gh_issue_number": 5, "close_reason": "operator_resolved"}
    )
    client = _client()

    result = ensure_issue(client, store, 1)

    assert result is None
    client.create_issue.assert_not_called()
    client.reopen.assert_not_called()
    store.set_gh_issue_number.assert_not_called()


def test_ensure_issue_repeated_gated_calls_on_operator_resolved_are_pure() -> None:
    """Repeated allow_create=False calls against an operator_resolved D4
    prior must produce ZERO GitHub or PG mutations on EITHER call — proves
    the operator_resolved branch (a local `relates = prior_number`
    assignment) has no repeatable side effect above the gate. Spec
    docs/superpowers/specs/2026-07-26-incident-sweep-only-create-design.md
    §5.1's invariant."""
    store = _store(
        most_recent_closed={"id": 0, "gh_issue_number": 5, "close_reason": "operator_resolved"}
    )
    client = _client()

    first = ensure_issue(client, store, 1)
    second = ensure_issue(client, store, 1)

    assert first is None
    assert second is None
    client.create_issue.assert_not_called()
    client.reopen.assert_not_called()
    client.comment.assert_not_called()
    store.set_gh_issue_number.assert_not_called()
    store.increment_reopen_count.assert_not_called()
```

- [ ] **Step 2: Run the new/modified tests to verify they fail correctly**

Run: `cd /Users/dro/rice/sibyl-incident-concurrency-fix && uv run pytest tests/unit/monitoring/test_incident_ensure.py -q`

Expected: the 8 modified tests now FAIL (they call with `allow_create=True` but `ensure_issue` doesn't accept that parameter yet — `TypeError: ensure_issue() got an unexpected keyword argument 'allow_create'`). The 3 new tests in Step 1b also FAIL or behave incorrectly (since `ensure_issue` currently has no gate — it will reach `create_issue` where the new tests expect it not to).

- [ ] **Step 3: Implement the `allow_create` parameter and gate in `incident_projector_github.py`**

Change the signature (add the new parameter):

```python
def ensure_issue(
    client: _GitHubClientLike,
    store: _IncidentStoreLike,
    incident_id: int,
    *,
    open_issues: list[dict[str, Any]] | None = None,
    redactor: Any = redact,
    allow_create: bool = False,
) -> int | None:
```

Update the docstring to state the new behavior and the purity invariant:

```python
    """Idempotently ensure a GitHub issue exists for ``incident_id``.

    Order: return-existing -> adopt-by-marker -> D4 (reopen-first on
    auto_resolved / relates-to on operator_resolved) -> create. Best-effort:
    failures during reopen/create are caught and result in ``None`` (leaving
    ``gh_issue_number`` NULL so the next call retries — dedup-safe via the
    adopt-by-marker step).

    ``allow_create`` defaults to ``False`` (fail-closed): unless the caller
    explicitly opts in, this function never reaches the create block, no
    matter how many times it's called. The sweep's ``run_reconcile`` is the
    only caller that passes ``allow_create=True`` — it is single-flighted
    by an flock, making it the sole place in the system that can ever
    create a new GitHub issue. Every branch above the create block (return-
    existing, adopt, D4) must remain pure or idempotent-only so repeated
    gated calls are always safe to retry.
    """
```

Insert the gate immediately after the D4 section (after the `elif prior["close_reason"] == "operator_resolved": relates = prior_number` line) and immediately before the `# ── CREATE ──` comment:

```python
        elif prior["close_reason"] == "operator_resolved":
            relates = prior_number

    if not allow_create:
        return None

    # ── CREATE ────────────────────────────────────────────────────────
```

(Everything else in the function is unchanged.)

- [ ] **Step 4: Run the tests again to verify they pass**

Run: `cd /Users/dro/rice/sibyl-incident-concurrency-fix && uv run pytest tests/unit/monitoring/test_incident_ensure.py -v`

Expected: all tests PASS, including the 8 modified and 3 new ones. Count should be 14 (original) + 3 (new) = 17 passed.

- [ ] **Step 5: Add the `GitHubProjector` open-branch `None`-handling test**

This is a documentation/regression test proving the *consumer* of the new default behaves correctly — it does not require any change to `GitHubProjector` itself (per this plan's Global Constraints). Add to `tests/unit/monitoring/test_incident_projector_github.py`, immediately after `test_open_action_calls_ensure_issue` (around line 38):

```python
def test_open_action_handles_none_from_ensure_issue_cleanly() -> None:
    """When ensure_issue returns None (the new default behavior — allow_create
    defaults to False), the open branch must not raise, retry, or attempt to
    read a gh_issue_number from the return value. It has none to read."""
    projector, _client, _store = _projector()

    with patch(
        "sibyl.monitoring.incident_projector_github.ensure_issue", return_value=None
    ) as mock_ensure:
        projector.project({"action": "open", "incident_id": 1, "inserted": True})

    mock_ensure.assert_called_once()
```

- [ ] **Step 6: Run the projector tests to verify they pass**

Run: `cd /Users/dro/rice/sibyl-incident-concurrency-fix && uv run pytest tests/unit/monitoring/test_incident_projector_github.py -v`

Expected: all tests PASS (the existing `test_open_action_calls_ensure_issue` still asserts `mock_ensure.assert_called_once_with(client, store, 1)` — no kwargs — which remains true, since `GitHubProjector` was not touched).

- [ ] **Step 7: Lint, format, typecheck**

Run:
```bash
cd /Users/dro/rice/sibyl-incident-concurrency-fix
uv run ruff check src/sibyl/monitoring/incident_projector_github.py tests/unit/monitoring/test_incident_ensure.py tests/unit/monitoring/test_incident_projector_github.py
uv run ruff format --check src/sibyl/monitoring/incident_projector_github.py tests/unit/monitoring/test_incident_ensure.py tests/unit/monitoring/test_incident_projector_github.py
uv run mypy src/sibyl/monitoring/incident_projector_github.py
```
Expected: `All checks passed!`, `2 files already formatted` (or however many changed — should report no reformatting needed if you matched the style above), `Success: no issues found`.

- [ ] **Step 8: Commit**

```bash
git -C /Users/dro/rice/sibyl-incident-concurrency-fix add src/sibyl/monitoring/incident_projector_github.py tests/unit/monitoring/test_incident_ensure.py tests/unit/monitoring/test_incident_projector_github.py
git -C /Users/dro/rice/sibyl-incident-concurrency-fix commit -F <msgfile>
```
Commit message (write to a temp file first, then `-F`): `feat(incidents): fail-closed allow_create gate on ensure_issue (closes ingress-vs-sweep create race)`

---

## Task 2: `run_reconcile()` opts in to `allow_create=True`

**Files:**
- Modify: `src/sibyl/monitoring/incident_reconcile.py` (line 110 as of this plan's writing)
- Modify: `tests/unit/monitoring/test_incident_reconcile.py`

**Interfaces:**
- Consumes: `ensure_issue(client, store, incident_id, *, open_issues=None, redactor=redact, allow_create: bool = False) -> int | None` — Task 1's output. This task is the ONLY caller anywhere in the codebase that passes `allow_create=True`.
- Produces: nothing new for later tasks — this is the last task in this plan.

**Context:** `test_incident_reconcile.py` has 6 fake `ensure_issue` replacements (lambdas and local functions passed to `pytest.MonkeyPatch.context().setattr(...)`) with signature `(client, store, inc_id, open_issues=None)`. Once the real call site passes `allow_create=True` as a keyword argument, every one of these fakes will raise `TypeError: <lambda>() got an unexpected keyword argument 'allow_create'` unless updated to accept it.

- [ ] **Step 1: Write/update the failing tests in `test_incident_reconcile.py`**

**(1a) Add an `allow_create` parameter to all 6 fake `ensure_issue` replacements.** Each currently has signature `(client, store, inc_id, open_issues=None)` (some use `client_arg`/`store_arg` as parameter names — keep whatever names each one already uses, just add the new parameter). Apply this same one-parameter addition to each of the 6:

In `test_reconcile_create_pass_capped_at_max_creates` (currently line 145):
```python
            lambda client, store, inc_id, open_issues=None: next(fresh_numbers),
```
→
```python
            lambda client, store, inc_id, open_issues=None, allow_create=False: next(
                fresh_numbers
            ),
```

In `test_reconcile_create_pass_uses_ensure_issue_chokepoint` (currently line 162):
```python
    def _fake_ensure_issue(client_arg, store_arg, inc_id, open_issues=None):
```
→
```python
    def _fake_ensure_issue(client_arg, store_arg, inc_id, open_issues=None, allow_create=False):
```

In `test_reconcile_create_not_counted_when_ensure_issue_returns_already_open_number` (currently line 187):
```python
            lambda client, store, inc_id, open_issues=None: 7,
```
→
```python
            lambda client, store, inc_id, open_issues=None, allow_create=False: 7,
```

In `test_reconcile_create_pass_stops_after_consecutive_failures` (currently line 209):
```python
    def _fake_ensure_issue(client_arg, store_arg, inc_id, open_issues=None):
```
→
```python
    def _fake_ensure_issue(client_arg, store_arg, inc_id, open_issues=None, allow_create=False):
```

In `test_reconcile_isolated_failure_does_not_trip_breaker` (currently line 236): same substitution as above.

In `test_reconcile_create_pass_one_bad_incident_does_not_abort_rest` (currently line 259): same substitution as above.

**(1b) Add a new regression test** proving the sweep is the one caller that opts in explicitly. Add to `test_incident_reconcile.py`, immediately after `test_reconcile_create_pass_uses_ensure_issue_chokepoint`:

```python
def test_reconcile_create_pass_passes_allow_create_true_explicitly() -> None:
    """run_reconcile is the ONLY caller in the system authorized to create a
    new GitHub issue — it must pass allow_create=True explicitly (never rely
    on ensure_issue's fail-closed default). Regression guard against a future
    edit accidentally dropping the system's only opt-in.
    docs/superpowers/specs/2026-07-26-incident-sweep-only-create-design.md
    §5.3."""
    store = MagicMock()
    client = MagicMock()
    client.list_open_incident_issues.return_value = []
    store.incidents_needing_issue.return_value = [{"id": 1, "signature_hash": "sigA"}]
    store.active_with_issue.return_value = []
    store.closed_with_issue.return_value = []

    calls = []

    def _fake_ensure_issue(client_arg, store_arg, inc_id, open_issues=None, allow_create=False):
        calls.append(allow_create)
        return 55

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("sibyl.monitoring.incident_reconcile.ensure_issue", _fake_ensure_issue)
        run_reconcile(store, client, max_creates=5)

    assert calls == [True]
```

- [ ] **Step 2: Run the tests to verify they fail correctly**

Run: `cd /Users/dro/rice/sibyl-incident-concurrency-fix && uv run pytest tests/unit/monitoring/test_incident_reconcile.py -q`

Expected: the new `test_reconcile_create_pass_passes_allow_create_true_explicitly` FAILS (`assert calls == [True]` fails because `calls == [False]` — the real call site doesn't pass `allow_create=True` yet). The 6 modified fakes' tests still PASS at this point (adding an unused kwarg with a default doesn't break them) — this step's meaningful new-test-fails-first coverage is the one new test.

- [ ] **Step 3: Implement the one-line change in `incident_reconcile.py`**

Change line 110 from:
```python
            n = ensure_issue(client, store, inc["id"], open_issues=open_issues)
```
to:
```python
            n = ensure_issue(client, store, inc["id"], open_issues=open_issues, allow_create=True)
```

- [ ] **Step 4: Run the tests again to verify they pass**

Run: `cd /Users/dro/rice/sibyl-incident-concurrency-fix && uv run pytest tests/unit/monitoring/test_incident_reconcile.py -v`

Expected: all tests PASS, including the new regression test.

- [ ] **Step 5: Run the full incident test suite + lint/format/typecheck**

Run:
```bash
cd /Users/dro/rice/sibyl-incident-concurrency-fix
uv run pytest tests/unit/monitoring/ -k incident -q
uv run ruff check src/sibyl/monitoring/incident_reconcile.py tests/unit/monitoring/test_incident_reconcile.py
uv run ruff format --check src/sibyl/monitoring/incident_reconcile.py tests/unit/monitoring/test_incident_reconcile.py
uv run mypy src/sibyl/monitoring/incident_reconcile.py
```
Expected: all incident tests pass (should be the P1b-merged baseline count plus the 3 new tests from Task 1 plus the 1 new test from this task — verify against whatever the actual pre-task baseline count is, reported by the implementer), ruff/format/mypy clean.

- [ ] **Step 6: Commit**

```bash
git -C /Users/dro/rice/sibyl-incident-concurrency-fix add src/sibyl/monitoring/incident_reconcile.py tests/unit/monitoring/test_incident_reconcile.py
git -C /Users/dro/rice/sibyl-incident-concurrency-fix commit -F <msgfile>
```
Commit message: `feat(incidents): run_reconcile is the sole allow_create=True caller (sweep-only issue creation)`

---

## Final verification (after both tasks)

- [ ] `cd /Users/dro/rice/sibyl-incident-concurrency-fix && just pre-push` — full local CI mirror green (ruff check/format, mypy on the diff, pytest, config/OpenAPI/guard drift, 54/54 guard tests, OCaml, smoke paths).
- [ ] No migration, no new store method, no new deploy unit touched — confirm with `git diff --stat main` that only the 4 files above changed.
