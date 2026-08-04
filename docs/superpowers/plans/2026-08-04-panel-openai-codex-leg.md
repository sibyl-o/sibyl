# Panel OpenAI Leg → Codex CLI Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** The expert-panel MCP server's OpenAI leg runs via `codex exec` on the ChatGPT subscription (`gpt-5.6-sol`) with zero remaining code paths that can bill the OpenAI API.

**Architecture:** `_openai_respond` in `tools/mcp-expert-panel/server.py` becomes an async subprocess wrapper around `codex exec` (read-only sandbox, empty scratch dir, `--ephemeral`, prompt via stdin, answer via `-o` last-message file). The provider registry's env-var slot for `openai` becomes `None` (availability = `codex` on PATH), `OPENAI_API_KEY` disappears from the server entirely, and `panel_status()` reports the leg as subscription-backed. Spec: `docs/superpowers/specs/2026-08-04-panel-openai-codex-leg-design.md`.

**Tech Stack:** Python 3.13, `asyncio.create_subprocess_exec`, FastMCP (`mcp.server.fastmcp`), pytest via the tool's own uv project.

## Global Constraints

- **Never-raises contract:** every leg returns `str`; failures render as `"[ERROR] ..."` strings (matches every other leg in `server.py`).
- **No `OPENAI_API_KEY` in server.py:** after Task 3, the literal string `OPENAI_API_KEY` must not appear anywhere in `server.py` (pinned by a test).
- **Model literals:** `OPENAI_DEFAULT = OPENAI_CODE_DEFAULT = "gpt-5.6-sol"`.
- **Timeout:** reuse the existing `STREAM_TOTAL_TIMEOUT` (1800.0 s) module constant — no new timeout knobs.
- **Test command (self-contained venv; repo venv does not carry `mcp`):**
  `uv run --directory /Users/dro/rice/sibyl-panel-codex/tools/mcp-expert-panel --with pytest python -m pytest test_server.py -q`
- **Worktree:** all file paths and git commands target `/Users/dro/rice/sibyl-panel-codex` (`git -C /Users/dro/rice/sibyl-panel-codex ...`). Never touch the primary checkout.
- **Commit style:** simple one-line messages. NEVER add Co-Authored-By or AI attribution.
- **Line length ≤ 100** (matches existing `server.py` style; repo ruff enforces).

---

### Task 1: Pure codex helpers

**Files:**
- Modify: `tools/mcp-expert-panel/server.py` (add helpers after `_delta_text`, ~line 238; extend imports)
- Test: `tools/mcp-expert-panel/test_server.py` (append section)

**Interfaces:**
- Consumes: nothing new (stdlib only).
- Produces (used by Task 2):
  - `_codex_effort(effort: str | None) -> str`
  - `_codex_prompt(system: str, prompt: str) -> str`
  - `_codex_argv(codex_bin: str, model: str, effort: str, scratch_dir: str, out_file: str) -> list[str]`
  - `_stderr_tail(stderr: bytes, limit: int = 300) -> str`

- [ ] **Step 1: Write the failing tests** — append to `test_server.py`:

```python
# ---------------------------------------------------------------------------
# Codex CLI leg (OpenAI via subscription) — pure helpers
# ---------------------------------------------------------------------------


def test_codex_effort_passes_through_supported_tiers():
    assert server._codex_effort("max") == "max"
    assert server._codex_effort("xhigh") == "xhigh"
    assert server._codex_effort("high") == "high"
    assert server._codex_effort("medium") == "medium"


def test_codex_effort_clamps_low_off_and_unknown_to_medium():
    # sol-tier models reject low efforts — mirror the old _openai_effort pro-clamp.
    for effort in ("low", "minimal", "off", "", None, "weird"):
        assert server._codex_effort(effort) == "medium"


def test_codex_prompt_without_system_is_prompt_unchanged():
    assert server._codex_prompt("", "just the question") == "just the question"


def test_codex_prompt_prepends_system_preamble():
    out = server._codex_prompt("be terse", "the question")
    assert out == "<system>\nbe terse\n</system>\n\nthe question"


def test_codex_argv_shape():
    argv = server._codex_argv("/opt/homebrew/bin/codex", "gpt-5.6-sol", "max", "/tmp/s", "/tmp/o")
    assert argv == [
        "/opt/homebrew/bin/codex",
        "exec",
        "-m",
        "gpt-5.6-sol",
        "-s",
        "read-only",
        "--ephemeral",
        "--skip-git-repo-check",
        "-C",
        "/tmp/s",
        "-c",
        "model_reasoning_effort=max",
        "--color",
        "never",
        "-o",
        "/tmp/o",
        "-",
    ]


def test_stderr_tail_bounds_and_decodes():
    assert server._stderr_tail(b"boom") == "boom"
    assert server._stderr_tail(b"x" * 1000) == "x" * 300
    assert server._stderr_tail(b"") == "(no stderr)"
    assert server._stderr_tail(b"\xff\xfeok") .endswith("ok")  # undecodable bytes replaced
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run --directory /Users/dro/rice/sibyl-panel-codex/tools/mcp-expert-panel --with pytest python -m pytest test_server.py -q -k codex_or_stderr --no-header` — actually use `-k "codex or stderr"`.
Expected: FAIL / ERROR with `AttributeError: module 'server' has no attribute '_codex_effort'`.

- [ ] **Step 3: Implement the helpers** — in `server.py`, extend the stdlib import block (`import shutil`, `import signal`, `import tempfile` alongside the existing `asyncio/hashlib/json/os/pathlib`), then add after `_delta_text` (before the "Provider clients" banner):

```python
# ---------------------------------------------------------------------------
# Codex CLI leg (OpenAI via ChatGPT subscription) — pure helpers
# ---------------------------------------------------------------------------

# Panel semantic effort -> codex `model_reasoning_effort`. sol-tier models reject
# low efforts (same reason _openai_effort clamped -pro models), so low/off/unknown
# clamp to medium rather than 400 the leg.
_CODEX_EFFORT = {"max": "max", "xhigh": "xhigh", "high": "high", "medium": "medium"}


def _codex_effort(effort: str | None) -> str:
    return _CODEX_EFFORT.get(effort or "", "medium")


def _codex_prompt(system: str, prompt: str) -> str:
    """codex exec has no system-prompt channel — prepend as a delimited preamble."""
    if not system:
        return prompt
    return f"<system>\n{system}\n</system>\n\n{prompt}"


def _codex_argv(codex_bin: str, model: str, effort: str, scratch_dir: str, out_file: str) -> list[str]:
    """Build the codex exec argv: pure model call, leg parity with the API legs.

    read-only sandbox + empty scratch cwd (-C) + --ephemeral = codex sees exactly the
    inline payload — no repo access, no persisted session. Final "-" = prompt on stdin
    (review payloads exceed ARG_MAX). -o = final answer file (no stdout/JSONL parsing).
    """
    return [
        codex_bin,
        "exec",
        "-m",
        model,
        "-s",
        "read-only",
        "--ephemeral",
        "--skip-git-repo-check",
        "-C",
        scratch_dir,
        "-c",
        f"model_reasoning_effort={_codex_effort(effort)}",
        "--color",
        "never",
        "-o",
        out_file,
        "-",
    ]


def _stderr_tail(stderr: bytes, limit: int = 300) -> str:
    text = stderr.decode("utf-8", errors="replace").strip()
    return text[-limit:] if text else "(no stderr)"
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run --directory /Users/dro/rice/sibyl-panel-codex/tools/mcp-expert-panel --with pytest python -m pytest test_server.py -q`
Expected: all PASS (new + pre-existing; `shutil`/`signal`/`tempfile` imports are used from Task 2 — if ruff flags them as unused at this commit, add them in Task 2 instead).

- [ ] **Step 5: Commit**

```bash
git -C /Users/dro/rice/sibyl-panel-codex add tools/mcp-expert-panel/server.py tools/mcp-expert-panel/test_server.py
git -C /Users/dro/rice/sibyl-panel-codex commit -m "feat(panel): codex CLI pure helpers (effort map, argv, prompt preamble)"
```

---

### Task 2: `_openai_respond` subprocess rewrite

**Files:**
- Modify: `tools/mcp-expert-panel/server.py`
  - Replace constants block at lines 103-106 (`OPENAI_DEFAULT`/`OPENAI_CODE_DEFAULT`/`OPENAI_PRO`/`OPENAI_API_BASE`)
  - Delete `_openai_effort` (lines 289-297)
  - Replace `_openai_respond` (lines 300-340)
- Test: `tools/mcp-expert-panel/test_server.py` (append section)

**Interfaces:**
- Consumes (Task 1): `_codex_effort`, `_codex_prompt`, `_codex_argv`, `_stderr_tail`; existing `_exc_str`, `STREAM_TOTAL_TIMEOUT`.
- Produces: `_openai_respond(system, prompt, model=OPENAI_DEFAULT, max_tokens=DEFAULT_MAX_TOKENS, effort="max") -> str` — same signature/registry slot as today (Tasks 3+ rely on it being registry-compatible).

- [ ] **Step 1: Write the failing tests** — append to `test_server.py`:

```python
# ---------------------------------------------------------------------------
# _openai_respond — codex exec subprocess wrapper (mocked, no real codex)
# ---------------------------------------------------------------------------
import pathlib


class _FakeCodexProc:
    def __init__(self, returncode: int, stderr: bytes, delay: float = 0.0):
        self.returncode = returncode
        self._stderr = stderr
        self._delay = delay
        self.stdin_payload: bytes | None = None
        self.killed = False
        self.pid = 4242424  # deliberately bogus: killpg must fall back to .kill()

    async def communicate(self, input: bytes | None = None):
        self.stdin_payload = input
        if self._delay:
            await asyncio.sleep(self._delay)
        return b"", self._stderr

    def kill(self):
        self.killed = True

    async def wait(self):
        return self.returncode


def _install_codex(monkeypatch, *, returncode=0, stderr=b"", answer="pong", delay=0.0):
    """Fake `codex` on PATH + create_subprocess_exec; writes `answer` to the -o file."""
    proc = _FakeCodexProc(returncode, stderr, delay)
    calls: dict = {}

    async def fake_exec(*argv, **kwargs):
        calls["argv"] = list(argv)
        calls["kwargs"] = kwargs
        if answer is not None:
            pathlib.Path(argv[argv.index("-o") + 1]).write_text(answer)
        return proc

    monkeypatch.setattr(server.shutil, "which", lambda _name: "/fake/bin/codex")
    monkeypatch.setattr(server.asyncio, "create_subprocess_exec", fake_exec)
    return proc, calls


def _openai_call(**overrides) -> str:
    kwargs = dict(system="sys", prompt="ping")
    kwargs.update(overrides)
    return asyncio.run(server._openai_respond(**kwargs))


def test_codex_respond_success_reads_last_message_file(monkeypatch):
    proc, calls = _install_codex(monkeypatch, answer="pong from sol\n")
    assert _openai_call() == "pong from sol"
    argv = calls["argv"]
    assert argv[0] == "/fake/bin/codex"
    assert argv[argv.index("-m") + 1] == "gpt-5.6-sol"
    assert "--ephemeral" in argv and "read-only" in argv and argv[-1] == "-"
    assert "model_reasoning_effort=max" in argv  # default effort


def test_codex_respond_pipes_system_and_prompt_via_stdin(monkeypatch):
    proc, _calls = _install_codex(monkeypatch)
    _openai_call(system="be terse", prompt="the q")
    assert proc.stdin_payload == b"<system>\nbe terse\n</system>\n\nthe q"


def test_codex_respond_runs_in_isolated_scratch_cwd(monkeypatch):
    _proc, calls = _install_codex(monkeypatch)
    _openai_call()
    argv, kwargs = calls["argv"], calls["kwargs"]
    scratch = argv[argv.index("-C") + 1]
    assert kwargs["cwd"] == scratch
    assert kwargs["start_new_session"] is True
    assert "panel-codex-" in scratch  # per-call temp dir, not the repo


def test_codex_respond_missing_binary_is_loud_error(monkeypatch):
    monkeypatch.setattr(server.shutil, "which", lambda _name: None)
    assert _openai_call() == "[ERROR] codex CLI not found on PATH"


def test_codex_respond_nonzero_exit_reports_stderr_tail(monkeypatch):
    _install_codex(monkeypatch, returncode=1, stderr=b"error: not logged in\n", answer=None)
    out = _openai_call()
    assert out == "[ERROR] OpenAI (gpt-5.6-sol) codex exit 1: error: not logged in"


def test_codex_respond_empty_output_on_success_is_error(monkeypatch):
    _install_codex(monkeypatch, answer=None)  # exit 0 but no last-message file
    assert _openai_call() == "[ERROR] OpenAI (gpt-5.6-sol) empty response (exit 0)"


def test_codex_respond_timeout_kills_and_reports(monkeypatch):
    proc, _calls = _install_codex(monkeypatch, delay=5.0)
    monkeypatch.setattr(server, "STREAM_TOTAL_TIMEOUT", 0.05)
    out = _openai_call()
    assert "timed out" in out and out.startswith("[ERROR] OpenAI (gpt-5.6-sol)")
    assert proc.killed


def test_codex_respond_effort_flows_into_argv(monkeypatch):
    _proc, calls = _install_codex(monkeypatch)
    _openai_call(effort="low")
    assert "model_reasoning_effort=medium" in calls["argv"]  # clamped
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run --directory /Users/dro/rice/sibyl-panel-codex/tools/mcp-expert-panel --with pytest python -m pytest test_server.py -q -k codex_respond`
Expected: FAIL — the current `_openai_respond` requires `OPENAI_API_KEY` and returns `[ERROR] OPENAI_API_KEY not set` (or attempts HTTP).

- [ ] **Step 3: Implement** — in `server.py`:

Replace lines 103-106 with:

```python
# OpenAI leg = codex CLI on the ChatGPT SUBSCRIPTION (2026-08-04) — not the paid API.
# Auth = `codex login` (ChatGPT); model/effort floor come from ~/.codex/config.toml but
# we pin both explicitly per call. No OPENAI_API_KEY anywhere in this server.
OPENAI_DEFAULT = "gpt-5.6-sol"
OPENAI_CODE_DEFAULT = "gpt-5.6-sol"
```

Delete `_openai_effort` entirely. Replace `_openai_respond` with:

```python
async def _openai_respond(
    system, prompt, model=OPENAI_DEFAULT, max_tokens=DEFAULT_MAX_TOKENS, effort="max"
) -> str:
    """OpenAI via `codex exec` (ChatGPT subscription — burns NO API credits).

    Pure model call for leg parity: read-only sandbox, empty scratch cwd, --ephemeral,
    prompt on stdin, answer read from the -o last-message file. max_tokens is accepted
    for registry-signature parity but unused — codex governs its own output budget.
    """
    del max_tokens  # signature parity with the API legs; codex has no direct equivalent
    codex = shutil.which("codex")
    if not codex:
        return "[ERROR] codex CLI not found on PATH"
    with tempfile.TemporaryDirectory(prefix="panel-codex-") as tmp:
        scratch = pathlib.Path(tmp) / "scratch"
        scratch.mkdir()
        out_file = pathlib.Path(tmp) / "last_message.txt"
        argv = _codex_argv(codex, model, effort, str(scratch), str(out_file))
        payload = _codex_prompt(system, prompt).encode()
        proc = None
        try:
            async with asyncio.timeout(STREAM_TOTAL_TIMEOUT):
                proc = await asyncio.create_subprocess_exec(
                    *argv,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.PIPE,
                    cwd=str(scratch),
                    start_new_session=True,  # own process group so timeout can kill children
                )
                _stdout, stderr_b = await proc.communicate(payload)
        except TimeoutError:
            if proc is not None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    proc.kill()
                await proc.wait()
            return f"[ERROR] OpenAI ({model}) codex timed out after {int(STREAM_TOTAL_TIMEOUT)}s"
        except Exception as exc:  # noqa: BLE001
            return f"[ERROR] OpenAI ({model}) codex request failed: {_exc_str(exc)}"
        if proc.returncode != 0:
            return f"[ERROR] OpenAI ({model}) codex exit {proc.returncode}: {_stderr_tail(stderr_b)}"
        try:
            text = out_file.read_text().strip()
        except OSError:
            text = ""
        if not text:
            return f"[ERROR] OpenAI ({model}) empty response (exit 0)"
        return text
```

(`ProcessLookupError` is a subclass of `OSError`, so the bogus-pid killpg fallback in the test exercises the real branch.)

- [ ] **Step 4: Run the full file to verify everything passes**

Run: `uv run --directory /Users/dro/rice/sibyl-panel-codex/tools/mcp-expert-panel --with pytest python -m pytest test_server.py -q`
Expected: all PASS. (No pre-existing test exercises `_openai_respond` over HTTP or `_openai_effort` — verified 2026-08-04.)

- [ ] **Step 5: Commit**

```bash
git -C /Users/dro/rice/sibyl-panel-codex add tools/mcp-expert-panel/server.py tools/mcp-expert-panel/test_server.py
git -C /Users/dro/rice/sibyl-panel-codex commit -m "feat(panel): OpenAI leg runs via codex exec on the ChatGPT subscription"
```

---

### Task 3: Key-blind registry, availability, status, docs

**Files:**
- Modify: `tools/mcp-expert-panel/server.py`
  - `_KEY_NAMES` (lines 52-60): drop `"OPENAI_API_KEY"`
  - `_PROVIDERS` (line 584): `"openai": (None, _openai_respond, OPENAI_DEFAULT, "subscription")`
  - `_available_models` (lines 602-603): handle `env is None` → `shutil.which("codex")`
  - `panel_status` (lines 813-834): extract `_status_payload()`, subscription entry for openai
  - Module docstring header table + POLICY/COST section, FastMCP `instructions`, `ask_openai`/`panel_consult`/`panel_review` docstrings
- Test: `tools/mcp-expert-panel/test_server.py` (append section)

**Interfaces:**
- Consumes (Task 2): registry-compatible `_openai_respond`, `OPENAI_DEFAULT`.
- Produces: `_status_payload() -> dict` (pure, JSON-serializable); `_available_models()` semantics: env-slot `None` ⇒ available iff `shutil.which("codex")`.

- [ ] **Step 1: Write the failing tests** — append to `test_server.py`:

```python
# ---------------------------------------------------------------------------
# Key-blind registry: openai availability = codex on PATH, never a key
# ---------------------------------------------------------------------------


def _clear_provider_keys(monkeypatch):
    for env, *_rest in server._PROVIDERS.values():
        if env:
            monkeypatch.delenv(env, raising=False)


def test_available_models_openai_present_iff_codex_on_path(monkeypatch):
    _clear_provider_keys(monkeypatch)
    monkeypatch.setattr(server.shutil, "which", lambda _name: "/fake/bin/codex")
    assert server._available_models() == ["openai"]
    monkeypatch.setattr(server.shutil, "which", lambda _name: None)
    assert server._available_models() == []


def test_openai_registry_row_is_keyless_subscription():
    env, _fn, default, cost = server._PROVIDERS["openai"]
    assert env is None
    assert default == "gpt-5.6-sol"
    assert cost == "subscription"


def test_status_payload_openai_has_no_key_fingerprint(monkeypatch):
    monkeypatch.setattr(server.shutil, "which", lambda _name: "/fake/bin/codex")
    entry = server._status_payload()["providers"]["openai"]
    assert entry == {
        "cost": "subscription",
        "default_model": "gpt-5.6-sol",
        "auth": "codex CLI (ChatGPT login)",
        "binary": "/fake/bin/codex",
    }


def test_status_payload_openai_missing_binary(monkeypatch):
    monkeypatch.setattr(server.shutil, "which", lambda _name: None)
    assert server._status_payload()["providers"]["openai"]["binary"] == "MISSING"


def test_status_payload_paid_legs_keep_key_fingerprints(monkeypatch):
    monkeypatch.setenv("MOONSHOT_API_KEY", "k")
    entry = server._status_payload()["providers"]["kimi"]
    assert entry["cost"] == "paid" and "key" in entry and "auth" not in entry


def test_server_source_never_references_openai_api_key():
    # THE no-spend guarantee: no line of server.py can even name the key.
    src = pathlib.Path(server.__file__).read_text()
    assert "OPENAI_API_KEY" not in src
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run --directory /Users/dro/rice/sibyl-panel-codex/tools/mcp-expert-panel --with pytest python -m pytest test_server.py -q -k "available_models or registry_row or status_payload or never_references"`
Expected: FAIL (`_status_payload` missing; registry row still `("OPENAI_API_KEY", ..., "paid")`; source still names the key).

- [ ] **Step 3: Implement** — in `server.py`:

`_KEY_NAMES`: delete the `"OPENAI_API_KEY",` line.

`_PROVIDERS`: `"openai": (None, _openai_respond, OPENAI_DEFAULT, "subscription"),`

```python
def _available_models() -> list[str]:
    out = []
    for name, (env, *_rest) in _PROVIDERS.items():
        if env is None:
            if shutil.which("codex"):  # subscription leg: binary presence IS availability
                out.append(name)
        elif os.environ.get(env):
            out.append(name)
    return out
```

`panel_status` → thin wrapper over a pure payload builder:

```python
def _status_payload() -> dict:
    def fp(v: str) -> str:
        return f"sha8={hashlib.sha256(v.encode()).hexdigest()[:8]} len={len(v)}" if v else "MISSING"

    providers: dict[str, dict] = {}
    for name, (env, _fn, dm, cost) in _PROVIDERS.items():
        if env is None:
            providers[name] = {
                "cost": cost,
                "default_model": dm,
                "auth": "codex CLI (ChatGPT login)",
                "binary": shutil.which("codex") or "MISSING",
            }
        else:
            providers[name] = {"cost": cost, "default_model": dm, "key": fp(os.environ.get(env, ""))}
    return {
        "available": _available_models(),
        "providers": providers,
        "max_tokens": DEFAULT_MAX_TOKENS,
        "note": (
            "Strongest model + MAX thinking per leg (panel is for hard problems). "
            "OpenAI runs on the codex CLI subscription (no API credits); the other six "
            "are paid APIs — lower reasoning_effort or use `providers` to economize."
        ),
    }


@mcp.tool()
async def panel_status() -> str:
    """Report configured providers (+ cost), default models, and key fingerprints (no secrets)."""
    return json.dumps(_status_payload(), indent=2)
```

Doc/copy updates (same commit):
- Module docstring line 11 → `OpenAI    gpt-5.6-sol (codex CLI)     model_reasoning_effort=max  (SUBSCRIPTION — no API credits)`; drop the stale `gpt-5.3-codex sunset` comment context at the constants.
- POLICY/COST bullet: `All PAID except OpenAI (codex CLI on the ChatGPT subscription — flat monthly, burns no API credits).`
- Key-resolution paragraph: note OPENAI_API_KEY is deliberately NOT bridged.
- FastMCP `instructions`: `"External model bridge: Gemini, OpenAI (codex CLI subscription), Grok, DeepSeek, GLM (z.ai), Kimi (Moonshot), Mistral (EU) — six PAID APIs + one subscription leg; Gemini/DeepSeek cheapest paid. ..."` (keep the BE ECONOMICAL sentence and panel_status pointer).
- `ask_openai` docstring: `"""Ask OpenAI (SUBSCRIPTION via codex CLI; default gpt-5.6-sol, model_reasoning_effort=max)."""`
- `panel_review` docstring: replace the `gpt-5.3-codex` sentence with `The OpenAI leg runs on the codex CLI subscription (gpt-5.6-sol).`

- [ ] **Step 4: Run the full suite**

Run: `uv run --directory /Users/dro/rice/sibyl-panel-codex/tools/mcp-expert-panel --with pytest python -m pytest test_server.py -q`
Expected: all PASS, including `test_server_source_never_references_openai_api_key`.

- [ ] **Step 5: Commit**

```bash
git -C /Users/dro/rice/sibyl-panel-codex add tools/mcp-expert-panel/server.py tools/mcp-expert-panel/test_server.py
git -C /Users/dro/rice/sibyl-panel-codex commit -m "feat(panel): key-blind openai registry — subscription leg, no OPENAI_API_KEY anywhere"
```

---

### Task 4: Drop the OpenAI API probe from the frontier check

**Files:**
- Modify: `tools/mcp-expert-panel/check_frontier_models.py:24` (the `openai` row in `_PROVIDERS`)

- [ ] **Step 1: Remove the row** — delete line 24 (`("openai", "OPENAI_API_KEY", ...)`) and add in its place a comment:

```python
    # openai: intentionally absent — the leg runs on the codex CLI subscription
    # (gpt-5.6-sol); freshness is governed by ~/.codex/config.toml, not an API listing.
```

- [ ] **Step 2: Sanity-check the script still parses**

Run: `uv run --directory /Users/dro/rice/sibyl-panel-codex/tools/mcp-expert-panel python -c "import ast, pathlib; ast.parse(pathlib.Path('check_frontier_models.py').read_text())"`
Expected: exit 0, no output. (Don't run the script itself — it makes live API calls.)

- [ ] **Step 3: Commit**

```bash
git -C /Users/dro/rice/sibyl-panel-codex add tools/mcp-expert-panel/check_frontier_models.py
git -C /Users/dro/rice/sibyl-panel-codex commit -m "chore(panel): drop OpenAI API probe from frontier check (leg is codex-CLI-backed)"
```

---

### Task 5: Gate, push, PR

- [ ] **Step 1: Full local CI mirror**

Run from the worktree: `cd /Users/dro/rice/sibyl-panel-codex && just pre-push`
Expected: green (ruff check + format, mypy/pytest on the branch diff, config/OpenAPI/guard drift). Fix anything red before proceeding (likely candidates: ruff line-length on the new helpers, unused-import if Task 1 landed imports early).

- [ ] **Step 2: Push + draft PR**

```bash
git -C /Users/dro/rice/sibyl-panel-codex push origin HEAD
```

Then create the PR with a body file (never inline backticks): Write the body to the scratchpad, `cd /Users/dro/rice/sibyl-panel-codex && gh pr create --draft --title "feat(panel): OpenAI leg via codex CLI subscription (gpt-5.6-sol)" --body-file <scratch>/pr_body.md`.

- [ ] **Step 3: Panel review (standing rule — all 7 legs, unasked)**

`panel_review` the diff that will merge (inline the full diff text in the payload — never `$(cat ...)` in an MCP arg). The OpenAI API leg may still be quota-dead; the other six suffice. Adjudicate per-finding vs source.

- [ ] **Step 4: Merge + deploy (operator-visible steps)**

1. `just safe-merge <pr>` (or flip ready + merge on green required checks).
2. Primary checkout: `SIBYL_ALLOW_MAIN_GIT=1 git -C /Users/dro/rice/sibyl pull` (`.mcp.json` launches the server from the primary checkout).
3. Comment out `OPENAI_API_KEY=` in `/Users/dro/rice/sibyl/.env` (operator file, NOT in the PR).
4. `/mcp` reconnect in the Claude session.

- [ ] **Step 5: Live smoke (subscription — free)**

- `panel_status()` → `openai` shows `subscription` + a real binary path, and appears in `available`.
- `ask_openai("Reply with the single word: pong")` → non-error answer from `gpt-5.6-sol`.

- [ ] **Step 6: Memory sync**

Update auto-memory `reference_panel_keys_env_bridge.md` (OpenAI leg no longer key-bridged; quota-exhaustion note obsolete) and add a one-line MEMORY.md pointer update. Teardown: `scripts/end-claude-session.sh panel-codex`.

---

## Self-review notes (done at plan-writing time)

- **Spec coverage:** invocation/effort/availability/status/key-blindness/probe-drop/.env/rollout → Tasks 1-5. `observability.py` untouched (spec: out of scope). ✔
- **Type consistency:** `_codex_argv(codex_bin, model, effort, scratch_dir, out_file)` used identically in Task 1 tests and Task 2 implementation; `_status_payload` name consistent between Task 3 test and impl. ✔
- **No placeholders:** every step carries runnable code/commands. ✔
- **Known judgment call:** `del max_tokens` keeps the registry's positional-call signature while making the non-use explicit (and ruff-clean) — documented in the docstring.
