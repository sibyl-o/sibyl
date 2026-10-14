"""
MCP Expert Panel — External model bridge for Claude Code.

Bridges Claude Code to external (non-Claude) frontier models so the panel
is a *diverse* set of voices. Claude Code IS the Claude perspective — no
Anthropic calls here (a second Claude adds no diversity).

Defaults = STRONGEST model + MAXIMUM thinking on the trusted legs (the panel is only
invoked for HARD problems). Two legs carry a PERMANENT low-effort ceiling (_EFFORT_CAP,
operator decision 2026-08-06 after a 4-round scored adjudication) — they stay on the
roster for convergence/dissent signal, priced accordingly:
    Gemini    gemini-3.1-pro-preview      thinkingLevel=high   (max for 3.x; also the default)
    OpenAI    gpt-6-luna (codex CLI)      model_reasoning_effort=max  (SUBSCRIPTION, no API)
    Grok      grok-4.6                    reasoning_effort=high (the /chat/completions ceiling)
    DeepSeek  deepseek-v4-pro             CAPPED low  (fabrication risk under uncertainty)
    GLM       glm-5.3                     reasoning_effort=max + thinking enabled
    Kimi      kimi-k3                     forced full thinking  (no dial to raise)
    Mistral   mistral-medium-3.5          CAPPED low  (lowest scored hit rate)

The five /chat/completions legs STREAM (2026-07-23): long always-on-thinking generations
used to die idle (blank ReadTimeouts, edge disconnects); streamed reasoning deltas keep the
wire hot and a mid-stream death after partial content returns the partial + [WARN] tail.

POLICY / COST
    - All PAID except OpenAI (codex CLI on the ChatGPT subscription — flat monthly, burns no
      API credits). Defaults deliberately MAXIMIZE thinking — economy is NOT the goal; correctness
      on hard problems is. DEFAULT_MAX_TOKENS=64000 gives reasoning headroom so a max-thinking
      answer doesn't truncate (otherwise you pay for the thinking and get an unusable cut-off,
      then re-run = double bill). Cost is per ACTUAL token, so the generous cap is free insurance.
    - To economize a specific call anyway: pass reasoning_effort="medium"/"low"/"off", and/or
      use `providers=` to fire only the legs you want (e.g. providers="gemini,openai").
    - panel_status() reports which providers are configured + key fingerprints.

Key resolution: a repo-root `.env` (if present) OVERRIDES the inherited env for
the provider keys, so editing `.env` is enough. The OpenAI key is deliberately
NOT bridged — that leg authenticates via `codex login`, never a key.

Usage (stdio): uv run --directory /path/to/mcp-expert-panel python server.py
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import pathlib
import re
import shutil
import signal
import tempfile
import urllib.parse
from datetime import UTC, datetime

import httpx
from mcp.server.fastmcp import FastMCP

# A BEST-EFFORT belt, not the invariant. httpx logs each request line, URL included, at
# INFO (httpcore's connection events are DEBUG), so a process that imports this server
# with INFO logging would print one line per leg call. The invariant is that no key is in a
# URL (header auth) and none reaches an error string (`_redact`), #2361; this only keeps
# the per-request noise down, and a caller can still turn the loggers back up.
for _noisy in ("httpx", "httpcore"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)

# ---------------------------------------------------------------------------
# .env bridge — repo-root .env overrides inherited env for our keys.
# ---------------------------------------------------------------------------

# Deliberately NO OpenAI key here: the OpenAI leg runs on the codex CLI subscription,
# and the server must stay incapable of billing the OpenAI API even by accident.
_KEY_NAMES = (
    "GEMINI_API_KEY",
    "GROK_API_KEY",
    "DEEPSEEK_API_KEY",
    "ZAI_API_KEY",
    "MOONSHOT_API_KEY",
    "MISTRAL_API_KEY",
)


def _load_env_keys() -> None:
    here = pathlib.Path(__file__).resolve()
    for parent in here.parents:
        envf = parent / ".env"
        if not envf.exists():
            continue
        try:
            for line in envf.read_text().splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k, v = k.strip(), v.strip().strip('"').strip("'")
                if k in _KEY_NAMES and v:
                    os.environ[k] = v
        except OSError:
            pass
        break


_load_env_keys()

mcp = FastMCP(
    "expert-panel",
    instructions=(
        "External model bridge: Gemini, OpenAI (codex CLI subscription), Grok, DeepSeek, "
        "GLM (z.ai), Kimi (Moonshot), Mistral (EU) — six PAID APIs + one subscription leg; "
        "Gemini/DeepSeek cheapest paid. Claude Code provides the Claude perspective natively. "
        "BE ECONOMICAL with paid providers — use the `providers` arg to limit which legs fire "
        "and lower reasoning effort for routine questions. Call panel_status() to see what's "
        "configured."
    ),
)

# ---------------------------------------------------------------------------
# Defaults (highest available, live-validated 2026-06-27)
# ---------------------------------------------------------------------------

GEMINI_DEFAULT = "gemini-3.1-pro-preview"
GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta"

# OpenAI leg = codex CLI on the ChatGPT SUBSCRIPTION (2026-08-04) — not the paid API.
# Auth = `codex login` (ChatGPT); model/effort floor come from ~/.codex/config.toml but
# we pin both explicitly per call. No OpenAI API key anywhere in this server.
# gpt-5.6-sol -> gpt-6-astra 2026-09-15 (codex-cli 0.154.0; ~/.codex/config.toml already
# read gpt-6-astra, but the per-call `-m` pin overrode it — the config is not the source of
# truth for what this leg sends). Bumping these two also moves the effort table below:
# see _CODEX_PROBED_MODEL.
# gpt-6-astra -> gpt-6-luna 2026-10-14 (operator: "use gpt-6-luna for the panel"). The
# ChatGPT account's codex catalog (`codex debug models`, fetched 2026-10-14T15:46:56Z) no
# longer lists gpt-6-astra or gpt-6.1-sol — both answered 400 "not supported when using Codex
# with a ChatGPT account" — and lists gpt-6-luna as its default.
OPENAI_DEFAULT = "gpt-6-luna"
OPENAI_CODE_DEFAULT = "gpt-6-luna"

GROK_DEFAULT = "grok-4.6"  # flagship (frontier as of 2026-08-14; was grok-4.5)
GROK_API_BASE = "https://api.x.ai/v1"

DEEPSEEK_DEFAULT = "deepseek-v4-pro"  # deepseek-v4-flash is cheaper
DEEPSEEK_API_BASE = "https://api.deepseek.com"

# glm-5.3 (created 2026-08-13 per z.ai's /models catalog) supersedes glm-5.2 (2026-06-16).
# The -flash sibling shares that date and is the CHEAP tier, not a newer flagship — bumping to
# it would quietly downgrade the leg. Keep this ID inside _GLM_REASONING_MODELS or the leg
# loses its thinking dial silently (see that tuple).
GLM_DEFAULT = "glm-5.3"  # z.ai flagship coder; glm-5.3-flash / glm-4.7 are cheaper
GLM_API_BASE = "https://api.z.ai/api/paas/v4"  # coding-plan quota base is /api/coding/paas/v4

KIMI_DEFAULT = "kimi-k3"  # Moonshot frontier (2026-07-22; was kimi-k2.7-code — k3 is newer gen)
KIMI_API_BASE = "https://api.moonshot.ai/v1"  # China override: https://api.moonshot.cn/v1

# mistral-medium = the EU REASONING flagship (plain mistral-large is NON-reasoning, wrong for a
# review panel). Stay in the medium/reasoning tier; 3.5 is the frontier medium as of 2026-08-06
# (verified live against the account's key, incl. confirming the API echoes back the exact model
# ID requested — no silent alias/fallback). Needs real max_tokens headroom or it returns
# finish_reason="length" on reasoning tokens before emitting content — same failure mode
# DEFAULT_MAX_TOKENS exists to avoid; a bare-minimum probe call will look broken when it isn't.
MISTRAL_DEFAULT = "mistral-medium-3.5"  # was mistral-medium-2604
MISTRAL_API_BASE = "https://api.mistral.ai/v1"

# DEFAULT_MAX_TOKENS: headroom so MAX-thinking answers don't truncate. Reasoning tokens bill as
# output on most legs, so a low cap = paid-for thinking + an unusable cut-off answer. 64000 is the
# safe ceiling across all 7 (< Gemini's 65536 hard cap & DeepSeek's ~64K thinking cap). Billed per
# actual token, so the generous cap is free insurance.
DEFAULT_MAX_TOKENS = 64000
HTTP_TIMEOUT = 600.0  # non-streaming legs (Gemini, OpenAI /responses)

# Streaming timeouts for the chat-completions legs (2026-07-23): the historical drop class
# was 20+ blank ReadTimeouts + "Server disconnected" — long always-on-thinking generations
# with ZERO bytes on the wire for minutes got killed (by us at 600s, or by provider edges).
# Streaming keeps the wire hot (thinking models stream reasoning deltas), so `read` only
# bounds the gap BETWEEN chunks; the asyncio cap bounds total wall time (> old 600s, so a
# long k3/medium-2604 think is no longer a death sentence — but still bounded).
STREAM_TIMEOUT = httpx.Timeout(connect=30.0, read=300.0, write=60.0, pool=30.0)
# 1500, not 1800 (2026-08-06): Claude Code's MCP client aborts a tool call after
# ~1800s with no response/progress, and panel_review emits nothing until ALL
# legs finish — so a single leg running to a 1800s cap put the aggregate's
# completion just PAST the client's abort, and the whole panel died at ~1802s
# with every leg's work discarded (twice on 2026-08-05, on a ~330-line diff at
# high and then medium effort). 1500 guarantees the panel returns (worst case:
# slowest leg errors at 1500s, aggregation adds seconds) comfortably inside the
# client window. Belt: the repo .mcp.json (untracked) also sets a per-server
# client timeout of 3600s.
STREAM_TOTAL_TIMEOUT = 1500.0

# ---------------------------------------------------------------------------
# Small pure helpers (unit-tested in test_server.py)
# ---------------------------------------------------------------------------


def _norm_effort(effort) -> str:
    """Canonical form of a caller-supplied effort: trimmed, lower-cased, never None.

    ONE definition, called at the entry of every leg that reads `effort`: `_grok_extra`,
    `_glm_extra`, `_mistral_extra`, `_gemini_respond`, `_cap_effort`, `_codex_effort`. (Not
    `_gemini_thinking_config`, which is a helper of `_gemini_respond` and documents that its
    argument is already canonical.)

    Why a miss is worse than an error: `_reasoning_on` compares against the single literal
    "off", and each leg's table is an exact key lookup, so an un-normalised argument does not
    fail — it MISSES both. `_grok_extra("grok-4.6", "OFF")` returned
    `{"reasoning_effort": "high"}` before this function existed (#2181): a request to switch
    thinking off, answered at that leg's ceiling.

    WHERE a miss lands is per-leg and is not one rule. Measured, all six:

        _grok_extra("grok-4.6", "BOGUS")     -> {"reasoning_effort": "high"}   ceiling
        _glm_extra("glm-5.3", "BOGUS")       -> {"reasoning_effort": "max"}    ceiling
        _gemini_thinking_config(d, "BOGUS")  -> {"thinkingLevel": "high"}      ceiling
        _codex_effort("BOGUS")               -> "medium"                       MIDDLE
        _cap_effort("DeepSeek", "BOGUS")     -> "low"  -> wire "low"           FLOOR
        _cap_effort("Mistral", "BOGUS")      -> "low"  -> "none"               FLOOR

    Two earlier drafts of this paragraph were wrong, in the two obvious ways: "the expensive
    end on every leg but codex" (false — the capped legs clamp to the floor) and then "on the
    UNCAPPED legs" (false — codex is uncapped and lands on the middle). The table above is
    there so the next draft does not have to be a third summary sentence.

    Each leg normalises at its own entry rather than trusting one upstream call, because there
    is no single choke point: `panel_consult`/`panel_review` reach the legs through
    `_gather_panel`, the `ask_*` tools call `_*_respond` directly, and the tests call the pure
    helpers directly again. `_cap_effort` LOOKS like the choke point and is not — it runs only
    for the two capped providers, which is exactly how #2181 survived #2180.

    `str()` keeps a non-string argument on the graceful path rather than raising AttributeError
    out of a pure helper and losing the leg. A TRUTHY non-string becomes an unrecognised key
    ("7"), taking the rows above. A FALSY one — 0, False, [], None — becomes "", and "" is NOT
    a uniform "no effort named": only three legs read it that way. Measured:

        _grok_extra("grok-4.6", "")   -> None            dial omitted
        _glm_extra("glm-5.3", "")     -> None            dial omitted
        _gemini_respond(..., "")      -> no thinkingConfig
        _codex_effort(None)           -> "medium"        same value as "BOGUS"
        _cap_effort("DeepSeek", None) -> "low", and it PRINTS "[effort-cap] DeepSeek: ''
                                         clamped to 'low'" — "" is not in _EFFORT_RANK, so it
                                         ranks as max exactly like garbage. The leg then sends
                                         {"reasoning_effort": "low", "thinking": enabled}:
                                         reasoning ON, from an effort nobody named.
        _cap_effort("Mistral", None)  -> "low" -> {"reasoning_effort": "none"}

    That DeepSeek row is a real wart and it is not this function's to fix — `_cap_effort` is
    where an empty effort would have to be distinguished from a typo. Recorded here, and
    pinned by test_every_leg_pins_what_an_unnamed_effort_does, so the next reader gets the
    measurement rather than a third confident summary of it.
    """
    return str(effort or "").strip().lower()


def _exc_str(exc: BaseException) -> str:
    """Render an exception with its type name — httpx timeout classes str() to ''
    which produced the historical blank '[ERROR] ... request failed: ' messages."""
    msg = str(exc).strip()
    return f"{type(exc).__name__}: {msg}" if msg else type(exc).__name__


def _redact(text: str, secret: str) -> str:
    """``text`` with every occurrence of ``secret`` (raw and URL-encoded) removed.

    Applied to every error string a leg returns that could quote a request or a provider's
    reply, so "the key is never in an error string" holds by construction, not by what a
    provider or an exception happens to echo (#2361)."""
    if not secret:
        return text
    for form in {secret, urllib.parse.quote(secret, safe="")}:
        text = text.replace(form, "[REDACTED]")
    return text


def _error_payload_message(data) -> str | None:
    """Extract an error message from a provider JSON body, or None if it isn't one.

    Shapes: OpenAI-compat {"error": {"message": ...}} / {"error": "..."},
    Mistral auth {"detail": "Unauthorized"} (no "error" key — this masqueraded as
    'Unexpected Mistral response' 63 times), Mistral capacity {"object": "error",
    "message": ...}.
    """
    if not isinstance(data, dict):
        return None
    # An explicit error envelope is unambiguous — honor it even if the frame also
    # carries a choices array (pass-2 DeepSeek). "error": null falls through.
    err = data.get("error")
    if isinstance(err, dict):
        msg = err.get("message")
        return str(msg) if msg else str(err)  # message:null must not render as "None"
    if err:
        return str(err)
    if "choices" in data:
        # Any frame carrying a choices KEY — content chunks AND empty-choices usage
        # tails — is stream furniture, never an error envelope. The loose shapes below
        # (bare "detail", object=="error") exist for HTTP error bodies only; evaluating
        # them against stream frames is pure false-positive surface (pass-1 Grok
        # CRITICAL, pass-2 Kimi usage-tail refinement).
        return None
    if data.get("detail"):
        return str(data["detail"])
    if data.get("object") == "error" and data.get("message"):
        return str(data["message"])
    return None


# WARN "truncated" only on POSITIVE evidence (pass-2 GLM/Kimi): a blacklist, not a
# whitelist — legitimate non-"stop" completions (tool_calls, end_turn, gateway-cased
# STOP) must not read as cut answers. Case-normalized: some gateways shout MAX_TOKENS.
_TRUNCATING_FINISH = frozenset({"length", "max_tokens", "content_filter"})


def _is_truncating(finish: str | None) -> bool:
    return (finish or "").lower() in _TRUNCATING_FINISH


_SSE_DONE = object()  # sentinel: the "data: [DONE]" terminator


def _parse_sse_data(line: str):
    """One SSE line -> chunk dict | _SSE_DONE | None (blank/comment/event/malformed)."""
    if not line.startswith("data:"):
        return None
    payload = line[5:].strip()
    if payload == "[DONE]":
        return _SSE_DONE
    try:
        data = json.loads(payload)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _delta_text(chunk: dict) -> tuple[str, str | None]:
    """Answer text + finish_reason from one stream chunk.

    delta.content may be a str (most legs) or typed blocks (Mistral reasoning models:
    keep type=="text", drop the thinking trace). delta.reasoning_content (DeepSeek/GLM/
    Kimi/Grok thinking) is deliberately ignored — it isn't answer text, but its chunks
    still reset the read timer, which is exactly why streaming fixes the drop class.
    """
    choices = chunk.get("choices") or []
    if not choices:
        return "", None
    first = choices[0]
    content = (first.get("delta") or {}).get("content")
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        # (b.get("text") or ""): a {"type":"text","text":null} block must not TypeError
        # the join — one malformed chunk must not kill the leg.
        text = "".join(
            (b.get("text") or "")
            for b in content
            if isinstance(b, dict) and b.get("type") == "text"
        )
    else:
        text = ""
    return text, first.get("finish_reason")


# ---------------------------------------------------------------------------
# Codex CLI leg (OpenAI via ChatGPT subscription) — pure helpers
# ---------------------------------------------------------------------------

# Panel semantic effort -> codex `model_reasoning_effort`. The panel's vocabulary
# (off | minimal | low | medium | high | xhigh | max) is WIDER than the dial codex accepts,
# so it cannot be passed through raw: this table, not the caller, decides what reaches the
# wire.
#
# PROBED 2026-10-14T18:25Z, codex-cli 0.155.1, this leg's own argv (`_codex_argv`), one
# `codex exec -m gpt-6-luna -c model_reasoning_effort=<v>` per value, prompt "Reply with the
# single word: pong" (raw output kept outside the repo, in the session's untracked handoff
# notes .claude/handoff/2026-10-14/panelluna/; the results are quoted here in full):
#     max | xhigh | high | medium | low | none   -> rc=0, answered "pong"
#     minimal -> 400 "Unsupported value: 'minimal' is not supported with the 'gpt-6-luna'
#                model. Supported values are: 'none', 'low', 'medium', 'high', 'xhigh', and
#                'max'."
# gpt-6-luna ACCEPTS "none", which gpt-6-astra refused (below). "off" was not re-probed: it is
# refused by the PARAMETER's enum, a layer above any one model.
#
# The previous model, PROBED 2026-09-15, codex-cli 0.154.0, one `codex exec -m gpt-6-astra -c
# model_reasoning_effort=<v>` per value:
#     max | xhigh | high | medium | low   -> rc=0, answered
#     minimal -> 400 "Unsupported value: 'minimal' is not supported with the 'gpt-6-astra'
#                model. Supported values are: 'low', 'medium', 'high', 'xhigh', and 'max'."
#                (code "unsupported_value", param "reasoning.effort")
#     off     -> 400 "[ReasoningEffortParam] [reasoning.effort] [invalid_enum_value] Invalid
#                value: 'off'. Supported values are: 'none', 'minimal', 'low', 'medium',
#                'high', 'xhigh', and 'max'."
#     none    -> 400 "Unsupported value: 'none' is not supported with the 'gpt-6-astra'
#                model. Supported values are: 'low', 'medium', 'high', 'xhigh', and 'max'."
# TWO validation layers, not one: "off" is refused by the PARAMETER's allowed values (which
# do list 'none' and 'minimal'), while "minimal" and "none" get past that and are refused by
# the MODEL's own narrower list. Allowed-for-the-parameter is therefore not the same as
# supported-by-this-model, which is why the accepted set below is named for a model.
#
# So "low" passes through; "minimal" and "off" clamp to "low". "off" is not a parameter value.
# Its one plausible synonym, "none", was refused by gpt-6-astra and is ACCEPTED by gpt-6-luna
# (both measured above), but "off" deliberately stays on "low": a review leg answering with no
# reasoning at all is not a floor anyone asked for, and moving it is a separate decision from
# a model bump. This leg has no `_reasoning_on` gate, `-c model_reasoning_effort=` is ALWAYS
# sent, so every panel value must resolve to something. Anything unrecognised clamps to
# "medium" — the panel's own vocabulary has no "none", so a caller's "none" is unrecognised.
#
# The rationale this block replaced read "sol-tier models reject low efforts". That is NOT
# reproducible: `codex exec -m gpt-5.6-sol -c model_reasoning_effort=low` returned rc=0 and
# answered on the same date. Whatever justified the 2026-08-04 clamp, the low rung is
# accepted by BOTH tiers today, so the retired model is not what licenses the pass-through —
# the astra probe is. Do not re-inherit that sentence: carried into a 7-leg review of this
# very change, it had six legs build a MAJOR finding on a 400 that does not happen.
#
# RESIDUAL, accepted with eyes open: `_codex_effort` is model-BLIND while this table is
# licensed against ONE model, and `panel_review(..., openai_model=...)` / `ask_openai(model=)`
# take free-form caller strings. Gating the low rung on `model == _CODEX_PROBED_MODEL` was
# considered and rejected ON MEASUREMENT: gpt-5.6-sol accepts "low" (rc=0, same date), so the
# gate would send it "medium" instead — DEARER than asked and an effort nobody requested, on
# the leg with the exhaustible quota, to prevent a rejection that does not occur. (No call
# site in this repo pins an OpenAI model at all — `rg 'openai_model\s*=' ` outside this file
# returns nothing — so the parameter's only users are ad-hoc; gpt-5.6-sol is simply the only
# other model measured.) No fixed value is provably valid on an arbitrary caller-supplied
# model anyway; the old "medium" had exactly the same unguaranteed property. The failure mode
# is loud and self-describing: `_openai_respond` returns "[ERROR] OpenAI (<model>) codex exit
# N: <stderr tail>" and that tail carries the API's own "Supported values are: ..." list.
#
# Unknown strings (unknown AFTER normalisation — a mis-cased rung is recognised and honoured)
# land on "medium": deliberately NOT "max" (this leg's scarce resource is an exhaustible
# ChatGPT subscription quota, out for the week to 2026-09-15) and deliberately NOT "low" (a
# mistyped "high" should not answer at the floor). Every substitution prints — see below.
_CODEX_EFFORT = {
    "max": "max",
    "xhigh": "xhigh",
    "high": "high",
    "medium": "medium",
    "low": "low",
    "minimal": "low",
    "off": "low",
}
# The accepted set is the MODEL'S OWN list, quoted from its 400 above ("Supported values
# are: 'none', 'low', 'medium', 'high', 'xhigh', and 'max'"), beside the model it came from.
# The suite pins both EXACTLY, not by subset: widening the licence is then a deliberate,
# visible act, and a default bump to a tier nobody re-probed reddens
# test_default_models_pass_reasoning_gates instead of 400-ing a live panel leg.
_CODEX_PROBED_MODEL = "gpt-6-luna"
_CODEX_ACCEPTED_EFFORTS = frozenset({"none", "low", "medium", "high", "xhigh", "max"})


def _codex_effort(effort: str | None) -> str:
    """Map a panel effort onto a value `_CODEX_PROBED_MODEL` accepts, and say so out loud.

    Normalised HERE because nothing upstream does it for this leg: `_cap_effort` normalises
    too, but it is only CALLED from the capped providers' respond functions (DeepSeek,
    Mistral) and codex is not one of them. Without it, "MAX" misses the table and silently
    lands on "medium" — the same bug class #2180 closed for GLM and #2181 closed for Grok and
    Gemini. The shared `_norm_effort` is what every leg now calls; see its docstring for why
    each entry point normalises instead of one upstream caller doing it once.

    Prints whenever the value sent differs from the value asked for, mirroring `_cap_effort`'s
    "[effort-cap]" line: a leg running at an effort nobody asked for, with nothing printed
    anywhere, is the #1431 injury. It substitutes on two mapped rungs ("minimal", "off") and
    on every unrecognised string, so the print is not a rare path — and it logs the RAW
    argument, not the normalised key, because what the caller sent is the diagnostic.
    """
    asked = _norm_effort(effort)
    mapped = _CODEX_EFFORT.get(asked, "medium")
    if mapped != asked:
        print(f"[effort-map] OpenAI: {effort!r} -> {mapped!r}", flush=True)
    return mapped


def _codex_effort_codomain_is_probed() -> bool:
    """Every value this leg can send is in the RECORDED probe result above.

    Bookkeeping, not a live probe: it checks the table's codomain and the unknown-string
    fallback against `_CODEX_ACCEPTED_EFFORTS`, which the suite pins to the exact values the
    model's own 400 named. Re-running `codex exec` is an operator act; this only stops the
    two constants drifting apart. It says nothing about a caller-pinned model — see RESIDUAL.
    """
    return (
        set(_CODEX_EFFORT.values()) <= _CODEX_ACCEPTED_EFFORTS
        and _codex_effort("no-such-effort") in _CODEX_ACCEPTED_EFFORTS
    )


#: Sent on every codex call. The leg runs in an EMPTY read-only scratch cwd by design
#: (`_codex_argv`: leg parity with the API legs, which never have a workspace). gpt-6-astra
#: reviewed the inline payload as given; gpt-6-luna's first two panels (2026-10-14) instead
#: answered "I can't review ... from this workspace: it is an empty scratch directory" and
#: once voted HOLD on that alone. Saying so is the parity: the API legs are told nothing
#: because they cannot look.
_CODEX_INPUT_NOTICE = (
    "You are running in an empty, read-only scratch directory with no repository or files. "
    "The text below is the complete material under review: do not look for a workspace, "
    "and answer from that text alone."
)


def _codex_prompt(system: str, prompt: str) -> str:
    """codex exec has no system-prompt channel — prepend as a delimited preamble, with the
    input notice (:data:`_CODEX_INPUT_NOTICE`) on every call."""
    if not system:
        return f"{_CODEX_INPUT_NOTICE}\n\n{prompt}"
    return f"<system>\n{system}\n\n{_CODEX_INPUT_NOTICE}\n</system>\n\n{prompt}"


def _codex_argv(
    codex_bin: str, model: str, effort: str, scratch_dir: str, out_file: str
) -> list[str]:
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


# The codex child must never see a credential that could bill the paid OpenAI API:
# even with the key gone from _KEY_NAMES, the operator's login shell may still export
# it, and codex MAY prefer an env API key over its ChatGPT login (version-dependent —
# don't bet the no-spend guarantee on it). Panel review 2026-08-04 (GLM/Kimi/Grok).
_CODEX_ENV_DENYLIST = frozenset({"OPENAI_API_KEY"})


def _codex_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k not in _CODEX_ENV_DENYLIST}


async def _reap(proc) -> None:
    """Ensure a spawned codex is dead and reaped. Never raises: reaping runs on error
    paths (timeout, cancellation, unexpected exceptions) and must not mask their
    messages — a ProcessLookupError from an already-dead child would otherwise escape
    the except block it runs in and break the never-raises contract.
    """
    if proc is None or proc.returncode is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)  # whole group: codex may spawn children
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass
    try:
        # Bounded: a D-state child that ignores SIGKILL must not hang the panel leg.
        async with asyncio.timeout(5.0):
            await proc.wait()
    except (TimeoutError, OSError):
        pass


# ---------------------------------------------------------------------------
# Provider clients — each returns text or an "[ERROR] ..." string (never raises)
# ---------------------------------------------------------------------------


# Panel semantic effort -> Gemini 3.x thinkingLevel. PROBED live 2026-09-16 against
# GEMINI_DEFAULT (gemini-3.1-pro-preview), one fixed prompt, one request per case,
# thought tokens billed by Google:
#     thinkingConfig OMITTED -> HTTP 200, thoughtsTokenCount=114
#     thinkingLevel=low      -> HTTP 200, thoughtsTokenCount=112
#     thinkingLevel=high     -> HTTP 200, thoughtsTokenCount=160
#     thinkingBudget=0       -> HTTP 400 {"code":400,"message":"Budget 0 is invalid. This
#                               model only works in thinking mode.","status":
#                               "INVALID_ARGUMENT"}
#
# Two measured facts decide this table, and they are the #2181 hole on this leg:
#   1. OMITTING thinkingConfig does NOT disable thinking — 114 thought tokens, not 0. The
#      old code implemented "off" by leaving the param out (`if effort and effort != "off"`),
#      so the one value that is supposed to stop the leg thinking was the only value that
#      left the dial to the model. "Off" never reached the wire as anything.
#   2. A 3.x model has NO off switch to reach for: thinkingBudget=0 is refused outright, in
#      the model's own words. So the honest floor is thinkingLevel="low" — the same clamp
#      `_CODEX_EFFORT` makes for the same reason ("off": "low"), on the same evidence shape.
#
# The n=1 caveat, stated rather than hidden: 114 (omitted) vs 112 (low) vs 160 (high) is ONE
# trivial prompt, so it is evidence that the omitted default sits near the low rung, and it
# is NOT a measurement of what the default IS. Nothing here rests on that reading — fact (1)
# needs only thoughts > 0, which is categorical.
#
# xhigh mapped to the FLOOR before this table existed: the old expression was
# `"high" if level in ("high", "max") else "low"`, and xhigh ranks ABOVE high in
# `_EFFORT_RANK`, so the panel's second-strongest rung ran this leg at its weakest — the
# #1431 injury (a leg silently weaker than asked) with no bump required to cause it.
#
# Unknown strings resolve to "high" — the same POLICY as `_GROK_EFFORT`/`_GLM_EFFORT` (an
# unrecognised effort must not be the one that makes the panel quieter), not the same value:
# measured, `_grok_extra("grok-4.6", "BOGUS")` sends "high" and `_glm_extra("glm-5.3",
# "BOGUS")` sends "max", because each leg's expensive end is named differently. "high" is this
# leg's, since `_GEMINI_ACCEPTED_LEVELS` is {low, high}. (`_CODEX_EFFORT` lands unknowns on
# "medium" instead, a deliberate exception: that leg spends an exhaustible subscription quota
# rather than metered tokens.)
_GEMINI_THINKING_LEVEL = {
    "max": "high",
    "xhigh": "high",
    "high": "high",
    "medium": "low",
    "low": "low",
    "minimal": "low",
    "off": "low",
}
# The probed codomain, beside the model it was probed against — same shape as
# `_CODEX_PROBED_MODEL`/`_CODEX_ACCEPTED_EFFORTS`. Gemini 3.x may well accept other level
# names; none were probed, so none may be emitted. This leg had NO #1431 bump guard at all
# before #2181: every other leg's gate is a model tuple that `test_default_models_pass_
# reasoning_gates` can check, and Gemini's gate is this table, so the equality below is what
# a default bump to an unprobed model now has to argue with.
_GEMINI_PROBED_MODEL = "gemini-3.1-pro-preview"
_GEMINI_ACCEPTED_LEVELS = frozenset({"low", "high"})


def _gemini_thinking_config(model: str, level: str) -> dict:
    """Gemini thinkingConfig for an ALREADY-NORMALISED level (see `_norm_effort`).

    3.x: thinkingLevel (low|high), table above. 2.5/2.0: thinkingBudget, where 0 is a real
    off — that branch is why the model test comes first, and it is now REACHABLE. It was
    dead code from the day it was written: 996f2f9b9 (2026-06-28) introduced it in the same
    commit that set GEMINI_DEFAULT to gemini-3.1-pro-preview, and its only caller guarded
    `effort != "off"`, so `level == "off"` could never be true. Sending it to a 3.x model is
    a 400 that loses the leg for the round (probed above), so the branch order is load-bearing.
    """
    if "2.5" in model or "2.0" in model:
        return {"thinkingBudget": 0 if level == "off" else -1}
    return {"thinkingLevel": _GEMINI_THINKING_LEVEL.get(level, "high")}


def _gemini_level_codomain_is_probed() -> bool:
    """Every level this leg can send is in the RECORDED probe result above. Suite-asserted.

    Bookkeeping, not a live probe: it checks the table's codomain and the unknown-string
    fallback, and says nothing about a caller-pinned model. Asked against
    `_GEMINI_PROBED_MODEL`, never `GEMINI_DEFAULT` — a default bumped to a 2.5 id would take
    the thinkingBudget branch, and a `["thinkingLevel"]` subscript on that dict is a KeyError
    raised out of a suite-asserted predicate, which fails for the wrong reason and names the
    wrong problem. The default/probed equality is asserted separately, where it reads as the
    bump guard it is.
    """
    return set(_GEMINI_THINKING_LEVEL.values()) <= _GEMINI_ACCEPTED_LEVELS and (
        _gemini_thinking_config(_GEMINI_PROBED_MODEL, "no-such-effort")["thinkingLevel"]
        in _GEMINI_ACCEPTED_LEVELS
    )


async def _gemini_respond(
    system, prompt, model=GEMINI_DEFAULT, max_tokens=DEFAULT_MAX_TOKENS, effort="high"
) -> str:
    api_key = os.environ.get("GEMINI_API_KEY", "")
    if not api_key:
        return "[ERROR] GEMINI_API_KEY not set"
    gen: dict = {"maxOutputTokens": max_tokens}
    # Normalised here for the same reason as every other leg (see `_norm_effort`). The guard
    # keeps ONLY its falsy arm: "the caller named no effort, so send no thinkingConfig and
    # leave the dial to the model". The `!= "off"` arm is gone — that arm was the bug, not
    # the safety: it routed the one value meaning "stop thinking" into the one branch that
    # sends nothing, and omitting the param measured 114 thought tokens (probe above).
    effort = _norm_effort(effort)
    if effort:
        gen["thinkingConfig"] = _gemini_thinking_config(model, effort)
    body: dict = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": gen,
    }
    if system:
        body["system_instruction"] = {"parts": [{"text": system}]}
    try:
        async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as client:
            # The key goes in the header the Gemini API accepts, never the URL: httpx logs
            # every request URL at INFO, and its errors can quote the URL (#2361).
            resp = await client.post(
                f"{GEMINI_API_BASE}/models/{model}:generateContent",
                headers={"x-goog-api-key": api_key},
                json=body,
            )
        data = resp.json()
    except Exception as exc:  # noqa: BLE001
        return _redact(f"[ERROR] Gemini ({model}) request failed: {_exc_str(exc)}", api_key)
    if isinstance(data, dict) and data.get("error"):
        return _redact(
            f"[ERROR] Gemini ({model}): {data['error'].get('message', data['error'])}", api_key
        )
    try:
        cand = data["candidates"][0]
        text = "".join(
            p.get("text", "") for p in cand.get("content", {}).get("parts", []) if "text" in p
        )
        return text or _redact(
            f"[ERROR] Gemini ({model}) no text (finishReason={cand.get('finishReason')})", api_key
        )
    except (KeyError, IndexError):
        return _redact(f"[ERROR] Unexpected Gemini response: {str(data)[:400]}", api_key)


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
    # ignore_cleanup_errors: rmtree racing a not-yet-dead child's cwd must not raise
    # past the never-raises boundary. POSIX-only wrapper (start_new_session/killpg) —
    # this server only ever runs on the operator's Mac.
    with tempfile.TemporaryDirectory(prefix="panel-codex-", ignore_cleanup_errors=True) as tmp:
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
                    env=_codex_env(),  # never hand the child a billable API key
                    start_new_session=True,  # own process group so timeout can kill children
                )
                _stdout, stderr_b = await proc.communicate(payload)
        except TimeoutError:
            return f"[ERROR] OpenAI ({model}) codex timed out after {STREAM_TOTAL_TIMEOUT:g}s"
        except Exception as exc:  # noqa: BLE001
            return f"[ERROR] OpenAI ({model}) codex request failed: {_exc_str(exc)}"
        finally:
            # Runs before ANY exit — returns above, and BaseExceptions (CancelledError)
            # neither handler sees. A live codex must not outlive its scratch dir.
            await _reap(proc)
        if proc.returncode != 0:
            return (
                f"[ERROR] OpenAI ({model}) codex exit {proc.returncode}: {_stderr_tail(stderr_b)}"
            )
        try:
            text = out_file.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            text = ""
        if not text:
            return f"[ERROR] OpenAI ({model}) empty response (exit 0)"
        return text


async def _chat_compat_respond(
    label,
    base,
    key_env,
    system,
    prompt,
    model,
    max_tokens=DEFAULT_MAX_TOKENS,
    extra_body: dict | None = None,
) -> str:
    """Shared OpenAI-compatible /chat/completions client (Grok, DeepSeek, GLM, Kimi, Mistral).

    STREAMING (2026-07-23): requests are sent with stream=True and accumulated chunk-by-chunk.
    Rationale: the dominant historical failure was long always-on-thinking generations dying
    with zero bytes on the wire — 20+ blank ReadTimeouts at the old 600s cap plus "Server
    disconnected without sending a response" (provider edges killing idle connections).
    Streamed reasoning deltas keep the connection hot, so only the gap BETWEEN chunks is
    timeout-bounded; total wall time is capped at STREAM_TOTAL_TIMEOUT. A mid-stream death
    after partial content returns the partial answer + a [WARN] tail instead of discarding
    paid-for tokens.

    Reasoning is per-provider: forced/model-encoded for some (Kimi), a top-level dial for the
    rest (Grok/DeepSeek/GLM/Mistral). Each caller passes its OWN `extra_body` (e.g.
    {"reasoning_effort": "max"}) gated to its model id, so a reasoning param never leaks to a
    provider that would 400 on it. extra_body is merged last so the caller has the final say.
    """
    api_key = os.environ.get(key_env, "")
    if not api_key:
        return f"[ERROR] {key_env} not set"
    messages = ([{"role": "system", "content": system}] if system else []) + [
        {"role": "user", "content": prompt}
    ]
    body = {"model": model, "messages": messages, "max_tokens": max_tokens, "stream": True}
    if extra_body:
        body.update(extra_body)
    parts: list[str] = []
    finish: str | None = None
    completed = False  # saw [DONE] or a finish_reason — anything else is a truncated stream
    try:
        async with asyncio.timeout(STREAM_TOTAL_TIMEOUT):
            async with httpx.AsyncClient(timeout=STREAM_TIMEOUT) as client:
                async with client.stream(
                    "POST",
                    f"{base}/chat/completions",
                    headers={
                        "Authorization": f"Bearer {api_key}",
                        "Content-Type": "application/json",
                        "Accept": "text/event-stream",
                    },
                    json=body,
                ) as resp:
                    # >= 300: httpx doesn't follow redirects by default — a 301 would
                    # otherwise stream the redirect body into a bogus "empty content".
                    if resp.status_code >= 300:
                        raw = (await resp.aread()).decode("utf-8", errors="replace")
                        try:
                            msg = _error_payload_message(json.loads(raw)) or raw[:300]
                        except ValueError:
                            msg = raw[:300]
                        msg = msg or "(empty response body)"
                        return f"[ERROR] {label} ({model}) HTTP {resp.status_code}: {msg}"
                    async for line in resp.aiter_lines():
                        data = _parse_sse_data(line)
                        if data is None:
                            continue
                        if data is _SSE_DONE:
                            completed = True
                            break
                        err = _error_payload_message(data)
                        if err:
                            # Same policy as disconnect: paid-for partial is returned, flagged.
                            partial = "".join(parts)
                            if partial:
                                return partial + (
                                    f"\n\n[WARN] {label} ({model}) "
                                    f"stream error after partial content: {err}"
                                )
                            return f"[ERROR] {label} ({model}) {err}"
                        piece, fr = _delta_text(data)
                        if piece:
                            parts.append(piece)
                        if fr:
                            finish = fr
                            completed = True
    except Exception as exc:  # noqa: BLE001
        partial = "".join(parts)
        if completed and partial:
            # Completion state beats transport state (pass-2 Kimi): the model already
            # declared its end (finish_reason seen) — a hiccup in the finish->[DONE] gap
            # must not stamp a false "interrupted" WARN on a complete answer. Truncating
            # finish reasons still get their honest tail below.
            if _is_truncating(finish):
                return partial + f"\n\n[WARN] {label} ({model}) truncated: finish_reason={finish}"
            return partial
        if partial:
            # Paid-for tokens: return what arrived, flagged, instead of discarding it.
            return partial + f"\n\n[WARN] {label} ({model}) stream interrupted: {_exc_str(exc)}"
        return f"[ERROR] {label} ({model}) request failed: {_exc_str(exc)}"
    text = "".join(parts)
    if not text:
        # Typical cause: thinking consumed the whole max_tokens budget (finish_reason=length).
        return f"[ERROR] {label} ({model}) empty content (finish_reason={finish})"
    if _is_truncating(finish):
        # A cut answer must not look complete and authoritative.
        return text + f"\n\n[WARN] {label} ({model}) truncated: finish_reason={finish}"
    if not completed:
        # Clean EOF with no [DONE] and no finish_reason: silent-truncation guard.
        return text + f"\n\n[WARN] {label} ({model}) stream ended without finish_reason"
    return text


def _reasoning_on(effort) -> bool:
    """True unless the caller asked for no reasoning. Argument must ALREADY be normalised.

    This is an exact `!= "off"` test and deliberately stays one. Folding `_norm_effort` in
    here would be the wrong repair: it would make a leg that forgot to normalise LOOK fixed —
    its off-switch would start working — while its table lookup stayed case-sensitive, so
    "LOW" would still resolve to the leg's expensive default. That is half a fix wearing the
    costume of a whole one, and it would have hidden #2181 rather than surfaced it. Every
    caller normalises at its own entry; the cross-leg test in test_server.py is what notices
    when one does not.
    """
    return bool(effort) and effort != "off"


# Permanent per-provider effort ceilings (OPERATOR decision 2026-08-06, from a
# 4-round scored adjudication: Mistral ~0-for-5 on substantive claims; DeepSeek
# fabricated CRITICAL blockers for post-cutoff versions on #1732). These legs
# stay on the roster for convergence signal but never burn max thinking. The
# cap is a CEILING: a caller's lower request (e.g. "off") still wins.
#
# Governance note (panel #1735 review, Kimi): any panel opinion about changing
# THIS dict is conflicted — the panel would be adjudicating its own compute.
# Changes here are operator-only decisions; panel output about the cap is
# evidence, never approval.
#
# Economy verified by token measurement (2026-08-06, same fixed prompt):
#   Mistral  high=1771 completion tokens vs none/omitted=375/307  (~5x cheaper)
#   DeepSeek max=270 reasoning/609 total vs low=179/334           (~45% cheaper)
_EFFORT_CAP = {"DeepSeek": "low", "Mistral": "low"}
_EFFORT_RANK = {"off": 0, "minimal": 1, "low": 2, "medium": 3, "high": 4, "xhigh": 5, "max": 6}


def _cap_effort(provider: str, effort: str) -> str:
    # Normalize before ranking so "High"/" low " don't dodge or over-trip the
    # ceiling. Unknown strings rank as max — fail-CLOSED toward the cap: on a
    # cost ceiling the safe direction for garbage input is cheap, not expensive.
    effort = _norm_effort(effort)
    cap = _EFFORT_CAP.get(provider)
    if cap is None:
        return effort
    if _EFFORT_RANK.get(effort, _EFFORT_RANK["max"]) <= _EFFORT_RANK[cap]:
        return effort
    print(f"[effort-cap] {provider}: {effort!r} clamped to {cap!r}", flush=True)
    return cap


# Per-provider mapping of the panel's semantic effort → each API's own scale/ceiling.
_GROK_EFFORT = {
    "max": "high",
    "xhigh": "high",
    "high": "high",
    "medium": "medium",
    "low": "low",
    "minimal": "low",
}
# NOTE: "low"/"minimal" historically floored UP to "high" here, which silently
# defeated every economy request on this leg. With the permanent cap above,
# "low" must actually mean low ("low" is a live-verified valid value).
_DEEPSEEK_EFFORT = {
    "max": "max",
    "xhigh": "max",
    "high": "high",
    "medium": "high",
    "low": "low",
    "minimal": "low",
}


# Models live-verified to accept top-level reasoning_effort (absent ⇒ "low", so omitting it
# on a supported model silently degrades the leg — the #1431 regression: defaults bumped to
# grok-4.5 while the gate still said 4.3-only, running every panel Grok leg at LOW effort).
# Extend this tuple only after a live probe confirms the param doesn't 400.
_GROK_REASONING_MODELS = ("grok-4.3", "grok-4.5", "grok-4.6")
# grok-4.6 live-probed 2026-08-14: reasoning_effort=high accepted, 124
# reasoning tokens on a trivial prompt — the param is honored, not ignored.


def _grok_extra(model: str, effort: str) -> dict | None:
    """reasoning_effort extra_body for Grok, or None when gated off/unsupported.

    `effort` is normalised here because nothing downstream of this leg cleans it up — the
    #2181 hole, and the one `_glm_extra`'s docstring named as still open when #2180 shipped.
    Grok is uncapped, so `_cap_effort` never runs for it; without normalisation
    `_reasoning_on` read "OFF" as reasoning-ON and `_GROK_EFFORT.get("OFF", "high")` missed
    the table, so a request to switch thinking off ran the leg at its ceiling. Measured on
    `main` at 6c835ae7b before this change: "off" -> None, but "OFF" / " off " / "Off" ->
    {"reasoning_effort": "high"}.
    """
    effort = _norm_effort(effort)
    if not (_reasoning_on(effort) and any(v in model for v in _GROK_REASONING_MODELS)):
        return None
    return {"reasoning_effort": _GROK_EFFORT.get(effort, "high")}


# GLM models live-probed to accept top-level reasoning_effort WITH thinking enabled. Same
# discipline as _GROK_REASONING_MODELS: extend only after a probe confirms no 400, because a
# default bumped past this tuple drops the dial silently (the #1431 shape). Probed live
# 2026-09-11 on one fixed hard prompt, reasoning tokens billed by z.ai:
#     effort=max + thinking  -> 2695     effort=low + thinking -> 0     params omitted -> 1769
# So the param is HONORED, not merely tolerated, and a stale gate is not a no-op: it costs
# ~34% of the leg's thinking while still looking like it works. "low" disables thinking
# outright, which is why _EFFORT_CAP'd legs must not be pointed at this dial by accident.
# glm-5.3-flash (the cheap sibling) was probed the same day, accepts both params and echoes
# its own model ID back, so it is listed explicitly rather than caught by a loose match.
# EXACT membership, not a substring test. A substring gate answers True for ids that were
# never probed and are not in this tuple — "glm-5.30" contains "glm-5.3" — so the bump guard
# in test_default_models_pass_reasoning_gates could pass for a default nobody ever called.
# Exact match makes an unprobed id fall through to None: the leg keeps answering without its
# dial instead of taking a 400 (the leg lost outright for the round). Be honest about the
# trade: the None path is the QUIETER of the two, not the louder one — a 400 prints
# "[ERROR] GLM raised: ..." while a withheld dial prints nothing anywhere and only shows up
# as a weaker answer, which is the #1431 shape. It is chosen because it costs less, and the
# loud guard that covers the case that matters is test_default_models_pass_reasoning_gates
# (in test_server.py, not below), which reddens the moment a DEFAULT moves off this list. An
# explicit override to an unlisted id gets no such warning.
_GLM_REASONING_MODELS = ("glm-5.2", "glm-5.3", "glm-5.3-flash")

# glm-5.3 accepts a NARROWER set than glm-5.2 — the panel's semantic effort cannot be passed
# through raw. Probed live 2026-09-11 against glm-5.3, one request per value:
#     max -> 200 | high -> 200 | low -> 200 | medium -> 400 | xhigh -> 400
#     400 body: {"code":"1210","message":"This model always engages in thinking and cannot be
#                disabled; please use low, high, or max"}
# glm-5.2 answers 200 on "medium", so the pass-through that was correct for 5.2 turns into a
# DEAD LEG on 5.3 — the model bump, not the gate, is what breaks it.
#
# medium floors UP to high. Do NOT read that as "same as _DEEPSEEK_EFFORT": DeepSeek is in
# _EFFORT_CAP, so _cap_effort clamps its effort to "low" BEFORE that dict is consulted and its
# medium->high entry never reaches the wire. GLM is uncapped, so this one does. The choice is
# therefore a real standing surcharge on every medium request, taken deliberately: #1431 is
# the house injury (a leg silently running weaker than asked), and "low" is still available as
# the economy path for a caller who wants it.
#
# Unknown strings resolve to "max" for the same reason — an unrecognised effort must not reach
# the wire verbatim, and of the accepted values the expensive one is the one that cannot make
# the panel quieter. _cap_effort's "unknown ranks as max" comment is NOT the precedent here:
# that ranking is safe because a cap then clips it, and GLM has no cap.
#
# glm-5.2 is mapped by the same table, so an explicit glm-5.2 override now sends "high" where
# it used to send "medium" — dearer on a model that accepted the cheaper value. Accepted
# deliberately: one table per leg beats a per-version branch for a model that is no longer the
# default, and every value here is one glm-5.2 accepts.
_GLM_EFFORT = {
    "max": "max",
    "xhigh": "max",
    "high": "high",
    "medium": "high",
    "low": "low",
    "minimal": "low",
}
# The probed codomain (2026-09-11). Kept beside the table so the invariant
# `set(_GLM_EFFORT.values()) <= _GLM_ACCEPTED_EFFORTS` has one place to read, rather than a
# second copy of the value set living in a test.
_GLM_ACCEPTED_EFFORTS = frozenset({"low", "high", "max"})


def _glm_extra(model: str, effort: str) -> dict | None:
    """reasoning_effort + thinking extra_body for GLM, or None when gated off/unsupported.

    Top-level reasoning_effort takes effect only with thinking enabled, and omitting it does
    NOT guarantee max (the default is disputed), so send both explicitly. Gated to probed
    models: an unknown ID gets nothing rather than a 400 mid-panel.

    `effort` is normalised here because nothing downstream of this leg cleans it up:
    _cap_effort normalises too, but it is only CALLED from the capped providers' respond
    functions (DeepSeek, Mistral) and GLM is not one of them. Without it `_reasoning_on` — an
    exact `!= "off"` test — reads "OFF" as reasoning-on and the table miss sends "max",
    turning a request to switch thinking OFF into the most expensive setting on offer.

    GLM was NOT the only leg in that position, and this docstring never claimed it was: it
    named `_grok_extra` as still holed, which was #2181. That issue's own blast-radius
    reading ("uncapped legs only. Grok is the remaining one") was short by one — `_gemini_respond`
    is uncapped too and had the same hole, in a different shape. Both are closed now, and the
    shared `_norm_effort` is the single definition all of them call.
    """
    effort = _norm_effort(effort)
    if not (_reasoning_on(effort) and model in _GLM_REASONING_MODELS):
        return None
    return {
        "reasoning_effort": _GLM_EFFORT.get(effort, "max"),
        "thinking": {"type": "enabled"},
    }


def _glm_effort_codomain_is_probed() -> bool:
    """Every value the table can emit was probed against z.ai. Asserted by the suite."""
    return set(_GLM_EFFORT.values()) <= _GLM_ACCEPTED_EFFORTS


def _mistral_extra(model: str, effort: str) -> dict | None:
    """reasoning_effort extra_body for Mistral, or None when gated off/unsupported.

    The medium tier IS Mistral's reasoning tier (plain mistral-large is non-reasoning and
    400s on the param), so gate on the tier prefix — not a pinned version like the old
    "medium-3-5" gate, which went stale the moment #1431 bumped the default to medium-2604.

    Historically hardcoded "high" whenever reasoning was on — which silently
    defeated economy requests. Live probes 2026-08-06: the API 400s on
    reasoning_effort="low"/"medium"; "high" and "none" are the accepted values.
    Token measurement (same fixed prompt): high=1771 completion tokens,
    none=375, omitted=307 — so "none" ≈ omitted, both ~5x cheaper than high;
    absent does NOT default to high. Capped efforts send an EXPLICIT "none"
    (self-documenting in request logs; immune to a future absent⇒high change).

    Normalised here too, although `_mistral_respond` runs `_cap_effort` first and so already
    hands this function a canonical string. That upstream safety is BORROWED: it holds only
    while `_mistral_respond` keeps making that call, and this function cannot see whether it
    did. One line makes the guarantee local.

    An earlier draft justified the line by claiming that taking Mistral out of `_EFFORT_CAP`
    would re-open #2181 here "with no other edit anywhere". That is FALSE, and running it is
    how it was caught: `_cap_effort` normalises BEFORE it looks the provider up, so with the
    "Mistral" row deleted `_cap_effort("Mistral", "OFF")` still returns "off". Dropping the row
    changes the ceiling, not the normalisation. The line's real value is narrower — it survives
    the CALL going away, not the dict entry — and the test that pins it says so.
    """
    effort = _norm_effort(effort)
    if not (_reasoning_on(effort) and "mistral-medium" in model):
        return None
    if _EFFORT_RANK.get(effort, _EFFORT_RANK["max"]) <= _EFFORT_RANK["medium"]:
        return {"reasoning_effort": "none"}
    return {"reasoning_effort": "high"}


async def _grok_respond(
    system, prompt, model=GROK_DEFAULT, max_tokens=DEFAULT_MAX_TOKENS, effort="max"
) -> str:
    # Top-level reasoning_effort (none|low|medium|high); absent ⇒ "low". Gated to verified
    # models so an override can't 400. Reasoning tokens don't count against output.
    return await _chat_compat_respond(
        "Grok",
        GROK_API_BASE,
        "GROK_API_KEY",
        system,
        prompt,
        model,
        max_tokens,
        _grok_extra(model, effort),
    )


async def _deepseek_respond(
    system, prompt, model=DEEPSEEK_DEFAULT, max_tokens=DEFAULT_MAX_TOKENS, effort="max"
) -> str:
    # deepseek-v4-pro "Think Max": reasoning_effort + thinking enabled. Absent ⇒ "high" is
    # INHERITED, not measured here: no probe record accompanies it, and the leg answered HTTP
    # 402 Insufficient Balance on 2026-09-16, so it could not be re-checked. It matters
    # because "off" is implemented by omission on this leg — see
    # test_what_off_itself_sends_is_pinned_per_leg, which pins that and says why it was not
    # changed. Note "high" is one rung BELOW this table's ceiling, which is "max".
    # CoT bills toward max_tokens (keep ≤64K). Don't add logprobs or echo reasoning_content.
    effort = _cap_effort("DeepSeek", effort)
    extra = (
        {"reasoning_effort": _DEEPSEEK_EFFORT.get(effort, "max"), "thinking": {"type": "enabled"}}
        if (_reasoning_on(effort) and "deepseek-v4" in model)
        else None
    )
    return await _chat_compat_respond(
        "DeepSeek", DEEPSEEK_API_BASE, "DEEPSEEK_API_KEY", system, prompt, model, max_tokens, extra
    )


async def _glm_respond(
    system, prompt, model=GLM_DEFAULT, max_tokens=DEFAULT_MAX_TOKENS, effort="max"
) -> str:
    extra = _glm_extra(model, effort)
    return await _chat_compat_respond(
        "GLM", GLM_API_BASE, "ZAI_API_KEY", system, prompt, model, max_tokens, extra
    )


async def _kimi_respond(
    system, prompt, model=KIMI_DEFAULT, max_tokens=DEFAULT_MAX_TOKENS, effort="max"
) -> str:
    # kimi-k3 (like k2.7-code) forces full thinking — no dial, nothing to send.
    # NEVER send thinking={"type":"disabled"} — the one param that 400s on these models.
    return await _chat_compat_respond(
        "Kimi", KIMI_API_BASE, "MOONSHOT_API_KEY", system, prompt, model, max_tokens
    )


async def _mistral_respond(
    system, prompt, model=MISTRAL_DEFAULT, max_tokens=DEFAULT_MAX_TOKENS, effort="max"
) -> str:
    # mistral-medium-* is the REASONING tier. EU = the only non-US/China voice.
    # Permanently capped to low effort (see _EFFORT_CAP). Gate detail: _mistral_extra.
    effort = _cap_effort("Mistral", effort)
    return await _chat_compat_respond(
        "Mistral",
        MISTRAL_API_BASE,
        "MISTRAL_API_KEY",
        system,
        prompt,
        model,
        max_tokens,
        _mistral_extra(model, effort),
    )


# Registry: name -> (env var, coroutine fn, default model, cost). Add a provider
# by appending one row + (for OpenAI-compatible APIs) a one-line _*_respond wrapper.
_PROVIDERS = {
    "gemini": ("GEMINI_API_KEY", _gemini_respond, GEMINI_DEFAULT, "paid"),
    "openai": (None, _openai_respond, OPENAI_DEFAULT, "subscription"),
    "grok": ("GROK_API_KEY", _grok_respond, GROK_DEFAULT, "paid"),
    "deepseek": ("DEEPSEEK_API_KEY", _deepseek_respond, DEEPSEEK_DEFAULT, "paid"),
    "glm": ("ZAI_API_KEY", _glm_respond, GLM_DEFAULT, "paid"),
    "kimi": ("MOONSHOT_API_KEY", _kimi_respond, KIMI_DEFAULT, "paid"),
    "mistral": ("MISTRAL_API_KEY", _mistral_respond, MISTRAL_DEFAULT, "paid"),
}
_LABELS = {
    "gemini": "Gemini",
    "openai": "OpenAI",
    "grok": "Grok",
    "deepseek": "DeepSeek",
    "glm": "GLM",
    "kimi": "Kimi",
    "mistral": "Mistral",
}


def _available_models() -> list[str]:
    out = []
    for name, (env, *_rest) in _PROVIDERS.items():
        if env is None:
            if shutil.which("codex"):  # subscription leg: binary presence IS availability
                out.append(name)
        elif os.environ.get(env):
            out.append(name)
    return out


def _select_providers(providers: str | None) -> list[str]:
    avail = _available_models()
    if not providers:
        return avail
    want = {p.strip().lower() for p in providers.replace(",", " ").split()}
    return [p for p in avail if p in want]


# ---------------------------------------------------------------------------
# Live system state — the panel's own oracle
# ---------------------------------------------------------------------------
#
# Measured 2026-09-08/09 (transcript forensics, 12 wrong claims): 5 of 7 legs
# confirmed a wrong prior the author handed them as "verified", and 6 of 7
# endorsed a wrong reading of a PR body. A majority that re-derives the prompt's
# own arithmetic is CORRELATED with the prompt, not independent of it. The only
# cheap fix the panel found for itself: give every leg the same MEASURED state
# (`sibyl doctor state --brief`, ≤8 KB, content-hashed) and make each
# load-bearing claim either quote a line of it or wear a visible [UNVERIFIED].

PANEL_LEG_CONTRACT = (
    "For every load-bearing factual claim about the running system, quote the "
    "LIVE SYSTEM STATE line it rests on or tag it [UNVERIFIED]. A majority that "
    "re-derives the prompt's own arithmetic is not independent evidence."
)

# The brief's shape is a CONTRACT, mirrored here rather than imported: this tool
# is standalone and must not import sibyl. First line `LIVE STATE host=…
# measured=<iso>`, five `## <section>` headers, last line `sha256=<64 hex>`,
# ≤8192 bytes. See sibyl.doctor.state_brief.
STATE_MAX_BYTES = 8192
STATE_MAX_AGE_SECONDS = 6 * 3600
STATE_SECTIONS = ("flags", "units", "registry", "ledger", "calendar")

_STATE_MEASURED_RE = re.compile(r"\bmeasured=(\S+)")
_STATE_HEADER_RE = re.compile(r"^LIVE STATE host=\S+")
_STATE_SHA_RE = re.compile(r"^sha256=([0-9a-f]{64})$")
_STATE_UNAVAILABLE_PREFIX = "LIVE STATE UNAVAILABLE:"

# Tokens the renderer keeps OUT of its content hash: they are clocks, not facts,
# so a re-observation of unchanged state must not move the digest.
_STATE_HEADER_STAMPS: tuple[str, ...] = ("measured=",)
_STATE_SECTION_STAMPS: tuple[str, ...] = ("observed=", "db_now=", "now_utc=")


def _state_stamp(brief: str) -> tuple[str, str]:
    """``(measured_at, sha256)`` from a `sibyl doctor state --brief`; 'unknown' if absent."""
    lines = brief.strip().splitlines()
    measured = _STATE_MEASURED_RE.search(lines[0]) if lines else None
    sha = _STATE_SHA_RE.match(lines[-1].strip()) if lines else None
    return (measured.group(1) if measured else "unknown", sha.group(1) if sha else "unknown")


def _state_hashed_line(line: str, index: int) -> str:
    """The renderer's hashed form of one shown line (timestamps stripped).

    `split()`, not `split(" ")`: one double space anywhere in a header leaves an
    EMPTY token, which starts with none of the stamp prefixes, so the filter kept
    it and the rejoin reproduced the double space — every brief would then read
    as tampered with ("content hash does not match the footer"). The renderer
    collapses runs of whitespace for exactly this reason and derives its own
    hashed form by this same rule (`sibyl.doctor.state_brief.drop_stamps`);
    `testdata/state_brief_golden.*` pins the pair from both trees.
    """
    if index == 0:
        drop = _STATE_HEADER_STAMPS
    elif line.startswith("## "):
        drop = _STATE_SECTION_STAMPS
    else:
        return line
    return " ".join(t for t in line.split() if not t.startswith(drop))


def _state_digest(body_lines: list[str]) -> str:
    digest = hashlib.sha256()
    for index, line in enumerate(body_lines):
        digest.update(_state_hashed_line(line, index).encode("utf-8"))
        digest.update(b"\n")
    return digest.hexdigest()


def _state_age_seconds(measured_at: str) -> float | None:
    try:
        stamp = datetime.fromisoformat(measured_at)
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=UTC)
    return (datetime.now(UTC) - stamp).total_seconds()


def validate_state_brief(brief: str) -> tuple[str, str, str, str]:
    """``(status, reason, measured_at, sha)`` for a candidate brief.

    Status is VALID, STALE (structurally sound but older than six hours),
    INVALID (fails the contract) or UNAVAILABLE (the collector said so). Only
    the first two are shown to the legs AS STATE; nothing else was checked
    before — any non-blank string became a "LIVE SYSTEM STATE" block, the sha
    regex matched anywhere in it, and a caller could append whatever they liked
    after a valid footer.
    """
    text = brief.strip()
    lines = text.splitlines()
    if not lines:
        return ("INVALID", "empty", "unknown", "unknown")
    if lines[0].startswith(_STATE_UNAVAILABLE_PREFIX):
        return (
            "UNAVAILABLE",
            lines[0][len(_STATE_UNAVAILABLE_PREFIX) :].strip() or "no reason given",
            "unknown",
            "unknown",
        )
    # The RAW bytes, not `text`: the collector (`session_start_state.sh`) sizes
    # the file it read, so measuring the stripped copy here let leading/trailing
    # whitespace straddle the cap — the two gatekeepers would disagree about the
    # same brief, and the cap is a promise about the bytes that reach a prompt.
    size = len(brief.encode("utf-8"))
    if size > STATE_MAX_BYTES:
        return ("INVALID", f"{size} bytes over the {STATE_MAX_BYTES} cap", "unknown", "unknown")
    if not _STATE_HEADER_RE.match(lines[0]):
        return ("INVALID", "first line is not 'LIVE STATE host=<host>'", "unknown", "unknown")
    footer = _STATE_SHA_RE.match(lines[-1].strip())
    if footer is None:
        return ("INVALID", "last line is not 'sha256=<64 hex>'", "unknown", "unknown")
    sha = footer.group(1)
    measured_match = _STATE_MEASURED_RE.search(lines[0])
    if measured_match is None:
        return ("INVALID", "header carries no measured= stamp", "unknown", sha)
    measured_at = measured_match.group(1)
    present = [s for s in STATE_SECTIONS if any(ln.startswith(f"## {s} ") for ln in lines)]
    missing = [s for s in STATE_SECTIONS if s not in present]
    if missing:
        return ("INVALID", f"missing section(s): {', '.join(missing)}", measured_at, sha)
    recomputed = _state_digest(lines[:-1])
    if recomputed != sha:
        return ("INVALID", "content hash does not match the footer", measured_at, sha)
    age = _state_age_seconds(measured_at)
    if age is None:
        return ("INVALID", f"measured={measured_at} is not a timestamp", measured_at, sha)
    if age > STATE_MAX_AGE_SECONDS:
        return ("STALE", f"measured {age / 3600:.1f}h ago", measured_at, sha)
    return ("VALID", f"measured {max(age, 0.0) / 3600:.1f}h ago", measured_at, sha)


def _state_block(state_brief: str) -> str:
    """The block a leg sees, or the ONE line that says why there is no state."""
    status, reason, measured_at, sha = validate_state_brief(state_brief)
    if status in ("INVALID", "UNAVAILABLE"):
        # Never as facts: one line, clearly labelled, with nothing quotable in it.
        return f"LIVE SYSTEM STATE: {status} ({reason}) — treat every system fact as [UNVERIFIED]."
    label = "VALID" if status == "VALID" else "STALE"
    return (
        f"LIVE SYSTEM STATE ({label}, measured {measured_at}, {reason}, sha {sha}) — cite a "
        f"line from this block, or tag the claim [UNVERIFIED]:\n{state_brief.strip()}"
    )


def _with_live_state(system: str, state_brief: str) -> str:
    """Append the state block and the leg contract AFTER the system instructions.

    Prepending 7 KB of state pushed the persona and the task instructions into
    the middle of the prompt, which is where instructions are least reliably
    followed. Empty/blank `state_brief` returns `system` unchanged — no contract,
    no block — so a call without the oracle is byte-identical to the pre-oracle
    behaviour.
    """
    if not state_brief or not state_brief.strip():
        return system
    return f"{system}\n\n{_state_block(state_brief)}\n\n{PANEL_LEG_CONTRACT}"


def _state_note(state_brief: str) -> str:
    """Header suffix so the transcript records WHICH state the legs were shown."""
    if not state_brief or not state_brief.strip():
        return ""
    status, reason, measured_at, sha = validate_state_brief(state_brief)
    if status in ("INVALID", "UNAVAILABLE"):
        return f"  —  **State:** {status} ({reason}) — no state was shown to the legs"
    return f"  —  **State:** {status} sha {sha[:12]} measured {measured_at}"


def _state_quotable_lines(state_brief: str) -> list[str]:
    """Brief FACT lines: quoting one is evidence of having read the state.

    Headers do not count. The document header and the five `## <section>` lines
    carry the clocks and the summary counts, so `cited=true` was earnable by
    quoting a timestamp — which is exactly the "re-derived from the prompt's own
    text" behaviour the measurement exists to detect. Only body lines qualify.
    """
    status, _reason, _measured, _sha = validate_state_brief(state_brief)
    if status in ("INVALID", "UNAVAILABLE"):
        return []
    return [
        line.strip()
        for line in state_brief.strip().splitlines()[1:-1]
        if len(line.strip()) >= _STATE_MIN_QUOTE_CHARS and not line.startswith("## ")
    ]


#: Below this, a "quote" is a coincidence rather than a citation.
_STATE_MIN_QUOTE_CHARS = 16


def _leg_cited(answer: str, quotable: list[str]) -> bool:
    """Did this leg obey the contract — quote a state line, or tag [UNVERIFIED]?

    A MEASUREMENT, not enforcement. The contract was free text with no way to
    tell whether any leg followed it; recording the answer per leg is what makes
    the next round's "did the oracle help?" a number rather than an impression.
    """
    if "[UNVERIFIED]" in answer:
        return True
    return any(line in answer for line in quotable)


def _cited_suffix(answer: str, quotable: list[str], enabled: bool) -> str:
    return f"  —  cited={str(_leg_cited(answer, quotable)).lower()}" if enabled else ""


# ---------------------------------------------------------------------------
# Panel gather
# ---------------------------------------------------------------------------


async def _gather_panel(system, prompt, selected, models, effort) -> dict[str, str]:
    tasks: dict[str, object] = {}
    for name in selected:
        _env, fn, default_model, _cost = _PROVIDERS[name]
        tasks[_LABELS[name]] = fn(
            system, prompt, models.get(name, default_model), DEFAULT_MAX_TOKENS, effort
        )
    results = await asyncio.gather(*tasks.values(), return_exceptions=True)
    return {
        name: (res if isinstance(res, str) else f"[ERROR] {name} raised: {res!r}")
        for name, res in zip(tasks.keys(), results)
    }


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


@mcp.tool()
async def ask_gemini(
    prompt: str,
    system: str = "",
    model: str = GEMINI_DEFAULT,
    max_tokens: int = DEFAULT_MAX_TOKENS,
    thinking_level: str = "max",
) -> str:
    """Ask Gemini (PAID; default gemini-3.1-pro-preview, max thinking = thinkingLevel high)."""
    return await _gemini_respond(system, prompt, model, max_tokens, thinking_level)


@mcp.tool()
async def ask_openai(
    prompt: str,
    system: str = "",
    model: str = OPENAI_DEFAULT,
    max_tokens: int = DEFAULT_MAX_TOKENS,
    reasoning_effort: str = "max",
) -> str:
    """Ask OpenAI (SUBSCRIPTION via codex CLI; default gpt-6-luna, model_reasoning_effort=max)."""
    return await _openai_respond(system, prompt, model, max_tokens, reasoning_effort)


@mcp.tool()
async def ask_grok(
    prompt: str, system: str = "", model: str = GROK_DEFAULT, max_tokens: int = DEFAULT_MAX_TOKENS
) -> str:
    """Ask xAI Grok (PAID; default grok-4.6 flagship at reasoning_effort=high)."""
    return await _grok_respond(system, prompt, model, max_tokens)


@mcp.tool()
async def ask_deepseek(
    prompt: str,
    system: str = "",
    model: str = DEEPSEEK_DEFAULT,
    max_tokens: int = DEFAULT_MAX_TOKENS,
) -> str:
    """Ask DeepSeek (PAID, cheapest frontier; default deepseek-v4-pro. v4-flash is cheaper)."""
    return await _deepseek_respond(system, prompt, model, max_tokens)


@mcp.tool()
async def ask_glm(
    prompt: str, system: str = "", model: str = GLM_DEFAULT, max_tokens: int = DEFAULT_MAX_TOKENS
) -> str:
    """Ask z.ai GLM (PAID; OpenAI-compatible; default glm-5.3; glm-5.3-flash/glm-4.7 cheaper)."""
    return await _glm_respond(system, prompt, model, max_tokens)


@mcp.tool()
async def ask_kimi(
    prompt: str, system: str = "", model: str = KIMI_DEFAULT, max_tokens: int = DEFAULT_MAX_TOKENS
) -> str:
    """Ask Moonshot Kimi (PAID; OpenAI-compatible; default kimi-k3, always-on thinking)."""
    return await _kimi_respond(system, prompt, model, max_tokens)


@mcp.tool()
async def ask_mistral(
    prompt: str,
    system: str = "",
    model: str = MISTRAL_DEFAULT,
    max_tokens: int = DEFAULT_MAX_TOKENS,
) -> str:
    """Ask Mistral (PAID, EU; OpenAI-compatible; default mistral-medium-3.5 reasoning model)."""
    return await _mistral_respond(system, prompt, model, max_tokens)


@mcp.tool()
async def panel_consult(
    question: str,
    context: str = "",
    state_brief: str = "",
    providers: str = "",
    reasoning_effort: str = "max",
    gemini_model: str = GEMINI_DEFAULT,
    openai_model: str = OPENAI_DEFAULT,
    grok_model: str = GROK_DEFAULT,
    deepseek_model: str = DEEPSEEK_DEFAULT,
    glm_model: str = GLM_DEFAULT,
    kimi_model: str = KIMI_DEFAULT,
    mistral_model: str = MISTRAL_DEFAULT,
) -> str:
    """
    Consult external models on a question. One provider failing won't fail the panel.

    Args:
        question: The question.
        context: Optional context.
        state_brief: Optional `sibyl doctor state --brief` output. When given, every leg
                     is shown it as LIVE SYSTEM STATE and bound by the leg contract:
                     quote a line of it for each load-bearing claim, or tag [UNVERIFIED].
        providers: ECONOMY — comma list to limit which legs fire (e.g. "gemini,openai").
                   Empty = all configured. All paid; Gemini/DeepSeek are the cheapest legs.
        reasoning_effort: max | high | medium | low | off (default max; drives paid cost).
    """
    selected = _select_providers(providers)
    if not selected:
        return "[ERROR] No external models configured/selected. Set keys or widen `providers`."
    system = "Answer the question directly and specifically. Be concise but thorough."
    if context:
        system += f"\n\nContext: {context}"
    system = _with_live_state(system, state_brief)
    models = {
        "gemini": gemini_model,
        "openai": openai_model,
        "grok": grok_model,
        "deepseek": deepseek_model,
        "glm": glm_model,
        "kimi": kimi_model,
        "mistral": mistral_model,
    }
    answers = await _gather_panel(system, question, selected, models, reasoning_effort)
    quotable = _state_quotable_lines(state_brief)
    sections = [
        f"## External Consultation{_state_note(state_brief)}\n**Question:** {question}\n"
        f"**Providers:** {', '.join(answers)}"
    ]
    sections += [
        f"**{name}:**{_cited_suffix(ans, quotable, bool(quotable))}\n{ans}"
        for name, ans in answers.items()
    ]
    return "\n\n---\n\n".join(sections)


@mcp.tool()
async def panel_review(
    code: str,
    focus: str = "",
    context: str = "",
    state_brief: str = "",
    providers: str = "",
    reasoning_effort: str = "max",
    gemini_model: str = GEMINI_DEFAULT,
    openai_model: str = OPENAI_CODE_DEFAULT,
    grok_model: str = GROK_DEFAULT,
    deepseek_model: str = DEEPSEEK_DEFAULT,
    glm_model: str = GLM_DEFAULT,
    kimi_model: str = KIMI_DEFAULT,
    mistral_model: str = MISTRAL_DEFAULT,
) -> str:
    """
    Independent code reviews from external models. The OpenAI leg runs on the codex CLI
    subscription (gpt-6-luna). One provider failing won't fail the panel.

    Args:
        code: The code to review.
        focus: Optional focus area.
        context: Optional codebase context.
        state_brief: Optional `sibyl doctor state --brief` output. When given, every leg
                     is shown it as LIVE SYSTEM STATE and bound by the leg contract:
                     quote a line of it for each load-bearing claim, or tag [UNVERIFIED].
        providers: ECONOMY — comma list to limit which legs fire. Empty = all configured.
        reasoning_effort: max | high | medium | low | off (default max — strongest thinking).
    """
    selected = _select_providers(providers)
    if not selected:
        return "[ERROR] No external models configured/selected. Set keys or widen `providers`."
    system = (
        "You are a senior code reviewer. Provide specific, actionable feedback. "
        "For each issue: state the problem, why it matters, suggest a fix. "
        "Rate severity CRITICAL/HIGH/MEDIUM/LOW. If the code is good, say so."
    )
    if focus:
        system += f"\n\nFocus especially on: {focus}"
    if context:
        system += f"\n\nCodebase context: {context}"
    system = _with_live_state(system, state_brief)
    models = {
        "gemini": gemini_model,
        "openai": openai_model,
        "grok": grok_model,
        "deepseek": deepseek_model,
        "glm": glm_model,
        "kimi": kimi_model,
        "mistral": mistral_model,
    }
    reviews = await _gather_panel(
        system, f"Review this code:\n\n```\n{code}\n```", selected, models, reasoning_effort
    )
    quotable = _state_quotable_lines(state_brief)
    sections = [
        f"## External Code Reviews{'  —  **Focus:** ' + focus if focus else ''}"
        f"{_state_note(state_brief)}"
    ]
    sections += [
        f"### {name}{_cited_suffix(rev, quotable, bool(quotable))}\n\n{rev}"
        for name, rev in reviews.items()
    ]
    sections.append(
        "\n---\n*Claude Code reviews natively — reconcile these with your own analysis.*"
    )
    return "\n\n---\n\n".join(sections)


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
            providers[name] = {
                "cost": cost,
                "default_model": dm,
                "key": fp(os.environ.get(env, "")),
            }
    for name, cap in _EFFORT_CAP.items():
        if name in providers:
            providers[name]["effort_cap"] = cap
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


def main():
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
