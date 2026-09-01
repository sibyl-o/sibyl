"""Task 7: verdict_shepherd.draft_memo — the bare-runtime wrapper.

Composes Task 5's context pack (`shepherd_pack.assemble`) and Task 6's
prompt/lint (`shepherd_memo.build_prompt`/`lint_memo`) with the ONE
sanctioned drafting runtime, `sibyl.claude_cli.ClaudeCliClient(bare=True,
cwd=<fresh tmpdir>)` (global constraints: exact symbol, never
`ClaudeCLIClient`, never `claude_print_invoker.call_llm`).

Two test families, per the task-7 brief:

* **Injected-fake (`invoke=<callable>`)** — the seam that keeps this suite
  free of real CLI calls (the determinism boundary: an LLM call is
  inherently nondeterministic, so tests must never invoke the real
  binary). The fake stands in for `ClaudeCliClient.messages.create(...)`
  and must mirror its REAL response shape — every fake response here is
  built from the actual `sibyl.claude_cli._CliResponse`/`_CliTextBlock`
  dataclasses, not an invented shape, so a wrapper that read the wrong
  attribute name would fail here exactly as it would in production.
* **No-injection isolation (`invoke=None`)** — exercises the REAL
  production path: `ClaudeCliClient.__init__` is monkeypatched to a
  recorder that captures constructor kwargs and snapshots
  `SIBYL_CLAUDE_CLI_TIMEOUT` at construction time, then DELEGATES to the
  real `__init__` — so `.messages.create()`, `_invoke`, and
  `_parse_response` (including the bare-mode turn-guarantee raise) all
  still run as real, unmodified production code. Only the OS-level
  boundary (`subprocess.Popen`) is faked, mirroring this repo's existing
  `test_claude_cli.py` convention.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from sibyl.claude_cli import ClaudeCliClient, _CliResponse, _CliTextBlock
from sibyl.monitoring.shepherd_memo import (
    DECISION_FENCE,
    MemoLintError,
    build_prompt,
    lint_memo,
    verdict_identity_from_pack,
    verdict_outcome_from_pack,
)
from sibyl.monitoring.shepherd_pack import Pack
from sibyl.monitoring.shepherd_pack import assemble as pack_assemble
from sibyl.monitoring.verdict_ledger import Verdict
from sibyl.monitoring.verdict_shepherd import draft_memo

_REPO_ROOT = Path(__file__).resolve().parents[3]

_IDENTITY = (
    "rsi_run4_a7",
    "-",
    "derivation_report",
    "3963bfcc03f94e51ba68f8c21d452bce1e72041eb12d23a4d06c6afb46a3d89a",
)


# ---------------------------------------------------------------------------
# Fixtures: a REAL Pack (via shepherd_pack.assemble against the real repo
# docs — the same pattern test_shepherd_memo.py's TestRealPackIntegration
# uses) and memo bodies built from its OWN build_prompt() decision block.
# ---------------------------------------------------------------------------


def _v(**kw: object) -> Verdict:
    base: dict[str, object] = dict(
        source="data/research/rsi_run4_a7/derivation_report.json",
        run=_IDENTITY[0],
        attempt=_IDENTITY[1],
        kind=_IDENTITY[2],
        outcome="TERMINAL",
        actionable=True,
        headline="derivation TERMINAL — terminal_non_powerable",
        content_sha256=_IDENTITY[3],
        provenance={"base_seed": 20260828},
    )
    base.update(kw)
    return Verdict(**base)  # type: ignore[arg-type]


def _real_pack(**verdict_kw: object) -> Pack:
    return pack_assemble("RSI-A7", _v(**verdict_kw), [], [], root=_REPO_ROOT)


def _decision_block_from_prompt(prompt: str) -> str:
    """The identity-filled/operator-blank fenced block `build_prompt`
    instructs the drafting model to reproduce verbatim — extracted from
    the prompt itself so fixture memos always carry THIS pack's real
    identity, never a hand-typed guess."""
    start = prompt.index(DECISION_FENCE)
    close = prompt.index("\n```", start + len(DECISION_FENCE))
    return prompt[start : close + len("\n```")]


def _option_block(option_id: str, title: str) -> str:
    return (
        f"## Option ({option_id}): {title}\n"
        "\n"
        "```diff\n"
        "- old\n"
        "+ new\n"
        "```\n"
        "\n"
        "**§9 status:** forward-only; appended after filing, never in-place.\n"
        "\n"
    )


def _memo_body(pack: Pack, *, options: str, model: str) -> str:
    prompt = build_prompt(pack)
    block = _decision_block_from_prompt(prompt)
    return (
        "## Fired Criterion\n"
        "\n"
        "The registered stop criterion, quoted verbatim.\n"
        "**Measured:** 0.05\n"
        "**Registered bar:** 0.03\n"
        "\n"
        "## Failure Analysis\n"
        "\n"
        "What the numbers exclude and leave open.\n"
        "\n"
        f"{options}"
        "## Consequences\n"
        "\n"
        "| power | bias budget | precedent | cost |\n"
        "|---|---|---|---|\n"
        "| low | none | none | low |\n"
        "\n"
        "## Recommendation\n"
        "\n"
        "No binding recommendation; operator decides.\n"
        "\n"
        f"**Drafted-by:** {model}\n"
        "\n"
        f"{block}\n"
    )


def _valid_memo(pack: Pack, *, model: str = "claude-sonnet-5") -> str:
    """Lints clean: two Option sections, all required sections/lines."""
    options = _option_block("option-1", "Do nothing further") + _option_block(
        "option-2", "File a forward-only amendment"
    )
    return _memo_body(pack, options=options, model=model)


def _broken_memo(pack: Pack, *, model: str = "claude-sonnet-5") -> str:
    """Deliberately fails lint: only ONE '## Option' heading (2-4 required)
    — the single, pinned violation `TestInjectedInvokeRetry`/
    `TestInjectedInvokeRaiseAfterRetry` key off."""
    options = _option_block("option-1", "Do nothing further")
    return _memo_body(pack, options=options, model=model)


_EXPECTED_OPTION_COUNT_VIOLATION = "memo must have 2-4 '## Option' headings, found 1"


class TestFixtureSanity:
    """The fixtures above are hand-built strings, not `shepherd_memo`
    internals — guard that they actually mean what the test classes below
    assume before trusting any assertion built on top of them."""

    def test_valid_memo_lints_clean(self) -> None:
        pack = _real_pack()
        assert (
            lint_memo(
                _valid_memo(pack),
                verdict_outcome=verdict_outcome_from_pack(pack),
                expected_identity=verdict_identity_from_pack(pack),
            )
            == []
        )

    def test_broken_memo_has_exactly_the_expected_violation(self) -> None:
        pack = _real_pack()
        violations = lint_memo(
            _broken_memo(pack),
            verdict_outcome=verdict_outcome_from_pack(pack),
            expected_identity=verdict_identity_from_pack(pack),
        )
        assert violations == [_EXPECTED_OPTION_COUNT_VIOLATION]


# ---------------------------------------------------------------------------
# Injected-fake seam: happy / retry / raise
# ---------------------------------------------------------------------------


class TestInjectedInvokeHappyPath:
    def test_clean_first_draft_returns_immediately_no_retry(self) -> None:
        pack = _real_pack()
        memo = _valid_memo(pack, model="claude-fake-model-x")
        prompts: list[str] = []

        def fake_invoke(prompt: str) -> _CliResponse:
            prompts.append(prompt)
            return _CliResponse(content=[_CliTextBlock(text=memo)], model="claude-fake-model-x")

        text, model_id = draft_memo(pack, invoke=fake_invoke)

        assert text == memo
        assert model_id == "claude-fake-model-x"
        assert len(prompts) == 1
        assert prompts[0] == build_prompt(pack)


class TestInjectedInvokeRetry:
    def test_lint_failure_retries_once_with_violations_appended(self) -> None:
        pack = _real_pack()
        broken = _broken_memo(pack)
        clean = _valid_memo(pack)
        prompts: list[str] = []
        replies = iter(
            [
                _CliResponse(content=[_CliTextBlock(text=broken)], model="m1"),
                _CliResponse(content=[_CliTextBlock(text=clean)], model="m2"),
            ]
        )

        def fake_invoke(prompt: str) -> _CliResponse:
            prompts.append(prompt)
            return next(replies)

        text, model_id = draft_memo(pack, invoke=fake_invoke)

        assert text == clean
        assert model_id == "m2"
        assert len(prompts) == 2
        # retry prompt is built ON TOP of the original prompt ...
        assert prompts[1].startswith(prompts[0])
        # ... and carries the exact, pinned violation text from the first pass.
        assert _EXPECTED_OPTION_COUNT_VIOLATION in prompts[1]


class TestInjectedInvokeRaiseAfterRetry:
    def test_both_attempts_fail_lint_raises_memo_lint_error_with_second_pass_violations(
        self,
    ) -> None:
        pack = _real_pack()
        broken = _broken_memo(pack)
        prompts: list[str] = []

        def fake_invoke(prompt: str) -> _CliResponse:
            prompts.append(prompt)
            return _CliResponse(content=[_CliTextBlock(text=broken)], model="m")

        outcome = verdict_outcome_from_pack(pack)
        expected_second_pass = lint_memo(
            broken,
            verdict_outcome=outcome,
            expected_identity=verdict_identity_from_pack(pack),
        )

        with pytest.raises(MemoLintError) as excinfo:
            draft_memo(pack, invoke=fake_invoke)

        assert excinfo.value.violations == expected_second_pass
        assert expected_second_pass == [_EXPECTED_OPTION_COUNT_VIOLATION]
        assert len(prompts) == 2  # exactly one retry, never more


class TestInjectedInvokeRuntimeErrorRaises:
    """M1: no Ollama fallback — a runtime failure RAISES, and is never
    treated as a lint-retriable condition."""

    def test_runtime_error_on_first_call_propagates_without_retry(self) -> None:
        pack = _real_pack()
        calls: list[str] = []

        def fake_invoke(prompt: str) -> _CliResponse:
            calls.append(prompt)
            raise RuntimeError("claude CLI hard error: boom")

        with pytest.raises(RuntimeError, match="boom"):
            draft_memo(pack, invoke=fake_invoke)

        assert len(calls) == 1

    def test_runtime_error_on_retry_call_propagates(self) -> None:
        pack = _real_pack()
        broken = _broken_memo(pack)
        calls: list[str] = []

        def fake_invoke(prompt: str) -> _CliResponse:
            calls.append(prompt)
            if len(calls) == 1:
                return _CliResponse(content=[_CliTextBlock(text=broken)], model="m")
            raise RuntimeError("boom on retry")

        with pytest.raises(RuntimeError, match="boom on retry"):
            draft_memo(pack, invoke=fake_invoke)

        assert len(calls) == 2


class TestInvokeConsumesRealResponseShape:
    """Directly pins the "fake models the real API" lesson: `draft_memo`
    must read `.content[0].text` and `.model` — the actual
    `_CliResponse`/`_CliTextBlock` attribute names (see `claude_cli.py`'s
    own module-docstring usage example: ``resp.content[0].text`` /
    ``resp.usage.input_tokens``) — never an invented shortcut."""

    def test_real_dataclasses_lack_any_invented_shortcut_attributes(self) -> None:
        response = _CliResponse(content=[_CliTextBlock(text="x")], model="m")
        assert not hasattr(response, "text")
        assert not hasattr(response, "model_id")
        assert not hasattr(response.content[0], "content")

    def test_wrapper_consumes_content_zero_text_and_model(self) -> None:
        pack = _real_pack()
        memo = _valid_memo(pack)
        response = _CliResponse(content=[_CliTextBlock(text=memo)], model="claude-sonnet-5")

        text, model_id = draft_memo(pack, invoke=lambda _prompt: response)

        assert text == memo
        assert model_id == "claude-sonnet-5"


# ---------------------------------------------------------------------------
# No-injection isolation: the invoke=None production path, real
# ClaudeCliClient.__init__ / _invoke / _parse_response, faked only at the
# subprocess.Popen boundary (this repo's established test_claude_cli.py
# convention) so the bare-mode turn guarantee is REAL, not reimplemented.
# ---------------------------------------------------------------------------


class _FakePopen:
    """Stand-in for ``subprocess.Popen`` — mirrors `test_claude_cli.py`'s
    `_FakePopen` exactly (``_invoke`` drives it via ``communicate()``, not
    ``subprocess.run``)."""

    def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = "") -> None:
        self._returncode = returncode
        self._stdout = stdout
        self._stderr = stderr
        self.returncode: int | None = None
        self.pid = 4242

    def communicate(self, input=None, timeout=None):  # noqa: A002 - match stdlib kwarg name
        self.returncode = self._returncode
        return self._stdout, self._stderr


def _envelope(text: str, *, num_turns: object = 1, stop_reason: str = "end_turn") -> str:
    """A real Claude Code CLI JSON envelope. `num_turns=None` omits the key
    entirely — the documented residual (a MISSING num_turns does not raise)."""
    payload: dict[str, object] = {
        "type": "result",
        "result": text,
        "usage": {"input_tokens": 10, "output_tokens": 10},
        "stop_reason": stop_reason,
    }
    if num_turns is not None:
        payload["num_turns"] = num_turns
    return json.dumps(payload)


def _patch_client_init(monkeypatch: pytest.MonkeyPatch) -> tuple[list[dict], list[object]]:
    """The brief's exact seam: wrap `ClaudeCliClient.__init__` to record
    constructor kwargs and snapshot `SIBYL_CLAUDE_CLI_TIMEOUT` at
    construction time, then DELEGATE to the real `__init__` so every
    downstream method is genuine production code."""
    calls: list[dict] = []
    env_snapshots: list[object] = []
    original_init = ClaudeCliClient.__init__

    def recorder(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        calls.append(dict(kwargs))
        env_snapshots.append(os.environ.get("SIBYL_CLAUDE_CLI_TIMEOUT"))
        original_init(self, *args, **kwargs)

    monkeypatch.setattr(ClaudeCliClient, "__init__", recorder)
    return calls, env_snapshots


def _patch_popen_returning(
    monkeypatch: pytest.MonkeyPatch, stdout: str
) -> tuple[list[dict], list[dict | None]]:
    """Fake the OS-level boundary only — `_run_once`/`_invoke`/
    `_parse_response` all still run for real above it. Snapshots each
    call's `cwd` state (exists/empty/basename) AT CALL TIME, since
    `draft_memo`'s own `finally` removes the tmpdir before the caller can
    inspect it afterwards."""
    popen_calls: list[dict] = []
    cwd_snapshots: list[dict | None] = []

    def fake_popen(cmd, **kwargs):  # type: ignore[no-untyped-def]
        popen_calls.append(kwargs)
        cwd = kwargs.get("cwd")
        if cwd is None:
            cwd_snapshots.append(None)
        else:
            p = Path(cwd)
            cwd_snapshots.append(
                {
                    "exists": p.is_dir(),
                    "empty": p.is_dir() and not any(p.iterdir()),
                    "basename": p.name,
                }
            )
        return _FakePopen(stdout=stdout)

    monkeypatch.setattr("subprocess.Popen", fake_popen)
    return popen_calls, cwd_snapshots


class TestNoInjectionIsolation:
    def test_constructs_bare_client_extends_timeout_uses_fresh_empty_non_repo_tmpdir(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("SIBYL_CLAUDE_CLI_TIMEOUT", raising=False)
        pack = _real_pack()
        memo = _valid_memo(pack)
        calls, env_snapshots = _patch_client_init(monkeypatch)
        popen_calls, cwd_snapshots = _patch_popen_returning(monkeypatch, _envelope(memo))

        text, model_id = draft_memo(pack)

        assert text == memo
        assert isinstance(model_id, str) and model_id
        # constructor kwargs, recorded before the real __init__ ran
        assert len(calls) == 1
        assert calls[0]["bare"] is True
        cwd = calls[0]["cwd"]
        assert cwd is not None
        assert env_snapshots == ["600"]  # set BEFORE construction, per the brief
        # a fresh, empty, non-repo directory — snapshotted at Popen call time
        assert len(popen_calls) == 1
        snap = cwd_snapshots[0]
        assert snap is not None
        assert snap["exists"] is True
        assert snap["empty"] is True
        assert snap["basename"].startswith("shepherd-")
        resolved = Path(cwd).resolve()
        assert resolved != _REPO_ROOT
        assert _REPO_ROOT not in resolved.parents
        # tmpdir removed in `finally` on the SUCCESS path
        assert not Path(cwd).exists()
        # env restored to "absent" (its pre-call state)
        assert "SIBYL_CLAUDE_CLI_TIMEOUT" not in os.environ

    def test_pre_existing_timeout_env_var_is_restored_not_clobbered(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SIBYL_CLAUDE_CLI_TIMEOUT", "42")
        pack = _real_pack()
        memo = _valid_memo(pack)
        _patch_client_init(monkeypatch)
        _patch_popen_returning(monkeypatch, _envelope(memo))

        draft_memo(pack)

        assert os.environ["SIBYL_CLAUDE_CLI_TIMEOUT"] == "42"

    def test_turn_guarantee_pin_num_turns_2_raises_runtime_error_and_still_cleans_up(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Pins `ClaudeCliClient._parse_response`'s OWN bare-mode check
        (claude_cli.py is frozen — this test proves the assumption
        `draft_memo` relies on, it does not reimplement it): a JSON
        envelope reporting ``num_turns=2`` under `bare=True` raises
        `RuntimeError`, and the tmpdir/env cleanup still runs on this
        FAILURE path."""
        monkeypatch.delenv("SIBYL_CLAUDE_CLI_TIMEOUT", raising=False)
        pack = _real_pack()
        calls, env_snapshots = _patch_client_init(monkeypatch)
        _patch_popen_returning(monkeypatch, _envelope("some drafted text", num_turns=2))

        with pytest.raises(RuntimeError, match=r"num_turns=2"):
            draft_memo(pack)

        assert calls[0]["bare"] is True
        assert env_snapshots == ["600"]
        cwd = calls[0]["cwd"]
        assert not Path(cwd).exists()  # tmpdir removed on the FAILURE path too
        assert "SIBYL_CLAUDE_CLI_TIMEOUT" not in os.environ

    def test_missing_num_turns_key_does_not_raise_documented_residual(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The flip side of the pin above, explicitly recorded per the
        brief: a MISSING ``num_turns`` key (as opposed to one present and
        `!= 1`) does NOT trip the bare-mode guarantee. This is a residual
        this task inherits, not one it closes — `claude_cli.py` is
        frozen."""
        pack = _real_pack()
        memo = _valid_memo(pack)
        _patch_client_init(monkeypatch)
        _patch_popen_returning(monkeypatch, _envelope(memo, num_turns=None))

        text, model_id = draft_memo(pack)

        assert text == memo
        assert isinstance(model_id, str) and model_id

    def test_mkdtemp_failure_does_not_leak_env_var_into_parent(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Ruling 12, fix round 1: before this fix, both the "600" env-var
        SET and ``tempfile.mkdtemp()`` ran BEFORE the ``try`` block, so a
        ``mkdtemp`` failure (e.g. a full ``/tmp`` — a real gmk precedent)
        skipped the ``finally`` restore entirely and the override leaked
        permanently into the parent process. Both now run INSIDE the
        ``try``."""
        monkeypatch.delenv("SIBYL_CLAUDE_CLI_TIMEOUT", raising=False)
        pack = _real_pack()
        calls, _ = _patch_client_init(monkeypatch)

        def boom(*args: object, **kwargs: object) -> str:
            raise OSError("[Errno 28] No space left on device: '/tmp'")

        monkeypatch.setattr("tempfile.mkdtemp", boom)

        with pytest.raises(OSError, match="No space left"):
            draft_memo(pack)

        assert "SIBYL_CLAUDE_CLI_TIMEOUT" not in os.environ
        assert calls == []  # ClaudeCliClient never reached construction

    def test_mkdtemp_failure_restores_pre_existing_env_var(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Same failure mode with a PRE-EXISTING env var value — confirms
        RESTORATION, not merely absence, survives a `mkdtemp` failure."""
        monkeypatch.setenv("SIBYL_CLAUDE_CLI_TIMEOUT", "42")
        pack = _real_pack()

        def boom(*args: object, **kwargs: object) -> str:
            raise OSError("boom")

        monkeypatch.setattr("tempfile.mkdtemp", boom)

        with pytest.raises(OSError, match="boom"):
            draft_memo(pack)

        assert os.environ["SIBYL_CLAUDE_CLI_TIMEOUT"] == "42"
