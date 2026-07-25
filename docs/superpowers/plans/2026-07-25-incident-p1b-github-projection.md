# Incident GitHub Projection (P1b) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax.

**Goal:** Turn incidents into real GitHub Issues on `sibyl-o/sibyl` — open→create, recurrence→comment, close→close, D4 reopen — behind a NEW `SIBYL_INCIDENTS_GITHUB` flag, secrets-redacted, write-mostly + reconcile-on-boot. Merging is inert (flags off).

**Architecture:** A `GitHubProjector` (behind `DryRunProjector`'s `.project(action)` interface) maps incident transitions to a small `gh`-CLI `GitHubClient`, gated on `gh_issue_number IS NULL`, redacting every off-box string. A `sibyl-incident-sweep` timer runs `due_closes → close → project` (the missing runtime executor) plus a `gh issue list` reconcile (gmk has no ingress). `get_ingress()` picks the real projector only when the flag + a PAT are present.

**Tech Stack:** Python 3.12, `gh` CLI (via injectable `GhRunner`), psycopg2 (`get_db()`), pytest (mocked `gh` + mocked DB — no real-GitHub tests).

**Spec:** `docs/superpowers/specs/2026-07-25-incident-p1b-github-projection-design.md`.

## Global Constraints

- **Inert to merge.** Everything behind `SIBYL_INCIDENTS_GITHUB` (truthy) AND requires `SIBYL_INCIDENTS_ENABLED=1` AND a PAT (`SIBYL_INCIDENTS_GH_TOKEN`). Missing any ⇒ dry-run (P1a behavior), loud warning. No real GitHub writes until the operator flips the flag.
- **The column is `gh_issue_number`** (mig 056), NOT `github_issue_number`. (Task 8 fixes the P1a breadcrumb comment that mistyped it.)
- **`gh` CLI via an injectable `GhRunner = Callable[[list[str]], tuple[int, str, str]]`** (repo idiom: `subprocess.run(["gh", *args], capture_output=True, text=True, timeout=..., check=False)`). The client's default runner sets `GH_TOKEN=<pat>` in the subprocess env and always passes `--repo <SIBYL_INCIDENTS_GH_REPO default sibyl-o/sibyl>`. Parse `--json` stdout regardless of rc; on a mutation `rc != 0` raise a typed `GitHubError` the projector catches.
- **Redact every off-box string** (title/body/comment). **Redaction test fixtures MUST be gitleaks-safe** — use obviously-fake token shapes (e.g. `ghp_` + repeated chars, `xoxb-EXAMPLE-...`), and if `just pre-push`'s gitleaks step still flags them, add the test file to the gitleaks allowlist (per the repo's "secret-tooling PRs allowlist their own fixtures" rule). Verify with the gitleaks gate before commit.
- **Unit tests only** (mock the injected `GhRunner`; mock the DB via `fake_db`). NO test writes to real GitHub.
- **Fail-soft:** the projector never raises into the ingress (the P0 `_project` wrapper is the outer net, but each projector branch also try/excepts). A `gh` failure leaves `gh_issue_number` NULL ⇒ retried by the next recurrence/reconcile.
- **Before each commit:** `uv run ruff check` + `uv run ruff format --check` + `uv run mypy` on changed src files. Commit with `git -C /Users/dro/rice/sibyl-slack-incident-p1b commit -F <msgfile>` (the `cd && git commit` form is hook-blocked). NO AI-attribution trailer.
- Work in the worktree `/Users/dro/rice/sibyl-slack-incident-p1b` (branch `claude/slack-incident-p1b-2026-07-25`, off P1a). Dev DB up; migrations at 057.

## File Structure

| File | Change |
|---|---|
| `src/sibyl/monitoring/incident_redact.py` | CREATE — pure `redact(text)` |
| `src/sibyl/monitoring/incident_store.py` | MODIFY — add `get`, `set_gh_issue_number`, `incidents_needing_issue`, `active_with_issue`, `most_recent_closed`, `mark_operator_resolved` |
| `src/sibyl/monitoring/incident_github.py` | CREATE — `GitHubClient` (gh-CLI, injectable runner) + `GitHubError` |
| `src/sibyl/monitoring/incident_projector_github.py` | CREATE — `GitHubProjector.project(action)` |
| `src/sibyl/monitoring/incident_ingress.py` | MODIFY — D4 reopen: on `res.inserted`, emit reopen/open_relates/open |
| `src/sibyl/monitoring/incident_hook.py` | MODIFY — `get_ingress()` picks `GitHubProjector` when the flag+PAT are set |
| `src/sibyl/monitoring/incident_reconcile.py` | CREATE — close-sweep + reconcile |
| `scripts/incident_sweep.py` | CREATE — timer entrypoint (flag-gated, `sys.exit(3)` when off) |
| `deploy/systemd-user/sibyl-incident-sweep.{service,timer}` | CREATE |
| `.env.example`, `docs/SECRETS.md` | MODIFY — the 3 env vars |
| (tests mirror each) | |

---

### Task 1: Redaction (`incident_redact.py`, pure)

**Files:** Create `src/sibyl/monitoring/incident_redact.py`; Test `tests/unit/monitoring/test_incident_redact.py`.

**Interface:** `redact(text: str) -> str`.

- [ ] **Step 1: Failing test** (gitleaks-safe fake tokens — repeated/`EXAMPLE` shapes so they don't match real-secret entropy rules; if pre-push's gitleaks still flags, add this file to the gitleaks allowlist):
```python
# tests/unit/monitoring/test_incident_redact.py
from __future__ import annotations
import pytest
from sibyl.monitoring.incident_redact import redact

@pytest.mark.parametrize("raw", [
    "token ghp_" + "A" * 36,               # GitHub PAT shape
    "slack xoxb-EXAMPLE-EXAMPLE-EXAMPLE",   # Slack bot token shape
    "key sk-" + "B" * 40,                   # OpenAI-style
    "user@example.com emailed",             # email
    "path /Users/sibyl/.secret/key.pem",    # home path
    "path /home/sibyl/.config/token",       # home path
])
def test_redact_strips_sensitive(raw):
    out = redact(raw)
    assert "ghp_" not in out or "AAAA" not in out
    assert "xoxb-EXAMPLE" not in out
    assert "sk-BBBB" not in out
    assert "@example.com" not in out
    assert "/Users/sibyl" not in out and "/home/sibyl" not in out
    assert "[redacted]" in out

def test_redact_keeps_benign_text():
    s = "ledger drift 3.50 on kraken at 13:01"
    assert redact(s) == s  # no secrets → unchanged

def test_redact_handles_none_and_empty():
    assert redact("") == ""
```
- [ ] **Step 2: RED** — `uv run pytest tests/unit/monitoring/test_incident_redact.py -q` → ModuleNotFound.
- [ ] **Step 3: Implement**
```python
# src/sibyl/monitoring/incident_redact.py
"""Redact secrets/PII from any string before it leaves the Tailscale box
(GitHub issue titles/bodies/comments). Pure. Fail-open on odd input."""
from __future__ import annotations
import re

_RED = "[redacted]"
_PATTERNS = [
    re.compile(r"\bghp_[A-Za-z0-9]{20,}\b"),                      # GitHub PAT (classic)
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),             # GitHub PAT (fine-grained)
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{8,}\b"),              # Slack tokens
    re.compile(r"\bsk-[A-Za-z0-9]{20,}\b"),                       # OpenAI-style
    re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),  # email
    re.compile(r"(?:/Users|/home)/[^\s'\"]+"),                   # absolute home paths
    re.compile(r"\b[A-Fa-f0-9]{32,}\b"),                          # long hex (hashes/keys)
]

def redact(text: str) -> str:
    if not text:
        return text
    out = text
    for pat in _PATTERNS:
        out = pat.sub(_RED, out)
    return out
```
- [ ] **Step 4: GREEN** + ruff/format/mypy clean + `uv run just pre-push`'s gitleaks step passes on this file (or allowlist it). Actually just run the gitleaks scan the repo uses locally if available; else confirm at pre-push time.
- [ ] **Step 5: Commit** — `feat(incidents): secret/PII redaction for off-box GitHub writes`.

---

### Task 2: `IncidentStore` P1b helpers

**Files:** Modify `src/sibyl/monitoring/incident_store.py` + `tests/unit/monitoring/test_incident_store.py`.

**Interfaces (add to `IncidentStore`):**
- `get(self, incident_id: int) -> dict | None` — `{id, signature_hash, severity, domain, state, close_reason, gh_issue_number, reopen_count}` via `fetch_one_dict`-style read.
- `set_gh_issue_number(self, incident_id: int, number: int) -> None` — `UPDATE ... SET gh_issue_number=%s, gh_last_synced_at=now() WHERE id=%s`.
- `incidents_needing_issue(self) -> list[dict]` — active (`state IN {_ACTIVE_STATES}`) with `gh_issue_number IS NULL`.
- `active_with_issue(self) -> list[dict]` — active with `gh_issue_number IS NOT NULL` (`{id, gh_issue_number, signature_hash}`).
- `most_recent_closed(self, signature_hash: str) -> dict | None` — latest `state IN ('resolved','closed')` for the signature: `{id, gh_issue_number, close_reason}`, `ORDER BY id DESC LIMIT 1`.
- `mark_operator_resolved(self, incident_id: int) -> bool` — `UPDATE ... SET state='resolved', close_reason='operator_resolved' WHERE id=%s AND state IN {_ACTIVE_STATES}`.

- [ ] **Step 1: Failing tests** (mock `fake_db`; assert SQL + args). Example for two of them:
```python
def test_get_reads_projector_columns(fake_db):
    db, cur = fake_db
    cur.fetchone.return_value = (7, "sig", "critical", "crypto", "open", None, None, 0)
    with patch("sibyl.monitoring.incident_store.get_db", return_value=db):
        row = IncidentStore().get(7)
    assert row["id"] == 7 and row["gh_issue_number"] is None
    sql, args = cur.execute.call_args[0]
    assert "FROM incidents WHERE id=%s" in sql and args == (7,)

def test_set_gh_issue_number_stamps_synced(fake_db):
    db, cur = fake_db
    with patch("sibyl.monitoring.incident_store.get_db", return_value=db):
        IncidentStore().set_gh_issue_number(7, 42)
    sql, args = cur.execute.call_args[0]
    assert "gh_issue_number=%s" in sql and "gh_last_synced_at=now()" in sql
    assert args == (42, 7)

def test_most_recent_closed_returns_reason_and_number(fake_db):
    db, cur = fake_db
    cur.fetchone.return_value = (3, 99, "auto_resolved")
    with patch("sibyl.monitoring.incident_store.get_db", return_value=db):
        r = IncidentStore().most_recent_closed("sig")
    assert r == {"id": 3, "gh_issue_number": 99, "close_reason": "auto_resolved"}
    sql, args = cur.execute.call_args[0]
    assert "state IN ('resolved', 'closed')" in sql and "ORDER BY id DESC LIMIT 1" in sql
    assert args == ("sig",)
```
(Add analogous tests for `incidents_needing_issue`, `active_with_issue`, `mark_operator_resolved` — assert the SQL predicates + rowcount-driven return.)
- [ ] **Step 2: RED.**
- [ ] **Step 3: Implement** the six methods. Reads use `self._db.get_connection()`; writes use `self._db.transaction()`; `%s` params. Reuse `_ACTIVE_STATES`. `get`/list methods build dicts from the row tuples (column order fixed in the SELECT). Example:
```python
    _PROJ_COLS = ("id", "signature_hash", "severity", "domain", "state",
                  "close_reason", "gh_issue_number", "reopen_count")

    def get(self, incident_id: int) -> dict[str, Any] | None:
        with self._db.get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT id, signature_hash, severity, domain, state, close_reason, "
                "gh_issue_number, reopen_count FROM incidents WHERE id=%s",
                (incident_id,),
            )
            row = cur.fetchone()
            return dict(zip(self._PROJ_COLS, row)) if row else None

    def set_gh_issue_number(self, incident_id: int, number: int) -> None:
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE incidents SET gh_issue_number=%s, gh_last_synced_at=now() WHERE id=%s",
                (number, incident_id),
            )

    def most_recent_closed(self, signature_hash: str) -> dict[str, Any] | None:
        with self._db.get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT id, gh_issue_number, close_reason FROM incidents "
                "WHERE signature_hash=%s AND state IN ('resolved', 'closed') "
                "ORDER BY id DESC LIMIT 1",
                (signature_hash,),
            )
            row = cur.fetchone()
            return (
                {"id": row[0], "gh_issue_number": row[1], "close_reason": row[2]}
                if row else None
            )
```
(Implement `incidents_needing_issue`/`active_with_issue` as `get_connection` reads returning `list[dict]`; `mark_operator_resolved` as a guarded `transaction` UPDATE returning `cur.rowcount > 0` — annotate `bool` per the P1a mypy lesson.)
- [ ] **Step 4: GREEN** + ruff/format/mypy clean.
- [ ] **Step 5: Commit** — `feat(incidents): store helpers for GitHub projection (get/set_gh_issue_number/reconcile reads)`.

---

### Task 3: `GitHubClient` (gh-CLI, injectable runner)

**Files:** Create `src/sibyl/monitoring/incident_github.py`; Test `tests/unit/monitoring/test_incident_github.py`.

**Interfaces:**
- `GhRunner = Callable[[list[str]], tuple[int, str, str]]`
- `class GitHubError(RuntimeError)`
- `GitHubClient(repo: str, token: str, *, runner: GhRunner | None = None)`; classmethod `from_env() -> GitHubClient | None` (None if repo/token missing).
- `create_issue(title, body, labels: list[str]) -> int`; `comment(number, body)`; `close(number, comment)`; `reopen(number, comment)`; `list_open_incident_issues() -> list[dict]`.

- [ ] **Step 1: Failing tests** (inject a fake runner capturing argv + returning scripted `(rc, out, err)`):
```python
# tests/unit/monitoring/test_incident_github.py
from __future__ import annotations
import json
import pytest
from sibyl.monitoring.incident_github import GitHubClient, GitHubError

def _runner(script):
    calls = []
    def run(args):
        calls.append(args)
        return script(args)
    run.calls = calls  # type: ignore[attr-defined]
    return run

def test_create_issue_parses_number():
    run = _runner(lambda a: (0, "https://github.com/sibyl-o/sibyl/issues/42\n", ""))
    c = GitHubClient("sibyl-o/sibyl", "ghp_x", runner=run)
    n = c.create_issue("t", "b", ["incident", "sev/critical"])
    assert n == 42
    argv = run.calls[0]
    assert argv[:3] == ["issue", "create", "--repo"] or "issue" in argv
    assert "--repo" in argv and "sibyl-o/sibyl" in argv
    assert "--label" in argv  # labels passed

def test_create_issue_raises_on_failure():
    run = _runner(lambda a: (1, "", "HTTP 403"))
    with pytest.raises(GitHubError):
        GitHubClient("r", "t", runner=run).create_issue("t", "b", [])

def test_list_open_incident_issues_parses_json():
    payload = json.dumps([{"number": 5, "title": "x", "body": "<!-- sig:abc -->"}])
    run = _runner(lambda a: (0, payload, ""))
    out = GitHubClient("r", "t", runner=run).list_open_incident_issues()
    assert out[0]["number"] == 5
    assert "--json" in run.calls[0]

def test_from_env_none_when_unset(monkeypatch):
    monkeypatch.delenv("SIBYL_INCIDENTS_GH_TOKEN", raising=False)
    assert GitHubClient.from_env() is None
```
- [ ] **Step 2: RED.**
- [ ] **Step 3: Implement.** Default runner sets `GH_TOKEN` in the subprocess env + always includes `--repo`:
```python
# src/sibyl/monitoring/incident_github.py
"""Minimal gh-CLI GitHub client for the incident projector. Injectable runner
for tests; the default runner sets GH_TOKEN (scoped PAT) and always passes
--repo (the daemon isn't cwd'd in the checkout)."""
from __future__ import annotations
import json
import logging
import os
import re
import threading
from collections.abc import Callable

logger = logging.getLogger(__name__)
GhRunner = Callable[[list[str]], "tuple[int, str, str]"]
_ISSUE_URL = re.compile(r"/issues/(\d+)")


class GitHubError(RuntimeError):
    pass


def _default_runner(token: str) -> GhRunner:
    import subprocess

    def run(args: list[str]) -> tuple[int, str, str]:
        env = {**os.environ, "GH_TOKEN": token}
        proc = subprocess.run(
            ["gh", *args], capture_output=True, text=True, timeout=60, check=False, env=env
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""

    return run


class GitHubClient:
    def __init__(self, repo: str, token: str, *, runner: GhRunner | None = None) -> None:
        self._repo = repo
        self._runner = runner or _default_runner(token)
        self._lock = threading.Lock()  # serialize writes (write-mostly)

    @classmethod
    def from_env(cls) -> "GitHubClient | None":
        repo = os.environ.get("SIBYL_INCIDENTS_GH_REPO", "sibyl-o/sibyl").strip()
        token = os.environ.get("SIBYL_INCIDENTS_GH_TOKEN", "").strip()
        if not repo or not token:
            return None
        return cls(repo, token)

    def _run(self, args: list[str]) -> tuple[int, str, str]:
        with self._lock:
            return self._runner([*args, "--repo", self._repo])

    def create_issue(self, title: str, body: str, labels: list[str]) -> int:
        args = ["issue", "create", "--title", title, "--body", body]
        for lbl in labels:
            args += ["--label", lbl]
        rc, out, err = self._run(args)
        if rc != 0:
            raise GitHubError(f"gh issue create failed (rc={rc}): {(err or out)[:200]}")
        m = _ISSUE_URL.search(out)
        if not m:
            raise GitHubError(f"gh issue create: no issue number in output: {out[:200]}")
        return int(m.group(1))

    def comment(self, number: int, body: str) -> None:
        rc, out, err = self._run(["issue", "comment", str(number), "--body", body])
        if rc != 0:
            raise GitHubError(f"gh issue comment failed (rc={rc}): {(err or out)[:200]}")

    def close(self, number: int, comment: str) -> None:
        rc, out, err = self._run(["issue", "close", str(number), "--comment", comment])
        if rc != 0:
            raise GitHubError(f"gh issue close failed (rc={rc}): {(err or out)[:200]}")

    def reopen(self, number: int, comment: str) -> None:
        rc, out, err = self._run(["issue", "reopen", str(number), "--comment", comment])
        if rc != 0:
            raise GitHubError(f"gh issue reopen failed (rc={rc}): {(err or out)[:200]}")

    def list_open_incident_issues(self) -> list[dict]:
        rc, out, _err = self._run(
            ["issue", "list", "--state", "open", "--label", "incident",
             "--limit", "500", "--json", "number,title,body"]
        )
        out = (out or "").strip()
        if not out:
            return []
        try:
            data = json.loads(out)
        except (json.JSONDecodeError, ValueError):
            return []
        return data if isinstance(data, list) else []
```
- [ ] **Step 4: GREEN** + ruff/format/mypy clean.
- [ ] **Step 5: Commit** — `feat(incidents): gh-CLI GitHubClient (injectable runner, scoped PAT, --repo)`.

---

### Task 4: `GitHubProjector`

**Files:** Create `src/sibyl/monitoring/incident_projector_github.py`; Test `tests/unit/monitoring/test_incident_projector_github.py`.

**Interface:** `GitHubProjector(client, store, *, redactor=redact)`; `.project(action: dict) -> None`.

Actions handled: `open`, `recurrence`, `close`, `reopen`, `open_relates` (D4). Each branch reads the incident via `store.get(id)`, redacts, and is fail-soft.

- [ ] **Step 1: Failing tests** (mock client + store):
```python
# tests/unit/monitoring/test_incident_projector_github.py
from unittest.mock import MagicMock
from sibyl.monitoring.incident_projector_github import GitHubProjector

def _proj(client, store):
    return GitHubProjector(client, store)

def test_open_creates_issue_when_number_null_and_stores_it():
    client, store = MagicMock(), MagicMock()
    store.get.return_value = {"id": 7, "signature_hash": "s", "severity": "critical",
                              "domain": "crypto", "state": "open",
                              "close_reason": None, "gh_issue_number": None, "reopen_count": 0}
    client.create_issue.return_value = 42
    _proj(client, store).project({"action": "open", "incident_id": 7, "signature": "sig"})
    client.create_issue.assert_called_once()
    store.set_gh_issue_number.assert_called_once_with(7, 42)

def test_open_is_noop_when_issue_exists():
    client, store = MagicMock(), MagicMock()
    store.get.return_value = {"id": 7, "gh_issue_number": 99, "severity": "critical",
                              "domain": "crypto", "signature_hash": "s", "state": "open",
                              "close_reason": None, "reopen_count": 0}
    _proj(client, store).project({"action": "open", "incident_id": 7})
    client.create_issue.assert_not_called()

def test_recurrence_comments_when_issue_exists():
    client, store = MagicMock(), MagicMock()
    store.get.return_value = {"id": 7, "gh_issue_number": 99, "severity": "warning",
                              "domain": None, "signature_hash": "s", "state": "open",
                              "close_reason": None, "reopen_count": 0}
    _proj(client, store).project({"action": "recurrence", "incident_id": 7,
                                  "occurrence_count": 5})
    client.comment.assert_called_once()

def test_close_closes_issue():
    client, store = MagicMock(), MagicMock()
    store.get.return_value = {"id": 7, "gh_issue_number": 99, "severity": "critical",
                              "domain": "crypto", "signature_hash": "s", "state": "resolved",
                              "close_reason": "auto_resolved", "reopen_count": 0}
    _proj(client, store).project({"action": "close", "incident_id": 7})
    client.close.assert_called_once()

def test_project_is_fail_soft():
    client, store = MagicMock(), MagicMock()
    store.get.side_effect = RuntimeError("db down")
    _proj(client, store).project({"action": "open", "incident_id": 7})  # must not raise

def test_open_creation_failure_leaves_number_null():
    from sibyl.monitoring.incident_github import GitHubError
    client, store = MagicMock(), MagicMock()
    store.get.return_value = {"id": 7, "gh_issue_number": None, "severity": "critical",
                              "domain": "crypto", "signature_hash": "s", "state": "open",
                              "close_reason": None, "reopen_count": 0}
    client.create_issue.side_effect = GitHubError("403")
    _proj(client, store).project({"action": "open", "incident_id": 7})  # swallowed
    store.set_gh_issue_number.assert_not_called()  # NULL preserved → retried later
```
- [ ] **Step 2: RED.**
- [ ] **Step 3: Implement.** Body builder embeds `<!-- sig:<hash> -->`; labels `["incident", f"sev/{severity}", f"domain/{domain}"]` (skip domain label if None); every string `redact()`-ed; whole `project` wrapped fail-soft:
```python
# src/sibyl/monitoring/incident_projector_github.py
"""GitHubProjector — maps incident actions to GitHub issues (behind the same
.project(action) interface as DryRunProjector). Gated on gh_issue_number IS NULL;
every off-box string redacted; fail-soft (a gh error leaves the number NULL so the
next recurrence/reconcile retries)."""
from __future__ import annotations
import logging
from typing import Any
from sibyl.monitoring.incident_redact import redact

logger = logging.getLogger(__name__)


class GitHubProjector:
    def __init__(self, client: Any, store: Any, *, redactor=redact) -> None:
        self._client = client
        self._store = store
        self._redact = redactor

    def _labels(self, inc: dict) -> list[str]:
        labels = ["incident", f"sev/{inc.get('severity', 'info')}"]
        if inc.get("domain"):
            labels.append(f"domain/{inc['domain']}")
        return labels

    def _body(self, inc: dict, extra: str = "") -> str:
        sig = inc.get("signature_hash", "")
        parts = [self._redact(extra)] if extra else []
        parts.append(f"<!-- sig:{sig} -->")
        return "\n\n".join(p for p in parts if p)

    def project(self, action: dict[str, Any]) -> None:
        try:
            self._dispatch(action)
        except Exception:  # noqa: BLE001 — never break the ingress/sweep
            logger.warning("github projector: action %s failed", action.get("action"),
                           exc_info=True)

    def _dispatch(self, action: dict[str, Any]) -> None:
        act = action.get("action")
        inc_id = action.get("incident_id")
        inc = self._store.get(inc_id) if inc_id is not None else None
        if inc is None:
            return
        num = inc.get("gh_issue_number")

        if act in ("open", "open_relates"):
            if num is not None:
                return  # idempotent — already have an issue
            extra = ""
            if act == "open_relates" and action.get("relates_to"):
                extra = f"Relates to #{action['relates_to']}"
            title = self._redact(f"[{inc.get('severity')}] {action.get('signature', '')}")[:200]
            number = self._client.create_issue(title, self._body(inc, extra), self._labels(inc))
            self._store.set_gh_issue_number(inc_id, number)
        elif act == "recurrence":
            if num is None:  # a prior create failed — retry as an open
                title = self._redact(f"[{inc.get('severity')}] {action.get('signature', '')}")[:200]
                number = self._client.create_issue(title, self._body(inc), self._labels(inc))
                self._store.set_gh_issue_number(inc_id, number)
            else:
                self._client.comment(num, self._redact(
                    f"Recurred (occurrence #{action.get('occurrence_count', '?')})."))
        elif act == "reopen":
            if num is not None:
                self._client.reopen(num, "Recurred after auto-resolve.")
        elif act == "close":
            if num is not None:
                self._client.close(num, f"Auto-resolved ({inc.get('close_reason', 'recovered')}).")
```
- [ ] **Step 4: GREEN** + ruff/format/mypy clean.
- [ ] **Step 5: Commit** — `feat(incidents): GitHubProjector (gated create, redacted, fail-soft, D4 actions)`.

---

### Task 5: D4 reopen at record time (ingress)

**Files:** Modify `src/sibyl/monitoring/incident_ingress.py` + `tests/unit/monitoring/test_incident_ingress.py`.

On `res.inserted` (a NEW active row), consult `store.most_recent_closed(sig_hash)` and emit the right action instead of a plain `open`:
- prior `auto_resolved` with a `gh_issue_number` → carry it onto the new row (`store.set_gh_issue_number(res.id, old_num)`) + emit `reopen`.
- prior `operator_resolved` → emit `open_relates` with `relates_to = old_num`.
- else → emit `open`.

- [ ] **Step 1: Failing tests** (mock store):
```python
def test_new_incident_after_auto_resolve_reopens_same_issue():
    store, projector = MagicMock(), MagicMock()
    store.record.return_value = IncidentUpsert(id=9, occurrence_count=1, inserted=True)
    store.active_incident.return_value = None
    store.most_recent_closed.return_value = {"id": 3, "gh_issue_number": 42,
                                             "close_reason": "auto_resolved"}
    IncidentIngress(store, projector).handle(
        event_type="ledger_drift", message="d", severity="critical",
        domain="crypto", entity="k", details={})
    store.set_gh_issue_number.assert_called_once_with(9, 42)
    assert projector.project.call_args[0][0]["action"] == "reopen"

def test_new_incident_after_operator_resolve_opens_relates():
    store, projector = MagicMock(), MagicMock()
    store.record.return_value = IncidentUpsert(id=9, occurrence_count=1, inserted=True)
    store.active_incident.return_value = None
    store.most_recent_closed.return_value = {"id": 3, "gh_issue_number": 42,
                                             "close_reason": "operator_resolved"}
    IncidentIngress(store, projector).handle(
        event_type="ledger_drift", message="d", severity="critical",
        domain="crypto", entity="k", details={})
    action = projector.project.call_args[0][0]
    assert action["action"] == "open_relates" and action["relates_to"] == 42

def test_new_incident_no_prior_opens_plain():
    store, projector = MagicMock(), MagicMock()
    store.record.return_value = IncidentUpsert(id=9, occurrence_count=1, inserted=True)
    store.active_incident.return_value = None
    store.most_recent_closed.return_value = None
    IncidentIngress(store, projector).handle(
        event_type="ledger_drift", message="d", severity="critical",
        domain="crypto", entity="k", details={})
    assert projector.project.call_args[0][0]["action"] == "open"
```
- [ ] **Step 2: RED.**
- [ ] **Step 3: Implement.** Replace the `if res.inserted:` branch:
```python
        if res.inserted:
            prior = self._store.most_recent_closed(sig_hash)
            if prior and prior.get("gh_issue_number") and prior.get("close_reason") == "auto_resolved":
                self._store.set_gh_issue_number(res.id, prior["gh_issue_number"])
                self._project({"action": "reopen", "incident_id": res.id,
                               "signature": sig_debug, "occurrence_count": res.occurrence_count})
            elif prior and prior.get("gh_issue_number") and prior.get("close_reason") == "operator_resolved":
                self._project({"action": "open_relates", "incident_id": res.id,
                               "relates_to": prior["gh_issue_number"], "signature": sig_debug,
                               "occurrence_count": res.occurrence_count})
            else:
                self._project({"action": "open", "incident_id": res.id, "inserted": True,
                               "signature": sig_debug, "occurrence_count": res.occurrence_count})
        elif self._store.claim_projection_slot(res.id, self._rate_limit_s):
            ...  # recurrence branch unchanged
```
Keep the whole thing inside `handle()` which is already reached via the fail-soft `webhook_hook`/`alert_hook` wrappers. `most_recent_closed`/`set_gh_issue_number` are best-effort — a raising store is caught by the outer wrapper (existing behavior). Update the existing `test_new_incident_projects_open` to set `store.most_recent_closed.return_value = None`.
- [ ] **Step 4: GREEN** (ingress tests) + ruff/format/mypy clean.
- [ ] **Step 5: Commit** — `feat(incidents): D4 reopen-vs-new at record time (auto→reopen, operator→relates)`.

---

### Task 6: Flag wiring (`incident_hook.py`)

**Files:** Modify `src/sibyl/monitoring/incident_hook.py` + `tests/unit/monitoring/test_incident_hooks.py`.

`build_ingress()` (after the existing flag + PG-probe gates): if `SIBYL_INCIDENTS_GITHUB` truthy AND `GitHubClient.from_env()` is not None → `projector = GitHubProjector(client, store)`; else `DryRunProjector()`. Fail-soft: any error building the GitHub projector → fall back to dry-run with a warning.

- [ ] **Step 1: Failing tests:**
```python
def test_github_projector_used_when_flag_and_token(monkeypatch):
    monkeypatch.setenv("SIBYL_INCIDENTS_ENABLED", "1")
    monkeypatch.setenv("SIBYL_INCIDENTS_GITHUB", "1")
    monkeypatch.setenv("SIBYL_INCIDENTS_GH_TOKEN", "ghp_x")
    from sibyl.monitoring import incident_hook as ih
    ih.reset_ingress()
    monkeypatch.setattr(ih, "_pg_reachable", lambda: True)
    ing = ih.get_ingress()
    from sibyl.monitoring.incident_projector_github import GitHubProjector
    assert isinstance(ing._projector, GitHubProjector)

def test_dryrun_when_github_flag_off(monkeypatch):
    monkeypatch.setenv("SIBYL_INCIDENTS_ENABLED", "1")
    monkeypatch.delenv("SIBYL_INCIDENTS_GITHUB", raising=False)
    from sibyl.monitoring import incident_hook as ih
    ih.reset_ingress()
    monkeypatch.setattr(ih, "_pg_reachable", lambda: True)
    from sibyl.monitoring.incident_projector_dryrun import DryRunProjector
    assert isinstance(ih.get_ingress()._projector, DryRunProjector)
```
- [ ] **Step 2: RED.**
- [ ] **Step 3: Implement** in `build_ingress()` (replace the `IncidentIngress(IncidentStore(), DryRunProjector())` construction):
```python
        from sibyl.monitoring.incident_ingress import IncidentIngress
        from sibyl.monitoring.incident_projector_dryrun import DryRunProjector
        from sibyl.monitoring.incident_store import IncidentStore

        store = IncidentStore()
        projector = DryRunProjector()
        if _truthy("SIBYL_INCIDENTS_GITHUB"):
            try:
                from sibyl.monitoring.incident_github import GitHubClient
                from sibyl.monitoring.incident_projector_github import GitHubProjector

                client = GitHubClient.from_env()
                if client is not None:
                    projector = GitHubProjector(client, store)
                else:
                    logger.warning("SIBYL_INCIDENTS_GITHUB set but no PAT — staying dry-run")
            except Exception:  # noqa: BLE001
                logger.warning("github projector unavailable — staying dry-run", exc_info=True)
        return IncidentIngress(store, projector)
```
- [ ] **Step 4: GREEN** + full incident_hooks + webhooks suites (no regression) + ruff/format/mypy.
- [ ] **Step 5: Commit** — `feat(incidents): SIBYL_INCIDENTS_GITHUB selects GitHubProjector (else dry-run, fail-soft)`.

---

### Task 7: Reconcile + close-sweep

**Files:** Create `src/sibyl/monitoring/incident_reconcile.py` + `scripts/incident_sweep.py`; Test `tests/unit/monitoring/test_incident_reconcile.py`.

**Interfaces:**
- `run_close_sweep(store, projector, *, stability_seconds: int) -> int` — `due_closes` → `close(auto_resolved)` → `project({"action":"close", ...})`; returns count closed.
- `run_reconcile(store, client, projector) -> dict` — heal: for `incidents_needing_issue()` → `project open` (retry); for `active_with_issue()` not in the live `gh issue list` open set → `store.mark_operator_resolved`. Returns a small stats dict.

- [ ] **Step 1: Failing tests** (mock store/client/projector):
```python
def test_close_sweep_closes_due_incidents():
    from sibyl.monitoring.incident_reconcile import run_close_sweep
    store, projector = MagicMock(), MagicMock()
    store.due_closes.return_value = [3, 9]
    store.close.return_value = True
    n = run_close_sweep(store, projector, stability_seconds=120)
    assert n == 2
    assert store.close.call_count == 2
    assert projector.project.call_count == 2
    assert projector.project.call_args_list[0][0][0]["action"] == "close"

def test_reconcile_marks_operator_resolved_when_issue_gone():
    from sibyl.monitoring.incident_reconcile import run_reconcile
    store, client, projector = MagicMock(), MagicMock(), MagicMock()
    store.incidents_needing_issue.return_value = []
    store.active_with_issue.return_value = [{"id": 7, "gh_issue_number": 42, "signature_hash": "s"}]
    client.list_open_incident_issues.return_value = []  # 42 not open ⇒ operator closed it
    run_reconcile(store, client, projector)
    store.mark_operator_resolved.assert_called_once_with(7)

def test_reconcile_retries_missing_issue():
    from sibyl.monitoring.incident_reconcile import run_reconcile
    store, client, projector = MagicMock(), MagicMock(), MagicMock()
    store.incidents_needing_issue.return_value = [{"id": 5}]
    store.active_with_issue.return_value = []
    client.list_open_incident_issues.return_value = []
    run_reconcile(store, client, projector)
    assert projector.project.call_args[0][0]["action"] == "open"
```
- [ ] **Step 2: RED.**
- [ ] **Step 3: Implement** `incident_reconcile.py` (pure orchestration over the injected store/client/projector; each incident wrapped so one failure doesn't abort the sweep) + `scripts/incident_sweep.py` (the flag-gated timer entrypoint):
```python
# scripts/incident_sweep.py  (skeleton — flag-gated, sys.exit(3) when off)
import os, sys
def main() -> int:
    if os.environ.get("SIBYL_INCIDENTS_ENABLED") != "1" or \
       os.environ.get("SIBYL_INCIDENTS_GITHUB", "0").strip().lower() not in ("1","true","yes","on"):
        print("incident-sweep disabled (needs SIBYL_INCIDENTS_ENABLED=1 + SIBYL_INCIDENTS_GITHUB)")
        return 3
    from sibyl.monitoring.incident_github import GitHubClient
    from sibyl.monitoring.incident_projector_github import GitHubProjector
    from sibyl.monitoring.incident_reconcile import run_close_sweep, run_reconcile
    from sibyl.monitoring.incident_store import IncidentStore
    client = GitHubClient.from_env()
    if client is None:
        print("incident-sweep: no PAT")
        return 3
    store = IncidentStore()
    projector = GitHubProjector(client, store)
    run_close_sweep(store, projector, stability_seconds=int(os.environ.get("SIBYL_INCIDENTS_STABILITY_S", "120")))
    run_reconcile(store, client, projector)
    return 0
if __name__ == "__main__":
    sys.exit(main())
```
- [ ] **Step 4: GREEN** + ruff/format/mypy.
- [ ] **Step 5: Commit** — `feat(incidents): close-sweep + reconcile (due_closes executor + gh-list heal)`.

---

### Task 8: Deploy units + env docs + breadcrumb fix

**Files:** Create `deploy/systemd-user/sibyl-incident-sweep.service` + `.timer`; Modify `.env.example`, `docs/SECRETS.md`, and the `gh_issue_number` breadcrumb comment in `incident_store.py`.

- [ ] **Step 1:** `sibyl-incident-sweep.service` (Type=oneshot, EnvironmentFile, ExecStart `.venv/bin/python scripts/incident_sweep.py`, `RestartPreventExitStatus=3` N/A for oneshot — instead the exit-3 is a clean no-op; MemoryMax=512M, NoNewPrivileges) + `.timer` (`OnBootSec=3min`, `OnUnitActiveSec=10min`, RandomizedDelaySec, `[Install] WantedBy=timers.target`). Mirror `sibyl-dispatch-draft-sweep.{service,timer}` + the dispatch-listener self-disable convention. Both self-inert until the flags+PAT are set.
- [ ] **Step 2:** `.env.example` "Optional toggles" — add `# SIBYL_INCIDENTS_GITHUB=0` and `# SIBYL_INCIDENTS_GH_REPO=sibyl-o/sibyl` with explanatory comments. `docs/SECRETS.md` "Observability + control plane" table — add a `SIBYL_INCIDENTS_GH_TOKEN` row (fine-scoped PAT, single-repo issues+PR; "never log it"); bump the key-count comment.
- [ ] **Step 3:** Fix the P1a breadcrumb in `incident_store.py` `record()` — change `github_issue_number` → `gh_issue_number` (the real column name) in the NOTE comment.
- [ ] **Step 4:** `uv run pytest tests/unit/monitoring/ -k incident -q` (no test regression from the doc/unit changes) + ruff/format on any touched `.py`. Deploy units aren't imported (no test), but `just pre-push`'s unit-drift/config checks must pass.
- [ ] **Step 5: Commit** — `feat(incidents): sibyl-incident-sweep unit + env docs + gh_issue_number breadcrumb fix`.

---

## Final verification
- [ ] `cd /Users/dro/rice/sibyl-slack-incident-p1b && just pre-push` green (incl. ruff format, mypy, gitleaks — allowlist the redaction fixtures if needed).
- [ ] `uv run pytest tests/unit/monitoring/ -k incident -q` all green.
- [ ] Confirm flags off ⇒ dry-run (the P1a inertness tests still pass; `get_ingress` returns a DryRunProjector-backed ingress).

## Self-review (spec coverage)
- §5.1 flag/projector select → Task 6. §5.2 redaction → Task 1. §5.3 client → Task 3. §5.4 projector → Task 4. §5.5 store helpers → Task 2. §5.6 D4 reopen → Task 5. §5.7 sweep+reconcile → Task 7. §5.8 deploy/env → Task 8.
- **No new migration** — reuses `gh_issue_number` (mig 056). **No real-GitHub test** — acceptance is the operator soak (§6/§7 rollout).
- **Out of P1b (documented):** Slack notice/approvals (P1c), off-box self-health (P1d), canonical-scope inhibition fix (tidy).
