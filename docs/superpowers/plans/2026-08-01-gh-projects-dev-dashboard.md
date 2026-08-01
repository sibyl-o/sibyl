# GH Projects + Milestones Dev Dashboard Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Give the repo owner a GitHub-native dashboard (7 Milestones + 6 Projects v2 + a nightly sync Action) that shows both strategic release-ladder position and tactical dev-work status, without reading `docs/ROADMAP.md`/ADRs directly.

**Architecture:** Two standalone Python scripts (`scripts/setup_gh_dashboard.py` for one-time idempotent creation of Milestones/label/Projects/fields/tracking-issues, `scripts/sync_release_gate.py` for the recurring criteria→field sync) share a small `gh` CLI wrapper module (`scripts/_gh_project_lib.py`). A new GH Actions workflow runs the sync script nightly on the existing self-hosted gmk runner pool. All GitHub-side mutations go through `gh` CLI/API calls (no GitHub App, no GraphQL client library).

**Tech Stack:** Python 3 (stdlib `subprocess`/`json`/`argparse`/`dataclasses` only — no new dependency), `gh` CLI 2.96.0+, GitHub Actions (self-hosted runner), `pytest` + `unittest.mock`.

## Global Constraints

- Spec of record: `docs/superpowers/specs/2026-08-01-gh-projects-dev-dashboard-design.md` (PR #1622). Every task below implements one piece of that spec; do not deviate from the decisions in its §2 table without checking back with the user.
- No new Python dependencies — stdlib only (`subprocess`, `json`, `argparse`, `dataclasses`, `re`, `sys`). This mirrors `scripts/sync_stats.py`'s style, the closest existing precedent for a "compute + sync a doc/external-state" script in this repo.
- All scripts follow the `scripts/sync_stats.py` structure: module docstring (motivation + usage + exit codes) → `from __future__ import annotations` → small pure functions first, I/O-touching functions after → `argparse`-based `main()`.
- Tests load the script via `importlib.util.spec_from_file_location` (these are standalone scripts, not an installed package) — mirror `tests/unit/scripts/test_sync_stats.py`'s `_load_module()` helper exactly.
- Run tests with `uv run pytest tests/unit/scripts/ -o "addopts=" -q` (unit-only default `addopts` already excludes nothing relevant here, but be explicit since these are new files pytest must discover).
- Two prerequisites belong to the **repo owner**, not to whoever executes this plan — flagged again at the exact task where they block:
  1. `gh auth refresh -s project` (interactive local `gh` auth) — blocks Task 8's live execution.
  2. A `PROJECTS_SYNC_TOKEN` repo secret (fine-grained PAT with Projects v2 write) — blocks Task 9's live trigger.
- Commit style: simple messages, no Co-Authored-By (per this repo's CLAUDE.md). Work happens on the existing worktree/branch `claude/gh-dashboard-spec-2026-08-01` (PR #1622 already open for the spec) — continue committing to that same branch/PR rather than opening a new one, since this plan is still docs+tooling for the same unmerged change.

---

### Task 1: `gh` CLI wrapper core (`scripts/_gh_project_lib.py`)

**Files:**
- Create: `scripts/_gh_project_lib.py`
- Test: `tests/unit/scripts/test_gh_project_lib.py`

**Interfaces:**
- Produces: `run_gh(args: list[str], input_text: str | None = None) -> str` (raises `GhCommandError` on nonzero exit), `run_gh_json(args: list[str]) -> Any`, exception class `GhCommandError(RuntimeError)` carrying `.args_list`, `.returncode`, `.stderr`.

- [ ] **Step 1: Write the failing tests**

```python
# tests/unit/scripts/test_gh_project_lib.py
"""Tests for scripts/_gh_project_lib.py — the shared `gh` CLI wrapper.

Every function here shells out to the real `gh` binary in production; tests
never do that — they monkeypatch subprocess.run and assert on the argv gh
would have received, plus on how stdout/stderr/returncode get turned into
either a return value or a GhCommandError.
"""

from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "_gh_project_lib.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("_gh_project_lib", _SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


gh_lib = _load_module()


def _fake_run(returncode: int, stdout: str = "", stderr: str = ""):
    def _inner(args, input=None, capture_output=None, text=None, check=None):
        result = MagicMock()
        result.args = args
        result.returncode = returncode
        result.stdout = stdout
        result.stderr = stderr
        return result

    return _inner


def test_run_gh_returns_stdout_on_success(monkeypatch):
    monkeypatch.setattr(subprocess, "run", _fake_run(0, stdout="hello\n"))
    assert gh_lib.run_gh(["issue", "list"]) == "hello\n"


def test_run_gh_prepends_gh_binary(monkeypatch):
    captured = {}

    def _capture(args, **kwargs):
        captured["args"] = args
        result = MagicMock()
        result.returncode = 0
        result.stdout = ""
        result.stderr = ""
        return result

    monkeypatch.setattr(subprocess, "run", _capture)
    gh_lib.run_gh(["project", "list", "--owner", "sibyl-o"])
    assert captured["args"] == ["gh", "project", "list", "--owner", "sibyl-o"]


def test_run_gh_raises_on_nonzero_exit(monkeypatch):
    monkeypatch.setattr(subprocess, "run", _fake_run(1, stderr="boom"))
    with pytest.raises(gh_lib.GhCommandError) as exc_info:
        gh_lib.run_gh(["issue", "list"])
    assert exc_info.value.returncode == 1
    assert "boom" in str(exc_info.value)


def test_run_gh_passes_input_text(monkeypatch):
    captured = {}

    def _capture(args, input=None, **kwargs):
        captured["input"] = input
        result = MagicMock()
        result.returncode = 0
        result.stdout = ""
        result.stderr = ""
        return result

    monkeypatch.setattr(subprocess, "run", _capture)
    gh_lib.run_gh(["issue", "comment", "1", "--body-file", "-"], input_text="hi")
    assert captured["input"] == "hi"


def test_run_gh_json_parses_stdout(monkeypatch):
    monkeypatch.setattr(subprocess, "run", _fake_run(0, stdout='{"a": 1}'))
    assert gh_lib.run_gh_json(["project", "list", "--format", "json"]) == {"a": 1}
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/unit/scripts/test_gh_project_lib.py -o "addopts=" -q`
Expected: FAIL — `scripts/_gh_project_lib.py` does not exist yet (collection error).

- [ ] **Step 3: Write the implementation**

```python
# scripts/_gh_project_lib.py
"""Shared `gh` CLI wrapper for the GH Projects/Milestones dev dashboard.

Used by scripts/setup_gh_dashboard.py (one-time idempotent creation) and
scripts/sync_release_gate.py (recurring criteria sync). All GitHub-side
mutations in this dashboard go through the `gh` CLI, never a raw GraphQL/REST
client — this module is the single subprocess boundary so callers can be
unit-tested by monkeypatching subprocess.run instead of mocking network I/O.

Design spec: docs/superpowers/specs/2026-08-01-gh-projects-dev-dashboard-design.md
"""

from __future__ import annotations

import json
import subprocess
from typing import Any


class GhCommandError(RuntimeError):
    """A `gh` invocation exited non-zero."""

    def __init__(self, args_list: list[str], returncode: int, stderr: str) -> None:
        self.args_list = args_list
        self.returncode = returncode
        self.stderr = stderr
        super().__init__(
            f"gh {' '.join(args_list)} exited {returncode}: {stderr.strip()}"
        )


def run_gh(args: list[str], input_text: str | None = None) -> str:
    """Run `gh <args>`, returning stdout. Raises GhCommandError on failure."""
    result = subprocess.run(
        ["gh", *args],
        input=input_text,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise GhCommandError(args, result.returncode, result.stderr)
    return result.stdout


def run_gh_json(args: list[str]) -> Any:
    """Run `gh <args>` and parse stdout as JSON."""
    return json.loads(run_gh(args))
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/unit/scripts/test_gh_project_lib.py -o "addopts=" -q`
Expected: PASS (5 tests)

- [ ] **Step 5: Commit**

```bash
cd /Users/dro/rice/sibyl-gh-dashboard-spec
git add scripts/_gh_project_lib.py tests/unit/scripts/test_gh_project_lib.py
git commit -m "feat(scripts): gh CLI wrapper core for the dev-dashboard tooling"
```

---

### Task 2: Lookup helpers (`scripts/_gh_project_lib.py`)

**Files:**
- Modify: `scripts/_gh_project_lib.py`
- Modify: `tests/unit/scripts/test_gh_project_lib.py`

**Interfaces:**
- Consumes: `run_gh_json` from Task 1.
- Produces: `find_project_by_title(owner: str, title: str) -> dict | None`, `find_field_by_name(owner: str, project_number: int, name: str) -> dict | None`, `find_item_by_content_title(owner: str, project_number: int, title: str) -> dict | None`. Each returns the raw `gh --format json` dict for the matched object, or `None`.

- [ ] **Step 1: Write the failing tests**

Append to `tests/unit/scripts/test_gh_project_lib.py`:

```python
def _mock_json(monkeypatch, mapping):
    """monkeypatch gh_lib.run_gh_json to return mapping[tuple(args)]."""

    def _fake(args):
        key = tuple(args)
        if key not in mapping:
            raise AssertionError(f"unexpected gh args: {args}")
        return mapping[key]

    monkeypatch.setattr(gh_lib, "run_gh_json", _fake)


def test_find_project_by_title_matches(monkeypatch):
    _mock_json(
        monkeypatch,
        {
            (
                "project",
                "list",
                "--owner",
                "sibyl-o",
                "--format",
                "json",
                "-L",
                "100",
            ): {
                "projects": [
                    {"number": 1, "id": "PVT_1", "title": "Measurement"},
                    {"number": 2, "id": "PVT_2", "title": "Release Ladder"},
                ],
                "totalCount": 2,
            }
        },
    )
    result = gh_lib.find_project_by_title("sibyl-o", "Release Ladder")
    assert result == {"number": 2, "id": "PVT_2", "title": "Release Ladder"}


def test_find_project_by_title_no_match_returns_none(monkeypatch):
    _mock_json(
        monkeypatch,
        {
            (
                "project",
                "list",
                "--owner",
                "sibyl-o",
                "--format",
                "json",
                "-L",
                "100",
            ): {"projects": [], "totalCount": 0}
        },
    )
    assert gh_lib.find_project_by_title("sibyl-o", "Nope") is None


def test_find_field_by_name_matches(monkeypatch):
    _mock_json(
        monkeypatch,
        {
            (
                "project",
                "field-list",
                "2",
                "--owner",
                "sibyl-o",
                "--format",
                "json",
                "-L",
                "100",
            ): {
                "fields": [
                    {"id": "F_1", "name": "Title"},
                    {
                        "id": "F_2",
                        "name": "Gate Status",
                        "options": [
                            {"id": "OPT_PASS", "name": "PASS"},
                            {"id": "OPT_FAIL", "name": "FAIL"},
                        ],
                    },
                ]
            }
        },
    )
    result = gh_lib.find_field_by_name("sibyl-o", 2, "Gate Status")
    assert result["id"] == "F_2"
    assert result["options"][0]["name"] == "PASS"


def test_find_item_by_content_title_matches(monkeypatch):
    _mock_json(
        monkeypatch,
        {
            (
                "project",
                "item-list",
                "2",
                "--owner",
                "sibyl-o",
                "--format",
                "json",
                "-L",
                "100",
            ): {
                "items": [
                    {
                        "id": "ITEM_1",
                        "title": "Release Gate: v1.0",
                        "content": {"title": "Release Gate: v1.0", "url": "..."},
                    },
                    {
                        "id": "ITEM_2",
                        "title": "Release Gate: v1.1",
                        "content": {"title": "Release Gate: v1.1", "url": "..."},
                    },
                ]
            }
        },
    )
    result = gh_lib.find_item_by_content_title("sibyl-o", 2, "Release Gate: v1.1")
    assert result["id"] == "ITEM_2"
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/unit/scripts/test_gh_project_lib.py -o "addopts=" -q`
Expected: FAIL — `AttributeError: module '_gh_project_lib' has no attribute 'find_project_by_title'` (and the other two).

- [ ] **Step 3: Write the implementation**

Append to `scripts/_gh_project_lib.py`:

```python
def find_project_by_title(owner: str, title: str) -> dict | None:
    """Look up a GH Project (v2) by exact title. None if no match."""
    data = run_gh_json(
        ["project", "list", "--owner", owner, "--format", "json", "-L", "100"]
    )
    for project in data.get("projects", []):
        if project.get("title") == title:
            return project
    return None


def find_field_by_name(owner: str, project_number: int, name: str) -> dict | None:
    """Look up a custom field on a Project by exact name. None if no match."""
    data = run_gh_json(
        [
            "project",
            "field-list",
            str(project_number),
            "--owner",
            owner,
            "--format",
            "json",
            "-L",
            "100",
        ]
    )
    for field in data.get("fields", []):
        if field.get("name") == name:
            return field
    return None


def find_item_by_content_title(
    owner: str, project_number: int, title: str
) -> dict | None:
    """Look up a Project item by its content's (issue/PR) exact title."""
    data = run_gh_json(
        [
            "project",
            "item-list",
            str(project_number),
            "--owner",
            owner,
            "--format",
            "json",
            "-L",
            "100",
        ]
    )
    for item in data.get("items", []):
        content_title = item.get("content", {}).get("title", item.get("title"))
        if content_title == title:
            return item
    return None
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/unit/scripts/test_gh_project_lib.py -o "addopts=" -q`
Expected: PASS (9 tests)

- [ ] **Step 5: Commit**

```bash
git add scripts/_gh_project_lib.py tests/unit/scripts/test_gh_project_lib.py
git commit -m "feat(scripts): project/field/item lookup helpers in gh CLI wrapper"
```

**Note for implementer:** the exact JSON key names above (`projects`/`title`/`number`/`id`, `fields`/`options`, `items`/`content`) match `gh`'s documented Projects v2 JSON output shape as of 2.96.0, but this repo's `gh` auth currently lacks the `project` scope so it could not be confirmed against a live call while writing this plan (see Task 8's prerequisite). **First step of Task 8** is running one real `gh project list --owner sibyl-o --format json | jq .` and diffing the actual shape against what's coded here — fix field names then if they differ, before trusting any of this module's lookups.

---

### Task 3: Criteria parsing + aggregation (`scripts/sync_release_gate.py`)

**Files:**
- Create: `scripts/sync_release_gate.py`
- Test: `tests/unit/scripts/test_sync_release_gate.py`

**Interfaces:**
- Produces: `@dataclass CriterionResult(gate: str, status: str, detail: str)`, `parse_criteria_output(text: str) -> list[CriterionResult]`, `aggregate_gate_status(results: list[CriterionResult]) -> str` (one of `"PASS"`/`"FAIL"`/`"WARN"`/`"SKIP"`).

This task is pure logic — no `gh` calls, no I/O. It parses the exact output format of `scripts/verify_release_criteria.sh --v11`: `printf '%-4s %-5s %s\n' "$gate" "$status" "$detail"` (confirmed at `scripts/verify_release_criteria.sh:726`).

- [ ] **Step 1: Write the failing tests**

```python
# tests/unit/scripts/test_sync_release_gate.py
"""Tests for scripts/sync_release_gate.py.

Covers the two pure functions first (parsing scripts/verify_release_criteria.sh's
fixed-width output, aggregating per-criterion PASS/FAIL/WARN/SKIP into one
rung-level status) — these need no gh CLI and no mocking. gh-touching sync
logic is covered in test_sync_release_gate_sync.py-style tests added in Task 4.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "sync_release_gate.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("sync_release_gate", _SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


sync_release_gate = _load_module()

SAMPLE_OUTPUT = """\
M1   FAIL  no decision-look artifact on gmk — first pre-registered look 2026-08-19
M2   FAIL  control_1n frozen at 6 rows since 2026-07-16 (structurally unreachable)
M3   PASS  strategy_trials.py::current_n_trials wired
M4   FAIL  M4 is accruing toward its n>=100 window
M5   PASS  measurement-health status=pass
M6   WARN  pyproject at 1.0.1-dev, no cut yet
M7   PASS  C8/C10/C11 unchanged
M8   PASS  M8 satisfied same day via branch protection on the new sibyl-o org
M9   PASS  Status: Accepted
"""


def test_parse_criteria_output_parses_all_rows():
    results = sync_release_gate.parse_criteria_output(SAMPLE_OUTPUT)
    assert len(results) == 9
    assert results[0].gate == "M1"
    assert results[0].status == "FAIL"
    assert "2026-08-19" in results[0].detail
    assert results[2].gate == "M3"
    assert results[2].status == "PASS"


def test_parse_criteria_output_ignores_blank_lines():
    text = "M1   PASS  ok\n\nM2   PASS  ok\n"
    results = sync_release_gate.parse_criteria_output(text)
    assert len(results) == 2


def test_parse_criteria_output_ignores_non_matching_lines():
    text = "VERDICT: NOT READY — 3 gate(s) FAIL, 0 unverifiable\nM1   PASS  ok\n"
    results = sync_release_gate.parse_criteria_output(text)
    assert len(results) == 1
    assert results[0].gate == "M1"


def test_aggregate_gate_status_fail_wins():
    results = sync_release_gate.parse_criteria_output(SAMPLE_OUTPUT)
    assert sync_release_gate.aggregate_gate_status(results) == "FAIL"


def test_aggregate_gate_status_warn_when_no_fail():
    results = [
        sync_release_gate.CriterionResult("M1", "PASS", "ok"),
        sync_release_gate.CriterionResult("M2", "WARN", "caveat"),
    ]
    assert sync_release_gate.aggregate_gate_status(results) == "WARN"


def test_aggregate_gate_status_skip_when_no_fail_or_warn():
    results = [
        sync_release_gate.CriterionResult("M1", "PASS", "ok"),
        sync_release_gate.CriterionResult("M2", "SKIP", "gmk unreachable"),
    ]
    assert sync_release_gate.aggregate_gate_status(results) == "SKIP"


def test_aggregate_gate_status_pass_when_all_pass():
    results = [
        sync_release_gate.CriterionResult("M1", "PASS", "ok"),
        sync_release_gate.CriterionResult("M2", "PASS", "ok"),
    ]
    assert sync_release_gate.aggregate_gate_status(results) == "PASS"


def test_aggregate_gate_status_empty_is_pending():
    assert sync_release_gate.aggregate_gate_status([]) == "PENDING"
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/unit/scripts/test_sync_release_gate.py -o "addopts=" -q`
Expected: FAIL — `scripts/sync_release_gate.py` does not exist.

- [ ] **Step 3: Write the implementation**

```python
# scripts/sync_release_gate.py
"""Sync scripts/verify_release_criteria.sh output into the "Release Ladder"
GH Project's per-rung tracking issue.

Usage::

    scripts/verify_release_criteria.sh --v11 | \\
        uv run python scripts/sync_release_gate.py --rung v1.1

    # dry run — parse + aggregate + print what WOULD be synced, no gh calls
    scripts/verify_release_criteria.sh --v11 | \\
        uv run python scripts/sync_release_gate.py --rung v1.1 --dry-run

Design spec: docs/superpowers/specs/2026-08-01-gh-projects-dev-dashboard-design.md
(§4 Automation). Aggregation rule (spec §4 step 3): FAIL beats WARN beats SKIP
beats PASS; an empty criteria list (a rung with no scorecard implemented yet,
per spec §6) aggregates to PENDING.

Exit codes:
  0 — synced (or --dry-run completed)
  1 — gh command failed
  2 — usage error / rung not found in the Release Ladder project
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass

sys.path.insert(0, str(__file__.rsplit("/", 1)[0]))
import _gh_project_lib as gh_lib  # noqa: E402

_ROW_RE = re.compile(r"^(M\d+)\s+(PASS|FAIL|WARN|SKIP)\s+(.*)$")

_STATUS_PRIORITY = ["FAIL", "WARN", "SKIP", "PASS"]


@dataclass
class CriterionResult:
    gate: str
    status: str
    detail: str


def parse_criteria_output(text: str) -> list[CriterionResult]:
    """Parse scripts/verify_release_criteria.sh's fixed-width table rows.

    Row format (scripts/verify_release_criteria.sh:726):
    ``printf '%-4s %-5s %s\\n' "$gate" "$status" "$detail"``. Lines that don't
    match (blank lines, the trailing VERDICT line) are silently skipped.
    """
    results = []
    for line in text.splitlines():
        match = _ROW_RE.match(line)
        if match:
            gate, status, detail = match.groups()
            results.append(CriterionResult(gate, status, detail.strip()))
    return results


def aggregate_gate_status(results: list[CriterionResult]) -> str:
    """Roll per-criterion statuses into one rung-level status.

    FAIL > WARN > SKIP > PASS; empty input means no scorecard exists yet
    for this rung (spec §6) — that's PENDING, not PASS.
    """
    if not results:
        return "PENDING"
    statuses = {r.status for r in results}
    for candidate in _STATUS_PRIORITY:
        if candidate in statuses:
            return candidate
    return "PENDING"
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/unit/scripts/test_sync_release_gate.py -o "addopts=" -q`
Expected: PASS (7 tests)

- [ ] **Step 5: Commit**

```bash
git add scripts/sync_release_gate.py tests/unit/scripts/test_sync_release_gate.py
git commit -m "feat(scripts): parse + aggregate verify_release_criteria.sh output"
```

---

### Task 4: Sync-to-GitHub logic + CLI entrypoint (`scripts/sync_release_gate.py`)

**Files:**
- Modify: `scripts/sync_release_gate.py`
- Modify: `tests/unit/scripts/test_sync_release_gate.py`
- Modify: `scripts/README.md` (add inventory row)

**Interfaces:**
- Consumes: `CriterionResult`, `parse_criteria_output`, `aggregate_gate_status` (Task 3); `find_project_by_title`, `find_field_by_name`, `find_item_by_content_title`, `run_gh` (Task 1/2).
- Produces: `sync_gate_status(owner: str, project_title: str, rung: str, results: list[CriterionResult], dry_run: bool = False) -> str` (returns the aggregate status it synced/would sync), `main(argv: list[str] | None = None) -> int`.

- [ ] **Step 1: Write the failing tests**

Append to `tests/unit/scripts/test_sync_release_gate.py`:

Also add `import io` and `import pytest` to the file's existing top-of-file import block (next to `import importlib.util`) — Task 3's version of this file needed neither; this task's `pytest.raises` and the stdin-swap test do.

```python
_FAKE_PROJECT = {"number": 6, "id": "PVT_LADDER", "title": "Release Ladder"}
_FAKE_GATE_STATUS_FIELD = {
    "id": "F_GATE",
    "name": "Gate Status",
    "options": [
        {"id": "OPT_PASS", "name": "PASS"},
        {"id": "OPT_FAIL", "name": "FAIL"},
        {"id": "OPT_WARN", "name": "WARN"},
        {"id": "OPT_SKIP", "name": "SKIP"},
        {"id": "OPT_PENDING", "name": "PENDING"},
    ],
}
_FAKE_DETAIL_FIELD = {"id": "F_DETAIL", "name": "Criteria Detail"}
_FAKE_SYNCED_FIELD = {"id": "F_SYNCED", "name": "Last Synced"}
_FAKE_ITEM = {
    "id": "ITEM_V11",
    "title": "Release Gate: v1.1",
    "content": {"url": "https://github.com/sibyl-o/sibyl/issues/1621"},
}


def _patch_lookups(monkeypatch, item=_FAKE_ITEM):
    monkeypatch.setattr(
        sync_release_gate.gh_lib, "find_project_by_title", lambda o, t: _FAKE_PROJECT
    )

    def _fake_find_field(owner, number, name):
        return {
            "Gate Status": _FAKE_GATE_STATUS_FIELD,
            "Criteria Detail": _FAKE_DETAIL_FIELD,
            "Last Synced": _FAKE_SYNCED_FIELD,
        }[name]

    monkeypatch.setattr(sync_release_gate.gh_lib, "find_field_by_name", _fake_find_field)
    monkeypatch.setattr(
        sync_release_gate.gh_lib,
        "find_item_by_content_title",
        lambda o, n, t: item,
    )


def test_sync_gate_status_dry_run_makes_no_gh_calls(monkeypatch):
    _patch_lookups(monkeypatch)
    calls = []
    monkeypatch.setattr(sync_release_gate.gh_lib, "run_gh", lambda *a, **k: calls.append(a) or "")
    results = [sync_release_gate.CriterionResult("M1", "FAIL", "detail")]
    status = sync_release_gate.sync_gate_status(
        "sibyl-o", "Release Ladder", "v1.1", results, dry_run=True
    )
    assert status == "FAIL"
    assert calls == []


def test_sync_gate_status_missing_item_raises(monkeypatch):
    _patch_lookups(monkeypatch, item=None)
    with pytest.raises(sync_release_gate.RungNotFoundError):
        sync_release_gate.sync_gate_status(
            "sibyl-o", "Release Ladder", "v1.1", [], dry_run=False
        )


def test_sync_gate_status_calls_item_edit_for_each_field(monkeypatch):
    _patch_lookups(monkeypatch)
    calls = []
    monkeypatch.setattr(
        sync_release_gate.gh_lib, "run_gh", lambda args, **k: calls.append(args) or ""
    )
    results = [sync_release_gate.CriterionResult("M1", "FAIL", "no look yet")]
    sync_release_gate.sync_gate_status(
        "sibyl-o", "Release Ladder", "v1.1", results, dry_run=False
    )
    gate_status_call = [c for c in calls if "--single-select-option-id" in c]
    assert len(gate_status_call) == 1
    assert "OPT_FAIL" in gate_status_call[0]
    detail_call = [c for c in calls if "--field-id" in c and "F_DETAIL" in c]
    assert len(detail_call) == 1
    assert "--text" in detail_call[0]
    synced_call = [c for c in calls if "F_SYNCED" in c]
    assert len(synced_call) == 1
    assert "--date" in synced_call[0]
    comment_call = [c for c in calls if c[:2] == ["issue", "comment"]]
    assert len(comment_call) == 1
    assert comment_call[0][2] == "https://github.com/sibyl-o/sibyl/issues/1621"


def test_main_treats_empty_parse_as_skip_not_pending(monkeypatch, capsys):
    """If verify_release_criteria.sh crashes before emitting any M-rows,
    stdin is empty/garbage and parse_criteria_output returns []. main() must
    NOT let that fall through to aggregate_gate_status([]) == "PENDING" (that
    meaning is reserved for "no scorecard exists yet" per spec §6) — an empty
    parse on a rung that DOES have a scorecard (v1.1, the only one wired) is
    a sync failure and must report SKIP (spec §4's failure mode)."""
    _patch_lookups(monkeypatch)
    calls = []
    monkeypatch.setattr(
        sync_release_gate.gh_lib, "run_gh", lambda args, **k: calls.append(args) or ""
    )
    monkeypatch.setattr("sys.stdin", io.StringIO("not a valid table\n"))
    exit_code = sync_release_gate.main(["--rung", "v1.1"])
    assert exit_code == 0
    gate_status_call = next(c for c in calls if "--single-select-option-id" in c)
    assert "OPT_SKIP" in gate_status_call
    detail_call = next(c for c in calls if "F_DETAIL" in c)
    assert "no parseable criteria rows" in detail_call[detail_call.index("--text") + 1]
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/unit/scripts/test_sync_release_gate.py -o "addopts=" -q`
Expected: FAIL — `AttributeError: module 'sync_release_gate' has no attribute 'sync_gate_status'` (and `RungNotFoundError`, `gh_lib`).

- [ ] **Step 3: Write the implementation**

Append to `scripts/sync_release_gate.py` (after `aggregate_gate_status`):

```python
class RungNotFoundError(RuntimeError):
    """The Release Ladder project has no `Release Gate: <rung>` item yet."""


def sync_gate_status(
    owner: str,
    project_title: str,
    rung: str,
    results: list[CriterionResult],
    dry_run: bool = False,
) -> str:
    """Compute the aggregate status for `rung` and push it to its tracking
    issue's Project fields + post the full criteria table as a comment.

    Returns the aggregate status (synced, or that WOULD be synced if
    dry_run). Raises RungNotFoundError if no `Release Gate: <rung>` item
    exists in the named project yet (run scripts/setup_gh_dashboard.py
    first).
    """
    status = aggregate_gate_status(results)
    detail_lines = "\n".join(f"{r.gate}  {r.status}  {r.detail}" for r in results)
    item_title = f"Release Gate: {rung}"

    project = gh_lib.find_project_by_title(owner, project_title)
    item = None
    if project is not None:
        item = gh_lib.find_item_by_content_title(owner, project["number"], item_title)
    if project is None or item is None:
        raise RungNotFoundError(
            f"no '{item_title}' item in project '{project_title}' for owner "
            f"'{owner}' — run scripts/setup_gh_dashboard.py first"
        )

    if dry_run:
        return status

    gate_field = gh_lib.find_field_by_name(owner, project["number"], "Gate Status")
    detail_field = gh_lib.find_field_by_name(owner, project["number"], "Criteria Detail")
    synced_field = gh_lib.find_field_by_name(owner, project["number"], "Last Synced")
    option_id = next(
        o["id"] for o in gate_field["options"] if o["name"] == status
    )

    gh_lib.run_gh(
        [
            "project",
            "item-edit",
            "--id",
            item["id"],
            "--project-id",
            project["id"],
            "--field-id",
            gate_field["id"],
            "--single-select-option-id",
            option_id,
        ]
    )
    gh_lib.run_gh(
        [
            "project",
            "item-edit",
            "--id",
            item["id"],
            "--project-id",
            project["id"],
            "--field-id",
            detail_field["id"],
            "--text",
            detail_lines,
        ]
    )
    import datetime

    today = datetime.date.today().isoformat()
    gh_lib.run_gh(
        [
            "project",
            "item-edit",
            "--id",
            item["id"],
            "--project-id",
            project["id"],
            "--field-id",
            synced_field["id"],
            "--date",
            today,
        ]
    )
    gh_lib.run_gh(
        [
            "issue",
            "comment",
            item["content"]["url"],
            "--body",
            f"Gate status: {status}\n\n{detail_lines}",
        ]
    )
    return status


_EMPTY_PARSE_DETAIL = (
    "verify_release_criteria.sh produced no parseable criteria rows "
    "(script may have crashed before emitting output, or stdin was empty) "
    "— check the workflow run log"
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rung", required=True, help='e.g. "v1.1"')
    parser.add_argument("--owner", default="sibyl-o")
    parser.add_argument("--project-title", default="Release Ladder")
    parser.add_argument(
        "--dry-run", action="store_true", help="parse + aggregate only, no gh calls"
    )
    args = parser.parse_args(argv)

    text = sys.stdin.read()
    results = parse_criteria_output(text)
    if not results:
        # Reaching main() at all means this rung HAS a scorecard (only v1.1
        # is ever invoked today) — so zero parsed rows means the sync itself
        # failed, not "no scorecard yet" (that's aggregate_gate_status([])'s
        # PENDING meaning, used only by setup_gh_dashboard.py's initial seed).
        # Spec §4 failure mode: never let a broken sync look like a stale
        # PASS/FAIL — report SKIP with a diagnostic instead.
        results = [CriterionResult("SYNC", "SKIP", _EMPTY_PARSE_DETAIL)]

    try:
        status = sync_gate_status(
            args.owner, args.project_title, args.rung, results, dry_run=args.dry_run
        )
    except RungNotFoundError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except gh_lib.GhCommandError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    print(f"{args.rung}: {status}" + (" (dry-run)" if args.dry_run else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
```

**Implementer note — fix the `issue comment` target:** the placeholder call
above uses `item_title` ("Release Gate: v1.1") as the target for
`gh issue comment`, but that subcommand needs an issue number or URL, not a
title. Fix before this task is done: have `sync_gate_status` also resolve
the issue's number/URL — the item dict returned by
`find_item_by_content_title` includes `content.url` (per Task 2's shape),
so replace the `issue comment` call's target with
`item["content"]["url"]` and update the corresponding test's mock item
fixture (`_FAKE_ITEM`) to include a `"content": {"url": "https://github.com/sibyl-o/sibyl/issues/NNN"}`
key, and assert the comment call's second argument equals that URL.

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/unit/scripts/test_sync_release_gate.py -o "addopts=" -q`
Expected: PASS (11 tests)

- [ ] **Step 5: Add to `scripts/README.md` inventory table**

Add a row (alphabetical position doesn't matter, the table isn't sorted):

```
| `sync_release_gate.py` | Parse `verify_release_criteria.sh` output and sync PASS/FAIL/WARN/SKIP into the "Release Ladder" GH Project (design: `docs/superpowers/specs/2026-08-01-gh-projects-dev-dashboard-design.md`) | `scripts/verify_release_criteria.sh --v11 \| uv run python scripts/sync_release_gate.py --rung v1.1` |
```

- [ ] **Step 6: Commit**

```bash
git add scripts/sync_release_gate.py tests/unit/scripts/test_sync_release_gate.py scripts/README.md
git commit -m "feat(scripts): sync release-gate status into the Release Ladder project"
```

---

### Task 5: Idempotent Milestone + label creation (`scripts/setup_gh_dashboard.py`)

**Files:**
- Create: `scripts/setup_gh_dashboard.py`
- Test: `tests/unit/scripts/test_setup_gh_dashboard.py`

**Interfaces:**
- Consumes: `run_gh`, `run_gh_json` (Task 1).
- Produces: `RUNGS = ["v1.1", "v1.2", "v1.3", "v1.4", "v1.5", "v2.0", "v3.0"]`, `ensure_milestone(owner: str, repo: str, title: str) -> dict`, `ensure_label(owner: str, repo: str) -> None`.

- [ ] **Step 1: Write the failing tests**

```python
# tests/unit/scripts/test_setup_gh_dashboard.py
"""Tests for scripts/setup_gh_dashboard.py — one-time idempotent creation of
the 7 Milestones, the `release-gate` label, the 6 GH Projects (v2) with their
custom fields, and the 7 release-gate tracking issues.

Every gh-touching function here is idempotent by construction: check-then-act
for milestones/projects/fields (gh has no native "create if missing"), or
`--force` upsert for the label (gh label create IS idempotent given --force).
Tests assert the check-then-act branching, not real gh behavior.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "setup_gh_dashboard.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("setup_gh_dashboard", _SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


setup_gh_dashboard = _load_module()


def test_rungs_constant_matches_roadmap_ladder():
    assert setup_gh_dashboard.RUNGS == [
        "v1.1",
        "v1.2",
        "v1.3",
        "v1.4",
        "v1.5",
        "v2.0",
        "v3.0",
    ]


def test_ensure_milestone_returns_existing_without_creating(monkeypatch):
    calls = []

    def _fake_run_gh_json(args):
        calls.append(args)
        return [{"title": "v1.1", "number": 5}, {"title": "v1.2", "number": 6}]

    monkeypatch.setattr(setup_gh_dashboard.gh_lib, "run_gh_json", _fake_run_gh_json)
    result = setup_gh_dashboard.ensure_milestone("sibyl-o", "sibyl", "v1.1")
    assert result == {"title": "v1.1", "number": 5}
    # only the list call happened, no POST
    assert all(c[0:2] == ["api", "repos/sibyl-o/sibyl/milestones"] for c in calls)
    assert len(calls) == 1


def test_ensure_milestone_creates_when_missing(monkeypatch):
    list_call_count = [0]

    def _fake_run_gh_json(args):
        if "-X" not in args:
            list_call_count[0] += 1
            return []
        return {"title": "v1.3", "number": 7}

    monkeypatch.setattr(setup_gh_dashboard.gh_lib, "run_gh_json", _fake_run_gh_json)
    result = setup_gh_dashboard.ensure_milestone("sibyl-o", "sibyl", "v1.3")
    assert result == {"title": "v1.3", "number": 7}
    assert list_call_count[0] == 1


def test_ensure_label_uses_force_upsert(monkeypatch):
    calls = []
    monkeypatch.setattr(
        setup_gh_dashboard.gh_lib, "run_gh", lambda args, **k: calls.append(args) or ""
    )
    setup_gh_dashboard.ensure_label("sibyl-o", "sibyl")
    assert calls == [
        [
            "label",
            "create",
            "release-gate",
            "--repo",
            "sibyl-o/sibyl",
            "--color",
            "5319e7",
            "--description",
            "Release-ladder gate-status tracking issue (scripts/setup_gh_dashboard.py)",
            "--force",
        ]
    ]
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/unit/scripts/test_setup_gh_dashboard.py -o "addopts=" -q`
Expected: FAIL — `scripts/setup_gh_dashboard.py` does not exist.

- [ ] **Step 3: Write the implementation**

```python
# scripts/setup_gh_dashboard.py
"""One-time idempotent setup for the GH Projects + Milestones dev dashboard.

Creates (skipping anything that already exists):
  - 7 Milestones: v1.1, v1.2, v1.3, v1.4, v1.5, v2.0, v3.0
  - 1 label: release-gate
  - 6 GH Projects (v2): Measurement, Data, Models, Execution-Trading,
    Ops-Infra, Release Ladder — each with its custom fields
  - 7 tracking issues ("Release Gate: v1.1" .. "Release Gate: v3.0"),
    labeled release-gate, milestoned, added to the Release Ladder project,
    initial Gate Status = PENDING

Usage::

    gh auth refresh -s project   # ONE-TIME, run by a human — see spec §5
    uv run python scripts/setup_gh_dashboard.py

Safe to re-run — every step checks for an existing object by name/title
before creating one.

Design spec: docs/superpowers/specs/2026-08-01-gh-projects-dev-dashboard-design.md

Exit codes:
  0 — setup complete (idempotently)
  1 — a gh command failed
"""

from __future__ import annotations

import sys

sys.path.insert(0, str(__file__.rsplit("/", 1)[0]))
import _gh_project_lib as gh_lib  # noqa: E402

RUNGS = ["v1.1", "v1.2", "v1.3", "v1.4", "v1.5", "v2.0", "v3.0"]

BUCKET_PROJECTS = ["Measurement", "Data", "Models", "Execution-Trading", "Ops-Infra"]
LADDER_PROJECT = "Release Ladder"


def ensure_milestone(owner: str, repo: str, title: str) -> dict:
    """Return the existing Milestone matching `title`, creating it if absent."""
    existing = gh_lib.run_gh_json(
        ["api", f"repos/{owner}/{repo}/milestones", "-f", "state=all"]
    )
    for milestone in existing:
        if milestone.get("title") == title:
            return milestone
    return gh_lib.run_gh_json(
        [
            "api",
            f"repos/{owner}/{repo}/milestones",
            "-X",
            "POST",
            "-f",
            f"title={title}",
        ]
    )


def ensure_label(owner: str, repo: str) -> None:
    """Create (or update, via --force) the release-gate label."""
    gh_lib.run_gh(
        [
            "label",
            "create",
            "release-gate",
            "--repo",
            f"{owner}/{repo}",
            "--color",
            "5319e7",
            "--description",
            "Release-ladder gate-status tracking issue (scripts/setup_gh_dashboard.py)",
            "--force",
        ]
    )
```

**Implementer note:** `test_ensure_milestone_creates_when_missing`'s fake
checks `"-X" not in args` to decide list-vs-create — this works because the
real `ensure_milestone` only ever passes `-X` on the create call, but it is
a slightly indirect signal. If you find it flaky/confusing while
implementing, an equally valid fix is asserting on `args[-1]` (`"state=all"`
vs a `f"title={title}"` value) instead — either is fine, keep whichever
reads clearer once the real function exists.

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/unit/scripts/test_setup_gh_dashboard.py -o "addopts=" -q`
Expected: PASS (4 tests)

- [ ] **Step 5: Commit**

```bash
git add scripts/setup_gh_dashboard.py tests/unit/scripts/test_setup_gh_dashboard.py
git commit -m "feat(scripts): idempotent milestone + label setup for the dev dashboard"
```

---

### Task 6: Idempotent Project + custom-field creation (`scripts/setup_gh_dashboard.py`)

**Files:**
- Modify: `scripts/setup_gh_dashboard.py`
- Modify: `tests/unit/scripts/test_setup_gh_dashboard.py`

**Interfaces:**
- Consumes: `find_project_by_title` (Task 2), `run_gh_json`, `run_gh` (Task 1).
- Produces: `ensure_project(owner: str, repo: str, title: str) -> dict`, `ensure_field(owner: str, project_number: int, name: str, data_type: str, options: list[str] | None = None) -> dict`.

- [ ] **Step 1: Write the failing tests**

Append to `tests/unit/scripts/test_setup_gh_dashboard.py`:

```python
def test_ensure_project_returns_existing_without_creating(monkeypatch):
    monkeypatch.setattr(
        setup_gh_dashboard.gh_lib,
        "find_project_by_title",
        lambda o, t: {"number": 3, "id": "PVT_3", "title": "Data"},
    )
    calls = []
    monkeypatch.setattr(
        setup_gh_dashboard.gh_lib, "run_gh_json", lambda a: calls.append(a) or {}
    )
    result = setup_gh_dashboard.ensure_project("sibyl-o", "sibyl", "Data")
    assert result == {"number": 3, "id": "PVT_3", "title": "Data"}
    assert calls == []


def test_ensure_project_creates_and_links_when_missing(monkeypatch):
    monkeypatch.setattr(
        setup_gh_dashboard.gh_lib, "find_project_by_title", lambda o, t: None
    )
    json_calls = []

    def _fake_json(args):
        json_calls.append(args)
        return {"number": 9, "id": "PVT_9", "title": "Models"}

    plain_calls = []
    monkeypatch.setattr(setup_gh_dashboard.gh_lib, "run_gh_json", _fake_json)
    monkeypatch.setattr(
        setup_gh_dashboard.gh_lib, "run_gh", lambda a, **k: plain_calls.append(a) or ""
    )
    result = setup_gh_dashboard.ensure_project("sibyl-o", "sibyl", "Models")
    assert result == {"number": 9, "id": "PVT_9", "title": "Models"}
    assert json_calls == [
        ["project", "create", "--owner", "sibyl-o", "--title", "Models", "--format", "json"]
    ]
    assert plain_calls == [
        ["project", "link", "9", "--owner", "sibyl-o", "--repo", "sibyl"]
    ]


def test_ensure_field_returns_existing_without_creating(monkeypatch):
    monkeypatch.setattr(
        setup_gh_dashboard.gh_lib,
        "find_field_by_name",
        lambda o, n, name: {"id": "F_TYPE", "name": "Type"},
    )
    calls = []
    monkeypatch.setattr(
        setup_gh_dashboard.gh_lib, "run_gh_json", lambda a: calls.append(a) or {}
    )
    result = setup_gh_dashboard.ensure_field("sibyl-o", 1, "Type", "SINGLE_SELECT", ["feature", "bug"])
    assert result == {"id": "F_TYPE", "name": "Type"}
    assert calls == []


def test_ensure_field_creates_single_select_when_missing(monkeypatch):
    monkeypatch.setattr(
        setup_gh_dashboard.gh_lib, "find_field_by_name", lambda o, n, name: None
    )
    calls = []

    def _fake_json(args):
        calls.append(args)
        return {"id": "F_NEW", "name": "Gate Status"}

    monkeypatch.setattr(setup_gh_dashboard.gh_lib, "run_gh_json", _fake_json)
    result = setup_gh_dashboard.ensure_field(
        "sibyl-o", 6, "Gate Status", "SINGLE_SELECT", ["PASS", "FAIL", "WARN", "SKIP", "PENDING"]
    )
    assert result == {"id": "F_NEW", "name": "Gate Status"}
    assert calls == [
        [
            "project",
            "field-create",
            "6",
            "--owner",
            "sibyl-o",
            "--name",
            "Gate Status",
            "--data-type",
            "SINGLE_SELECT",
            "--single-select-options",
            "PASS,FAIL,WARN,SKIP,PENDING",
            "--format",
            "json",
        ]
    ]


def test_ensure_field_creates_text_field_without_options_flag(monkeypatch):
    monkeypatch.setattr(
        setup_gh_dashboard.gh_lib, "find_field_by_name", lambda o, n, name: None
    )
    calls = []

    def _fake_json(args):
        calls.append(args)
        return {"id": "F_DETAIL", "name": "Criteria Detail"}

    monkeypatch.setattr(setup_gh_dashboard.gh_lib, "run_gh_json", _fake_json)
    setup_gh_dashboard.ensure_field("sibyl-o", 6, "Criteria Detail", "TEXT")
    assert calls == [
        [
            "project",
            "field-create",
            "6",
            "--owner",
            "sibyl-o",
            "--name",
            "Criteria Detail",
            "--data-type",
            "TEXT",
            "--format",
            "json",
        ]
    ]
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/unit/scripts/test_setup_gh_dashboard.py -o "addopts=" -q`
Expected: FAIL — `AttributeError: ... has no attribute 'ensure_project'` (and `ensure_field`).

- [ ] **Step 3: Write the implementation**

Append to `scripts/setup_gh_dashboard.py`:

```python
def ensure_project(owner: str, repo: str, title: str) -> dict:
    """Return the existing Project (v2) matching `title`, creating + linking
    it to `repo` if absent."""
    existing = gh_lib.find_project_by_title(owner, title)
    if existing is not None:
        return existing
    project = gh_lib.run_gh_json(
        ["project", "create", "--owner", owner, "--title", title, "--format", "json"]
    )
    gh_lib.run_gh(
        ["project", "link", str(project["number"]), "--owner", owner, "--repo", repo]
    )
    return project


def ensure_field(
    owner: str,
    project_number: int,
    name: str,
    data_type: str,
    options: list[str] | None = None,
) -> dict:
    """Return the existing field matching `name` on the project, creating it
    if absent. `options` is required (and only meaningful) for SINGLE_SELECT."""
    existing = gh_lib.find_field_by_name(owner, project_number, name)
    if existing is not None:
        return existing
    args = [
        "project",
        "field-create",
        str(project_number),
        "--owner",
        owner,
        "--name",
        name,
        "--data-type",
        data_type,
    ]
    if options:
        args += ["--single-select-options", ",".join(options)]
    args += ["--format", "json"]
    return gh_lib.run_gh_json(args)
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/unit/scripts/test_setup_gh_dashboard.py -o "addopts=" -q`
Expected: PASS (8 tests)

- [ ] **Step 5: Commit**

```bash
git add scripts/setup_gh_dashboard.py tests/unit/scripts/test_setup_gh_dashboard.py
git commit -m "feat(scripts): idempotent project + custom-field setup for the dev dashboard"
```

---

### Task 7: Release-gate tracking issues + `main()` CLI (`scripts/setup_gh_dashboard.py`)

**Files:**
- Modify: `scripts/setup_gh_dashboard.py`
- Modify: `tests/unit/scripts/test_setup_gh_dashboard.py`
- Modify: `scripts/README.md`

**Interfaces:**
- Consumes: everything from Tasks 5-6, plus `find_item_by_content_title` (Task 2).
- Produces: `ensure_release_gate_issue(owner: str, repo: str, rung: str, project: dict, gate_field: dict) -> dict`, `main(argv: list[str] | None = None) -> int`.

- [ ] **Step 1: Write the failing tests**

Append to `tests/unit/scripts/test_setup_gh_dashboard.py`:

```python
def test_ensure_release_gate_issue_returns_existing_item(monkeypatch):
    monkeypatch.setattr(
        setup_gh_dashboard.gh_lib,
        "find_item_by_content_title",
        lambda o, n, t: {"id": "ITEM_EXIST", "title": "Release Gate: v1.2"},
    )
    calls = []
    monkeypatch.setattr(
        setup_gh_dashboard.gh_lib, "run_gh", lambda a, **k: calls.append(a) or ""
    )
    project = {"number": 6, "id": "PVT_LADDER"}
    gate_field = {"id": "F_GATE", "options": [{"id": "OPT_PENDING", "name": "PENDING"}]}
    result = setup_gh_dashboard.ensure_release_gate_issue(
        "sibyl-o", "sibyl", "v1.2", project, gate_field
    )
    assert result == {"id": "ITEM_EXIST", "title": "Release Gate: v1.2"}
    assert calls == []


def test_ensure_release_gate_issue_creates_when_missing(monkeypatch):
    monkeypatch.setattr(
        setup_gh_dashboard.gh_lib, "find_item_by_content_title", lambda o, n, t: None
    )
    calls = []

    def _fake_run_gh(args, **kwargs):
        calls.append(args)
        if args[:2] == ["issue", "create"]:
            return "https://github.com/sibyl-o/sibyl/issues/1700\n"
        return '{"id": "ITEM_NEW"}'

    monkeypatch.setattr(setup_gh_dashboard.gh_lib, "run_gh", _fake_run_gh)
    project = {"number": 6, "id": "PVT_LADDER"}
    gate_field = {"id": "F_GATE", "options": [{"id": "OPT_PENDING", "name": "PENDING"}]}
    result = setup_gh_dashboard.ensure_release_gate_issue(
        "sibyl-o", "sibyl", "v1.3", project, gate_field
    )
    assert result == {"id": "ITEM_NEW"}
    create_call = calls[0]
    assert create_call[:2] == ["issue", "create"]
    assert "--title" in create_call
    assert "Release Gate: v1.3" in create_call
    assert "--label" in create_call
    assert "release-gate" in create_call
    assert "--milestone" in create_call
    assert "v1.3" in create_call
    add_call = calls[1]
    assert add_call[:2] == ["project", "item-add"]
    assert "https://github.com/sibyl-o/sibyl/issues/1700" in add_call
    edit_call = calls[2]
    assert edit_call[:2] == ["project", "item-edit"]
    assert "OPT_PENDING" in edit_call
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/unit/scripts/test_setup_gh_dashboard.py -o "addopts=" -q`
Expected: FAIL — `AttributeError: ... has no attribute 'ensure_release_gate_issue'`.

- [ ] **Step 3: Write the implementation**

Append to `scripts/setup_gh_dashboard.py`:

```python
def ensure_release_gate_issue(
    owner: str, repo: str, rung: str, project: dict, gate_field: dict
) -> dict:
    """Return the existing `Release Gate: <rung>` project item, creating the
    issue + adding it to the Release Ladder project + setting its initial
    Gate Status = PENDING if absent."""
    title = f"Release Gate: {rung}"
    existing = gh_lib.find_item_by_content_title(owner, project["number"], title)
    if existing is not None:
        return existing

    body = (
        f"Tracks the {rung} release-gate scorecard, synced from "
        f"`scripts/verify_release_criteria.sh` by "
        f".github/workflows/release-gate-sync.yml. Do not edit this issue's "
        f"body or fields by hand — the nightly sync overwrites them. "
        f"See docs/superpowers/specs/2026-08-01-gh-projects-dev-dashboard-design.md."
    )
    issue_url = gh_lib.run_gh(
        [
            "issue",
            "create",
            "--repo",
            f"{owner}/{repo}",
            "--title",
            title,
            "--body",
            body,
            "--label",
            "release-gate",
            "--milestone",
            rung,
        ]
    ).strip()

    item = gh_lib.run_gh_json(
        [
            "project",
            "item-add",
            str(project["number"]),
            "--owner",
            owner,
            "--url",
            issue_url,
            "--format",
            "json",
        ]
    )

    pending_option_id = next(
        o["id"] for o in gate_field["options"] if o["name"] == "PENDING"
    )
    gh_lib.run_gh(
        [
            "project",
            "item-edit",
            "--id",
            item["id"],
            "--project-id",
            project["id"],
            "--field-id",
            gate_field["id"],
            "--single-select-option-id",
            pending_option_id,
        ]
    )
    return item


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--owner", default="sibyl-o")
    parser.add_argument("--repo", default="sibyl")
    args = parser.parse_args(argv)

    try:
        for rung in RUNGS:
            ensure_milestone(args.owner, args.repo, rung)
        ensure_label(args.owner, args.repo)

        for title in BUCKET_PROJECTS:
            project = ensure_project(args.owner, args.repo, title)
            ensure_field(
                args.owner,
                project["number"],
                "Type",
                "SINGLE_SELECT",
                ["feature", "bug", "research", "hardening"],
            )

        ladder_project = ensure_project(args.owner, args.repo, LADDER_PROJECT)
        gate_field = ensure_field(
            args.owner,
            ladder_project["number"],
            "Gate Status",
            "SINGLE_SELECT",
            ["PASS", "FAIL", "WARN", "SKIP", "PENDING"],
        )
        ensure_field(args.owner, ladder_project["number"], "Criteria Detail", "TEXT")
        ensure_field(args.owner, ladder_project["number"], "Last Synced", "DATE")

        for rung in RUNGS:
            ensure_release_gate_issue(
                args.owner, args.repo, rung, ladder_project, gate_field
            )
    except gh_lib.GhCommandError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    print("Setup complete (idempotent — re-run any time).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest tests/unit/scripts/test_setup_gh_dashboard.py -o "addopts=" -q`
Expected: PASS (10 tests)

- [ ] **Step 5: Add to `scripts/README.md` inventory table**

```
| `setup_gh_dashboard.py` | One-time idempotent creation of the 7 release Milestones, `release-gate` label, 6 GH Projects (v2) + fields, and 7 release-gate tracking issues (design: `docs/superpowers/specs/2026-08-01-gh-projects-dev-dashboard-design.md`) | `gh auth refresh -s project` (once, interactive) then `uv run python scripts/setup_gh_dashboard.py` |
```

- [ ] **Step 6: Commit**

```bash
git add scripts/setup_gh_dashboard.py tests/unit/scripts/test_setup_gh_dashboard.py scripts/README.md
git commit -m "feat(scripts): release-gate tracking issues + setup_gh_dashboard.py CLI"
```

---

### Task 8: Live execution — create the real Milestones/Projects/issues

**Files:** none (no code changes — this task runs Tasks 5-7's script against the real `sibyl-o/sibyl` repo).

This is the task where GitHub-side objects actually get created. It cannot be done by an agent running non-interactively: it needs the repo owner's own `gh` session upgraded to the `project` scope first (spec §5).

- [ ] **Step 1: Owner runs the auth upgrade (blocking prerequisite)**

Ask the repo owner to run, in their own terminal (not via an agent):

```bash
gh auth refresh -s project
```

Do not proceed to Step 2 until this is confirmed done — `gh project list --owner sibyl-o` should stop erroring with "missing required scopes".

- [ ] **Step 2: Verify the JSON shape assumptions from Task 2's implementer note**

```bash
gh project list --owner sibyl-o --format json | jq .
```

Compare the real output's keys against what `find_project_by_title`
(`scripts/_gh_project_lib.py`) expects (`projects[].{number,id,title}`,
top-level `totalCount`). If they differ, fix `_gh_project_lib.py`'s three
lookup functions now, re-run their unit tests
(`uv run pytest tests/unit/scripts/test_gh_project_lib.py -o "addopts=" -q`),
and commit the fix before continuing.

- [ ] **Step 3: Dry-run the setup script's early steps manually**

Before running the full script, sanity-check the riskiest single call (Project creation, since it's the hardest to reason about without seeing real output) in isolation:

```bash
gh project create --owner sibyl-o --title "Measurement" --format json
```

Confirm it returns a JSON object with `number` and `id`. If the repo owner
would rather not have a stray "Measurement" project from this manual check,
delete it after confirming the shape: `gh project delete <number> --owner sibyl-o`
(the real setup script will recreate it cleanly on its next run since it's idempotent).

- [ ] **Step 4: Run the full setup script**

```bash
cd /Users/dro/rice/sibyl-gh-dashboard-spec
uv run python scripts/setup_gh_dashboard.py
```

Expected output ends with `Setup complete (idempotent — re-run any time).`
and exit code 0.

- [ ] **Step 5: Verify manually**

```bash
gh api repos/sibyl-o/sibyl/milestones -f state=all --jq '.[].title'
# expect: v1.1 v1.2 v1.3 v1.4 v1.5 v2.0 v3.0 (order not guaranteed)

gh project list --owner sibyl-o --format json --jq '.projects[].title'
# expect: Measurement Data Models Execution-Trading Ops-Infra "Release Ladder"

gh issue list --repo sibyl-o/sibyl -l release-gate --json title,milestone \
  --jq '.[] | "\(.title) -> \(.milestone.title)"'
# expect 7 rows, "Release Gate: v1.1 -> v1.1" through "Release Gate: v3.0 -> v3.0"
```

- [ ] **Step 6: Re-run to confirm idempotency**

```bash
uv run python scripts/setup_gh_dashboard.py
```

Expected: same success output, and Step 5's verification commands still
show exactly 7 milestones / 6 projects / 7 release-gate issues — no
duplicates. This is the actual regression test for "safe to re-run" since
it mutates real GitHub state; there is no unit-test substitute for it.

- [ ] **Step 7: Manual step the tooling cannot do — configure Project views**

`gh` CLI has no `project view-create`/`view-edit` subcommand (confirmed
2026-08-01 against gh 2.96.0 — `gh project --help` lists no `view`
management verb beyond read-only `view`). The spec's view design (§3.2's
"flat table, `is:open`, sorted by last-updated" default per bucket
Project; §3.3's "one row per rung, ladder order" for Release Ladder) must
be configured by the repo owner by hand in the GitHub web UI, once, after
this task. Note this to the owner explicitly rather than silently leaving
default GitHub views in place — a default Project view groups by Status,
not by what the spec asked for.

---

### Task 9: GH Actions sync workflow (`.github/workflows/release-gate-sync.yml`)

**Files:**
- Create: `.github/workflows/release-gate-sync.yml`

**Interfaces:**
- Consumes: `scripts/verify_release_criteria.sh --v11` (existing), `scripts/sync_release_gate.py` (Task 4), a `PROJECTS_SYNC_TOKEN` repo secret (owner-provisioned prerequisite, spec §5).

No pytest cycle for this task — GH Actions workflows aren't unit-testable in this repo's toolchain. The "test" is a manual `workflow_dispatch` trigger + observed real result (Step 4).

- [ ] **Step 1: Owner provisions the PAT secret (blocking prerequisite)**

Ask the repo owner to create a fine-grained PAT with **two** permission
grants, not one — `sync_release_gate.py` (Task 4) calls both the Projects
v2 API (`gh project item-edit`) and the Issues API (`gh issue comment`), and
a PAT scoped to Projects alone will 403 on the comment call:
- **Projects: Read and write** (account-scoped — Projects v2 PATs are
  user-scoped, not repo-scoped, since a project can span repos)
- **Issues: Read and write** on the `sibyl-o/sibyl` repository specifically

Add it as a repo secret:

```
gh secret set PROJECTS_SYNC_TOKEN --repo sibyl-o/sibyl
# (paste the PAT when prompted)
```

Do not proceed to Step 3 (live trigger) until this is confirmed done.

- [ ] **Step 2: Write the workflow**

```yaml
# .github/workflows/release-gate-sync.yml
name: Release Gate Sync

on:
  schedule:
    - cron: "0 7 * * *"  # nightly, 07:00 UTC
  push:
    branches: [main]
    paths:
      - "docs/adr/026-v1.1-readiness.md"
      - "scripts/verify_release_criteria.sh"
  workflow_dispatch: {}

jobs:
  sync:
    runs-on: [self-hosted, gmk]
    steps:
      - uses: actions/checkout@v4

      - name: Sync v1.1 gate status
        env:
          GH_TOKEN: ${{ secrets.PROJECTS_SYNC_TOKEN }}
        run: |
          set -uo pipefail
          # NOT `set -e`: scripts/verify_release_criteria.sh legitimately
          # exits 1 (a real FAIL among criteria) or 2 (a real SKIP/INCOMPLETE)
          # as its NORMAL way of reporting red status — that is exactly the
          # data this job exists to sync, not an error condition. `|| true`
          # makes that explicit so a future reader doesn't "fix" it back to
          # `set -e`. Redirect to a file rather than a live pipe so the sync
          # script's stdin is unambiguous regardless of the producer's exit
          # code; sync_release_gate.py's own empty-parse guard (Task 4)
          # reports SKIP if the file ends up empty (a genuine crash).
          scripts/verify_release_criteria.sh --v11 --remote gmk > /tmp/v11_output.txt || true
          uv run python scripts/sync_release_gate.py --rung v1.1 < /tmp/v11_output.txt
```

**Implementer note on `runs-on: [self-hosted, gmk]`:** verify the actual
label(s) this repo's gmk runner pool registers under —
`gh api repos/sibyl-o/sibyl/actions/runners --jq '.runners[].labels[].name'`
— and use the real label set here instead of assuming `gmk` is registered
verbatim (other workflows in `.github/workflows/` already target the pool;
grep one, e.g. `grep -l "self-hosted" .github/workflows/*.yml`, and copy its
exact `runs-on:` value for consistency rather than diverging).

**Implementer note on `--remote gmk`:** per spec §4's flagged risk, this
only works unchanged if passwordless self-SSH (`ssh gmk` issued from gmk
itself) is already configured for the runner's user. Test this specific
command by hand once on gmk before trusting the workflow
(`ssh gmk true && echo OK`); if it hangs or prompts, either configure a
loopback SSH key for the runner's user, or change the invocation to
`--remote localhost`, or (larger change, out of scope here per spec §6) add
a local-mode short-circuit to `verify_release_criteria.sh` itself.

- [ ] **Step 3: Commit and push**

```bash
cd /Users/dro/rice/sibyl-gh-dashboard-spec
git add .github/workflows/release-gate-sync.yml
git commit -m "feat(ci): nightly release-gate sync workflow"
git push
```

**Note on triggering:** GitHub only recognizes `workflow_dispatch` and
`schedule` triggers for a workflow file that exists on the repo's
**default branch** — you cannot `gh workflow run` a workflow that only
exists on this PR's branch, even though the file is already pushed. That
means Step 4 below cannot run until PR #1622 (this branch) is merged to
`main`. Between now and merge, the only available check is static: `gh
workflow view --repo sibyl-o/sibyl -R sibyl-o/sibyl .github/workflows/release-gate-sync.yml`
against the file on disk (`--ref` to point at this branch) to confirm gh
parses the YAML without error, or simply `yamllint`/a local YAML parser —
this is not a substitute for Step 4, only a syntax sanity check.

- [ ] **Step 4: After merge — manually trigger once and verify end-to-end**

Once PR #1622 has merged and `main` includes this workflow file:

```bash
gh workflow run "Release Gate Sync" --repo sibyl-o/sibyl
# wait, then:
gh run list --repo sibyl-o/sibyl --workflow=release-gate-sync.yml --limit 1
gh run view <run-id> --repo sibyl-o/sibyl --log
```

Then check the real result — look up the tracking issue's number first
(`gh issue view` needs a number or URL, not the title string):

```bash
issue_number=$(gh issue list --repo sibyl-o/sibyl -l release-gate --search "Release Gate: v1.1 in:title" --json number --jq '.[0].number')
gh issue view "$issue_number" --repo sibyl-o/sibyl --json comments \
  --jq '.comments[-1].body'
```

Expected: a new comment with the v1.1 M1-M9 criteria table, and (per the
2026-08-01 ROADMAP drift audit earlier this session) an aggregate `FAIL`
status given M1/M2/M4 are currently failing/unreachable.

- [ ] **Step 5: Final commit if Step 4 required fixes**

If Step 4 surfaced a fix (wrong runner label, SSH issue, JSON shape
mismatch), commit it now with a message describing what broke and why —
e.g. `fix(ci): correct self-hosted runner label for release-gate-sync`.
This will be a follow-up PR/commit against `main` directly (or a fresh
branch), since this plan's own branch is already merged by this point.

---

## Post-plan: what's still manual / explicitly deferred

Per spec §6, none of these are part of this plan — listed here so nothing
gets silently assumed "done":

- Scorecards for v1.2-v1.5, v2.0, v3.0 don't exist yet
  (`scripts/verify_release_criteria.sh` only has `--v11`); those 6 rungs'
  tracking issues stay at `Gate Status = PENDING` until someone writes
  their scorecards, separately.
- `--json` flag on `verify_release_criteria.sh` (would replace
  `sync_release_gate.py`'s regex parse) — nice-to-have, not built here.
- A `Domain` field on bucket-Project issues — explicitly declined by the
  owner during brainstorming.
- Auto-assigning new issues to the right bucket Project — filing into the
  correct Project stays manual for now.
- Project *view* configuration (Task 8 Step 7) — one-time manual GitHub UI
  step, not automatable via `gh` CLI as of 2.96.0.
