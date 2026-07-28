"""Thin, testable wrapper over the ``gh`` CLI for the incident GitHub projection.

``GitHubClient`` is the sole seam between the incident system and GitHub —
later projector/reconcile code calls it, nothing calls it yet (P1b Task 3).
``comment``/``close``/``reopen``/``add_label`` are retried with backoff on transient errors
(rate limit / abuse / 429 / 502 / 503); ``close``/``reopen`` are additionally
idempotent against an already-closed/already-open state — including an
"already" result observed only after a mid-retry re-run — so a retried
projection never raises on its own prior success. ``create_issue`` is
deliberately SINGLE-ATTEMPT, never retried: create is non-idempotent, so a
transient failure whose create actually succeeded server-side would otherwise
retry into a second, duplicate issue. Crash-idempotency for create is
restored by the projector's adopt-by-marker on the next reconcile pass, not
by retrying here. Reads (``list_open_incident_issues``/``issue_state``) never
retry and never raise — callers fail-soft to their existing behavior.
"""

from __future__ import annotations

import json
import logging
import os
import random
import re
import subprocess
import time
from collections.abc import Callable
from typing import Any

logger = logging.getLogger(__name__)

# A gh runner returns (returncode, stdout, stderr). Mirrors the shape used by
# sibyl.dispatch.pr_merge_consumer.GhRunner.
GhRunner = Callable[[list[str]], "tuple[int, str, str]"]

_DEFAULT_REPO = "sibyl-o/sibyl"

_ISSUE_NUM_RE = re.compile(r"/issues/(\d+)")
_RETRYABLE_RE = re.compile(r"(?i)rate limit|secondary|abuse|\b429\b|502|503")
_ALREADY_RE = re.compile(r"(?i)already")


class GitHubError(RuntimeError):
    """Raised when a gh-CLI mutation fails non-retryably or exhausts retries."""


class GitHubClient:
    """Wraps ``gh issue ...`` with retry/backoff + idempotent close/reopen."""

    def __init__(
        self,
        repo: str,
        token: str,
        *,
        runner: GhRunner | None = None,
        max_retries: int = 2,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.repo = repo
        self._token = token
        self._max_retries = max_retries
        self._sleep = sleep
        self._runner = runner if runner is not None else self._build_default_runner(token)

    @staticmethod
    def _build_default_runner(token: str) -> GhRunner:
        """Default gh runner: shells out with GH_TOKEN/GH_PROMPT_DISABLED in
        the env. ``--repo`` is NOT added here — every client method builds it
        into the argv itself (via ``_argv``) so injected fake runners in
        tests see the exact same argv the default runner would receive."""

        def run(args: list[str]) -> tuple[int, str, str]:
            env = {**os.environ, "GH_TOKEN": token, "GH_PROMPT_DISABLED": "1"}
            proc = subprocess.run(
                ["gh", *args],
                capture_output=True,
                text=True,
                timeout=120,
                env=env,
                check=False,
            )
            return proc.returncode, proc.stdout or "", proc.stderr or ""

        return run

    def _argv(self, args: list[str]) -> list[str]:
        """Every gh invocation targets this client's repo explicitly."""
        return [*args, "--repo", self.repo]

    @classmethod
    def from_env(cls) -> GitHubClient | None:
        """Build a client from ``SIBYL_INCIDENTS_GH_REPO``/``_GH_TOKEN``.

        Returns ``None`` when the token is unset/empty — callers fail-soft
        to dry-run rather than shelling out with no auth.
        """
        token = os.environ.get("SIBYL_INCIDENTS_GH_TOKEN", "")
        if not token:
            return None
        repo = os.environ.get("SIBYL_INCIDENTS_GH_REPO") or _DEFAULT_REPO
        return cls(repo, token)

    # ── mutations (retried) ─────────────────────────────────────────────

    def create_issue(self, title: str, body: str, labels: list[str]) -> int:
        """Single attempt — no retry. Create is non-idempotent: a retried
        transient failure whose create succeeded server-side would mint a
        SECOND issue. Crash-idempotency is restored by ensure_issue's
        adopt-by-marker on the next reconcile pass."""
        args = ["issue", "create", "--title", title, "--body", body]
        for label in labels:
            args += ["--label", label]
        rc, out, err = self._runner(self._argv(args))
        if rc != 0:
            raise GitHubError(f"gh issue create failed rc={rc}: {err}")
        match = _ISSUE_NUM_RE.search(out)
        if not match:
            raise GitHubError(f"could not parse issue number from gh output: {out!r}")
        return int(match.group(1))

    def comment(self, number: int, body: str) -> None:
        self._run_with_retry(self._argv(["issue", "comment", str(number), "--body", body]))

    def add_label(self, number: int, label: str) -> None:
        """``gh issue edit <n> --add-label <label>``. Retried via the same
        ``_run_with_retry`` path as ``comment`` — adding a label GitHub
        already applied returns ``rc=0`` (verified against the real repo,
        genuinely idempotent server-side), so no ``_ALREADY_RE``-style
        check is needed here, unlike ``close``/``reopen``."""
        self._run_with_retry(self._argv(["issue", "edit", str(number), "--add-label", label]))

    def close(self, number: int, comment: str) -> None:
        self._run_idempotent_or_retry(
            self._argv(["issue", "close", str(number), "--comment", comment])
        )

    def reopen(self, number: int, comment: str) -> None:
        self._run_idempotent_or_retry(
            self._argv(["issue", "reopen", str(number), "--comment", comment])
        )

    # ── reads (never retry, never raise) ────────────────────────────────

    def list_open_incident_issues(self) -> list[dict[str, Any]]:
        args = self._argv(
            [
                "issue",
                "list",
                "--state",
                "open",
                "--label",
                "incident",
                "--json",
                "number,title,body",
                # gh issue list defaults to 30 — >30 open incident issues would
                # silently truncate the adopt-scan and cause duplicate creates.
                "--limit",
                "200",
            ]
        )
        try:
            rc, out, err = self._runner(args)
        except Exception:  # noqa: BLE001 — read path is fail-soft by contract
            logger.warning("list_open_incident_issues: runner raised", exc_info=True)
            return []
        if rc != 0:
            logger.warning("list_open_incident_issues failed rc=%s stderr=%s", rc, err)
            return []
        try:
            parsed = json.loads(out)
        except (json.JSONDecodeError, TypeError):
            logger.warning("list_open_incident_issues: unparseable json: %r", out)
            return []
        if not isinstance(parsed, list):
            return []
        return parsed

    def issue_state(self, number: int) -> str | None:
        args = self._argv(["issue", "view", str(number), "--json", "state"])
        try:
            rc, out, err = self._runner(args)
        except Exception:  # noqa: BLE001 — read path is fail-soft by contract
            logger.warning("issue_state: runner raised", exc_info=True)
            return None
        if rc != 0:
            logger.warning("issue_state(%s) failed rc=%s stderr=%s", number, rc, err)
            return None
        try:
            parsed = json.loads(out)
            state = parsed.get("state")
        except (json.JSONDecodeError, TypeError, AttributeError):
            logger.warning("issue_state(%s): unparseable json: %r", number, out)
            return None
        return state if isinstance(state, str) else None

    # ── retry/backoff + idempotency plumbing ────────────────────────────

    def _run_idempotent_or_retry(self, args: list[str]) -> None:
        """Run a close/reopen mutation: an 'already' stderr short-circuits to
        success BEFORE retry classification — idempotency wins even if the
        stderr also happens to look retryable."""
        rc, _out, err = self._runner(args)
        if rc == 0:
            return
        if _ALREADY_RE.search(err):
            logger.info("gh %s: treating as already-idempotent (stderr=%r)", args[:2], err)
            return
        self._retry_after_first_failure(args, rc, err)

    def _run_with_retry(self, args: list[str]) -> tuple[int, str, str]:
        rc, out, err = self._runner(args)
        if rc == 0:
            return rc, out, err
        return self._retry_after_first_failure(args, rc, err)

    def _retry_after_first_failure(
        self, args: list[str], rc: int, err: str
    ) -> tuple[int, str, str]:
        attempt = 0
        while attempt < self._max_retries:
            if not _RETRYABLE_RE.search(err):
                raise GitHubError(f"gh {' '.join(args[:2])} failed rc={rc}: {err}")
            delay = min(30, 2**attempt) + random.uniform(0, 0.5)
            self._sleep(delay)
            attempt += 1
            rc, out, err = self._runner(args)
            # Re-check idempotency on EVERY re-run, not just the first attempt:
            # a 502-on-actual-success followed by a retry that comes back
            # "already closed" must not raise — else run_close_sweep/reconcile
            # would mislabel the incident.
            if rc == 0 or _ALREADY_RE.search(err):
                return rc, out, err
        raise GitHubError(f"gh {' '.join(args[:2])} failed rc={rc} after retries: {err}")
