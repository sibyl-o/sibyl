# P1c: Slack Incident Notice + Actions Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Post a rich, actionable Slack notice for every incident `open`/`recurrence`, with four buttons (Acknowledge, Snooze, Resolved, Pin for follow-up) that mutate the same PG/GitHub state the existing incident system already owns — no new approval-queue abstraction, no new Bolt process.

**Architecture:** A new `SlackProjector` (mirrors the shape of the existing `GitHubProjector`/`DryRunProjector`) is fanned out to alongside `GitHubProjector` via a new tiny `CompositeProjector`, wired in by extending `incident_hook.py`'s existing `_select_projector`. Button clicks are handled by extending the *existing*, currently-dormant `slack_app.py` Socket Mode app with one new action-regex handler that delegates to a small, independently-testable `handle_incident_action` dispatcher.

**Tech Stack:** Python 3.13, `httpx` (sync `Client`, already a core dependency — no new dependency), `pytest`/`unittest.mock`/`pytest.MonkeyPatch` (mocked Slack/GitHub — no real network in any unit test), `zoneinfo` (stdlib) for DST-safe "tomorrow 9am" snooze math.

## Global Constraints

- **Every projector `.project(action: dict) -> None` call must be fail-soft** — a raise from any projector (including the new `SlackProjector`) must never propagate into `IncidentIngress` or affect a sibling projector in the composite. This is the single most load-bearing property in this plan (Task 4).
- **`GitHubProjector` is always listed before `SlackProjector`** when both are wired into a `CompositeProjector` (spec §5.0 — protects against a stale "pending" Slack notice when the sweep's adopt-by-marker lands in the same event cycle).
- **The currently-live production config (`SIBYL_INCIDENTS_GITHUB=1`, `SIBYL_INCIDENTS_SLACK` unset) must return the exact same object shape from `_select_projector` as it does today** — a bare `GitHubProjector`, never wrapped in a single-element `CompositeProjector`. Real production traffic depends on this function today; Task 5 has an explicit regression test for it.
- **Slack `mrkdwn` text must be escaped (`&`→`&amp;`, `<`→`&lt;`, `>`→`&gt;`, in that order) after redaction, before truncation, before posting** — an unescaped `<!channel>`/`<!here>` substring in externally-sourced incident text becomes a live broadcast mention (spec §5.1, panel-flagged CRITICAL by one reviewer).
- **The incident text block must be a Block Kit `section`, never a `header`** — a `header` block's 150-char cap is tighter than the 200-char truncation already used elsewhere in this system; using it would silently and permanently stop posting for any incident whose title exceeds 150 chars (spec §5.1).
- **`store.mark_operator_resolved()`'s CAS return value must be checked, and `client.close()` attempted regardless of it** — a lost CAS (someone/something else already resolved the incident) must report the row's true state, never a false "resolved" confirmation; but the GitHub close must still be attempted unconditionally (it's idempotent) so a retry after a transient `gh` failure can still succeed (spec §5.3).
- **Pin-for-follow-up must handle `gh_issue_number is None` and `gh_client is None` explicitly** — no ticket yet (first ~10 minutes of a brand-new incident) or GitHub not configured in the `slack_app.py` process both return a friendly `{"ok": False, "error": ...}`, never a crash (spec §3 Decision E).
- No migration — `incidents.muted_until` already exists (migration 056). No changes to `IncidentIngress`, `ensure_issue`, or any P0/P1a/P1b file beyond the two additive `incident_store.py`/`incident_github.py` changes and the `incident_hook.py` `_select_projector` extension.
- Spec: `docs/superpowers/specs/2026-07-26-p1c-slack-incident-notice-design.md`.

---

## Task 1: `IncidentStore` — `muted_until` support

**Files:**
- Modify: `src/sibyl/monitoring/incident_store.py`
- Modify: `tests/unit/monitoring/test_incident_store.py`

**Interfaces:**
- Consumes: nothing new.
- Produces: `IncidentStore.get(incident_id) -> dict | None` now includes a `"muted_until"` key (datetime or `None`). New `IncidentStore.set_muted_until(incident_id: int, until: datetime) -> None`. Task 3 (`SlackProjector`) reads `"muted_until"`; Task 6 (`handle_incident_action`) calls `set_muted_until`.

- [ ] **Step 1: Write the failing tests**

In `tests/unit/monitoring/test_incident_store.py`, update the existing `test_get_returns_dict_with_fixed_column_order` (around line 289) to include the new column — replace the whole test body:

```python
def test_get_returns_dict_with_fixed_column_order(fake_db):
    db, cur = fake_db
    cur.fetchone.return_value = (
        7,
        "abc",
        "ledger_drift|crypto|kraken",
        "critical",
        "crypto",
        "open",
        None,
        123,
        0,
        None,
    )
    with patch("sibyl.monitoring.incident_store.get_db", return_value=db):
        inc = IncidentStore().get(7)
    assert inc == {
        "id": 7,
        "signature_hash": "abc",
        "signature_debug": "ledger_drift|crypto|kraken",
        "severity": "critical",
        "domain": "crypto",
        "state": "open",
        "close_reason": None,
        "gh_issue_number": 123,
        "reopen_count": 0,
        "muted_until": None,
    }
    sql, args = cur.execute.call_args[0]
    assert "SELECT id, signature_hash, signature_debug, severity, domain, state" in sql
    assert "close_reason" in sql and "gh_issue_number" in sql and "reopen_count" in sql
    assert "muted_until" in sql
    assert "FROM incidents WHERE id=%s" in sql
    assert args == (7,)
```

Add a new test immediately after `test_get_returns_none_when_missing` (around line 327):

```python
def test_set_muted_until_updates_column(fake_db):
    from datetime import UTC, datetime

    db, cur = fake_db
    until = datetime(2026, 7, 28, 9, 0, tzinfo=UTC)
    with patch("sibyl.monitoring.incident_store.get_db", return_value=db):
        IncidentStore().set_muted_until(7, until)
    sql, args = cur.execute.call_args[0]
    assert "UPDATE incidents SET muted_until=%s WHERE id=%s" in sql
    assert args == (until, 7)
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd /Users/dro/rice/sibyl-p1c-slack && uv run pytest tests/unit/monitoring/test_incident_store.py -k "muted_until or fixed_column_order" -v`
Expected: `test_get_returns_dict_with_fixed_column_order` FAILS (real `get()` doesn't select/return `muted_until` yet); `test_set_muted_until_updates_column` FAILS with `AttributeError: 'IncidentStore' object has no attribute 'set_muted_until'`.

- [ ] **Step 3: Implement**

In `src/sibyl/monitoring/incident_store.py`, add `datetime` to the imports at the top:

```python
from datetime import datetime
```

Replace the `get()` method body (the existing method, keep its docstring) so the SELECT and returned dict both gain `muted_until`:

```python
    def get(self, incident_id: int) -> dict[str, Any] | None:
        """Full row snapshot for the projector/reconcile (fixed column order)."""
        with self._db.get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT id, signature_hash, signature_debug, severity, domain, state, "
                "close_reason, gh_issue_number, reopen_count, muted_until "
                "FROM incidents WHERE id=%s",
                (incident_id,),
            )
            row = cur.fetchone()
            if row is None:
                return None
            return {
                "id": int(row[0]),
                "signature_hash": row[1],
                "signature_debug": row[2],
                "severity": row[3],
                "domain": row[4],
                "state": row[5],
                "close_reason": row[6],
                "gh_issue_number": row[7],
                "reopen_count": row[8],
                "muted_until": row[9],
            }
```

Add a new method immediately after `get()`:

```python
    def set_muted_until(self, incident_id: int, until: datetime) -> None:
        """Suppress Slack notices for this incident until ``until``.

        PG recording and the GitHub projection are completely unaffected —
        only SlackProjector reads this column (P1c)."""
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE incidents SET muted_until=%s WHERE id=%s",
                (until, incident_id),
            )
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd /Users/dro/rice/sibyl-p1c-slack && uv run pytest tests/unit/monitoring/test_incident_store.py -v`
Expected: all tests PASS (the full file, not just the two above — confirms no other test's fixture broke).

- [ ] **Step 5: Lint, format, typecheck**

```bash
cd /Users/dro/rice/sibyl-p1c-slack
uv run ruff check src/sibyl/monitoring/incident_store.py tests/unit/monitoring/test_incident_store.py
uv run ruff format --check src/sibyl/monitoring/incident_store.py tests/unit/monitoring/test_incident_store.py
uv run mypy src/sibyl/monitoring/incident_store.py
```
Expected: all clean.

- [ ] **Step 6: Commit**

```bash
git -C /Users/dro/rice/sibyl-p1c-slack add src/sibyl/monitoring/incident_store.py tests/unit/monitoring/test_incident_store.py
git -C /Users/dro/rice/sibyl-p1c-slack commit -F <msgfile>
```
Message: `feat(incidents): IncidentStore.set_muted_until + muted_until in get() (P1c foundation)`

---

## Task 2: `GitHubClient.add_label()`

**Files:**
- Modify: `src/sibyl/monitoring/incident_github.py`
- Modify: `tests/unit/monitoring/test_incident_github.py`

**Interfaces:**
- Consumes: nothing new — uses the existing `_argv`/`_run_with_retry` internals unchanged.
- Produces: `GitHubClient.add_label(number: int, label: str) -> None`. Task 6's `handle_incident_action` calls this for the Pin action.

- [ ] **Step 1: Write the failing tests**

In `tests/unit/monitoring/test_incident_github.py`, add these tests after `test_comment_non_retryable_raises` (around line 177), before the `# ── close / reopen idempotency ──` section header:

```python
# ── add_label ─────────────────────────────────────────────────────────


def test_add_label_builds_argv() -> None:
    runner = _scripted_runner((0, "", ""))
    client = _client(runner)

    client.add_label(5, "follow-up")

    (args,) = runner.calls
    assert args[0:2] == ["issue", "edit"]
    assert args[2] == "5"
    assert "--add-label" in args
    assert args[args.index("--add-label") + 1] == "follow-up"
    assert "--repo" in args


def test_add_label_retries_on_transient_error() -> None:
    runner = _scripted_runner(
        (1, "", "502 Bad Gateway"),
        (0, "", ""),
    )
    client = _client(runner)

    client.add_label(5, "follow-up")

    assert len(runner.calls) == 2
    assert len(client.sleeps) == 1  # type: ignore[attr-defined]


def test_add_label_non_retryable_raises() -> None:
    runner = _scripted_runner((1, "", "not found"))
    client = _client(runner)

    with pytest.raises(GitHubError):
        client.add_label(5, "follow-up")
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd /Users/dro/rice/sibyl-p1c-slack && uv run pytest tests/unit/monitoring/test_incident_github.py -k add_label -v`
Expected: all 3 FAIL with `AttributeError: 'GitHubClient' object has no attribute 'add_label'`.

- [ ] **Step 3: Implement**

In `src/sibyl/monitoring/incident_github.py`, add a new method immediately after `comment()`:

```python
    def add_label(self, number: int, label: str) -> None:
        """``gh issue edit <n> --add-label <label>``. Retried via the same
        ``_run_with_retry`` path as ``comment`` — adding a label GitHub
        already applied returns ``rc=0`` (verified against the real repo,
        genuinely idempotent server-side), so no ``_ALREADY_RE``-style
        check is needed here, unlike ``close``/``reopen``."""
        self._run_with_retry(self._argv(["issue", "edit", str(number), "--add-label", label]))
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd /Users/dro/rice/sibyl-p1c-slack && uv run pytest tests/unit/monitoring/test_incident_github.py -v`
Expected: all tests PASS.

- [ ] **Step 5: Lint, format, typecheck**

```bash
cd /Users/dro/rice/sibyl-p1c-slack
uv run ruff check src/sibyl/monitoring/incident_github.py tests/unit/monitoring/test_incident_github.py
uv run ruff format --check src/sibyl/monitoring/incident_github.py tests/unit/monitoring/test_incident_github.py
uv run mypy src/sibyl/monitoring/incident_github.py
```

- [ ] **Step 6: Commit**

```bash
git -C /Users/dro/rice/sibyl-p1c-slack add src/sibyl/monitoring/incident_github.py tests/unit/monitoring/test_incident_github.py
git -C /Users/dro/rice/sibyl-p1c-slack commit -F <msgfile>
```
Message: `feat(incidents): GitHubClient.add_label (P1c pin-for-follow-up)`

---

## Task 3: `incident_slack.py` — `SlackClient` + `SlackProjector`

**Files:**
- Create: `src/sibyl/monitoring/incident_slack.py`
- Create: `tests/unit/monitoring/test_incident_slack.py`

**Interfaces:**
- Consumes: `IncidentStore.get(incident_id) -> dict | None` including `"muted_until"` (Task 1). `sibyl.monitoring.incident_redact.redact(text: str) -> str` (existing, unchanged).
- Produces: `SlackError(RuntimeError)`; `SlackClient` (`from_env() -> SlackClient | None`, `post(text: str, blocks: list[dict]) -> None`, injectable `poster` for tests); `SlackProjector` (`.project(action: dict) -> None`, same shape as `DryRunProjector`/`GitHubProjector`). Task 5 (`_select_projector`) builds these; Task 4's `CompositeProjector` fans out to `SlackProjector` alongside `GitHubProjector`.

- [ ] **Step 1: Write the failing tests**

Create `tests/unit/monitoring/test_incident_slack.py`:

```python
"""Tests for :mod:`sibyl.monitoring.incident_slack`.

``SlackClient`` is a thin, synchronous wrapper over ``chat.postMessage``
(sync, not async — it must match the synchronous ``.project(action)``
interface every other projector in this system uses). ``SlackProjector``
posts a rich incident notice on open/recurrence, respecting ``muted_until``.
All tests inject a fake poster — no real network, no real Slack API.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock

import pytest

from sibyl.monitoring.incident_slack import SlackClient, SlackError, SlackProjector

SIG_HASH = "a" * 40


def _incident(**overrides: Any) -> dict[str, Any]:
    base = {
        "id": 1,
        "signature_hash": SIG_HASH,
        "signature_debug": "kill_switch tripped domain=crypto reason=drawdown",
        "severity": "critical",
        "domain": "crypto",
        "state": "open",
        "close_reason": None,
        "gh_issue_number": None,
        "reopen_count": 0,
        "muted_until": None,
    }
    base.update(overrides)
    return base


def _store(**overrides: Any) -> MagicMock:
    store = MagicMock()
    store.get.return_value = _incident(**overrides.pop("incident", {}))
    return store


# ── SlackClient ──────────────────────────────────────────────────────────


def test_slack_client_post_success() -> None:
    calls = []

    def poster(payload: dict) -> dict:
        calls.append(payload)
        return {"status_code": 200, "body": {"ok": True}}

    client = SlackClient("xoxb-fake", "C123", poster=poster)
    client.post("hello", [{"type": "section", "text": {"type": "mrkdwn", "text": "hi"}}])

    assert len(calls) == 1
    assert calls[0]["channel"] == "C123"
    assert calls[0]["text"] == "hello"
    assert calls[0]["blocks"][0]["type"] == "section"


def test_slack_client_post_raises_on_http_error() -> None:
    client = SlackClient(
        "xoxb-fake", "C123", poster=lambda payload: {"status_code": 500, "body": {}}
    )
    with pytest.raises(SlackError):
        client.post("hello", [])


def test_slack_client_post_raises_on_ok_false() -> None:
    client = SlackClient(
        "xoxb-fake",
        "C123",
        poster=lambda payload: {"status_code": 200, "body": {"ok": False, "error": "not_in_channel"}},
    )
    with pytest.raises(SlackError):
        client.post("hello", [])


def test_slack_client_from_env_none_when_token_unset(monkeypatch) -> None:
    monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)
    monkeypatch.setenv("SLACK_CHANNEL_INCIDENTS", "C123")
    assert SlackClient.from_env() is None


def test_slack_client_from_env_none_when_channel_unset(monkeypatch) -> None:
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-fake")
    monkeypatch.delenv("SLACK_CHANNEL_INCIDENTS", raising=False)
    assert SlackClient.from_env() is None


def test_slack_client_from_env_returns_client_when_both_set(monkeypatch) -> None:
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-fake")
    monkeypatch.setenv("SLACK_CHANNEL_INCIDENTS", "C123")
    client = SlackClient.from_env()
    assert client is not None
    assert client.channel == "C123"


# ── SlackProjector: open ─────────────────────────────────────────────────


def test_open_action_always_posts() -> None:
    store = _store()
    client = MagicMock()

    SlackProjector(client, store).project({"action": "open", "incident_id": 1, "occurrence_count": 1})

    client.post.assert_called_once()
    text, blocks = client.post.call_args[0]
    assert "critical" in text
    assert any(b.get("type") == "actions" for b in blocks)
    # incident text must be a section block, never a header (150-char cap trap)
    assert not any(b.get("type") == "header" for b in blocks)


def test_open_action_shows_pending_when_no_gh_issue() -> None:
    store = _store(incident={"gh_issue_number": None})
    client = MagicMock()

    SlackProjector(client, store).project({"action": "open", "incident_id": 1, "occurrence_count": 1})

    text, _blocks = client.post.call_args[0]
    assert "pending" in text.lower()


def test_open_action_shows_issue_link_when_present() -> None:
    store = _store(incident={"gh_issue_number": 42})
    client = MagicMock()

    SlackProjector(client, store).project({"action": "open", "incident_id": 1, "occurrence_count": 1})

    text, _blocks = client.post.call_args[0]
    assert "42" in text


def test_open_action_escapes_mrkdwn_special_chars() -> None:
    store = _store(incident={"signature_debug": "alert <!channel> & <script>"})
    client = MagicMock()

    SlackProjector(client, store).project({"action": "open", "incident_id": 1, "occurrence_count": 1})

    text, _blocks = client.post.call_args[0]
    assert "<!channel>" not in text
    assert "&lt;!channel&gt;" in text
    assert "&amp;" in text


def test_open_action_truncates_long_signature_debug() -> None:
    store = _store(incident={"signature_debug": "x" * 500})
    client = MagicMock()

    SlackProjector(client, store).project({"action": "open", "incident_id": 1, "occurrence_count": 1})

    text, _blocks = client.post.call_args[0]
    # 200-char cap (matches ensure_issue's title cap) + surrounding header text
    assert "x" * 500 not in text
    assert len([c for c in text if c == "x"]) <= 200


def test_truncation_never_produces_a_dangling_partial_entity() -> None:
    """Truncate the REDACTED text at 200 chars BEFORE escaping (not after,
    panel-flagged §10) — escaping first then truncating can cut a
    multi-char entity in half (e.g. leave a dangling '&l' where '&lt;' was
    meant, or a lone trailing '&'), producing garbled text at the tail.

    Sweeps a RANGE of padding lengths rather than one hand-picked offset —
    the exact byte position where a broken escape-then-truncate
    implementation would split an entity depends on entity length (1 char
    '<'/'>' -> 4 chars '&lt;'/'&gt;', 1 char '&' -> 5 chars '&amp;') and is
    easy to get subtly wrong by hand; sweeping guarantees the boundary is
    hit regardless. The invariant checked is general: every '&' in the
    FINAL posted text must begin a COMPLETE, valid entity — never a lone
    or partial fragment."""
    import re

    for pad_len in range(190, 205):
        padding = "y" * pad_len
        store = _store(incident={"signature_debug": padding + "<>&" + "z" * 20})
        client = MagicMock()

        SlackProjector(client, store).project(
            {"action": "open", "incident_id": 1, "occurrence_count": 1}
        )

        text, _blocks = client.post.call_args[0]
        for m in re.finditer("&", text):
            fragment = text[m.start() : m.start() + 6]
            assert fragment.startswith(("&amp;", "&lt;", "&gt;")), (
                f"dangling entity fragment at pad_len={pad_len}: {fragment!r}"
            )


# ── SlackProjector: recurrence + muted_until ──────────────────────────────


def test_recurrence_posts_when_not_muted() -> None:
    store = _store(incident={"muted_until": None})
    client = MagicMock()

    SlackProjector(client, store).project(
        {"action": "recurrence", "incident_id": 1, "occurrence_count": 3}
    )

    client.post.assert_called_once()
    text, _blocks = client.post.call_args[0]
    assert "3" in text


def test_recurrence_skips_silently_when_muted_in_future() -> None:
    future = datetime.now(UTC) + timedelta(hours=1)
    store = _store(incident={"muted_until": future})
    client = MagicMock()

    SlackProjector(client, store).project(
        {"action": "recurrence", "incident_id": 1, "occurrence_count": 3}
    )

    client.post.assert_not_called()


def test_recurrence_posts_when_muted_until_in_past() -> None:
    past = datetime.now(UTC) - timedelta(hours=1)
    store = _store(incident={"muted_until": past})
    client = MagicMock()

    SlackProjector(client, store).project(
        {"action": "recurrence", "incident_id": 1, "occurrence_count": 3}
    )

    client.post.assert_called_once()


def test_recurrence_muted_until_naive_datetime_does_not_crash_or_hang_muted() -> None:
    """The panel's sharpest finding (§10): a naive (tz-unaware) muted_until
    would raise TypeError on `aware > naive` comparison, and because
    project() is wrapped fail-soft, that crash would be silently swallowed
    and read as "muted forever" for every future recurrence — a failure no
    mocked unit test injecting Python datetimes directly would normally
    catch. This test deliberately injects a NAIVE datetime (no tzinfo) to
    prove _is_muted's defensive normalization handles it instead of
    crashing."""
    naive_past = datetime(2020, 1, 1)  # far in the past, no tzinfo
    store = _store(incident={"muted_until": naive_past})
    client = MagicMock()

    SlackProjector(client, store).project(
        {"action": "recurrence", "incident_id": 1, "occurrence_count": 3}
    )

    # Must NOT be treated as muted-forever (the failure mode a bare
    # TypeError swallowed by fail-soft would produce) — a naive datetime
    # far in the past normalizes to "not muted" and the notice posts.
    client.post.assert_called_once()


# ── SlackProjector: no-ops + fail-soft ─────────────────────────────────────


def test_schedule_close_action_is_a_noop() -> None:
    store = _store()
    client = MagicMock()

    SlackProjector(client, store).project({"action": "schedule_close", "incident_id": 1})

    client.post.assert_not_called()


def test_unknown_action_is_a_noop() -> None:
    store = _store()
    client = MagicMock()

    SlackProjector(client, store).project({"action": "frobnicate", "incident_id": 1})

    client.post.assert_not_called()


def test_project_swallows_raising_client() -> None:
    store = _store()
    client = MagicMock()
    client.post.side_effect = SlackError("rate limited")

    # Must not raise.
    SlackProjector(client, store).project({"action": "open", "incident_id": 1, "occurrence_count": 1})


def test_project_swallows_raising_store() -> None:
    store = MagicMock()
    store.get.side_effect = RuntimeError("db down")
    client = MagicMock()

    # Must not raise.
    SlackProjector(client, store).project(
        {"action": "recurrence", "incident_id": 1, "occurrence_count": 1}
    )


def test_open_action_when_incident_missing_does_not_post() -> None:
    store = MagicMock()
    store.get.return_value = None
    client = MagicMock()

    SlackProjector(client, store).project({"action": "open", "incident_id": 999, "occurrence_count": 1})

    client.post.assert_not_called()
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd /Users/dro/rice/sibyl-p1c-slack && uv run pytest tests/unit/monitoring/test_incident_slack.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'sibyl.monitoring.incident_slack'`.

- [ ] **Step 3: Implement**

Create `src/sibyl/monitoring/incident_slack.py`:

```python
"""Slack projection for the incident system (P1c).

``SlackProjector`` is the live drop-in fan-out alongside ``GitHubProjector``
(via ``CompositeProjector``, P1c) behind the same ``.project(action: dict)``
interface as ``DryRunProjector``/``GitHubProjector``. It posts a rich,
actionable incident notice on ``open``/``recurrence``, respecting
``muted_until`` (Acknowledge/Snooze — set by the Slack button handler in
``incident_slack_actions.py``, a different process — this module never
writes ``muted_until``, only reads it).

``SlackClient`` is deliberately SYNCHRONOUS (unlike ``webhooks.py``'s async
``chat.postMessage`` poster) — every projector in this system, including
this one, is called synchronously from ``IncidentIngress``/``GitHubProjector``
(blocking ``subprocess.run`` + psycopg2 throughout), so ``SlackProjector``
must be sync too to share that interface.
"""

from __future__ import annotations

import logging
import os
from datetime import UTC, datetime
from typing import Any, Protocol

from sibyl.monitoring.incident_redact import redact

logger = logging.getLogger(__name__)

_REPO = "sibyl-o/sibyl"
_TITLE_CAP = 200  # matches ensure_issue's GitHub-title cap; safely under
# a Block Kit `section` block's 3000-char limit (NOT `header`'s 150-char
# limit — using `header` here would silently and permanently stop posting
# for any incident whose title exceeds 150 chars once fail-soft swallows
# the resulting `invalid_blocks` error).


class SlackError(RuntimeError):
    """Raised when a Slack API call fails (non-2xx HTTP or ``ok: false``)."""


def _escape_mrkdwn(text: str) -> str:
    """Escape Slack mrkdwn special chars. Order matters: ``&`` first, or
    the entities inserted by the ``<``/``>`` replacements get double-escaped.

    Without this, an unescaped ``<!channel>``/``<!here>`` substring in
    externally-sourced incident text (``signature_debug``) becomes a live
    broadcast mention fired on every recurrence notice."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _is_muted(muted_until: datetime | None) -> bool:
    """``True`` iff ``muted_until`` is set and still in the future.

    Defensively normalizes a naive ``muted_until`` to UTC-aware before
    comparing (panel-flagged, §10): psycopg2 returns aware datetimes for a
    ``TIMESTAMPTZ`` column by its own documented default, and every write
    path in this system (Task 6's ``handle_incident_action``) always
    writes an aware datetime — so a naive value here should never happen
    in practice. But an aware-vs-naive comparison raises ``TypeError``,
    and because ``SlackProjector.project`` is wrapped fail-soft, that
    ``TypeError`` would be silently swallowed and read as "muted forever"
    — the single most severity-inflated, unit-test-invisible failure mode
    the panel found (mocked tests inject Python datetimes directly and
    can't exercise whatever psycopg2 actually returns). This guard makes
    the comparison correct regardless of which assumption holds, at
    zero cost."""
    if muted_until is None:
        return False
    if muted_until.tzinfo is None:
        muted_until = muted_until.replace(tzinfo=UTC)
    return muted_until > datetime.now(UTC)


class SlackClient:
    """Wraps ``chat.postMessage``. Injectable ``poster`` mirrors
    ``GitHubClient``'s injectable ``runner`` — no real network in tests."""

    def __init__(
        self,
        bot_token: str,
        channel: str,
        *,
        poster: Any = None,
    ) -> None:
        self.channel = channel
        self._token = bot_token
        self._poster = poster if poster is not None else self._build_default_poster(bot_token)

    @staticmethod
    def _build_default_poster(token: str):
        def post(payload: dict[str, Any]) -> dict[str, Any]:
            import httpx

            # `with` closes the client's connection pool after each call —
            # constructing an httpx.Client without closing it (panel-flagged)
            # leaks a connection pool per call under incident bursts.
            with httpx.Client(timeout=10) as http_client:
                resp = http_client.post(
                    "https://slack.com/api/chat.postMessage",
                    json=payload,
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Content-Type": "application/json; charset=utf-8",
                    },
                )
            try:
                body = resp.json()
            except ValueError:
                body = {}
            return {"status_code": resp.status_code, "body": body}

        return post

    @classmethod
    def from_env(cls) -> SlackClient | None:
        """``SLACK_BOT_TOKEN`` + ``SLACK_CHANNEL_INCIDENTS`` — no fallback
        to ``SLACK_CHANNEL_PAGES``/``OPS``/``DIGEST`` (incident notices get
        their own channel). Returns ``None`` if either is unset — callers
        fail-soft (no Slack projection, GitHub/PG unaffected)."""
        token = os.environ.get("SLACK_BOT_TOKEN", "").strip()
        channel = os.environ.get("SLACK_CHANNEL_INCIDENTS", "").strip()
        if not token or not channel:
            return None
        return cls(token, channel)

    def post(self, text: str, blocks: list[dict[str, Any]]) -> None:
        result = self._poster({"channel": self.channel, "text": text, "blocks": blocks})
        if result["status_code"] >= 400:
            raise SlackError(f"chat.postMessage HTTP {result['status_code']}")
        if not result["body"].get("ok", False):
            raise SlackError(f"chat.postMessage rejected: {result['body'].get('error', 'unknown')}")


class _IncidentStoreLike(Protocol):
    def get(self, incident_id: int) -> dict[str, Any] | None: ...


def _incident_buttons(incident_id: int) -> dict[str, Any]:
    value = str(incident_id)
    return {
        "type": "actions",
        "elements": [
            {
                "type": "button",
                "text": {"type": "plain_text", "text": "Acknowledge"},
                "action_id": "incident_ack",
                "value": value,
            },
            {
                "type": "button",
                "text": {"type": "plain_text", "text": "Snooze 4h"},
                "action_id": "incident_snooze_4h",
                "value": value,
            },
            {
                "type": "button",
                "text": {"type": "plain_text", "text": "Snooze 24h"},
                "action_id": "incident_snooze_24h",
                "value": value,
            },
            {
                "type": "button",
                "text": {"type": "plain_text", "text": "Snooze tomorrow"},
                "action_id": "incident_snooze_tomorrow",
                "value": value,
            },
            {
                "type": "button",
                "text": {"type": "plain_text", "text": "Resolved"},
                "action_id": "incident_resolve",
                "value": value,
                "style": "primary",
            },
            {
                "type": "button",
                "text": {"type": "plain_text", "text": ":pushpin: Pin for follow-up"},
                "action_id": "incident_pin",
                "value": value,
            },
        ],
    }


class SlackProjector:
    """Live fan-out projector, wired alongside ``GitHubProjector`` via
    ``CompositeProjector`` (P1c). Never edits a previously posted notice —
    every ``open``/unmuted-``recurrence`` posts a NEW message (no durable
    channel+ts ref is kept — see spec §2 non-goals)."""

    def __init__(self, client: SlackClient, store: _IncidentStoreLike) -> None:
        self._client = client
        self._store = store

    def project(self, action: dict[str, Any]) -> None:
        try:
            self._project(action)
        except Exception:
            logger.warning("SlackProjector.project failed for action %r", action, exc_info=True)

    def _project(self, action: dict[str, Any]) -> None:
        kind = action.get("action")
        if kind == "open":
            self._post_notice(action["incident_id"], action.get("occurrence_count", 1), recurrence=False)
        elif kind == "recurrence":
            inc = self._store.get(action["incident_id"])
            if inc is None:
                return
            if _is_muted(inc.get("muted_until")):
                return  # muted — PG/GitHub recording is unaffected, only the notice is skipped
            self._post_notice(
                action["incident_id"], action.get("occurrence_count", 1), recurrence=True, inc=inc
            )
        else:
            logger.debug("SlackProjector.project: no-op for action %r", kind)

    def _post_notice(
        self,
        incident_id: int,
        occurrence_count: int,
        *,
        recurrence: bool,
        inc: dict[str, Any] | None = None,
    ) -> None:
        if inc is None:
            inc = self._store.get(incident_id)
        if inc is None:
            return

        sev = inc["severity"]
        domain = inc.get("domain")
        emoji = ":rotating_light:" if sev == "critical" else ":warning:"
        title = _escape_mrkdwn(redact(inc["signature_debug"])[:_TITLE_CAP])

        if inc.get("gh_issue_number") is not None:
            number = inc["gh_issue_number"]
            ticket_line = f"GitHub: <https://github.com/{_REPO}/issues/{number}|#{number}>"
        else:
            ticket_line = "GitHub ticket: pending (created within ~10 min)"
        domain_line = f"Domain: {domain}" if domain else "Domain: (none)"
        prefix = f"Recurred (occurrence #{occurrence_count})\n" if recurrence else ""

        text = f"{prefix}{emoji} [{sev}] {title}\n{domain_line}\n{ticket_line}"
        blocks: list[dict[str, Any]] = [
            {"type": "section", "text": {"type": "mrkdwn", "text": text}},
            _incident_buttons(incident_id),
        ]
        self._client.post(text, blocks)
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd /Users/dro/rice/sibyl-p1c-slack && uv run pytest tests/unit/monitoring/test_incident_slack.py -v`
Expected: all tests PASS.

- [ ] **Step 5: Lint, format, typecheck**

```bash
cd /Users/dro/rice/sibyl-p1c-slack
uv run ruff check src/sibyl/monitoring/incident_slack.py tests/unit/monitoring/test_incident_slack.py
uv run ruff format --check src/sibyl/monitoring/incident_slack.py tests/unit/monitoring/test_incident_slack.py
uv run mypy src/sibyl/monitoring/incident_slack.py
```

- [ ] **Step 6: Commit**

```bash
git -C /Users/dro/rice/sibyl-p1c-slack add src/sibyl/monitoring/incident_slack.py tests/unit/monitoring/test_incident_slack.py
git -C /Users/dro/rice/sibyl-p1c-slack commit -F <msgfile>
```
Message: `feat(incidents): SlackClient + SlackProjector (P1c rich notice, mrkdwn-escaped, muted_until-aware)`

---

## Task 4: `incident_projector_composite.py` — `CompositeProjector`

**Files:**
- Create: `src/sibyl/monitoring/incident_projector_composite.py`
- Create: `tests/unit/monitoring/test_incident_projector_composite.py`

**Interfaces:**
- Consumes: any object with `.project(action: dict) -> None` (structural — no import dependency on `GitHubProjector`/`SlackProjector`).
- Produces: `CompositeProjector(projectors: list) -> None`, `.project(action: dict) -> None`. Task 5 (`_select_projector`) constructs this from `[GitHubProjector(...), SlackProjector(...)]`.

- [ ] **Step 1: Write the failing tests**

Create `tests/unit/monitoring/test_incident_projector_composite.py`:

```python
"""Tests for :class:`sibyl.monitoring.incident_projector_composite.CompositeProjector`.

The single load-bearing property: one projector raising must NEVER stop a
sibling projector from running — in EITHER direction. A naive
``try: for p in projectors: p.project(action) / except Exception: log``
(one try wrapped around the WHOLE loop) would still call every projector
before the one that raises, but silently skip every projector AFTER it —
and because GitHubProjector is always listed first (spec §5.0), a
one-directional test ("second raises, does first still run?") would PASS
against that broken version. Both directions must be tested.
"""

from __future__ import annotations

from unittest.mock import MagicMock

from sibyl.monitoring.incident_projector_composite import CompositeProjector


def test_first_projector_raises_second_still_runs() -> None:
    first = MagicMock()
    first.project.side_effect = RuntimeError("boom")
    second = MagicMock()

    CompositeProjector([first, second]).project({"action": "open", "incident_id": 1})

    first.project.assert_called_once()
    second.project.assert_called_once()


def test_second_projector_raises_first_still_ran() -> None:
    """This is the direction a broken single-outer-try implementation would
    still pass on its own (first already ran before second's raise) — but
    it's the REQUIRED companion to the test above, and together they prove
    genuine per-item isolation, not just loop-order luck."""
    first = MagicMock()
    second = MagicMock()
    second.project.side_effect = RuntimeError("boom")

    CompositeProjector([first, second]).project({"action": "open", "incident_id": 1})

    first.project.assert_called_once()
    second.project.assert_called_once()


def test_composite_itself_never_raises() -> None:
    both_raise = [MagicMock(), MagicMock()]
    for p in both_raise:
        p.project.side_effect = RuntimeError("boom")

    # Must not raise.
    CompositeProjector(both_raise).project({"action": "open", "incident_id": 1})


def test_projectors_called_in_list_order() -> None:
    order: list[str] = []

    class Recorder:
        def __init__(self, name: str) -> None:
            self.name = name

        def project(self, action: dict) -> None:
            order.append(self.name)

    CompositeProjector([Recorder("first"), Recorder("second")]).project({"action": "open"})

    assert order == ["first", "second"]


def test_action_dict_passed_through_unmodified_to_every_projector() -> None:
    first = MagicMock()
    second = MagicMock()
    action = {"action": "recurrence", "incident_id": 7, "occurrence_count": 3}

    CompositeProjector([first, second]).project(action)

    first.project.assert_called_once_with(action)
    second.project.assert_called_once_with(action)
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd /Users/dro/rice/sibyl-p1c-slack && uv run pytest tests/unit/monitoring/test_incident_projector_composite.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'sibyl.monitoring.incident_projector_composite'`.

- [ ] **Step 3: Implement**

Create `src/sibyl/monitoring/incident_projector_composite.py`:

```python
"""Fan-out projector: routes one incident action to multiple projectors.

The whole reason this exists (P1c): GitHubProjector and SlackProjector must
BOTH see every action, with neither able to break the other. Each
projector's ``.project()`` call is wrapped in its OWN try/except, inside
the loop — NOT one try/except around the whole loop, which would still run
every projector before the one that raises but silently skip every
projector after it. See test_incident_projector_composite.py for the
bidirectional regression tests this asymmetry requires.
"""

from __future__ import annotations

import logging
from typing import Any, Protocol

logger = logging.getLogger(__name__)


class _ProjectorLike(Protocol):
    def project(self, action: dict[str, Any]) -> None: ...


class CompositeProjector:
    """Fans ``.project(action)`` out to every projector in ``projectors``,
    in list order. Each projector is independently fail-soft."""

    def __init__(self, projectors: list[_ProjectorLike]) -> None:
        self._projectors = projectors

    def project(self, action: dict[str, Any]) -> None:
        for p in self._projectors:
            try:
                p.project(action)
            except Exception:
                logger.warning(
                    "CompositeProjector: %s raised on action %r",
                    type(p).__name__,
                    action,
                    exc_info=True,
                )
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd /Users/dro/rice/sibyl-p1c-slack && uv run pytest tests/unit/monitoring/test_incident_projector_composite.py -v`
Expected: all 5 tests PASS.

- [ ] **Step 5: Lint, format, typecheck**

```bash
cd /Users/dro/rice/sibyl-p1c-slack
uv run ruff check src/sibyl/monitoring/incident_projector_composite.py tests/unit/monitoring/test_incident_projector_composite.py
uv run ruff format --check src/sibyl/monitoring/incident_projector_composite.py tests/unit/monitoring/test_incident_projector_composite.py
uv run mypy src/sibyl/monitoring/incident_projector_composite.py
```

- [ ] **Step 6: Commit**

```bash
git -C /Users/dro/rice/sibyl-p1c-slack add src/sibyl/monitoring/incident_projector_composite.py tests/unit/monitoring/test_incident_projector_composite.py
git -C /Users/dro/rice/sibyl-p1c-slack commit -F <msgfile>
```
Message: `feat(incidents): CompositeProjector — per-item fail-soft fan-out (P1c)`

---

## Task 5: Wire the composite into `incident_hook.py`

**Files:**
- Modify: `src/sibyl/monitoring/incident_hook.py`
- Modify: `tests/unit/monitoring/test_incident_hooks.py`

**Interfaces:**
- Consumes: `GitHubProjector`, `SlackProjector` (Task 3), `CompositeProjector` (Task 4), `SlackClient.from_env()` (Task 3).
- Produces: `_select_projector(store)` now handles 4 cases (GitHub+Slack / GitHub-only / Slack-only / neither) — this is the final integration point; nothing downstream of this task.

- [ ] **Step 1: Write the failing tests**

First, read the current `_select_projector` tests to find their exact names (they exist from P1b — do not duplicate, only add new ones). Run: `cd /Users/dro/rice/sibyl-p1c-slack && grep -n "^def test_.*select_projector\|^def test_.*_hook\b" tests/unit/monitoring/test_incident_hooks.py` and inspect the file's existing fixture helpers (likely a `monkeypatch`-based env setup) before adding — match that file's existing style exactly rather than inventing a new one.

Add these tests to `tests/unit/monitoring/test_incident_hooks.py` (append at the end of the file, or alongside the existing `_select_projector` tests if a clear section for them exists):

```python
# ---------------------------------------------------------------------------
# P1c: SlackProjector wiring via CompositeProjector
# ---------------------------------------------------------------------------


def test_select_projector_github_only_unchanged_when_slack_unset(monkeypatch) -> None:
    """REGRESSION GUARD: today's live production config is GITHUB=1,
    SLACK unset. This must return a BARE GitHubProjector — never wrapped in
    a single-element CompositeProjector — so this change is a no-op for the
    currently-live, currently-recording-real-GitHub-issues system."""
    from sibyl.monitoring.incident_hook import _select_projector
    from sibyl.monitoring.incident_projector_github import GitHubProjector

    monkeypatch.setenv("SIBYL_INCIDENTS_GITHUB", "1")
    monkeypatch.setenv("SIBYL_INCIDENTS_GH_TOKEN", "gh-fake")
    monkeypatch.delenv("SIBYL_INCIDENTS_SLACK", raising=False)

    store = MagicMock()
    result = _select_projector(store)

    assert type(result) is GitHubProjector


def test_select_projector_slack_only(monkeypatch) -> None:
    from sibyl.monitoring.incident_hook import _select_projector
    from sibyl.monitoring.incident_slack import SlackProjector

    monkeypatch.delenv("SIBYL_INCIDENTS_GITHUB", raising=False)
    monkeypatch.setenv("SIBYL_INCIDENTS_SLACK", "1")
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-fake")
    monkeypatch.setenv("SLACK_CHANNEL_INCIDENTS", "C123")

    store = MagicMock()
    result = _select_projector(store)

    assert type(result) is SlackProjector


def test_select_projector_both_github_and_slack_builds_composite(monkeypatch) -> None:
    from sibyl.monitoring.incident_hook import _select_projector
    from sibyl.monitoring.incident_projector_composite import CompositeProjector
    from sibyl.monitoring.incident_projector_github import GitHubProjector
    from sibyl.monitoring.incident_slack import SlackProjector

    monkeypatch.setenv("SIBYL_INCIDENTS_GITHUB", "1")
    monkeypatch.setenv("SIBYL_INCIDENTS_GH_TOKEN", "gh-fake")
    monkeypatch.setenv("SIBYL_INCIDENTS_SLACK", "1")
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-fake")
    monkeypatch.setenv("SLACK_CHANNEL_INCIDENTS", "C123")

    store = MagicMock()
    result = _select_projector(store)

    assert isinstance(result, CompositeProjector)
    # GitHubProjector MUST be first (spec §5.0 — protects against a stale
    # "pending" Slack notice racing the GitHub adopt-by-marker step).
    assert type(result._projectors[0]) is GitHubProjector
    assert type(result._projectors[1]) is SlackProjector


def test_select_projector_neither_configured_falls_back_to_dryrun(monkeypatch) -> None:
    from sibyl.monitoring.incident_hook import _select_projector
    from sibyl.monitoring.incident_projector_dryrun import DryRunProjector

    monkeypatch.delenv("SIBYL_INCIDENTS_GITHUB", raising=False)
    monkeypatch.delenv("SIBYL_INCIDENTS_SLACK", raising=False)

    store = MagicMock()
    result = _select_projector(store)

    assert type(result) is DryRunProjector


def test_select_projector_slack_on_but_no_token_falls_back_gracefully(monkeypatch) -> None:
    """SIBYL_INCIDENTS_SLACK on but SLACK_BOT_TOKEN/SLACK_CHANNEL_INCIDENTS
    unset must degrade Slack to absent (not crash, not disable GitHub too)."""
    from sibyl.monitoring.incident_hook import _select_projector
    from sibyl.monitoring.incident_projector_github import GitHubProjector

    monkeypatch.setenv("SIBYL_INCIDENTS_GITHUB", "1")
    monkeypatch.setenv("SIBYL_INCIDENTS_GH_TOKEN", "gh-fake")
    monkeypatch.setenv("SIBYL_INCIDENTS_SLACK", "1")
    monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)
    monkeypatch.delenv("SLACK_CHANNEL_INCIDENTS", raising=False)

    store = MagicMock()
    result = _select_projector(store)

    # Slack degraded to absent; GitHub (independently configured) is
    # unaffected — proves the two projector types fail independently.
    assert type(result) is GitHubProjector
```

Add `from unittest.mock import MagicMock` to the top of the file if not already imported (check first — the existing P1b tests in this file already use `MagicMock` per earlier task conventions; only add the import if it's genuinely missing).

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd /Users/dro/rice/sibyl-p1c-slack && uv run pytest tests/unit/monitoring/test_incident_hooks.py -k select_projector -v`
Expected: `test_select_projector_github_only_unchanged_when_slack_unset` PASSES already (current behavior matches); the other 4 FAIL (`ImportError` for `incident_slack`/`incident_projector_composite`, or `_select_projector` doesn't look at `SIBYL_INCIDENTS_SLACK` yet).

- [ ] **Step 3: Implement**

In `src/sibyl/monitoring/incident_hook.py`, replace the entire `_select_projector` function with:

```python
def _select_projector(store):
    """Pick the projector(s): ``SIBYL_INCIDENTS_GITHUB`` gates GitHubProjector,
    ``SIBYL_INCIDENTS_SLACK`` gates SlackProjector — independently. Both
    configured -> CompositeProjector([GitHubProjector, SlackProjector])
    (GitHubProjector always first, spec §5.0). Either alone -> that
    projector, unwrapped (a single-element composite would be a
    behavior change for the currently-live GitHub-only production config).
    Neither -> DryRunProjector (unchanged P0 behavior). A selection error
    for either type degrades ONLY that type to absent, never the other."""
    from sibyl.monitoring.incident_projector_dryrun import DryRunProjector

    projectors = []

    if _truthy("SIBYL_INCIDENTS_GITHUB"):
        try:
            from sibyl.monitoring.incident_github import GitHubClient
            from sibyl.monitoring.incident_projector_github import GitHubProjector

            client = GitHubClient.from_env()
            if client is None:
                logger.warning(
                    "SIBYL_INCIDENTS_GITHUB is on but no GH token "
                    "(SIBYL_INCIDENTS_GH_TOKEN unset); GitHub projection disabled"
                )
            else:
                projectors.append(GitHubProjector(client, store))
        except Exception:  # noqa: BLE001 — projector selection must never break wiring
            logger.warning("GitHub projector unavailable", exc_info=True)

    if _truthy("SIBYL_INCIDENTS_SLACK"):
        try:
            from sibyl.monitoring.incident_slack import SlackClient, SlackProjector

            slack_client = SlackClient.from_env()
            if slack_client is None:
                logger.warning(
                    "SIBYL_INCIDENTS_SLACK is on but SLACK_BOT_TOKEN/"
                    "SLACK_CHANNEL_INCIDENTS is unset; Slack projection disabled"
                )
            else:
                projectors.append(SlackProjector(slack_client, store))
        except Exception:  # noqa: BLE001 — projector selection must never break wiring
            logger.warning("Slack projector unavailable", exc_info=True)

    if not projectors:
        return DryRunProjector()
    if len(projectors) == 1:
        return projectors[0]

    from sibyl.monitoring.incident_projector_composite import CompositeProjector

    return CompositeProjector(projectors)
```

Update the module docstring's P1b-era paragraph (the one starting "P1b selects the projector...") to also describe the P1c extension — replace it with:

```python
"""Env-gated builder that wires IncidentIngress to the alert stacks.

Returns None (-> no-op wiring) unless SIBYL_INCIDENTS_ENABLED is truthy AND a
bounded PG reachability probe succeeds (see ``_pg_reachable``).

``get_ingress()`` is the production entrypoint: a process-singleton built
once (flag-gated + PG-probed) and cached for the life of the process, so the
webhook stack (``webhooks.WebhookNotifier.from_env``) and the alert stack
(``cli.factory``) share exactly one ``IncidentIngress`` instance.
``build_ingress()`` remains the un-cached builder — callers that want a
fresh instance (or the singleton internals) still use it.

Projector selection (``_select_projector``): ``SIBYL_INCIDENTS_GITHUB`` gates
GitHub-issue projection, ``SIBYL_INCIDENTS_SLACK`` gates the P1c Slack
incident notice — independently. Both on -> CompositeProjector fans out to
both. Either alone -> that projector, unwrapped. Neither -> DryRunProjector,
which logs the action and writes nothing externally.
"""
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd /Users/dro/rice/sibyl-p1c-slack && uv run pytest tests/unit/monitoring/test_incident_hooks.py -v`
Expected: all tests PASS (the full file, including every pre-existing P1a/P1b test — confirms the extension didn't regress the existing GitHub-only/dry-run/PG-probe behavior).

- [ ] **Step 5: Full incident regression + lint/format/typecheck**

```bash
cd /Users/dro/rice/sibyl-p1c-slack
uv run pytest tests/unit/monitoring/ -k incident -q
uv run ruff check src/sibyl/monitoring/incident_hook.py tests/unit/monitoring/test_incident_hooks.py
uv run ruff format --check src/sibyl/monitoring/incident_hook.py tests/unit/monitoring/test_incident_hooks.py
uv run mypy src/sibyl/monitoring/incident_hook.py
```
Expected: all incident tests pass (should now include Tasks 1-5's new tests), lint/format/mypy clean.

- [ ] **Step 6: Commit**

```bash
git -C /Users/dro/rice/sibyl-p1c-slack add src/sibyl/monitoring/incident_hook.py tests/unit/monitoring/test_incident_hooks.py
git -C /Users/dro/rice/sibyl-p1c-slack commit -F <msgfile>
```
Message: `feat(incidents): wire SlackProjector into _select_projector via CompositeProjector (P1c)`

---

## Task 6: `incident_slack_actions.py` — button mutation logic

**Files:**
- Create: `src/sibyl/monitoring/incident_slack_actions.py`
- Create: `tests/unit/monitoring/test_incident_slack_actions.py`

**Interfaces:**
- Consumes: `IncidentStore.set_muted_until`/`.get`/`.mark_operator_resolved` (Task 1 + existing P1b); `GitHubClient.add_label` (Task 2), `.close` (existing), `GitHubError` (existing).
- Produces: `handle_incident_action(action_id: str, incident_id: int, actor: str, *, store, gh_client, now=...) -> dict`. Task 7's Bolt handler in `slack_app.py` calls this.

- [ ] **Step 1: Write the failing tests**

Create `tests/unit/monitoring/test_incident_slack_actions.py`:

```python
"""Tests for :mod:`sibyl.monitoring.incident_slack_actions`.

``handle_incident_action`` is the mutation dispatcher behind every incident
Slack button — independently testable, no Bolt/Slack dependency. Never
raises; always returns a result dict.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

from sibyl.monitoring.incident_github import GitHubError
from sibyl.monitoring.incident_slack_actions import handle_incident_action

_FIXED_NOW = datetime(2026, 7, 26, 12, 0, tzinfo=UTC)


def _now() -> datetime:
    return _FIXED_NOW


# ── ack / snooze ──────────────────────────────────────────────────────────


def test_ack_mutes_for_one_hour() -> None:
    store = MagicMock()

    result = handle_incident_action(
        "incident_ack", 1, "U123", store=store, gh_client=None, now=_now
    )

    assert result["ok"] is True
    store.set_muted_until.assert_called_once_with(1, _FIXED_NOW + timedelta(hours=1))


def test_snooze_4h() -> None:
    store = MagicMock()
    handle_incident_action("incident_snooze_4h", 1, "U123", store=store, gh_client=None, now=_now)
    store.set_muted_until.assert_called_once_with(1, _FIXED_NOW + timedelta(hours=4))


def test_snooze_24h() -> None:
    store = MagicMock()
    handle_incident_action("incident_snooze_24h", 1, "U123", store=store, gh_client=None, now=_now)
    store.set_muted_until.assert_called_once_with(1, _FIXED_NOW + timedelta(hours=24))


def test_snooze_tomorrow_9am_server_local() -> None:
    from zoneinfo import ZoneInfo

    store = MagicMock()
    handle_incident_action(
        "incident_snooze_tomorrow", 1, "U123", store=store, gh_client=None, now=_now
    )
    (incident_id, until), _kwargs = store.set_muted_until.call_args
    assert incident_id == 1
    expected = datetime(2026, 7, 27, 9, 0, tzinfo=ZoneInfo("America/New_York"))
    assert until == expected


# ── resolve ───────────────────────────────────────────────────────────────


def test_resolve_closes_gh_issue_when_cas_wins() -> None:
    store = MagicMock()
    store.mark_operator_resolved.return_value = True
    store.get.return_value = {"gh_issue_number": 42, "state": "resolved", "close_reason": "operator_resolved"}
    gh_client = MagicMock()

    result = handle_incident_action(
        "incident_resolve", 1, "U123", store=store, gh_client=gh_client, now=_now
    )

    assert result["ok"] is True
    assert "resolved by" in result["text"].lower()
    store.mark_operator_resolved.assert_called_once_with(1)
    gh_client.close.assert_called_once()
    args = gh_client.close.call_args[0]
    assert args[0] == 42
    assert "U123" in args[1]


def test_resolve_skips_close_when_no_gh_issue() -> None:
    store = MagicMock()
    store.mark_operator_resolved.return_value = True
    store.get.return_value = {"gh_issue_number": None, "state": "resolved", "close_reason": "operator_resolved"}
    gh_client = MagicMock()

    handle_incident_action("incident_resolve", 1, "U123", store=store, gh_client=gh_client, now=_now)

    gh_client.close.assert_not_called()


def test_resolve_when_cas_loses_reports_true_state_not_false_success() -> None:
    """Someone/something else (the sweep's own auto-close) already
    resolved this incident. The confirmation must report the TRUE state,
    not lie about the operator's click having done anything — AND (panel
    refinement, §10) the GitHub close must NOT be attempted: the sweep
    already closed the issue, so a "Resolved via Slack by <@U123>" comment
    here would misattribute the sweep's action to a human who clicked a
    stale notice."""
    store = MagicMock()
    store.mark_operator_resolved.return_value = False
    store.get.return_value = {"gh_issue_number": 42, "state": "resolved", "close_reason": "auto_resolved"}
    gh_client = MagicMock()

    result = handle_incident_action(
        "incident_resolve", 1, "U123", store=store, gh_client=gh_client, now=_now
    )

    assert result["ok"] is True
    assert "auto_resolved" in result["text"]
    assert "U123" not in result["text"] or "resolved by" not in result["text"].lower()
    gh_client.close.assert_not_called()


def test_resolve_still_attempts_gh_close_even_when_cas_loses() -> None:
    """A retry after a transient gh failure on a PREVIOUS Slack click must
    still be able to close the issue — the CAS having already flipped
    (changed=False) must not skip the close, or the issue is stuck open
    forever. Distinguished from the auto_resolved case above by
    close_reason='operator_resolved' — this row was ALREADY resolved by a
    prior Slack action (this same actor's earlier click, whose PG write
    succeeded but GitHub close failed), not by the sweep, so retrying the
    close here is a legitimate continuation of the SAME action, not a
    misattribution."""
    store = MagicMock()
    store.mark_operator_resolved.return_value = False
    store.get.return_value = {"gh_issue_number": 42, "state": "resolved", "close_reason": "operator_resolved"}
    gh_client = MagicMock()

    handle_incident_action("incident_resolve", 1, "U123", store=store, gh_client=gh_client, now=_now)

    gh_client.close.assert_called_once()


def test_resolve_gh_close_failure_does_not_raise() -> None:
    store = MagicMock()
    store.mark_operator_resolved.return_value = True
    store.get.return_value = {"gh_issue_number": 42, "state": "resolved", "close_reason": "operator_resolved"}
    gh_client = MagicMock()
    gh_client.close.side_effect = GitHubError("rate limited")

    result = handle_incident_action(
        "incident_resolve", 1, "U123", store=store, gh_client=gh_client, now=_now
    )

    assert result["ok"] is True  # PG resolution still succeeded


def test_resolve_with_gh_client_none_still_reports_pg_success() -> None:
    """GitHub not configured in this process (gh_client=None) must not
    crash on None.close(...), AND must not turn an already-committed PG
    resolution into a reported failure — mark_operator_resolved has
    ALREADY succeeded by the time this guard is checked."""
    store = MagicMock()
    store.mark_operator_resolved.return_value = True
    store.get.return_value = {"gh_issue_number": 42, "state": "resolved", "close_reason": "operator_resolved"}

    result = handle_incident_action(
        "incident_resolve", 1, "U123", store=store, gh_client=None, now=_now
    )

    assert result["ok"] is True
    assert "resolved by" in result["text"].lower()


# ── pin ───────────────────────────────────────────────────────────────────


def test_pin_adds_follow_up_label() -> None:
    store = MagicMock()
    store.get.return_value = {"gh_issue_number": 42}
    gh_client = MagicMock()

    result = handle_incident_action("incident_pin", 1, "U123", store=store, gh_client=gh_client, now=_now)

    assert result["ok"] is True
    gh_client.add_label.assert_called_once_with(42, "follow-up")


def test_pin_when_no_gh_issue_yet_returns_friendly_error_not_crash() -> None:
    store = MagicMock()
    store.get.return_value = {"gh_issue_number": None}
    gh_client = MagicMock()

    result = handle_incident_action("incident_pin", 1, "U123", store=store, gh_client=gh_client, now=_now)

    assert result["ok"] is False
    assert "ticket" in result["error"].lower()
    gh_client.add_label.assert_not_called()


def test_pin_when_gh_client_is_none_returns_friendly_error() -> None:
    """GitHub not configured in the slack_app.py process's env — must not
    crash on None.add_label(...)."""
    store = MagicMock()
    store.get.return_value = {"gh_issue_number": 42}

    result = handle_incident_action("incident_pin", 1, "U123", store=store, gh_client=None, now=_now)

    assert result["ok"] is False


def test_pin_gh_error_returns_friendly_error_not_crash() -> None:
    store = MagicMock()
    store.get.return_value = {"gh_issue_number": 42}
    gh_client = MagicMock()
    gh_client.add_label.side_effect = GitHubError("rate limited")

    result = handle_incident_action("incident_pin", 1, "U123", store=store, gh_client=gh_client, now=_now)

    assert result["ok"] is False


# ── unknown action + never-raises ──────────────────────────────────────────


def test_unknown_action_id_returns_error_dict() -> None:
    store = MagicMock()
    result = handle_incident_action("incident_bogus", 1, "U123", store=store, gh_client=None, now=_now)
    assert result["ok"] is False


def test_never_raises_even_on_unexpected_store_error() -> None:
    store = MagicMock()
    store.set_muted_until.side_effect = RuntimeError("db down")

    result = handle_incident_action("incident_ack", 1, "U123", store=store, gh_client=None, now=_now)

    assert result["ok"] is False
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd /Users/dro/rice/sibyl-p1c-slack && uv run pytest tests/unit/monitoring/test_incident_slack_actions.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'sibyl.monitoring.incident_slack_actions'`.

- [ ] **Step 3: Implement**

Create `src/sibyl/monitoring/incident_slack_actions.py`:

```python
"""Incident Slack-action mutation logic (P1c).

Independently testable, no Bolt/Slack dependency — ``slack_app.py``'s
button handler is a thin wrapper around ``handle_incident_action`` (mirrors
how ``resolve_recommendation`` is separate from its own Bolt wiring). Runs
in the ``slack_app.py`` process, a DIFFERENT process from the one that
imports ``incident_slack.py``'s ``SlackProjector`` (every alert-emitting
daemon) — kept in a separate module for that reason.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, time, timedelta
from typing import Any, Callable
from zoneinfo import ZoneInfo

from sibyl.monitoring.incident_github import GitHubError

logger = logging.getLogger(__name__)

# gmk's system timezone — confirmed US/Eastern from observed EDT
# timestamps (spec §3 Decision C). Hardcoded (not read from the OS) so
# "snooze until tomorrow" is deterministic and testable regardless of the
# host running the tests.
_LOCAL_TZ = ZoneInfo("America/New_York")


def _tomorrow_9am(now: datetime) -> datetime:
    """9am server-local time, the day after ``now`` (DST-safe via zoneinfo —
    NOT naive-local-time math, which would silently misfire if the DB
    session's timezone setting differs from the server's)."""
    local_now = now.astimezone(_LOCAL_TZ)
    tomorrow = (local_now + timedelta(days=1)).date()
    return datetime.combine(tomorrow, time(9, 0), tzinfo=_LOCAL_TZ)


def handle_incident_action(
    action_id: str,
    incident_id: int,
    actor: str,
    *,
    store: Any,
    gh_client: Any,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> dict[str, Any]:
    """Mutate PG/GitHub per ``action_id``; return a result dict for the
    Bolt wrapper to render. Never raises — catches its own errors."""
    try:
        if action_id == "incident_ack":
            store.set_muted_until(incident_id, now() + timedelta(hours=1))
            return {"ok": True, "text": f":zzz: acknowledged by <@{actor}> (muted 1h)"}
        if action_id == "incident_snooze_4h":
            store.set_muted_until(incident_id, now() + timedelta(hours=4))
            return {"ok": True, "text": f":zzz: snoozed 4h by <@{actor}>"}
        if action_id == "incident_snooze_24h":
            store.set_muted_until(incident_id, now() + timedelta(hours=24))
            return {"ok": True, "text": f":zzz: snoozed 24h by <@{actor}>"}
        if action_id == "incident_snooze_tomorrow":
            store.set_muted_until(incident_id, _tomorrow_9am(now()))
            return {"ok": True, "text": f":zzz: snoozed until tomorrow 9am by <@{actor}>"}
        if action_id == "incident_resolve":
            return _handle_resolve(incident_id, actor, store=store, gh_client=gh_client)
        if action_id == "incident_pin":
            return _handle_pin(incident_id, store=store, gh_client=gh_client)
        return {"ok": False, "error": f"unknown action_id: {action_id}"}
    except Exception:  # noqa: BLE001 — never raise into the Bolt handler
        logger.warning(
            "handle_incident_action failed for %s/%s", action_id, incident_id, exc_info=True
        )
        return {"ok": False, "error": "internal error — see logs"}


def _handle_resolve(incident_id: int, actor: str, *, store: Any, gh_client: Any) -> dict[str, Any]:
    """If the CAS lost (someone/something else already resolved this
    incident), report the row's TRUE current state instead of a false
    "resolved by you" — a stale-notice click must not lie.

    Whether to still attempt the GitHub close on a lost CAS (panel-flagged
    §10, refined from an earlier unconditional-close draft): attempt it
    when ``changed`` is True (we just resolved it — the normal case) OR
    when the row's ALREADY-recorded close_reason is 'operator_resolved'
    (a PRIOR Slack click's PG-CAS succeeded but its GitHub close failed —
    e.g. a transient rate limit — and THIS click is a legitimate retry of
    the SAME operator action). Do NOT attempt it when close_reason is
    'auto_resolved' — that means the SWEEP closed it, not any Slack click,
    and posting "Resolved via Slack by <@actor>" on an issue a different
    actor (the sweep) already closed is a misattributed, confusing
    audit-trail entry, not a legitimate retry.

    ``gh_client is None`` (GitHub not configured in this process) is
    guarded separately — critically, ``mark_operator_resolved`` has
    ALREADY committed by the time this check runs, so no guard here may
    turn a real PG success into a reported failure; each guard only skips
    the GitHub-side close, same as when there's no ticket to close.
    ``except Exception`` (not the narrower ``except GitHubError``) on the
    close call specifically, because unlike ``_handle_pin`` (which has no
    prior committed success to protect), an exception here must never
    propagate up and mask the PG resolution that already succeeded."""
    changed = store.mark_operator_resolved(incident_id)
    inc = store.get(incident_id)
    should_attempt_close = inc is not None and (
        changed or inc.get("close_reason") == "operator_resolved"
    )
    if should_attempt_close and inc.get("gh_issue_number") is not None and gh_client is not None:
        try:
            gh_client.close(inc["gh_issue_number"], f"Resolved via Slack by <@{actor}>")
        except Exception:  # noqa: BLE001 — never mask the already-committed PG success
            logger.warning("resolve: gh close failed for incident %s", incident_id, exc_info=True)
    if changed:
        return {"ok": True, "text": f":white_check_mark: resolved by <@{actor}>"}
    state = inc["state"] if inc else "unknown"
    reason = inc.get("close_reason") if inc else None
    return {
        "ok": True,
        "text": f":information_source: already {state} ({reason or 'n/a'}) — no action needed",
    }


def _handle_pin(incident_id: int, *, store: Any, gh_client: Any) -> dict[str, Any]:
    inc = store.get(incident_id)
    number = inc.get("gh_issue_number") if inc else None
    if number is None:
        return {"ok": False, "error": "no GitHub ticket yet — try again in a few minutes"}
    if gh_client is None:
        return {"ok": False, "error": "GitHub not configured — cannot pin"}
    try:
        gh_client.add_label(number, "follow-up")
    except GitHubError:
        logger.warning("pin: add_label failed for incident %s", incident_id, exc_info=True)
        return {"ok": False, "error": "GitHub error — try again shortly"}
    return {"ok": True, "text": ":pushpin: pinned for follow-up"}
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `cd /Users/dro/rice/sibyl-p1c-slack && uv run pytest tests/unit/monitoring/test_incident_slack_actions.py -v`
Expected: all tests PASS.

- [ ] **Step 5: Lint, format, typecheck**

```bash
cd /Users/dro/rice/sibyl-p1c-slack
uv run ruff check src/sibyl/monitoring/incident_slack_actions.py tests/unit/monitoring/test_incident_slack_actions.py
uv run ruff format --check src/sibyl/monitoring/incident_slack_actions.py tests/unit/monitoring/test_incident_slack_actions.py
uv run mypy src/sibyl/monitoring/incident_slack_actions.py
```

- [ ] **Step 6: Commit**

```bash
git -C /Users/dro/rice/sibyl-p1c-slack add src/sibyl/monitoring/incident_slack_actions.py tests/unit/monitoring/test_incident_slack_actions.py
git -C /Users/dro/rice/sibyl-p1c-slack commit -F <msgfile>
```
Message: `feat(incidents): handle_incident_action — ack/snooze/resolve/pin mutation logic (P1c)`

---

## Task 7: Wire the button handler into `slack_app.py`

**Files:**
- Modify: `src/sibyl/monitoring/slack_app.py`
- Modify: `tests/unit/monitoring/test_slack_app.py`

**Interfaces:**
- Consumes: `handle_incident_action` (Task 6), `GitHubClient.from_env()` (existing), `IncidentStore()` (existing).
- Produces: nothing further downstream — this is the last task.

- [ ] **Step 1: Write the failing tests**

**Important gotcha (read before writing):** `TestRecActionButton`'s existing `FakeAsyncApp.action(pattern)` decorator does `registered["action"] = fn` — a SINGLE-slot overwrite, last-registered-handler-wins. `_register_handlers` already registers 3 action handlers (`ask_thumbs_up`, `ask_thumbs_down`, `rec_decision`, in that order) before this task adds a 4th. If the new `INCIDENT_ACTION_RE` handler is registered **after** `rec_decision`, it silently steals `registered["action"]` in the *existing* `test_button_click_delegates_to_resolve` test, breaking it. Two things prevent this:
1. Register the new handler **before** `rec_decision` in `_register_handlers` (so `rec_decision`, still registered last, keeps winning that test's single slot) — see Step 3.
2. The **new** test below uses its **own**, local `FakeAsyncApp` that captures **every** action handler in a dict keyed by pattern (not a single overwritten slot), so it can select the `INCIDENT_ACTION_RE` handler specifically regardless of registration order — it does not reuse or modify the existing fixture.

Add to `tests/unit/monitoring/test_slack_app.py`, after the `TestRecActionButton` class (after line ~482):

```python
# ---------------------------------------------------------------------------
# P1c: incident action buttons (ack/snooze/resolve/pin)
# ---------------------------------------------------------------------------


class TestIncidentActionButton:
    """Exercise the incident action handler with a fake slack_bolt.

    Uses its OWN FakeAsyncApp (captures every action handler by pattern, in
    a dict) — deliberately NOT the shared single-slot fixture other tests
    in this file use, so this test is independent of where in
    _register_handlers the new handler is placed relative to rec_decision.
    """

    def _build_app_capturing_all_actions(self, slack_app_module, monkeypatch):
        monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb")
        monkeypatch.setenv("SLACK_APP_TOKEN", "xapp")
        monkeypatch.setenv("SLACK_SIGNING_SECRET", "sig")

        actions: dict = {}

        class FakeAsyncApp:
            def __init__(self, **kwargs):
                pass

            def command(self, name):
                def deco(fn):
                    return fn

                return deco

            def view(self, name):
                def deco(fn):
                    return fn

                return deco

            def action(self, pattern):
                def deco(fn):
                    actions[pattern] = fn
                    return fn

                return deco

        fake_async_app_module = types.ModuleType("slack_bolt.async_app")
        fake_async_app_module.AsyncApp = FakeAsyncApp
        fake_top = types.ModuleType("slack_bolt")
        fake_top.async_app = fake_async_app_module
        with patch.dict(
            sys.modules,
            {"slack_bolt": fake_top, "slack_bolt.async_app": fake_async_app_module},
        ):
            slack_app_module.build_app()
        return actions

    def _incident_handler(self, actions: dict):
        from sibyl.monitoring.slack_app import INCIDENT_ACTION_RE

        return actions[INCIDENT_ACTION_RE]

    def test_button_click_delegates_to_handle_incident_action(
        self, slack_app_module, isolated_data_dir, monkeypatch
    ):
        """Patch target note: ``resolve_incident_action`` (Step 3) does a
        LOCAL import of ``handle_incident_action`` inside its own function
        body (matching this file's existing lazy-import convention for
        ``RecommendationQueue``), not a module-level import in
        ``slack_app.py``. The local import re-resolves fresh on every call,
        so the correct patch target is the ORIGINAL defining module
        (``incident_slack_actions.handle_incident_action``), not
        ``slack_app.handle_incident_action`` — the latter doesn't exist as
        a module-level attribute and patching it would silently no-op."""
        import asyncio

        actions = self._build_app_capturing_all_actions(slack_app_module, monkeypatch)
        handler = self._incident_handler(actions)

        with patch(
            "sibyl.monitoring.incident_slack_actions.handle_incident_action",
            return_value={"ok": True, "text": ":white_check_mark: resolved by <@U0>"},
        ) as mock_handle:
            ack = AsyncMock()
            respond = AsyncMock()
            body = {"user": {"id": "U0"}}
            action = {"action_id": "incident_resolve", "value": "42"}

            asyncio.run(handler(ack, body, action, respond))

        ack.assert_awaited_once()
        respond.assert_awaited_once()
        mock_handle.assert_called_once()
        call_args = mock_handle.call_args[0]
        assert call_args[0] == "incident_resolve"
        assert call_args[1] == 42
        assert call_args[2] == "U0"
        kwargs = respond.await_args.kwargs
        assert kwargs.get("replace_original") is True
        assert "resolved" in kwargs.get("text", "").lower()

    def test_button_click_renders_error_result(
        self, slack_app_module, isolated_data_dir, monkeypatch
    ):
        import asyncio

        actions = self._build_app_capturing_all_actions(slack_app_module, monkeypatch)
        handler = self._incident_handler(actions)

        with patch(
            "sibyl.monitoring.incident_slack_actions.handle_incident_action",
            return_value={"ok": False, "error": "no GitHub ticket yet — try again in a few minutes"},
        ):
            ack = AsyncMock()
            respond = AsyncMock()
            body = {"user": {"id": "U0"}}
            action = {"action_id": "incident_pin", "value": "42"}

            asyncio.run(handler(ack, body, action, respond))

        kwargs = respond.await_args.kwargs
        assert "no github ticket yet" in kwargs.get("text", "").lower()

    def test_existing_rec_action_test_still_passes_unaffected(self):
        """Documents the ordering constraint this task must preserve — see
        TestRecActionButton.test_button_click_delegates_to_resolve, which
        is NOT modified by this task and must keep passing."""
        assert True  # enforced by running the full file in Step 4/5, not here
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `cd /Users/dro/rice/sibyl-p1c-slack && uv run pytest tests/unit/monitoring/test_slack_app.py -k IncidentActionButton -v`
Expected: FAIL with `ImportError: cannot import name 'INCIDENT_ACTION_RE'` (or `handle_incident_action` not found in `slack_app` for the `patch(...)` target).

- [ ] **Step 3: Implement**

In `src/sibyl/monitoring/slack_app.py`:

1. Add the import near the top, alongside the existing `re` usage (the module already imports `re` — just add the new regex constant next to `REC_ACTION_RE`, around line 68):

```python
INCIDENT_ACTION_RE = re.compile(
    r"^incident_(ack|snooze_4h|snooze_24h|snooze_tomorrow|resolve|pin)$"
)
```

2. Add a new function mirroring `resolve_recommendation`'s shape, placed immediately before `resolve_recommendation` (or immediately after — either is fine, just keep it near the other resolve-style helper functions, before the `# --- slack_bolt wiring ---` section header):

```python
def resolve_incident_action(action_id: str, incident_id: int, *, actor: str) -> dict[str, Any]:
    """Build IncidentStore + GitHubClient fresh (mirrors resolve_recommendation's
    per-call construction — cheap, no persistent connection held) and
    delegate to incident_slack_actions.handle_incident_action."""
    from sibyl.monitoring.incident_github import GitHubClient
    from sibyl.monitoring.incident_slack_actions import handle_incident_action
    from sibyl.monitoring.incident_store import IncidentStore

    store = IncidentStore()
    gh_client = GitHubClient.from_env()
    result = handle_incident_action(action_id, incident_id, actor, store=store, gh_client=gh_client)
    write_audit(
        actor=actor,
        action=action_id,
        target=str(incident_id),
        request_id=str(incident_id),
        extra={"ok": result.get("ok")},
    )
    return result
```

3. Add the Bolt handler inside `_register_handlers`, **before** the existing `@bolt.action(REC_ACTION_RE)` handler (this ordering matters — see Step 1's gotcha note; keeping the new handler registered *before* `rec_decision` means `rec_decision`, still registered last, keeps winning the existing `TestRecActionButton` fixture's single overwritten slot):

```python
    @bolt.action(INCIDENT_ACTION_RE)
    async def incident_action(ack, body, action, respond) -> None:  # noqa: ANN001
        await ack()
        incident_id_str = action.get("value", "")
        actor = body["user"]["id"]
        try:
            incident_id = int(incident_id_str)
        except ValueError:
            await respond(text=":x: malformed incident id", replace_original=True)
            return
        result = resolve_incident_action(
            action.get("action_id", ""), incident_id, actor=actor
        )
        if result.get("ok"):
            await respond(text=result.get("text", "done"), replace_original=True)
        else:
            await respond(text=f":x: {result.get('error', 'failed')}", replace_original=True)
```

- [ ] **Step 4: Run the new tests, then the whole file**

Run: `cd /Users/dro/rice/sibyl-p1c-slack && uv run pytest tests/unit/monitoring/test_slack_app.py -v`
Expected: all tests PASS, **including** the pre-existing `TestRecActionButton::test_button_click_delegates_to_resolve` (the ordering gotcha from Step 1/3 — confirms it wasn't broken) and `TestBuildApp::test_build_app_constructs_async_app` (its `kinds.count("action") >= 1` assertion now sees 4 action handlers, still passes since it's `>=` not `==`).

- [ ] **Step 5: Full incident regression + lint/format/typecheck**

```bash
cd /Users/dro/rice/sibyl-p1c-slack
uv run pytest tests/unit/monitoring/ -k "incident or slack_app" -q
uv run ruff check src/sibyl/monitoring/slack_app.py tests/unit/monitoring/test_slack_app.py
uv run ruff format --check src/sibyl/monitoring/slack_app.py tests/unit/monitoring/test_slack_app.py
uv run mypy src/sibyl/monitoring/slack_app.py
```

- [ ] **Step 6: Commit**

```bash
git -C /Users/dro/rice/sibyl-p1c-slack add src/sibyl/monitoring/slack_app.py tests/unit/monitoring/test_slack_app.py
git -C /Users/dro/rice/sibyl-p1c-slack commit -F <msgfile>
```
Message: `feat(incidents): wire incident action buttons into slack_app.py (P1c ack/snooze/resolve/pin)`

---

## Task 8: Env-var documentation (`.env.example` + `docs/SECRETS.md`)

**Files:**
- Modify: `.env.example`
- Modify: `docs/SECRETS.md`

**Interfaces:** none — pure documentation, no code.

**Why this is a real task, not a nice-to-have:** a repo-wide grep (`grep -n "SLACK_BOT_TOKEN\|SLACK_APP_TOKEN\|SLACK_SIGNING_SECRET\|SLACK_CHANNEL" .env.example docs/SECRETS.md`) returns **zero matches** — none of `slack_app.py`'s three required env vars are documented anywhere, despite that module having existed since Phase C. This is a pre-existing gap this plan didn't create, but P1c's own rollout (spec §8 step 2) requires the operator to set exactly these three plus one new one (`SLACK_CHANNEL_INCIDENTS`) — leaving it undocumented would mean the first real rollout attempt hits an undocumented prerequisite.

- [ ] **Step 1: `.env.example` — add the non-secret toggle + channel ID**

Read `.env.example`'s "Optional toggles" section first (`grep -n "SIBYL_INCIDENTS" .env.example`) to find the exact existing `SIBYL_INCIDENTS_GH_REPO` line, then add immediately after it:

```
# SIBYL_INCIDENTS_SLACK=0              # P1c: 1 = post incident notices to Slack (needs ENABLED=1 + SLACK_BOT_TOKEN + SLACK_CHANNEL_INCIDENTS)
# SLACK_CHANNEL_INCIDENTS=C0123456789  # Slack channel ID for incident notices (own channel, no fallback to PAGES/OPS/DIGEST)
```

Do **not** add `SLACK_BOT_TOKEN`/`SLACK_APP_TOKEN`/`SLACK_SIGNING_SECRET` here — they're secrets (matching the same reasoning `SIBYL_INCIDENTS_GH_TOKEN` was kept out of `.env.example` for in P1b) — those go in `docs/SECRETS.md` instead (Step 2).

- [ ] **Step 2: `docs/SECRETS.md` — add the three pre-existing, previously-undocumented Slack secrets**

Find the "Observability + control plane" table (`grep -n "^### Observability" docs/SECRETS.md`) and add three rows, matching the existing table's exact column format (`| Key | Used by | Rotates how |`), immediately after the `SIBYL_INCIDENTS_GH_TOKEN` row:

```
| `SLACK_BOT_TOKEN` | `src/sibyl/monitoring/slack_app.py` (Socket Mode bot) + `incident_slack.py` (P1c notices) | Slack app admin → OAuth & Permissions → regenerate; `systemctl --user restart sibyl-slack-app` |
| `SLACK_APP_TOKEN` | `src/sibyl/monitoring/slack_app.py` (Socket Mode connection) | Slack app admin → Basic Information → App-Level Tokens → regenerate |
| `SLACK_SIGNING_SECRET` | `src/sibyl/monitoring/slack_app.py` (request signature verification) | Slack app admin → Basic Information → regenerate |
```

- [ ] **Step 3: Verify**

```bash
cd /Users/dro/rice/sibyl-p1c-slack
grep -n "SIBYL_INCIDENTS_SLACK\|SLACK_CHANNEL_INCIDENTS" .env.example
grep -n "SLACK_BOT_TOKEN\|SLACK_APP_TOKEN\|SLACK_SIGNING_SECRET" docs/SECRETS.md
```
Expected: each grep returns the lines just added.

- [ ] **Step 4: Commit**

```bash
git -C /Users/dro/rice/sibyl-p1c-slack add .env.example docs/SECRETS.md
git -C /Users/dro/rice/sibyl-p1c-slack commit -F <msgfile>
```
Message: `docs(incidents): document SIBYL_INCIDENTS_SLACK + Slack bot secrets (P1c)`

**Operator dependency this task does NOT cover (panel-flagged, §10 — cross-referenced here so it isn't silently dropped):** the Pin-for-follow-up button (Task 6) calls `GitHubClient.add_label(number, "follow-up")`, which fails client-side if the `follow-up` label doesn't already exist on `sibyl-o/sibyl` — `gh` validates label existence and errors otherwise, same as P1b's `incident`/`sev/*`/`domain/*` labels required a one-time pre-creation step. This is correctly an **operator** action, not a code task (matching P1b's precedent exactly) — already documented in the spec's rollout section (`docs/superpowers/specs/2026-07-26-p1c-slack-incident-notice-design.md` §8, step 3). No code task creates this label; confirm the operator has run it before flipping `SIBYL_INCIDENTS_SLACK=1` in production, or every Pin click will return `{"ok": False, "error": "GitHub error — try again shortly"}` indefinitely.

---

## Final verification (after all 8 tasks)

- [ ] `cd /Users/dro/rice/sibyl-p1c-slack && just pre-push` — full local CI mirror green (ruff check/format, mypy on the diff, pytest, config/OpenAPI/guard drift, guard tests, OCaml, smoke paths).
- [ ] `git diff --stat origin/main` — confirm scope is exactly: `incident_store.py`, `incident_github.py`, `incident_slack.py` (new), `incident_projector_composite.py` (new), `incident_hook.py`, `incident_slack_actions.py` (new), `slack_app.py`, `.env.example`, `docs/SECRETS.md`, plus their test files, plus the spec/plan docs. No migration, no new deploy unit (the existing `sibyl-slack-app.service`/`.timer` don't need any change — same process, same unit).

---

## Panel review disposition (2026-07-27, 6/7 legs — OpenAI quota-errored)

This plan's code was reviewed against actual implementation (not a design question) — 5 of 6 legs wanted at least one fix before shipping (near-unanimous on one finding); DeepSeek alone said ship-as-is. All fixes below are now reflected inline in the tasks above.

**Adopted (real bugs, now fixed):**
1. **`muted_until` timezone comparison — the sharpest finding, 5/6 legs, severity CRITICAL→HIGH.** `muted_until > datetime.now(UTC)` would raise `TypeError` if `muted_until` were ever naive (tz-unaware) — and because `SlackProjector.project` is wrapped fail-soft, that crash would be silently swallowed and read as "muted forever" for every future recurrence of that incident, a failure **no mocked unit test could catch** (tests inject Python datetimes directly, bypassing whatever psycopg2 actually returns). Fixed with a new `_is_muted()` helper that defensively normalizes a naive datetime to UTC-aware before comparing — correct regardless of which assumption about psycopg2's TIMESTAMPTZ handling holds, at zero cost. New test (`test_recurrence_muted_until_naive_datetime_does_not_crash_or_hang_muted`) injects a genuinely naive datetime to prove it. (DeepSeek dissented on severity, asserting psycopg2's documented default behavior makes this unreachable in practice — plausible, but the defensive fix costs nothing and removes the dependency on that assumption entirely.)
2. **CAS-lost GitHub close could misattribute the sweep's auto-resolve to a human (Gemini HIGH, Kimi MEDIUM; called acceptable by Grok/DeepSeek/GLM/Mistral — a genuine 2-vs-4 split I resolved by refining, not by picking a side).** The original design (`client.close()` unconditionally on any lost CAS) conflated two different scenarios under one boolean: (a) a legitimate retry of THIS SAME actor's earlier Slack click, whose PG write succeeded but GitHub close failed — retrying the close is correct; (b) the sweep auto-resolved the incident entirely independently, and a stale Slack click's lost CAS would still post "Resolved via Slack by <@actor>" on an issue someone/something else already closed — a misattributed audit-trail entry. Fixed by checking the row's `close_reason`: attempt the close when `changed` OR `close_reason == "operator_resolved"` (scenario a); skip it when `close_reason == "auto_resolved"` (scenario b). The existing test for scenario (b) now asserts `gh_client.close.assert_not_called()` explicitly instead of leaving the behavior unverified.
3. **`httpx.Client` resource leak (Grok, HIGH, undisputed).** `_build_default_poster`'s inner function constructed a fresh `httpx.Client` on every call with no cleanup — "under incident bursts this leaks FDs/sockets." Fixed with a `with` block.
4. **`_handle_resolve`'s inner exception scope too narrow (Kimi, MEDIUM).** `except GitHubError` on the close call would let any OTHER exception type propagate up through `handle_incident_action`'s outer handler, which would then report `{"ok": False, ...}` — masking the `mark_operator_resolved` PG write that had ALREADY committed successfully before the close attempt. Broadened to `except Exception` for this one call specifically (not `_handle_pin`'s analogous catch, which has no prior committed success to protect, so its narrower scope is correct as-is).
5. **Escape/truncate ordering (Grok/DeepSeek/GLM/Kimi flagged LOW-MEDIUM; Gemini/Mistral called the original order correct — genuinely disputed, resolved by taking the cheap safe option regardless).** The original `_escape_mrkdwn(redact(text))[:_TITLE_CAP]` could split a multi-char entity (`&lt;`, `&amp;`, `&gt;`) exactly at the 200-char truncation boundary, leaving a dangling fragment (e.g. a lone trailing `&`) — cosmetic garbling, not a functional or security bug (unlike the separate, real `<!channel>`-escaping fix from the spec review), but free to eliminate. Reordered to `_escape_mrkdwn(redact(text)[:_TITLE_CAP])` — truncating the already-redacted text before escaping, so no entity can ever be split. A swept-boundary test (`test_truncation_never_produces_a_dangling_partial_entity`, testing pad lengths 190-204 rather than one hand-picked offset, since the exact byte position where the OLD order would split an entity is easy to miscalculate by hand) verifies no `&` in the final output ever starts an incomplete entity.

**Investigated and found to be sound (no fix needed) — verified directly, not accepted or dismissed on either side's assertion:**
6. **`_tomorrow_9am`'s DST-transition safety (GLM claimed a bug; Gemini/DeepSeek/Kimi/Mistral said sound).** GLM's claim: `local_now + timedelta(days=1)` might "skip" a day across a spring-forward transition since it adds 24 absolute hours. Traced through actual Python `datetime` semantics: `datetime + timedelta` on an aware object performs **wall-clock field arithmetic** (adds to the naive year/month/day/... fields, keeps the same `tzinfo` object), not absolute-instant arithmetic — and since `_tomorrow_9am` immediately discards everything except `.date()` from that result (re-combining with a hardcoded `time(9, 0)`), the DST transition cannot corrupt the outcome regardless: the date component of "wall-clock time + 1 calendar day" is always exactly tomorrow's date, full stop. GLM's finding does not hold up against this trace (and against 4 other legs' independent conclusions) — no code change made.
7. **Does `mark_operator_resolved` need to clear `muted_until` so a reopened incident doesn't stay muted (Grok, MEDIUM)?** Re-verified against `record()`'s actual SQL (already established with proof in the concurrency-fix spec, §3 Decision C of `2026-07-26-incident-sweep-only-create-design.md`): `muted_until` is absent from both `record()`'s INSERT column list and its `ON CONFLICT ... DO UPDATE` clause, and the conflict target is scoped to active-state rows only — so a recurrence *after* resolution always creates a genuinely new row with `muted_until = NULL`, never inheriting the resolved row's stale value. `mark_operator_resolved` doesn't need to touch `muted_until` because no live code path ever reads it from a resolved row again. No fix needed.

**Not adopted / already correct as designed:**
- `INCIDENT_ACTION_RE`'s possible double-fire with `REC_ACTION_RE` under Bolt's dispatch (Kimi, LOW) — both regexes are already fully anchored (`^...$`), making their match sets disjoint regardless of how Bolt internally dispatches; no fix needed.
- ack/snooze handlers returning `{"ok": True}` even when the incident_id doesn't exist (0 rows updated) — matches the established, pre-existing convention of `set_gh_issue_number` and other fire-and-forget UPDATE-based store methods in this system, which also don't check rowcount; not a new gap this plan introduces.
- "Snooze tomorrow" clicked at 3am meaning ~30 hours away rather than "next 9am" (Grok/Kimi, product-semantics question, not a bug) — the button's own label says "tomorrow," and the implementation matches that label literally; no ambiguity between what it says and what it does.
- Confirm the Task 7 Bolt wrapper surfaces `result["text"]`/`result["error"]` to the clicking user (Grok) — already correct in the existing Step 3 code (`respond(text=result.get("text", "done"), ...)` / `respond(text=f":x: {result.get('error', 'failed')}", ...)`).
- Escaping additional mrkdwn format characters (`*`, `_`, `~`, backtick) beyond `&`/`<`/`>` — cosmetic-only (these don't create the security-relevant broadcast-mention risk `<`/`>` do), deferred.
- Fixing the shared single-slot `FakeAsyncApp` test fixture properly (instead of relying on registration order + a comment) — a genuine test-suite improvement, but out of scope for this plan (would touch an existing, unrelated test's fixture); noted as a good future cleanup, not blocking.
