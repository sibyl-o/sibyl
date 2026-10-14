"""Unit tests for the expert-panel MCP server's pure helpers + streaming client.

Run self-contained (the repo venv does not carry `mcp`):

    uv run --directory tools/mcp-expert-panel --with pytest python -m pytest test_server.py -q

Network-free: streaming paths are exercised through httpx.MockTransport with a
fake SSE wire, so the real client/parse/accumulate code runs end-to-end.
"""

from __future__ import annotations

import asyncio
import json
import pathlib
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import server

# ---------------------------------------------------------------------------
# _exc_str — blank str(exc) (httpx timeout classes) must never render blank
# ---------------------------------------------------------------------------


def test_exc_str_blank_message_shows_type_name():
    assert server._exc_str(httpx.ReadTimeout("")) == "ReadTimeout"


def test_exc_str_message_shows_type_and_message():
    assert server._exc_str(ValueError("boom")) == "ValueError: boom"


# ---------------------------------------------------------------------------
# _error_payload_message — provider error bodies, incl. Mistral's shapes
# ---------------------------------------------------------------------------


def test_error_payload_openai_style_dict():
    assert server._error_payload_message({"error": {"message": "quota exceeded"}}) == (
        "quota exceeded"
    )


def test_error_payload_error_as_string():
    assert server._error_payload_message({"error": "rate limited"}) == "rate limited"


def test_error_payload_mistral_401_detail():
    # api.mistral.ai auth failures: {"detail": "Unauthorized"} — no "error" key at all.
    assert server._error_payload_message({"detail": "Unauthorized"}) == "Unauthorized"


def test_error_payload_mistral_object_error():
    # Mistral capacity errors: {"object": "error", "message": "...", "type": "..."}
    body = {"object": "error", "message": "Service tier capacity exceeded", "type": "x"}
    assert server._error_payload_message(body) == "Service tier capacity exceeded"


def test_error_payload_none_for_normal_response():
    assert server._error_payload_message({"choices": [{"message": {"content": "hi"}}]}) is None


def test_error_payload_none_for_empty_dict():
    assert server._error_payload_message({}) is None


# ---------------------------------------------------------------------------
# _parse_sse_data — one SSE line -> dict chunk | DONE sentinel | None
# ---------------------------------------------------------------------------


def test_parse_sse_data_json_chunk():
    assert server._parse_sse_data('data: {"a": 1}') == {"a": 1}


def test_parse_sse_data_done_sentinel():
    assert server._parse_sse_data("data: [DONE]") is server._SSE_DONE


def test_parse_sse_data_ignores_blank_comment_event_lines():
    assert server._parse_sse_data("") is None
    assert server._parse_sse_data(": keep-alive") is None
    assert server._parse_sse_data("event: ping") is None


def test_parse_sse_data_ignores_malformed_json():
    assert server._parse_sse_data("data: {oops") is None


# ---------------------------------------------------------------------------
# _delta_text — extract answer text + finish_reason from one stream chunk
# ---------------------------------------------------------------------------


def _chunk(delta: dict, finish=None) -> dict:
    return {"choices": [{"delta": delta, "finish_reason": finish}]}


def test_delta_text_plain_string_content():
    assert server._delta_text(_chunk({"content": "hi"})) == ("hi", None)


def test_delta_text_typed_blocks_keep_only_text():
    # Mistral reasoning models stream content as typed blocks — drop thinking, keep text.
    blocks = [{"type": "thinking", "thinking": ["..."]}, {"type": "text", "text": "ans"}]
    assert server._delta_text(_chunk({"content": blocks})) == ("ans", None)


def test_delta_text_reasoning_content_is_ignored():
    # DeepSeek/GLM/Kimi/Grok stream thinking via delta.reasoning_content — not answer text.
    assert server._delta_text(_chunk({"reasoning_content": "mulling"})) == ("", None)


def test_delta_text_finish_reason_captured():
    assert server._delta_text(_chunk({}, finish="stop")) == ("", "stop")


def test_delta_text_empty_or_missing_choices():
    assert server._delta_text({"choices": []}) == ("", None)
    assert server._delta_text({"usage": {"total_tokens": 5}}) == ("", None)


# ---------------------------------------------------------------------------
# Reasoning-effort gates — #1431 bumped the defaults but not the gates
# ---------------------------------------------------------------------------


def test_grok_extra_45_gets_reasoning_effort():
    # grok-4.5 verified live 2026-07-23: accepts reasoning_effort (absent => "low").
    assert server._grok_extra("grok-4.5", "max") == {"reasoning_effort": "high"}


def test_grok_extra_43_still_gated_in():
    assert server._grok_extra("grok-4.3", "medium") == {"reasoning_effort": "medium"}


def test_grok_extra_off_and_unverified_models_send_nothing():
    assert server._grok_extra("grok-4.5", "off") is None
    assert server._grok_extra("grok-3", "max") is None


def test_mistral_extra_2604_gets_reasoning_effort():
    assert server._mistral_extra("mistral-medium-2604", "max") == {"reasoning_effort": "high"}


def test_mistral_extra_medium_3_5_still_gated_in():
    assert server._mistral_extra("mistral-medium-3-5", "high") == {"reasoning_effort": "high"}


def test_mistral_extra_non_medium_and_off_send_nothing():
    assert server._mistral_extra("mistral-large-2", "max") is None
    assert server._mistral_extra("mistral-medium-2604", "off") is None


def test_glm_extra_probed_models_get_effort_and_thinking():
    # Both params are required together: top-level reasoning_effort takes effect only with
    # thinking enabled. glm-5.3 probed live 2026-09-11 (2695 reasoning tokens at max vs 1769
    # with the params omitted, on one fixed prompt) — honored, not merely tolerated.
    for model in ("glm-5.2", "glm-5.3"):
        assert server._glm_extra(model, "max") == {
            "reasoning_effort": "max",
            "thinking": {"type": "enabled"},
        }


@pytest.mark.parametrize("model", ["glm-5.3", "glm-5.2", "glm-5.3-flash"])
@pytest.mark.parametrize(
    ("effort", "wire"),
    [
        ("max", "max"),
        ("xhigh", "max"),  # not an accepted z.ai value; 400s if passed through
        ("high", "high"),
        ("medium", "high"),  # ditto — and the standing surcharge is deliberate
        ("low", "low"),
        ("minimal", "low"),
    ],
)
def test_glm_extra_pins_every_semantic_effort_on_every_gated_model(model, effort, wire):
    # EVERY key, not a sample: a membership-only check lets a one-key rewrite (say max->low)
    # stay green while the leg silently runs weaker than asked — the #1431 shape this whole
    # class of test exists to prevent. glm-5.2 is included because the same table maps it.
    assert server._glm_extra(model, effort) == {
        "reasoning_effort": wire,
        "thinking": {"type": "enabled"},
    }


def test_glm_effort_table_can_only_emit_values_that_were_probed():
    # Two different assertions, and the second one IS a second copy of the set — deliberately.
    # The invariant is read from the module so it cannot go stale against the table; the
    # literal is a tamper-guard on _GLM_ACCEPTED_EFFORTS itself, since widening that frozenset
    # is the one edit that would make the invariant vacuously true. It pins nothing about what
    # z.ai accepts: that lives in the probe record, not in an assertion.
    assert server._glm_effort_codomain_is_probed()
    assert server._GLM_ACCEPTED_EFFORTS == {"low", "high", "max"}


@pytest.mark.parametrize("effort", ["OFF", "Off", " off ", ""])
def test_glm_extra_honours_a_request_to_turn_thinking_off_however_it_is_written(effort):
    # _reasoning_on is an exact `!= "off"` test and GLM never runs _cap_effort, so without
    # normalisation "OFF" reads as reasoning-ON and misses the table — sending "max", the
    # most expensive setting, in answer to a request to switch thinking off.
    #
    # What "off" buys on THIS leg is that the panel stops ASKING: no reasoning_effort and no
    # thinking key on the wire. It does not turn glm-5.3's thinking off — the 1210 body says
    # the model always thinks, and the 2026-09-11 probe billed 1769 reasoning tokens with both
    # params omitted. Only reasoning_effort="low" measured 0.
    assert server._glm_extra("glm-5.3", effort) is None


@pytest.mark.parametrize("effort", [" medium ", "MEDIUM", "Max", "LOW"])
def test_glm_extra_reads_case_and_whitespace_variants_as_the_effort_they_name(effort):
    expected = {"medium": "high", "max": "max", "low": "low"}[effort.strip().lower()]
    assert server._glm_extra("glm-5.3", effort)["reasoning_effort"] == expected


def test_glm_extra_never_sends_an_effort_zai_rejects():
    # The general guard: no input, recognised or not, may reach the wire as anything outside
    # the probed set. Passing the panel's "medium" through verbatim (correct for glm-5.2) is
    # a 400 on glm-5.3 — the whole leg lost for that round.
    for effort in ("max", "xhigh", "high", "medium", "low", "minimal", "off", "", "BOGUS", "  "):
        extra = server._glm_extra("glm-5.3", effort)
        if extra is not None:
            assert extra["reasoning_effort"] in server._GLM_ACCEPTED_EFFORTS, effort


@pytest.mark.parametrize("effort", ["BOGUS", "meduim", "turbo", "9"])
def test_glm_extra_pins_an_unrecognised_effort_to_the_expensive_end(effort):
    # Membership in the accepted set is NOT enough here: "high" and "low" are both accepted,
    # so `.get(effort, "max")` -> `.get(effort, "low")` is a one-word edit that leaves the
    # whole suite green while every typo'd effort silently runs the leg weaker than asked —
    # the #1431 injury exactly. The table's own comment calls unknown->max a deliberate
    # safety choice, so pin the value, not the set. Verified survivor before this test:
    # flipping the default to "high" passed 156/156.
    assert server._glm_extra("glm-5.3", effort)["reasoning_effort"] == "max"


def test_glm_extra_off_and_unprobed_models_send_nothing():
    # An unprobed ID sends nothing rather than risk a 400 that would kill the leg mid-panel.
    assert server._glm_extra("glm-5.3", "off") is None
    assert server._glm_extra("glm-4.6", "max") is None


def test_glm_extra_lists_the_probed_flash_sibling_in_full():
    # Probed 2026-09-11: glm-5.3-flash accepts both params. Assert the WHOLE dict — an
    # is-not-None assertion would survive a mutation that flipped thinking to disabled.
    assert server._glm_extra("glm-5.3-flash", "max") == {
        "reasoning_effort": "max",
        "thinking": {"type": "enabled"},
    }


def test_glm_extra_gate_is_exact_not_a_substring_match():
    # A substring gate answers True for ids nobody probed: "glm-5.30" contains "glm-5.3", so
    # a future default could satisfy the bump guard while never having been called once.
    assert "glm-5.30" not in server._GLM_REASONING_MODELS
    assert server._glm_extra("glm-5.30", "max") is None
    assert server._glm_extra("glm-5.3-preview", "max") is None


# ---------------------------------------------------------------------------
# #2181 — "off" is matched by EXACT string equality, so any other spelling of it
# missed the leg's table and resolved to that table's default: the leg's ceiling.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("effort", ["OFF", "Off", " off ", "oFf", "\toff\n", ""])
def test_grok_extra_honours_a_request_to_turn_thinking_off_however_it_is_written(effort):
    # The #2181 defect, measured on 6c835ae7b before the fix: "off" -> None, but every other
    # spelling -> {"reasoning_effort": "high"}. Grok is uncapped, so _cap_effort — the one
    # place that normalised — never ran for it.
    assert server._grok_extra("grok-4.6", effort) is None


@pytest.mark.parametrize("effort", [" medium ", "MEDIUM", "Low", "MINIMAL", "  max"])
def test_grok_extra_reads_case_and_whitespace_variants_as_the_effort_they_name(effort):
    # Normalising ONLY the off rung would leave the dearer half of the bug live: an
    # un-normalised "LOW" misses _GROK_EFFORT and resolves to the "high" default, which is
    # the leg's ceiling — an economy request answered at full price, silently.
    expected = {"medium": "medium", "low": "low", "minimal": "low", "max": "high"}[
        effort.strip().lower()
    ]
    assert server._grok_extra("grok-4.6", effort) == {"reasoning_effort": expected}


@pytest.mark.parametrize("effort", ["BOGUS", "meduim", "turbo", "9"])
def test_grok_extra_pins_an_unrecognised_effort_to_the_expensive_end(effort):
    # Pin the VALUE, not membership: "high" and "low" are both valid Grok values, so
    # `.get(effort, "high")` -> `.get(effort, "low")` is a one-word edit that would leave
    # every typo'd effort running the leg weaker than asked — the #1431 injury — with the
    # suite still green. Mirrors the equivalent GLM test above.
    assert server._grok_extra("grok-4.6", effort) == {"reasoning_effort": "high"}


def test_grok_extra_non_string_effort_stays_on_the_graceful_path():
    # A pure helper on a never-raises path must not AttributeError on a bad argument; an
    # unrecognised value resolves through the table's default instead.
    assert server._grok_extra("grok-4.6", None) is None
    assert server._grok_extra("grok-4.6", 3) == {"reasoning_effort": "high"}


@pytest.mark.parametrize("effort", ["off", "OFF", " off ", "Off"])
def test_gemini_sends_the_lowest_thinking_this_model_allows_when_asked_for_off(effort):
    # Gemini's half of #2181, which that issue's blast-radius reading missed. The old guard
    # was `if effort and effort != "off"`, so "off" was implemented by OMITTING
    # thinkingConfig — and omitting it does not disable thinking. Probed live 2026-09-16 on
    # gemini-3.1-pro-preview, one fixed prompt: omitted -> 114 thought tokens, not 0.
    # There is no off to send: thinkingBudget=0 on a 3.x model is HTTP 400 "Budget 0 is
    # invalid. This model only works in thinking mode." So "off" means the floor.
    assert server._gemini_thinking_config(server.GEMINI_DEFAULT, server._norm_effort(effort)) == {
        "thinkingLevel": "low"
    }


def test_gemini_25_override_still_gets_a_real_off_and_it_is_now_reachable():
    # The thinkingBudget=0 branch was dead from the day it was written: 996f2f9b9 (2026-06-28)
    # added it in the same commit that set GEMINI_DEFAULT to gemini-3.1-pro-preview, and its
    # only caller guarded `effort != "off"` — so `level == "off"` could never be true. 2.5
    # does support a real off, so the branch is correct; it was simply unreachable.
    assert server._gemini_thinking_config("gemini-2.5-flash", "off") == {"thinkingBudget": 0}
    assert server._gemini_thinking_config("gemini-2.5-flash", "max") == {"thinkingBudget": -1}


def test_gemini_never_sends_a_thinking_budget_of_zero_to_a_model_that_refuses_it():
    # Branch order is load-bearing: a 3.x model 400s on thinkingBudget=0 (probed), which
    # loses the leg for the whole round. No effort, recognised or not, may produce it.
    for effort in ("max", "xhigh", "high", "medium", "low", "minimal", "off", "", "BOGUS"):
        assert "thinkingBudget" not in server._gemini_thinking_config(server.GEMINI_DEFAULT, effort)


def test_gemini_does_not_answer_the_second_strongest_rung_at_its_weakest():
    # xhigh ranks ABOVE high in _EFFORT_RANK, and the old expression was
    # `"high" if level in ("high", "max") else "low"` — so the panel's second-strongest
    # effort ran this leg at its floor. No model bump was needed to cause it.
    assert server._EFFORT_RANK["xhigh"] > server._EFFORT_RANK["high"]
    assert server._gemini_thinking_config(server.GEMINI_DEFAULT, "xhigh") == {
        "thinkingLevel": "high"
    }


@pytest.mark.parametrize("effort", ["BOGUS", "meduim", "turbo"])
def test_gemini_pins_an_unrecognised_effort_to_the_expensive_end(effort):
    # Same reasoning as the Grok/GLM equivalents: "low" and "high" are both valid, so a
    # membership check alone would not notice the default being flipped to the quiet one.
    assert server._gemini_thinking_config(server.GEMINI_DEFAULT, effort) == {
        "thinkingLevel": "high"
    }


def test_gemini_level_table_can_only_emit_levels_that_were_probed():
    assert server._gemini_level_codomain_is_probed()
    assert server._GEMINI_ACCEPTED_LEVELS == {"low", "high"}


def test_gemini_codomain_check_survives_a_default_bumped_to_a_thinking_budget_model(monkeypatch):
    # The predicate asks _GEMINI_PROBED_MODEL, not GEMINI_DEFAULT, precisely so that a
    # default bumped onto a 2.5 id fails the bump guard (which names the problem) instead of
    # raising KeyError out of the codomain predicate (which does not).
    monkeypatch.setattr(server, "GEMINI_DEFAULT", "gemini-2.5-flash")
    assert server._gemini_level_codomain_is_probed()
    assert server.GEMINI_DEFAULT != server._GEMINI_PROBED_MODEL


def test_gemini_level_codomain_helper_can_say_no(monkeypatch):
    # The helper must be able to FAIL — a predicate that cannot return False is decoration.
    monkeypatch.setitem(server._GEMINI_THINKING_LEVEL, "max", "ultra")
    assert not server._gemini_level_codomain_is_probed()


@pytest.mark.parametrize("effort", ["OFF", " off ", "Off"])
def test_mistral_extra_is_locally_correct_not_merely_incidentally_safe(effort):
    # On the production path _mistral_respond runs _cap_effort first, so this leg was never
    # reachable with a non-canonical string and the wire test cannot tell whether the local
    # normalisation exists. That is precisely why this test does: removing the line leaves
    # the whole suite green (verified — mutation M9 survived before this test), while the
    # guarantee becomes a loan from the CALL in _mistral_respond. Not from _EFFORT_CAP: a
    # panel round claimed dropping the "Mistral" row would re-open #2181 here, and running it
    # refutes that — _cap_effort normalises before it looks the provider up, so with the row
    # gone _cap_effort("Mistral", "OFF") is still "off". What this line survives is the call
    # going away, not the dict entry.
    assert server._mistral_extra("mistral-medium-3.5", effort) is None


@pytest.mark.parametrize(
    ("effort", "wire"), [("MEDIUM", "none"), (" low ", "none"), ("HIGH", "high"), ("Max", "high")]
)
def test_mistral_extra_normalisation_is_pinned_above_the_off_rung_too(effort, wire):
    # Pinning only the off-spellings left half the line unheld: without the local
    # `_norm_effort`, "MEDIUM" misses _EFFORT_RANK, ranks as max, clears the medium bar and
    # sends "high" — an economy request answered at the only expensive value this API takes.
    assert server._mistral_extra("mistral-medium-2604", effort) == {"reasoning_effort": wire}


def test_dropping_the_mistral_cap_row_does_not_unnormalise_it(monkeypatch):
    # The refutation, pinned, so the corrected sentence in _mistral_extra's docstring cannot
    # drift back to the false one: normalisation is a property of CALLING _cap_effort, which
    # happens before the provider lookup, not of membership in _EFFORT_CAP.
    #
    # The first draft of THIS test was itself a tautology — it built the row-less dict and
    # then asserted only that "Mistral" was absent from it, never calling _cap_effort without
    # the row. It would have passed with the claim true or false. Actually remove the row.
    assert server._cap_effort("Mistral", "  OFF ") == "off"  # with the cap
    monkeypatch.setattr(
        server, "_EFFORT_CAP", {k: v for k, v in server._EFFORT_CAP.items() if k != "Mistral"}
    )
    assert "Mistral" not in server._EFFORT_CAP
    assert server._cap_effort("Mistral", "  OFF ") == "off"  # and without it
    assert server._cap_effort("Mistral", "MAX") == "max"  # the ceiling is what went, not this
    assert server._mistral_extra("mistral-medium-3.5", "  OFF ") is None


@pytest.mark.parametrize(
    ("effort", "wire"),
    [
        ("max", "high"),
        ("xhigh", "high"),
        ("high", "high"),
        ("medium", "none"),
        ("low", "none"),
        ("minimal", "none"),
    ],
)
def test_mistral_extra_pins_every_semantic_effort(effort, wire):
    # The panel named `return {"reasoning_effort": "none"}` -> `"low"` as a survivor and it
    # WAS one: test_a_dial_asked_for_at_max_actually_reaches_the_wire asserts only that the
    # key is truthy, and "low" is as truthy as "none". Per this leg's own probe record the
    # API 400s on "low"/"medium", so that one-word edit kills the leg on every capped call —
    # i.e. every call, since _EFFORT_CAP clamps this leg to low. Pin the VALUE, every rung.
    assert server._mistral_extra("mistral-medium-3.5", effort) == {"reasoning_effort": wire}


@pytest.mark.parametrize(
    ("effort", "wire"),
    [
        ("max", "high"),
        ("xhigh", "high"),
        ("high", "high"),
        ("medium", "medium"),
        ("low", "low"),
        ("minimal", "low"),
    ],
)
def test_grok_extra_pins_every_semantic_effort(effort, wire):
    # Same gap on Grok: the case/whitespace test above parametrises medium/low/minimal/max,
    # so `"xhigh": "high"` -> `"low"` and `"high": "high"` -> `"low"` both survived — the
    # #1431 injury, on the rungs a caller reaches for when they want the leg at full strength.
    assert server._grok_extra("grok-4.6", effort) == {"reasoning_effort": wire}


# The second id is an UNPROBED placeholder, present only to prove the branch is chosen by
# generation rather than by the one model id the probe used. It is deliberately not added to
# any gate: nothing here claims it exists.
@pytest.mark.parametrize("model", ["gemini-3.1-pro-preview", "gemini-9.9-unprobed"])
@pytest.mark.parametrize(
    ("effort", "level"),
    [
        ("max", "high"),
        ("xhigh", "high"),
        ("high", "high"),
        ("medium", "low"),
        ("low", "low"),
        ("minimal", "low"),
        ("off", "low"),
    ],
)
def test_gemini_pins_every_semantic_effort_on_the_thinking_level_branch(model, effort, level):
    # The gap four panel legs found independently, and every one of the seven rungs they
    # named DID survive when run: medium/low/high/minimal could each be flipped with the
    # suite 256/256 green, because the only Gemini assertions were off, xhigh, the unknown
    # fallback, and a {low, high} membership check — and both members satisfy membership.
    # This is the template test_glm_extra_pins_every_semantic_effort_on_every_gated_model
    # already sets for GLM; Gemini got the rewrite without it.
    assert server._gemini_thinking_config(model, effort) == {"thinkingLevel": level}


@pytest.mark.parametrize("model", ["gemini-2.5-flash", "gemini-2.5-pro", "gemini-2.0-flash"])
@pytest.mark.parametrize("effort", ["max", "xhigh", "high", "medium", "low", "minimal"])
def test_gemini_thinking_budget_branch_covers_both_legacy_generations(model, effort):
    # Deleting `or "2.0" in model` survived too: the only 2.x test drove gemini-2.5-flash, so
    # a 2.0 override would have fallen through to the thinkingLevel branch and sent a param
    # that generation does not take. Both generations, and every non-off rung, which on this
    # branch means dynamic max (-1) — the one thing that branch can say other than off.
    assert server._gemini_thinking_config(model, effort) == {"thinkingBudget": -1}
    assert server._gemini_thinking_config(model, "off") == {"thinkingBudget": 0}


def test_reasoning_on_is_an_exact_test_and_is_meant_to_stay_one():
    # Deliberate: folding _norm_effort in HERE would make a leg that forgot to normalise look
    # fixed (its off switch would start working) while its table lookup stayed case-sensitive,
    # so "LOW" would still resolve to that leg's expensive default. Half a fix wearing the
    # costume of a whole one. Pin the contract so a future tidy-up has to argue with it.
    assert server._reasoning_on("off") is False
    assert server._reasoning_on("OFF") is True
    assert server._reasoning_on("") is False
    assert server._norm_effort("  OFF\t") == "off"
    assert server._norm_effort(None) == ""
    assert server._norm_effort(7) == "7"


# ---------------------------------------------------------------------------
# _chat_compat_respond — real client code over a fake SSE wire
# ---------------------------------------------------------------------------


def _sse_bytes(*events: str) -> bytes:
    return b"".join(f"data: {e}\n\n".encode() for e in events)


def _install_transport(monkeypatch, handler):
    """Route server.py's AsyncClient through a MockTransport, keeping other kwargs."""
    transport = httpx.MockTransport(handler)
    real = httpx.AsyncClient

    def factory(**kw):
        kw.pop("transport", None)
        return real(transport=transport, **kw)

    monkeypatch.setattr(server.httpx, "AsyncClient", factory)


def _call(**overrides) -> str:
    kwargs = dict(
        label="Kimi",
        base="https://api.moonshot.ai/v1",
        key_env="MOONSHOT_API_KEY",
        system="",
        prompt="hi",
        model="kimi-k3",
    )
    kwargs.update(overrides)
    return asyncio.run(server._chat_compat_respond(**kwargs))


@pytest.fixture(autouse=True)
def _fake_key(monkeypatch):
    monkeypatch.setenv("MOONSHOT_API_KEY", "test-key")


def test_stream_happy_path_accumulates_deltas(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert body["stream"] is True
        events = [
            json.dumps(_chunk({"reasoning_content": "hmm"})),
            json.dumps(_chunk({"content": "Hello"})),
            json.dumps(_chunk({"content": " world"}, finish="stop")),
            "[DONE]",
        ]
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=_sse_bytes(*events)
        )

    _install_transport(monkeypatch, handler)
    assert _call() == "Hello world"


def test_stream_http_401_detail_reads_as_auth_error(monkeypatch):
    # The exact failure that masqueraded as "Unexpected Mistral response" 63 times.
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"detail": "Unauthorized"})

    _install_transport(monkeypatch, handler)
    out = _call(label="Mistral", model="mistral-medium-2604")
    assert out == "[ERROR] Mistral (mistral-medium-2604) HTTP 401: Unauthorized"


def test_stream_mid_stream_error_chunk_surfaces(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        events = [json.dumps({"error": {"message": "account suspended"}})]
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=_sse_bytes(*events)
        )

    _install_transport(monkeypatch, handler)
    assert _call() == "[ERROR] Kimi (kimi-k3) account suspended"


def test_stream_empty_content_reports_finish_reason(monkeypatch):
    # Thinking eats the whole max_tokens budget -> content empty, finish_reason=length.
    def handler(request: httpx.Request) -> httpx.Response:
        events = [
            json.dumps(_chunk({"reasoning_content": "endless thinking"})),
            json.dumps(_chunk({}, finish="length")),
            "[DONE]",
        ]
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=_sse_bytes(*events)
        )

    _install_transport(monkeypatch, handler)
    assert _call() == "[ERROR] Kimi (kimi-k3) empty content (finish_reason=length)"


def test_stream_disconnect_after_partial_returns_partial_with_warning(monkeypatch):
    class DyingStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield _sse_bytes(json.dumps(_chunk({"content": "partial answer"})))
            raise httpx.RemoteProtocolError("peer closed connection")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, stream=DyingStream()
        )

    _install_transport(monkeypatch, handler)
    out = _call()
    assert out.startswith("partial answer")
    assert "[WARN] Kimi (kimi-k3) stream interrupted: RemoteProtocolError" in out


def test_stream_disconnect_before_any_content_is_error_with_exc_type(monkeypatch):
    class DeadStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            raise httpx.ReadTimeout("")
            yield b""  # pragma: no cover

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, stream=DeadStream()
        )

    _install_transport(monkeypatch, handler)
    # The old blank "request failed: " must now name the exception class.
    assert _call() == "[ERROR] Kimi (kimi-k3) request failed: ReadTimeout"


def test_missing_key_short_circuits(monkeypatch):
    monkeypatch.delenv("MOONSHOT_API_KEY", raising=False)
    assert _call() == "[ERROR] MOONSHOT_API_KEY not set"


# ---------------------------------------------------------------------------
# Panel-review hardening (2026-07-23 review of this diff)
# ---------------------------------------------------------------------------


def test_error_payload_bypasses_chunks_with_choices():
    # A content chunk carrying stray top-level metadata (e.g. "detail") must NOT be
    # classified as an error — that would kill a healthy stream mid-flight.
    chunk = {"choices": [{"delta": {"content": "hi"}}], "detail": "trace-id-abc"}
    assert server._error_payload_message(chunk) is None


def test_error_payload_null_message_not_rendered_as_None():
    out = server._error_payload_message({"error": {"message": None}})
    assert out != "None"


def test_default_models_pass_reasoning_gates():
    # The #1431 regression detector: bumping a default model MUST keep the effort gate
    # open, or the leg silently degrades (Grok absent => "low"). This test fails loudly
    # at the moment of the bump instead.
    assert server._grok_extra(server.GROK_DEFAULT, "max") is not None
    assert server._mistral_extra(server.MISTRAL_DEFAULT, "max") is not None
    # GLM was the hole this guard did not cover: its gate was an inline "glm-5.2" in model,
    # unreachable from a test, so the 5.2 -> 5.3 bump would have degraded the leg in silence.
    assert server._glm_extra(server.GLM_DEFAULT, "max") is not None
    # OpenAI (codex CLI) has no model-gated extra_body, so its analogue of this gate is the
    # effort TABLE: the leg's default effort must survive it unclamped, every value the table
    # can emit must be one the probed model accepted, and the probe must have been run
    # against the model that is actually the default. A default bump with no re-probe — the
    # exact drift that left a sol-tier clamp in place — reddens here.
    assert server._codex_effort("max") == "max"
    assert server._codex_effort_codomain_is_probed()
    assert server.OPENAI_DEFAULT == server._CODEX_PROBED_MODEL
    assert server.OPENAI_CODE_DEFAULT == server._CODEX_PROBED_MODEL
    # Gemini had NO entry in this guard before #2181, because it had nothing to check: its
    # dial was an inline membership expression, not a table, so a default bump to a model
    # nobody probed was invisible here. Its analogue is now the same pair codex uses.
    assert server._gemini_level_codomain_is_probed()
    assert server.GEMINI_DEFAULT == server._GEMINI_PROBED_MODEL


def test_delta_text_null_text_block_is_safe():
    # {"type": "text", "text": null} must not TypeError the join (one malformed chunk
    # must not kill the leg).
    blocks = [{"type": "text", "text": None}, {"type": "text", "text": "ok"}]
    assert server._delta_text(_chunk({"content": blocks})) == ("ok", None)


def test_stream_mid_stream_error_after_partial_keeps_partial(monkeypatch):
    # Same policy as disconnect: paid-for tokens are returned, flagged — not discarded.
    def handler(request: httpx.Request) -> httpx.Response:
        events = [
            json.dumps(_chunk({"content": "half an answer"})),
            json.dumps({"error": {"message": "capacity exceeded"}}),
        ]
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=_sse_bytes(*events)
        )

    _install_transport(monkeypatch, handler)
    out = _call()
    assert out.startswith("half an answer")
    assert "[WARN] Kimi (kimi-k3) stream error after partial content: capacity exceeded" in out


def test_stream_length_truncation_with_content_warns(monkeypatch):
    # finish_reason=length with text = a truncated answer; must not look complete.
    def handler(request: httpx.Request) -> httpx.Response:
        events = [
            json.dumps(_chunk({"content": "truncated ans"}, finish="length")),
            "[DONE]",
        ]
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=_sse_bytes(*events)
        )

    _install_transport(monkeypatch, handler)
    out = _call()
    assert out.startswith("truncated ans")
    assert "[WARN] Kimi (kimi-k3) truncated: finish_reason=length" in out


def test_stream_eof_without_done_or_finish_warns(monkeypatch):
    # Clean TCP FIN mid-stream (no exception, no [DONE], no finish_reason) must not
    # return a truncated answer indistinguishable from a complete one.
    def handler(request: httpx.Request) -> httpx.Response:
        events = [json.dumps(_chunk({"content": "cut off"}))]
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=_sse_bytes(*events)
        )

    _install_transport(monkeypatch, handler)
    out = _call()
    assert out.startswith("cut off")
    assert "[WARN] Kimi (kimi-k3) stream ended without finish_reason" in out


def test_stream_finish_reason_without_done_is_complete(monkeypatch):
    # finish_reason present but no [DONE] frame = legitimate end, no warning.
    def handler(request: httpx.Request) -> httpx.Response:
        events = [json.dumps(_chunk({"content": "full answer"}, finish="stop"))]
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=_sse_bytes(*events)
        )

    _install_transport(monkeypatch, handler)
    assert _call() == "full answer"


def test_stream_redirect_status_is_error_not_empty_content(monkeypatch):
    # httpx does not follow redirects by default: a 301 would otherwise stream the
    # redirect body and end as a misleading "empty content".
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(301, headers={"location": "https://elsewhere"}, text="moved")

    _install_transport(monkeypatch, handler)
    assert _call() == "[ERROR] Kimi (kimi-k3) HTTP 301: moved"


def test_stream_http_error_empty_body_not_blank(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, content=b"")

    _install_transport(monkeypatch, handler)
    assert _call() == "[ERROR] Kimi (kimi-k3) HTTP 502: (empty response body)"


def test_error_payload_error_key_wins_even_with_choices():
    # DeepSeek pass-2: an explicit error envelope is unambiguous — must be detected even
    # if the frame also carries a choices array.
    frame = {"choices": [{"delta": {}}], "error": {"message": "boom"}}
    assert server._error_payload_message(frame) == "boom"


def test_error_payload_usage_tail_with_stray_detail_is_not_error():
    # Kimi pass-2: usage tails have choices: [] (falsy but PRESENT) — a stray trace
    # "detail" on one must not classify as a mid-stream error.
    frame = {"choices": [], "usage": {"total_tokens": 42}, "detail": "trace-id"}
    assert server._error_payload_message(frame) is None


def test_stream_tool_calls_finish_is_clean(monkeypatch):
    # GLM/Kimi pass-2: tool_calls/end_turn are legitimate completions — WARN only on
    # positive truncation evidence (length/max_tokens/content_filter).
    def handler(request: httpx.Request) -> httpx.Response:
        events = [json.dumps(_chunk({"content": "done"}, finish="tool_calls")), "[DONE]"]
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=_sse_bytes(*events)
        )

    _install_transport(monkeypatch, handler)
    assert _call() == "done"


def test_stream_uppercase_truncation_reason_still_warns(monkeypatch):
    # Case-normalized blacklist: a gateway shouting MAX_TOKENS is still truncation.
    def handler(request: httpx.Request) -> httpx.Response:
        events = [json.dumps(_chunk({"content": "cut"}, finish="MAX_TOKENS")), "[DONE]"]
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=_sse_bytes(*events)
        )

    _install_transport(monkeypatch, handler)
    out = _call()
    assert "[WARN] Kimi (kimi-k3) truncated: finish_reason=MAX_TOKENS" in out


def test_stream_disconnect_after_finish_stop_is_clean(monkeypatch):
    # Kimi pass-2 M1: the model declared completion (finish_reason=stop); a hiccup in
    # the finish->[DONE] gap must not stamp a false "interrupted" WARN on a full answer.
    class HiccupStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield _sse_bytes(json.dumps(_chunk({"content": "full answer"}, finish="stop")))
            raise httpx.RemoteProtocolError("dropped in the finish->DONE gap")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, stream=HiccupStream()
        )

    _install_transport(monkeypatch, handler)
    assert _call() == "full answer"


def test_stream_disconnect_after_finish_length_warns_truncated_not_interrupted(monkeypatch):
    # Completion state beats transport state: finish=length then disconnect is a
    # TRUNCATED answer, not an interrupted stream.
    class HiccupStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield _sse_bytes(json.dumps(_chunk({"content": "cut ans"}, finish="length")))
            raise httpx.RemoteProtocolError("dropped after finish")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, stream=HiccupStream()
        )

    _install_transport(monkeypatch, handler)
    out = _call()
    assert out.startswith("cut ans")
    assert "truncated: finish_reason=length" in out
    assert "stream interrupted" not in out


def test_stream_sends_accept_event_stream_header(monkeypatch):
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["accept"] = request.headers.get("accept")
        events = [json.dumps(_chunk({"content": "ok"}, finish="stop")), "[DONE]"]
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=_sse_bytes(*events)
        )

    _install_transport(monkeypatch, handler)
    assert _call() == "ok"
    assert seen["accept"] == "text/event-stream"


# ---------------------------------------------------------------------------
# Codex CLI leg (OpenAI via subscription) — pure helpers
# ---------------------------------------------------------------------------


def test_codex_effort_passes_through_supported_tiers():
    assert server._codex_effort("max") == "max"
    assert server._codex_effort("xhigh") == "xhigh"
    assert server._codex_effort("high") == "high"
    assert server._codex_effort("medium") == "medium"


def test_codex_effort_passes_probed_low_through():
    # Probed 2026-10-14, one `codex exec -m gpt-6-luna -c model_reasoning_effort=low`:
    # rc=0 (as gpt-6-astra did on 2026-09-15). Clamping a value the model accepts is the
    # #1431 shape — a leg running at an effort nobody asked for, with nothing printed anywhere.
    assert server._codex_effort("low") == "low"


def test_codex_effort_maps_sub_low_semantics_to_the_probed_floor():
    # Neither can be passed through. "minimal" is rejected with a 400 by the model (gpt-6-luna,
    # probed 2026-10-14: "Unsupported value: 'minimal' is not supported with the 'gpt-6-luna'
    # model"); "off" by the param schema (probed 2026-09-15). They get the cheapest rung the
    # panel deliberately uses, "low" — not luna's newly accepted "none" (a review leg with no
    # reasoning is a separate decision), and not the dearer "medium" they used to be raised to.
    assert server._codex_effort("minimal") == "low"
    assert server._codex_effort("off") == "low"


def test_codex_effort_clamps_empty_and_unknown_to_medium():
    # No intent to honour, and the string must never reach the wire verbatim (a 400 loses
    # the leg for the round). Not "max": this leg's quota is exhaustible.
    for effort in ("", None, "weird", "l0w", "none"):
        assert server._codex_effort(effort) == "medium"


def test_codex_effort_normalises_case_and_whitespace():
    # Nothing upstream cleans this leg's effort up — _cap_effort runs only for DeepSeek and
    # Mistral — so without the strip/lower "MAX" misses the table and silently degrades to
    # medium (the bug class #2180 closed for GLM). Tabs/newlines too: bare .strip() takes all
    # whitespace, and a .strip(" ") that only took spaces would pass a spaces-only test.
    assert server._codex_effort(" MAX ") == "max"
    assert server._codex_effort("\tMAX\n") == "max"
    assert server._codex_effort("Low") == "low"
    assert server._codex_effort("\r\nHigh\t") == "high"
    assert server._codex_effort("OFF") == "low"
    assert server._codex_effort("   ") == "medium"  # whitespace-only is not an asked rung


def test_codex_effort_non_string_stays_on_the_graceful_path():
    # A malformed argument must not raise out of a pure helper and cost the leg. str() routes
    # it to the unrecognised-key fallback: for a hashable non-string that restores what the
    # pre-PR `.get(effort or "", ...)` did, and for an unhashable one it is strictly new —
    # that lookup raised TypeError.
    for effort in (5, True, 3.5, ["max"], {"effort": "max"}):
        assert server._codex_effort(effort) == "medium"


def test_codex_effort_prints_when_it_substitutes(capsys):
    # The anti-#1431 mechanism: a substitution is never silent, on EVERY substituting path.
    # Asserting only the "off" line let three mutations through the 2026-09-15 round-2 panel
    # (OpenAI/Grok/DeepSeek/Kimi, R3): `if asked == "off"`, `if asked in {"off","minimal"}`,
    # and `if mapped != asked and asked in _CODEX_EFFORT` all kept that one line while going
    # silent on the unknown-string fallback — the path the comment calls the loud one.
    for effort, expect in (
        ("off", "[effort-map] OpenAI: 'off' -> 'low'"),
        ("minimal", "[effort-map] OpenAI: 'minimal' -> 'low'"),
        ("garbage", "[effort-map] OpenAI: 'garbage' -> 'medium'"),
        ("", "[effort-map] OpenAI: '' -> 'medium'"),
        (None, "[effort-map] OpenAI: None -> 'medium'"),
        (5, "[effort-map] OpenAI: 5 -> 'medium'"),
        # The RAW argument is logged, not the normalised key: a mis-cased sub-low rung must
        # show what the caller actually sent, or `{effort!r}` -> `{asked!r}` passes unseen.
        (" OFF ", "[effort-map] OpenAI: ' OFF ' -> 'low'"),
    ):
        server._codex_effort(effort)
        assert expect in capsys.readouterr().out


def test_codex_effort_is_silent_when_it_honours_the_request(capsys):
    # ... and a pass-through must NOT print, or the signal is noise. Case/whitespace-only
    # differences are honoured, not substituted, so they stay quiet too.
    for effort in ("max", "low", " MAX ", "Medium"):
        server._codex_effort(effort)
    assert capsys.readouterr().out == ""


def test_codex_effort_codomain_is_probed():
    # Every value this leg can send — table entries AND the unknown-string fallback — is one
    # the probed model returned rc=0 for. The invariant lives in server.py; this asserts it.
    assert server._codex_effort_codomain_is_probed()
    assert set(server._CODEX_EFFORT.values()) <= server._CODEX_ACCEPTED_EFFORTS
    assert server._codex_effort("no-such-effort") in server._CODEX_ACCEPTED_EFFORTS


def test_codex_effort_codomain_helper_can_say_no(monkeypatch):
    # The one mutation that survived the 2026-09-15 panel round (Grok, Q2): rewriting
    # _codex_effort_codomain_is_probed as `return True` passed the whole suite, because every
    # test either duplicated its checks inline or — like test_default_models_pass_reasoning
    # _gates — asserted only its truth. A guard that cannot fail is a rubber stamp, so drive
    # BOTH conjuncts to False.
    monkeypatch.setattr(server, "_CODEX_EFFORT", {**server._CODEX_EFFORT, "minimal": "minimal"})
    assert not server._codex_effort_codomain_is_probed()  # table value outside the licence
    monkeypatch.setattr(server, "_CODEX_EFFORT", {})  # every input now hits the fallback
    monkeypatch.setattr(server, "_CODEX_ACCEPTED_EFFORTS", frozenset({"max"}))
    assert not server._codex_effort_codomain_is_probed()  # fallback outside the licence


def test_probed_constants_are_pinned_not_merely_subset_checked():
    # A subset check can be satisfied by WIDENING the licence: adding an unprobed value to
    # _CODEX_ACCEPTED_EFFORTS, or a new key onto an already-probed value, reddens nothing
    # above. Both constants are policy, so both are pinned literally. The accepted set is the
    # model's own list, verbatim from gpt-6-luna's 400 (probed 2026-10-14): "Supported values
    # are: 'none', 'low', 'medium', 'high', 'xhigh', and 'max'". Changing either is then a
    # deliberate, visible act.
    assert server._CODEX_PROBED_MODEL == "gpt-6-luna"
    assert server._CODEX_ACCEPTED_EFFORTS == frozenset(
        {"none", "low", "medium", "high", "xhigh", "max"}
    )
    assert server._CODEX_EFFORT == {
        "max": "max",
        "xhigh": "xhigh",
        "high": "high",
        "medium": "medium",
        "low": "low",
        "minimal": "low",
        "off": "low",
    }


def test_codex_prompt_without_system_is_notice_then_prompt():
    out = server._codex_prompt("", "just the question")
    assert out == f"{server._CODEX_INPUT_NOTICE}\n\njust the question"


def test_codex_prompt_prepends_system_preamble():
    out = server._codex_prompt("be terse", "the question")
    assert out == f"<system>\nbe terse\n\n{server._CODEX_INPUT_NOTICE}\n</system>\n\nthe question"


def test_codex_prompt_says_the_payload_is_the_whole_input():
    # 2026-10-14, the first two gpt-6-luna panels: the leg answered "I can't review PR #2558
    # from this workspace: it is an empty scratch directory" and, on #2542, HOLD for the same
    # reason. The scratch cwd is empty BY DESIGN (_codex_argv: read-only sandbox, --ephemeral,
    # leg parity with the API legs); the model must be told so, every call, system or not.
    for system in ("", "be terse"):
        out = server._codex_prompt(system, "the payload")
        assert "empty" in server._CODEX_INPUT_NOTICE and "complete" in server._CODEX_INPUT_NOTICE
        assert server._CODEX_INPUT_NOTICE in out
        assert out.endswith("the payload")


def test_codex_argv_shape():
    argv = server._codex_argv("/opt/homebrew/bin/codex", "gpt-6-luna", "max", "/tmp/s", "/tmp/o")
    assert argv == [
        "/opt/homebrew/bin/codex",
        "exec",
        "-m",
        "gpt-6-luna",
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
    assert server._stderr_tail(b"\xff\xfeok").endswith("ok")  # undecodable bytes replaced


# ---------------------------------------------------------------------------
# _openai_respond — codex exec subprocess wrapper (mocked, no real codex)
# ---------------------------------------------------------------------------


class _FakeCodexProc:
    def __init__(self, exit_code: int, stderr: bytes, delay: float = 0.0):
        self.returncode: int | None = None  # None while "running", like the real API
        self._exit_code = exit_code
        self._stderr = stderr
        self._delay = delay
        self.stdin_payload: bytes | None = None
        self.killed = False  # .kill() fallback fired
        self.killed_by_group = False  # os.killpg path fired (via the fake in _install_codex)
        self.waited = False  # reaped — the no-zombie pin
        self.pid = 4242424

    async def communicate(self, input: bytes | None = None):
        self.stdin_payload = input
        if self._delay:
            await asyncio.sleep(self._delay)
        self.returncode = self._exit_code
        return b"", self._stderr

    def kill(self):
        self.killed = True
        self.returncode = -9

    async def wait(self):
        self.waited = True
        return self.returncode


def _install_codex(
    monkeypatch, *, returncode=0, stderr=b"", answer="pong", delay=0.0, killpg_ok=False
):
    """Fake `codex` on PATH + create_subprocess_exec; writes `answer` to the -o file.

    os.killpg is ALWAYS faked (recorded in calls["killpg"]) — never a live syscall
    with the fake pid. Default raises ProcessLookupError to exercise the .kill()
    fallback; killpg_ok=True simulates a successful group kill.
    """
    proc = _FakeCodexProc(returncode, stderr, delay)
    calls: dict = {"killpg": []}

    async def fake_exec(*argv, **kwargs):
        calls["argv"] = list(argv)
        calls["kwargs"] = kwargs
        if answer is not None:
            pathlib.Path(argv[argv.index("-o") + 1]).write_text(answer)
        return proc

    def fake_killpg(pgid, sig):
        calls["killpg"].append((pgid, sig))
        if not killpg_ok:
            raise ProcessLookupError
        proc.killed_by_group = True
        proc.returncode = -9

    monkeypatch.setattr(server.shutil, "which", lambda _name: "/fake/bin/codex")
    monkeypatch.setattr(server.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(server.os, "killpg", fake_killpg)
    return proc, calls


def _openai_call(**overrides) -> str:
    kwargs = dict(system="sys", prompt="ping")
    kwargs.update(overrides)
    return asyncio.run(server._openai_respond(**kwargs))


def test_codex_respond_success_reads_last_message_file(monkeypatch):
    _proc, calls = _install_codex(monkeypatch, answer="pong from luna\n")
    assert _openai_call() == "pong from luna"
    argv = calls["argv"]
    assert argv[0] == "/fake/bin/codex"
    assert argv[argv.index("-m") + 1] == "gpt-6-luna"
    assert "--ephemeral" in argv and "read-only" in argv and argv[-1] == "-"
    assert "model_reasoning_effort=max" in argv  # default effort


def test_codex_respond_pipes_system_and_prompt_via_stdin(monkeypatch):
    proc, _calls = _install_codex(monkeypatch)
    _openai_call(system="be terse", prompt="the q")
    # The input notice reaches the WIRE, not just the helper (2026-10-14, gpt-6-luna).
    assert proc.stdin_payload == (
        f"<system>\nbe terse\n\n{server._CODEX_INPUT_NOTICE}\n</system>\n\nthe q".encode()
    )


def test_codex_respond_runs_in_isolated_scratch_cwd(monkeypatch):
    _proc, calls = _install_codex(monkeypatch)
    _openai_call()
    argv, kwargs = calls["argv"], calls["kwargs"]
    scratch = argv[argv.index("-C") + 1]
    assert kwargs["cwd"] == scratch
    assert kwargs["start_new_session"] is True
    assert "panel-codex-" in scratch  # per-call temp dir, not the repo
    # stdio pins: stdout=PIPE would reintroduce JSONL parsing / deadlock risk silently.
    assert kwargs["stdin"] is server.asyncio.subprocess.PIPE
    assert kwargs["stdout"] is server.asyncio.subprocess.DEVNULL
    assert kwargs["stderr"] is server.asyncio.subprocess.PIPE


def test_codex_respond_missing_binary_is_loud_error(monkeypatch):
    monkeypatch.setattr(server.shutil, "which", lambda _name: None)
    assert _openai_call() == "[ERROR] codex CLI not found on PATH"


def test_codex_respond_nonzero_exit_reports_stderr_tail(monkeypatch):
    _install_codex(monkeypatch, returncode=1, stderr=b"error: not logged in\n", answer=None)
    out = _openai_call()
    assert out == "[ERROR] OpenAI (gpt-6-luna) codex exit 1: error: not logged in"


def test_codex_respond_empty_output_on_success_is_error(monkeypatch):
    _install_codex(monkeypatch, answer=None)  # exit 0 but no last-message file
    assert _openai_call() == "[ERROR] OpenAI (gpt-6-luna) empty response (exit 0)"


def test_codex_respond_timeout_kills_and_reaps(monkeypatch):
    proc, calls = _install_codex(monkeypatch, delay=5.0)  # killpg raises -> .kill() fallback
    monkeypatch.setattr(server, "STREAM_TOTAL_TIMEOUT", 0.05)
    out = _openai_call()
    assert "timed out" in out and out.startswith("[ERROR] OpenAI (gpt-6-luna)")
    assert calls["killpg"] == [(proc.pid, server.signal.SIGKILL)]
    assert proc.killed and proc.waited  # fallback fired, zombie reaped


def test_codex_respond_timeout_group_kill_success_skips_fallback(monkeypatch):
    proc, calls = _install_codex(monkeypatch, delay=5.0, killpg_ok=True)
    monkeypatch.setattr(server, "STREAM_TOTAL_TIMEOUT", 0.05)
    out = _openai_call()
    assert "timed out" in out
    assert calls["killpg"] == [(proc.pid, server.signal.SIGKILL)]
    assert proc.killed_by_group and not proc.killed and proc.waited


def test_codex_respond_unexpected_error_reaps_process(monkeypatch):
    # A non-timeout failure mid-communicate must not orphan a live codex (panel
    # review 2026-08-04: the original except-path returned without killing).
    proc, _calls = _install_codex(monkeypatch)

    async def boom(input=None):
        raise RuntimeError("event loop hiccup")

    proc.communicate = boom
    out = _openai_call()
    assert out == (
        "[ERROR] OpenAI (gpt-6-luna) codex request failed: RuntimeError: event loop hiccup"
    )
    assert proc.killed and proc.waited  # reaped on the unexpected-exception path too


def test_codex_respond_effort_flows_into_argv(monkeypatch):
    # End-to-end, not just the pure helper: what the child process actually receives.
    _proc, calls = _install_codex(monkeypatch)
    _openai_call(effort="low")
    assert "model_reasoning_effort=low" in calls["argv"]  # probed-valid, passes through


def test_codex_respond_unknown_effort_never_reaches_the_child_verbatim(monkeypatch):
    _proc, calls = _install_codex(monkeypatch)
    _openai_call(effort="turbo")
    assert "model_reasoning_effort=turbo" not in calls["argv"]
    assert "model_reasoning_effort=medium" in calls["argv"]  # clamped


def test_codex_env_scrubs_billable_key(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-live-would-bill")
    monkeypatch.setenv("PANEL_TEST_HARMLESS", "keep")
    env = server._codex_env()
    assert "OPENAI_API_KEY" not in env
    assert env["PANEL_TEST_HARMLESS"] == "keep"  # inheritance otherwise intact


def test_codex_respond_child_env_never_carries_the_key(monkeypatch):
    # THE runtime no-spend pin: even with the key exported in the parent env, the
    # codex child must not receive it (codex may prefer an env key over its login).
    monkeypatch.setenv("OPENAI_API_KEY", "sk-live-would-bill")
    _proc, calls = _install_codex(monkeypatch)
    _openai_call()
    child_env = calls["kwargs"]["env"]
    assert child_env is not None and "OPENAI_API_KEY" not in child_env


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
    assert default == "gpt-6-luna"
    assert cost == "subscription"


def test_status_payload_openai_has_no_key_fingerprint(monkeypatch):
    monkeypatch.setattr(server.shutil, "which", lambda _name: "/fake/bin/codex")
    entry = server._status_payload()["providers"]["openai"]
    assert entry == {
        "cost": "subscription",
        "default_model": "gpt-6-luna",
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


def test_server_source_cannot_read_the_openai_api_key():
    # The no-spend guarantee, scoped to READ/SEND paths: the key may be NAMED (the
    # child-env denylist needs the literal), but nothing may read its value or talk
    # to the paid API host. (Re-scoped 2026-08-04: the original "never name the key"
    # grep would have rejected the env-scrub fix itself.)
    src = pathlib.Path(server.__file__).read_text()
    assert 'environ.get("OPENAI_API_KEY"' not in src
    assert 'environ["OPENAI_API_KEY"]' not in src
    assert "api.openai.com" not in src
    assert "OPENAI_API_BASE" not in src
    assert "OPENAI_API_KEY" not in server._KEY_NAMES
    assert "OPENAI_API_KEY" in server._CODEX_ENV_DENYLIST


# ---------------------------------------------------------------------------
# Live system state in the panel prompt (state_brief + the per-leg contract)
# ---------------------------------------------------------------------------
#
# Measured 2026-09-08/09: 5 of 7 legs confirmed a wrong prior handed to them as
# "verified"; 6 of 7 endorsed a wrong reading of a PR body. The fix is to show
# every leg the same measured state and bind each claim to a line of it.
#
# The brief below is REAL output from `sibyl doctor state --brief` (regenerated
# 2026-09-10), footer included — a hand-written approximation could not exercise
# the digest recomputation, which is the check that makes tampering detectable.
# Only the `measured=` stamp is substituted, which is itself the proof that the
# renderer keeps clocks out of its content hash.

_SHA = "d02483f629b087ea5c34429ac7eff9b585b15466b3b091c095b215f9e1ff5b28"
_BRIEF_BODY = (
    (pathlib.Path(__file__).parent / "testdata" / "state_brief_body.txt").read_text().rstrip("\n")
)

# A WHOLE line: the contract asks a leg to quote the line its claim rests on,
# and "verbatim" is what makes the measurement unambiguous.
_QUOTABLE = (
    "crypto rows=1000 settled=900 open=100 quar=0 oldest_open=- newest_pred=- "
    "live_settle=2026-09-10T10:00Z recon_settle=-"
)


def _brief(*, age_hours: float = 0.5, body: str | None = None, sha: str = _SHA) -> str:
    measured = datetime.now(UTC) - timedelta(hours=age_hours)
    return (
        f"LIVE STATE host=gmk measured={measured.isoformat()} sections=5 cap_bytes=8192\n"
        f"{body if body is not None else _BRIEF_BODY}\n"
        f"sha256={sha}\n"
    )


def _capture_legs(monkeypatch, answers: dict[str, str] | None = None):
    """Route the panel to fake legs and capture the system context they got."""
    seen: dict[str, str] = {}

    async def fake_gather(system, prompt, selected, models, effort):
        seen["system"] = system
        seen["prompt"] = prompt
        return dict(answers) if answers else {"Gemini": "leg answer"}

    monkeypatch.setattr(server, "_gather_panel", fake_gather)
    monkeypatch.setattr(server, "_select_providers", lambda providers: ["gemini"])
    return seen


# -- validation -------------------------------------------------------------


def test_a_fresh_real_brief_validates_including_its_digest():
    status, reason, measured, sha = server.validate_state_brief(_brief())
    assert status == "VALID", reason
    assert sha == _SHA
    assert measured.startswith("20")


def test_only_the_measured_stamp_moves_between_two_reads_of_one_state():
    """The renderer keeps clocks out of the content hash; the bridge must too,
    or every brief older than one second would read as tampered with."""
    a, b = _brief(age_hours=0.1), _brief(age_hours=1.0)
    assert a != b
    assert server.validate_state_brief(a)[3] == server.validate_state_brief(b)[3] == _SHA
    assert server.validate_state_brief(b)[0] == "VALID"


def test_a_brief_older_than_six_hours_is_stale_not_valid():
    status, reason, _measured, sha = server.validate_state_brief(_brief(age_hours=7))
    assert status == "STALE"
    assert "7.0h ago" in reason
    assert sha == _SHA


@pytest.mark.parametrize(
    "brief,needle",
    [
        ("", "empty"),
        ("some prose a caller passed in", "first line is not"),
        (_brief().replace("open=100", "open=999"), "content hash does not match"),
        (_brief() + "and one more thing: nfl has never settled\n", "last line is not"),
        (_brief(sha="0" * 64), "content hash does not match"),
        (_brief(sha="notahash"), "last line is not"),
        (
            _brief(body="\n".join(_BRIEF_BODY.splitlines()[:6])),
            "missing section(s): registry, ledger, calendar",
        ),
        (_brief(body=_BRIEF_BODY + "\n" + "x" * 9000), "over the 8192 cap"),
    ],
)
def test_a_brief_that_fails_the_contract_is_invalid(brief, needle):
    status, reason, _measured, _sha = server.validate_state_brief(brief)
    assert status == "INVALID"
    assert needle in reason


def test_the_collectors_unavailable_line_is_recognised_not_parsed_as_state():
    status, reason, _m, _s = server.validate_state_brief(
        "LIVE STATE UNAVAILABLE: timed out after 20s — gmk facts are UNVERIFIED this session."
    )
    assert status == "UNAVAILABLE"
    assert "timed out after 20s" in reason


# -- injection --------------------------------------------------------------


def test_panel_review_appends_the_block_after_the_system_instructions(monkeypatch):
    """R6/Gemini. Prepending 7 KB of state pushed the persona and the task into
    the MIDDLE of the prompt, where instructions are least reliably followed."""
    seen = _capture_legs(monkeypatch)
    brief = _brief()
    out = asyncio.run(server.panel_review(code="x = 1", focus="units", state_brief=brief))
    system = seen["system"]
    assert system.startswith("You are a senior code reviewer")
    assert "Focus especially on: units" in system
    assert system.index("You are a senior code reviewer") < system.index("LIVE SYSTEM STATE")
    assert system.rstrip().endswith(server.PANEL_LEG_CONTRACT)
    assert _QUOTABLE in system
    assert "LIVE SYSTEM STATE (VALID, measured " in system
    assert f"sha {_SHA})" in system
    assert f"**State:** VALID sha {_SHA[:12]}" in out


def test_panel_consult_appends_the_block_after_the_system_instructions(monkeypatch):
    seen = _capture_legs(monkeypatch)
    out = asyncio.run(
        server.panel_consult(question="is nfl settling?", context="ctx", state_brief=_brief())
    )
    system = seen["system"]
    assert system.startswith("Answer the question directly")
    assert "Context: ctx" in system
    assert system.index("Context: ctx") < system.index("LIVE SYSTEM STATE")
    assert system.rstrip().endswith(server.PANEL_LEG_CONTRACT)
    assert seen["prompt"] == "is nfl settling?"
    assert f"**State:** VALID sha {_SHA[:12]}" in out


def test_a_stale_brief_is_shown_but_labelled(monkeypatch):
    seen = _capture_legs(monkeypatch)
    out = asyncio.run(server.panel_consult(question="q", state_brief=_brief(age_hours=9)))
    assert "LIVE SYSTEM STATE (STALE, measured " in seen["system"]
    assert _QUOTABLE in seen["system"], "stale state is still state; it is labelled, not withheld"
    assert "**State:** STALE" in out


@pytest.mark.parametrize(
    "brief",
    [
        "some prose a caller passed in",
        _brief().replace("open=100", "open=999"),
        "LIVE STATE UNAVAILABLE: ssh timed out",
    ],
)
def test_an_invalid_brief_is_injected_as_one_labelled_line_never_as_facts(monkeypatch, brief):
    """R6/OpenAI. ANY non-blank string became a LIVE SYSTEM STATE block: the sha
    regex matched anywhere, and a caller could append after a valid footer."""
    seen = _capture_legs(monkeypatch)
    asyncio.run(server.panel_consult(question="q", state_brief=brief))
    system = seen["system"]
    block = [ln for ln in system.splitlines() if ln.startswith("LIVE SYSTEM STATE")]
    assert len(block) == 1
    assert block[0].startswith(("LIVE SYSTEM STATE: INVALID", "LIVE SYSTEM STATE: UNAVAILABLE"))
    assert "treat every system fact as [UNVERIFIED]" in block[0]
    assert "open=999" not in system and "some prose a caller" not in system
    assert system.rstrip().endswith(server.PANEL_LEG_CONTRACT)


def test_panel_review_without_state_brief_has_no_block_and_no_contract(monkeypatch):
    seen = _capture_legs(monkeypatch)
    out = asyncio.run(server.panel_review(code="x = 1", focus="units"))
    system = seen["system"]
    assert "LIVE SYSTEM STATE" not in system
    assert server.PANEL_LEG_CONTRACT not in system
    assert "[UNVERIFIED]" not in system
    assert system.startswith("You are a senior code reviewer")
    assert "**State:**" not in out
    assert "cited=" not in out


def test_panel_consult_without_state_brief_is_unchanged(monkeypatch):
    seen = _capture_legs(monkeypatch)
    asyncio.run(server.panel_consult(question="q", context="ctx"))
    assert seen["system"] == (
        "Answer the question directly and specifically. Be concise but thorough.\n\nContext: ctx"
    )


def test_blank_state_brief_is_identity():
    assert server._with_live_state("sys", "") == "sys"
    assert server._with_live_state("sys", "   \n") == "sys"
    assert server._state_note("") == ""


def test_state_stamp_reads_first_and_last_line_or_unknown():
    measured, sha = server._state_stamp(_brief())
    assert sha == _SHA and measured.startswith("20")
    assert server._state_stamp("no stamp here") == ("unknown", "unknown")
    assert server._state_stamp("LIVE STATE host=h\nsha256=short\n") == ("unknown", "unknown")


# -- the contract, and whether anyone kept it -------------------------------


def test_contract_text_is_the_registered_wording():
    assert server.PANEL_LEG_CONTRACT == (
        "For every load-bearing factual claim about the running system, quote the "
        "LIVE SYSTEM STATE line it rests on or tag it [UNVERIFIED]. A majority that "
        "re-derives the prompt's own arithmetic is not independent evidence."
    )


def test_each_leg_is_measured_for_whether_it_cited_the_state(monkeypatch):
    """R16. The contract was free text with no measurement of whether the legs
    obeyed it, so "did the oracle help?" could only ever be an impression."""
    seen = _capture_legs(
        monkeypatch,
        answers={
            "Gemini": f"The ledger says `{_QUOTABLE}` so crypto is settling.",
            "OpenAI": "I believe crypto stopped settling in July [UNVERIFIED].",
            "Grok": "Crypto stopped settling in July. This is well known.",
        },
    )
    out = asyncio.run(server.panel_consult(question="q", state_brief=_brief()))
    assert seen["system"].endswith(server.PANEL_LEG_CONTRACT)
    assert "**Gemini:**  —  cited=true" in out
    assert "**OpenAI:**  —  cited=true" in out, "[UNVERIFIED] is the other half of the contract"
    assert "**Grok:**  —  cited=false" in out


def test_panel_review_records_cited_per_leg(monkeypatch):
    _capture_legs(
        monkeypatch,
        answers={"Gemini": f"line: {_QUOTABLE}", "Grok": "no evidence offered"},
    )
    out = asyncio.run(server.panel_review(code="x = 1", state_brief=_brief()))
    assert "### Gemini  —  cited=true" in out
    assert "### Grok  —  cited=false" in out


def test_a_short_coincidental_line_is_not_counted_as_a_citation():
    quotable = server._state_quotable_lines(_brief())
    assert all(len(line) >= 16 for line in quotable)
    assert "sha256=" not in "".join(quotable), "the footer is not a fact to cite"
    assert not server._leg_cited("crypto", quotable)
    assert server._leg_cited(f"per the brief: {_QUOTABLE}", quotable)


def test_an_invalid_brief_leaves_nothing_quotable():
    assert server._state_quotable_lines("some prose") == []
    assert server._state_quotable_lines("LIVE STATE UNAVAILABLE: ssh timed out") == []


def test_a_header_or_a_section_stamp_is_not_a_citation():
    """A14. `[:-1]` dropped only the footer, so the document header and the five
    `## <section>` lines stayed quotable — `cited=true` was earnable by quoting a
    CLOCK, which is the "re-derived from the prompt's own text" behaviour this
    measurement exists to detect. Only body lines are facts about the fleet."""
    brief = _brief()
    quotable = server._state_quotable_lines(brief)
    lines = brief.strip().splitlines()
    headers = [ln for ln in lines if ln.startswith("## ")]
    assert len(headers) == 5
    assert lines[0] not in quotable
    assert not any(h in quotable for h in headers)
    assert not server._leg_cited(f"the state says: {lines[0]}", quotable)
    assert not server._leg_cited(f"the state says: {headers[0]}", quotable)
    assert server._leg_cited(f"per the brief: {_QUOTABLE}", quotable)


# -- the cross-tree golden pin ----------------------------------------------
#
# The (b) ruling: KEEP the digest recomputation (it is the only check here that
# binds CONTENT rather than shape — a model can re-emit a brief with the middle
# 3 KB of unit lines dropped "to save tokens" and pass every structural check),
# on condition that a renderer change reds a test at CHANGE time.
#
# `_BRIEF_BODY` above cannot do that: it is a static capture living in THIS
# tree, so a renderer change leaves it green while every live brief goes
# INVALID. Not silently — `_state_note` stamps "**State:** INVALID (content hash
# does not match the footer)" into every panel response, so drift is loud in
# every transcript — but never at the moment of the change.
#
# So: ONE artifact, `testdata/state_brief_golden.{json,txt}`, asserted from both
# trees. `tests/unit/doctor/test_state_brief.py::TestGoldenPin` asserts the
# renderer reproduces the .txt byte-for-byte from the .json findings; the test
# below asserts THIS tree's independent reconstruction of the hashed lines
# reproduces that same footer. Change either side alone and one of the two reds.

_GOLDEN = (pathlib.Path(__file__).parent / "testdata" / "state_brief_golden.txt").read_text()


def _restamped_golden(age_hours: float = 0.5) -> str:
    """The golden brief with a fresh `measured=` — the stamp is not hashed, so
    re-stamping it must leave the footer valid. That is the same property the
    renderer claims, checked from the consumer's side."""
    measured = (datetime.now(UTC) - timedelta(hours=age_hours)).isoformat()
    lines = _GOLDEN.strip().splitlines()
    lines[0] = " ".join(
        f"measured={measured}" if t.startswith("measured=") else t for t in lines[0].split(" ")
    )
    return "\n".join(lines) + "\n"


def test_the_renderer_side_golden_validates_here_digest_included():
    status, reason, measured, sha = server.validate_state_brief(_restamped_golden())
    assert status == "VALID", reason
    assert sha == _GOLDEN.strip().splitlines()[-1].removeprefix("sha256=")
    assert measured.startswith("20")


def test_the_golden_carries_an_empty_observation_stamp():
    """O2. With `observed_at` empty the shown header still carries an
    `observed=` token; the renderer drops it and collapses the space it leaves,
    and this tree has to do exactly the same or the brief reads as tampered."""
    (flags_header,) = [ln for ln in _GOLDEN.splitlines() if ln.startswith("## flags ")]
    assert " observed= OK " in flags_header
    assert server._state_hashed_line(flags_header, 1).startswith("## flags OK ")
    assert server.validate_state_brief(_restamped_golden())[0] == "VALID"


def test_a_run_of_whitespace_in_a_header_is_normalised_not_kept_as_an_empty_token():
    """O2, the mechanism: `split(" ")` on a double space yields an EMPTY token,
    which starts with none of the stamp prefixes — so the filter kept it, the
    rejoin reproduced the double space, and every brief went INVALID."""
    line = "## ledger observed=t  db_now=x  OK db=1"
    assert server._state_hashed_line(line, 1) == "## ledger OK db=1"


def test_the_cap_is_measured_on_the_bytes_handed_over_not_a_stripped_copy():
    """A12. The collector (`session_start_state.sh`) sizes the FILE it read;
    this sized `brief.strip()`, so leading/trailing whitespace straddled the cap
    and the two gatekeepers could disagree about the same brief."""
    valid = _brief()
    pad = server.STATE_MAX_BYTES - len(valid.encode("utf-8"))
    assert pad > 0, "the fixture must start under the cap"
    oversized = " " * (pad + 1) + valid
    assert len(oversized.encode("utf-8")) > server.STATE_MAX_BYTES
    assert server.validate_state_brief(valid)[0] == "VALID"
    status, reason, _m, _s = server.validate_state_brief(oversized)
    assert status == "INVALID"
    assert f"over the {server.STATE_MAX_BYTES} cap" in reason


# ---------------------------------------------------------------------------
# #2181, the durable half: the contract asserted at the WIRE, over every leg the
# registry knows about, by driving the real _gather_panel. The pure-helper tests
# above pin the legs that were broken; these pin the ones that are not, and the
# one that gets added next.
# ---------------------------------------------------------------------------

# Derived from the registry, not typed out: a leg added to _PROVIDERS without normalising its
# effort is covered the moment it exists. `openai` is the codex CLI — a subprocess, not an
# httpx call — so it cannot be driven through MockTransport; its equivalent coverage is
# test_codex_effort_normalises_case_and_whitespace and
# test_codex_respond_unknown_effort_never_reaches_the_child_verbatim, and the test below
# makes that exclusion an assertion rather than a silent gap.
_WIRE_LEGS = tuple(n for n in server._PROVIDERS if n != "openai")
_OFF_SPELLINGS = ["OFF", "Off", " off ", "oFf", "\toff\n"]


def _wire_bodies(monkeypatch, provider: str, *efforts) -> list[dict]:
    """Drive the REAL respond coroutine once per effort; return the JSON bodies it sent.

    ONE transport install for the whole call. Installing it twice nests the factory and the
    OUTER one's `transport=` wins, so the second install's handler never runs: the requests go
    on landing in the FIRST closure's list, and the second closure's list stays empty. That
    produced "expected one request, got 0" on every leg including the dial-less one, i.e. a
    harness fault wearing the costume of a universal product bug. Worth the paragraph: the
    failure looked exactly like the thing under test.
    """
    sent: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        if "generativelanguage" in str(request.url):
            return httpx.Response(
                200, json={"candidates": [{"content": {"parts": [{"text": "ok"}]}}]}
            )
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_sse_bytes(json.dumps(_chunk({"content": "ok"}, finish="stop")), "[DONE]"),
        )

    for key in server._KEY_NAMES:
        monkeypatch.setenv(key, "test-key")
    _install_transport(monkeypatch, handler)
    for effort in efforts:
        before = len(sent)
        asyncio.run(server._gather_panel("", "hi", [provider], {}, effort))
        assert len(sent) == before + 1, f"{provider}/{effort!r}: {len(sent) - before} requests"
    return sent


@pytest.mark.parametrize("effort", _OFF_SPELLINGS)
@pytest.mark.parametrize("provider", _WIRE_LEGS)
def test_every_spelling_of_off_puts_the_same_bytes_on_the_wire_as_canonical_off(
    monkeypatch, provider, effort
):
    """Spelling-invariance, and ONLY that. The previous name — "no leg reads a request for
    off as a request for thinking" — claimed more than this test holds and more than the code
    does: on Gemini "off" puts {"thinkingLevel": "low"} on the wire, which the 2026-09-16
    probe measured at ~112 thought tokens, and on the chat-compat legs it omits the dial,
    which on GLM measured 1769. What "off" buys is spelling-invariant, not thinking-free.

    Leg-agnostic on purpose: it knows nothing about reasoning_effort, thinkingConfig or
    thinking, so it keeps holding when a leg's dial is renamed and it covers a leg added
    after it was written. #2181 was exactly this invariant failing on one leg while the
    suite stayed green, because every test of the effort tables called them with values that
    were already canonical.
    """
    variant, canonical = _wire_bodies(monkeypatch, provider, effort, "off")
    assert variant == canonical


@pytest.mark.parametrize("provider", _WIRE_LEGS)
def test_what_off_itself_sends_is_pinned_per_leg(monkeypatch, provider):
    """The equivalence test above is satisfiable by making every spelling equally WRONG.

    So pin the canonical value too, per leg, by name.

    Read the chat-compat assertions as a record of what the code does today, NOT as a claim
    that it is right. On those legs "off" is implemented by OMISSION — the extra is None, so
    `body.update(extra_body)` never runs and neither dial key reaches the wire — and omission
    is not off. It means "the panel stops asking", which is precisely the distinction
    test_glm_extra_honours_a_request_to_turn_thinking_off_however_it_is_written already draws
    for GLM on measured evidence: the 2026-09-11 probe billed 1769 reasoning tokens with the
    params omitted, and only reasoning_effort="low" measured 0.

    TWO legs are open, not one — an earlier draft of this docstring said "DeepSeek is the
    open one" while citing, three lines above, the measurement that convicts GLM.

    GLM is the MEASURED instance: `_glm_extra("glm-5.3", "off")` is None, and the 2026-09-11
    probe recorded beside `_GLM_REASONING_MODELS` says that configuration billed 1769
    reasoning tokens while `reasoning_effort="low"` billed 0. Nothing is missing to fix it.
    It is left alone because #2180 made that call deliberately and wrote down why — this PR
    is not the place to overturn another PR's recorded decision — not because the evidence is
    absent.

    DeepSeek is the UNMEASURED instance, raised by four panel legs against this PR and
    confirmed by tracing it: `_cap_effort("DeepSeek", "off")` returns "off" without printing
    (off is under the ceiling), `_reasoning_on("off")` is False, `extra` is None — and
    `_deepseek_respond`'s own comment says `absent => "high"`, which is one rung below that
    table's "max" ceiling, not at it. If that inherited sentence is true, a request for no
    thinking runs this leg near the top. It is NOT fixed here because the leg answered
    `[ERROR] DeepSeek (deepseek-v4-pro) HTTP 402: Insufficient Balance` to both panel rounds
    on 2026-09-16, so the probe that would license a floor-clamp cannot be run. Changing a
    provider's wire behaviour on the strength of one unverifiable comment is how #2181's own
    blast-radius claim came to be wrong. Filed separately; these assertions exist so the
    change is visible when someone does fix either leg.
    """
    (body,) = _wire_bodies(monkeypatch, provider, "off")
    if provider == "gemini":
        assert body["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "low"}
    else:
        assert "reasoning_effort" not in body
        assert "thinking" not in body


@pytest.mark.parametrize("provider", _WIRE_LEGS)
def test_a_dial_asked_for_at_max_actually_reaches_the_wire(monkeypatch, provider):
    """The two-sided test: a gate that says None to everything would pass every assertion
    above.

    Scope, stated because the previous wording ("each leg's dial is present iff the leg HAS
    one") was false: this holds for the legs _wire_bodies can drive. codex HAS a dial —
    _codex_effort maps all seven rungs and prints its substitutions — and is excluded from
    _WIRE_LEGS because it is a subprocess, not an httpx call. Its dial is pinned at the
    pure-function level only (test_codex_effort_* and _codex_argv), never at the wire.

    Among the legs this does drive: kimi has no dial at all (kimi-k3 forces full thinking and
    400s on thinking=disabled), gemini's dial is thinkingLevel rather than reasoning_effort,
    and DeepSeek/Mistral answer at their _EFFORT_CAP-clamped values — the cap doing its job,
    visibly.
    """
    (body,) = _wire_bodies(monkeypatch, provider, "max")
    if provider == "gemini":
        assert body["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "high"}
    elif provider == "kimi":
        assert "reasoning_effort" not in body
    else:
        # The VALUE, not truthiness. A truthiness assertion was the original here and it let
        # `_mistral_extra`'s "none" -> "low" through — a value this leg's API 400s on, so the
        # leg would be lost on every call with the suite green. Pinning the value also means
        # an _EFFORT_CAP row going missing reddens: DeepSeek and Mistral are at max here and
        # answer at their CAPPED wire values, which is the cap doing its job, visibly.
        assert body["reasoning_effort"] == _WIRE_AT_MAX[provider]


# What each chat-compat leg puts on the wire when the caller asks for max. DeepSeek and
# Mistral are clamped by _EFFORT_CAP (an operator decision, see that dict), so their entries
# are the CLAMPED values — remove a cap row and this table is what notices.
_WIRE_AT_MAX = {"grok": "high", "deepseek": "low", "glm": "max", "mistral": "none"}


def test_the_max_wire_table_covers_every_driven_leg_with_a_reasoning_effort_key():
    # Same anti-`testpaths` discipline as the registry check: a leg added with this dial must
    # force an entry here rather than silently skipping the value assertion.
    #
    # The two exclusions are excluded for OPPOSITE reasons and the old name conflated them:
    # gemini HAS a dial, under a different key (thinkingLevel), asserted inline in the value
    # test; kimi has no dial at all. codex is absent one level up, from _WIRE_LEGS itself.
    assert set(_WIRE_AT_MAX) == set(_WIRE_LEGS) - {"gemini", "kimi"}
    assert "gemini" in _WIRE_LEGS and "kimi" in _WIRE_LEGS  # excluded here, still driven
    assert "openai" not in _WIRE_LEGS  # excluded upstream: subprocess leg, cannot be driven


# What each driven leg puts on the wire when the caller names NO effort — "" after
# normalisation, from "", None, whitespace, or a falsy non-string. Measured, not assumed, and
# deliberately NOT uniform: three legs omit the dial, one clamps to its floor and turns
# reasoning ON, one sends an explicit off, one has no dial at all. None is "the dial key is
# absent"; a dict is the exact body subset that must be present.
_WIRE_UNNAMED = {
    "gemini": None,
    "grok": None,
    "glm": None,
    "kimi": None,
    "mistral": {"reasoning_effort": "none"},
    "deepseek": {"reasoning_effort": "low", "thinking": {"type": "enabled"}},
}


def test_the_unnamed_effort_table_covers_every_driven_leg():
    assert set(_WIRE_UNNAMED) == set(_WIRE_LEGS)


@pytest.mark.parametrize("effort", ["", None, "   ", "\t\n", 0, False, []])
@pytest.mark.parametrize("provider", _WIRE_LEGS)
def test_every_leg_pins_what_an_unnamed_effort_does(monkeypatch, provider, effort):
    """An effort nobody named is NOT read the same way by every leg, and two drafts of
    `_norm_effort`'s docstring claimed it was.

    The gap that let those drafts stand: the only empty-effort test drove gemini, and every
    off-spelling in `_OFF_SPELLINGS` is truthy. So the one case the summary sentence was
    about was the one case nothing on the wire held.

    The row that surprises: DeepSeek. "" is not a key in `_EFFORT_RANK`, so `_cap_effort`
    ranks it as max exactly like a typo, clamps it to the cap, prints
    `[effort-cap] DeepSeek: '' clamped to 'low'`, and the leg then sends
    `reasoning_effort="low"` with thinking enabled — reasoning ON, from an effort nobody
    asked for. Pinned rather than fixed: distinguishing "unnamed" from "garbage" belongs in
    `_cap_effort` and is a behaviour change on two legs, which this PR is not.
    """
    (body,) = _wire_bodies(monkeypatch, provider, effort)
    expected = _WIRE_UNNAMED[provider]
    if provider == "gemini":
        assert "thinkingConfig" not in body["generationConfig"]
    elif expected is None:
        assert "reasoning_effort" not in body
        assert "thinking" not in body
    else:
        assert {k: body.get(k) for k in expected} == expected


@pytest.mark.parametrize("effort", ["", None, "   ", "\t\n"])
def test_gemini_omits_the_dial_only_when_the_caller_names_no_effort(monkeypatch, effort):
    # `_gemini_respond`'s guard keeps one arm: falsy-after-normalisation means "send no
    # thinkingConfig and leave the dial to the model". Rewriting `if effort:` as `if True:`
    # survived the suite — no wire test drove an empty effort — so the one arm the fix
    # deliberately KEPT was the one arm nothing held. Whitespace-only counts as unnamed.
    (body,) = _wire_bodies(monkeypatch, "gemini", effort)
    assert "thinkingConfig" not in body["generationConfig"]
    assert body["generationConfig"]["maxOutputTokens"]


def test_cap_effort_says_out_loud_when_it_clamps(capsys):
    # Deleting this print survived the suite, while the sibling `[effort-map]` print in
    # _codex_effort is pinned by test_codex_effort_prints_when_it_substitutes. The claim the
    # print exists to satisfy is _codex_effort's own: "a leg running at an effort nobody
    # asked for, with nothing printed anywhere, is the #1431 injury." A clamp is exactly that.
    assert server._cap_effort("DeepSeek", "max") == "low"
    out = capsys.readouterr().out
    assert "[effort-cap]" in out and "DeepSeek" in out and "'low'" in out


def test_cap_effort_is_silent_when_it_honours_the_request(capsys):
    # ... and the two-sided half: a request at or under the ceiling, and any request on an
    # uncapped leg, must not print, or the signal is noise.
    assert server._cap_effort("DeepSeek", "low") == "low"
    assert server._cap_effort("Grok", "max") == "max"
    assert capsys.readouterr().out == ""


def test_the_wire_gate_accounts_for_every_provider_in_the_registry():
    # An allowlist that silently drops a provider is the `testpaths` trap: green, and
    # measuring nothing. Adding a leg must force a decision here.
    assert set(_WIRE_LEGS) | {"openai"} == set(server._PROVIDERS)
    assert set(_WIRE_LEGS) == set(server._PROVIDERS) - {"openai"}
