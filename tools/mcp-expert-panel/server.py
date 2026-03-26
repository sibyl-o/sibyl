"""
MCP Expert Panel — Multi-model orchestration server.

Enables structured conversations between Claude and Gemini,
acting as a panel of experts that can discuss, analyze, debate,
and synthesize insights on any topic.

Environment variables:
    ANTHROPIC_API_KEY  — Required for Claude API calls
    GEMINI_API_KEY     — Required for Gemini API calls

Usage (stdio, for Claude Code):
    uv run --directory /path/to/mcp-expert-panel python server.py
"""

from __future__ import annotations

import asyncio
import os
import time
from enum import Enum
from typing import Optional

import anthropic
import httpx
from mcp.server.fastmcp import FastMCP

# ---------------------------------------------------------------------------
# Server
# ---------------------------------------------------------------------------

mcp = FastMCP(
    "expert-panel",
    instructions=(
        "Multi-model expert panel server. Use these tools to orchestrate "
        "structured discussions between Claude and Gemini for richer analysis."
    ),
)

# ---------------------------------------------------------------------------
# Model clients
# ---------------------------------------------------------------------------

CLAUDE_DEFAULT = "claude-opus-4-20250514"
GEMINI_DEFAULT = "gemini-3-pro"
GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta"


async def _claude_respond(
    system: str,
    messages: list[dict],
    model: str = CLAUDE_DEFAULT,
    max_tokens: int = 4096,
) -> str:
    """Call the Claude Messages API."""
    client = anthropic.AsyncAnthropic()  # picks up ANTHROPIC_API_KEY from env
    try:
        resp = await client.messages.create(
            model=model,
            max_tokens=max_tokens,
            system=system,
            messages=messages,
        )
        return resp.content[0].text
    finally:
        await client.close()


async def _gemini_respond(
    system: str,
    contents: list[dict],
    model: str = GEMINI_DEFAULT,
    max_tokens: int = 4096,
) -> str:
    """Call the Gemini REST API directly via httpx (zero SDK dependency)."""
    api_key = os.environ.get("GEMINI_API_KEY", "")
    if not api_key:
        return "[ERROR] GEMINI_API_KEY not set"

    url = f"{GEMINI_API_BASE}/models/{model}:generateContent"
    body: dict = {
        "contents": contents,
        "generationConfig": {"maxOutputTokens": max_tokens},
    }
    if system:
        body["system_instruction"] = {"parts": [{"text": system}]}

    async with httpx.AsyncClient(timeout=120.0) as client:
        resp = await client.post(url, params={"key": api_key}, json=body)
        resp.raise_for_status()
        data = resp.json()

    try:
        return data["candidates"][0]["content"]["parts"][0]["text"]
    except (KeyError, IndexError):
        return f"[ERROR] Unexpected Gemini response: {data}"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _fmt_round(n: int, claude_text: str, gemini_text: str) -> str:
    return (
        f"### Round {n}\n\n"
        f"**Claude:**\n{claude_text}\n\n"
        f"**Gemini:**\n{gemini_text}"
    )


def _fmt_section(label: str, text: str) -> str:
    return f"### {label}\n\n{text}"


class PanelMode(str, Enum):
    parallel = "parallel"  # Both answer independently first, then react
    alternating = "alternating"  # Claude speaks, Gemini reacts, back and forth


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


@mcp.tool()
async def panel_discuss(
    topic: str,
    rounds: int = 2,
    context: str = "",
    mode: str = "parallel",
    claude_model: str = CLAUDE_DEFAULT,
    gemini_model: str = GEMINI_DEFAULT,
) -> str:
    """
    Multi-round expert panel discussion between Claude and Gemini.

    Args:
        topic: The topic or question to discuss.
        rounds: Number of discussion rounds (default 2).
        context: Optional context/instructions for the panelists.
        mode: 'parallel' (independent first takes, then react) or
              'alternating' (Claude→Gemini→Claude→...).
        claude_model: Claude model ID to use.
        gemini_model: Gemini model ID to use.
    """
    system = (
        "You are an expert panelist in a multi-model discussion. "
        "Be thoughtful, specific, and constructive. "
        "When responding to the other panelist, directly engage with their points — "
        "note where you agree, where you disagree, and add novel insights. "
        "Keep responses focused and substantive."
    )
    if context:
        system += f"\n\nAdditional context: {context}"

    sections: list[str] = []
    claude_msgs: list[dict] = []
    gemini_contents: list[dict] = []

    opening_prompt = f"Topic for discussion:\n\n{topic}\n\nShare your analysis and perspective."

    if mode == "parallel":
        # Round 1: both independently (parallel API calls)
        claude_msgs.append({"role": "user", "content": opening_prompt})
        gemini_contents.append({"role": "user", "parts": [{"text": opening_prompt}]})

        claude_r1, gemini_r1 = await asyncio.gather(
            _claude_respond(system, list(claude_msgs), claude_model),
            _gemini_respond(system, list(gemini_contents), gemini_model),
        )

        claude_msgs.append({"role": "assistant", "content": claude_r1})
        gemini_contents.append({"role": "model", "parts": [{"text": gemini_r1}]})

        sections.append(_fmt_round(1, claude_r1, gemini_r1))

        # Subsequent rounds: each sees the other's last response
        for r in range(2, rounds + 1):
            react_prompt_c = (
                f"Gemini's response:\n\n{gemini_contents[-1]['parts'][0]['text']}\n\n"
                "React to their points — agreements, disagreements, and new insights."
            )
            react_prompt_g = (
                f"Claude's response:\n\n{claude_msgs[-1]['content']}\n\n"
                "React to their points — agreements, disagreements, and new insights."
            )

            claude_msgs.append({"role": "user", "content": react_prompt_c})
            gemini_contents.append({"role": "user", "parts": [{"text": react_prompt_g}]})

            claude_rn, gemini_rn = await asyncio.gather(
                _claude_respond(system, list(claude_msgs), claude_model),
                _gemini_respond(system, list(gemini_contents), gemini_model),
            )

            claude_msgs.append({"role": "assistant", "content": claude_rn})
            gemini_contents.append({"role": "model", "parts": [{"text": gemini_rn}]})

            sections.append(_fmt_round(r, claude_rn, gemini_rn))

    else:  # alternating
        # Claude speaks first
        claude_msgs.append({"role": "user", "content": opening_prompt})
        claude_r = await _claude_respond(system, list(claude_msgs), claude_model)
        claude_msgs.append({"role": "assistant", "content": claude_r})

        last_claude = claude_r

        for r in range(1, rounds + 1):
            # Gemini reacts to Claude
            g_prompt = (
                f"Claude said:\n\n{last_claude}\n\n"
                "Respond with your perspective — agreements, disagreements, new insights."
                if r == 1
                else f"Claude responded:\n\n{last_claude}\n\n"
                "Continue the discussion — react and add new insights."
            )
            gemini_contents.append({"role": "user", "parts": [{"text": g_prompt}]})
            gemini_r = await _gemini_respond(system, list(gemini_contents), gemini_model)
            gemini_contents.append({"role": "model", "parts": [{"text": gemini_r}]})

            sections.append(_fmt_round(r, last_claude, gemini_r))

            if r < rounds:
                # Claude reacts to Gemini
                c_prompt = (
                    f"Gemini responded:\n\n{gemini_r}\n\n"
                    "Continue the discussion — react and add new insights."
                )
                claude_msgs.append({"role": "user", "content": c_prompt})
                claude_r = await _claude_respond(system, list(claude_msgs), claude_model)
                claude_msgs.append({"role": "assistant", "content": claude_r})
                last_claude = claude_r

    header = f"## Expert Panel Discussion\n**Topic:** {topic}\n**Mode:** {mode} | **Rounds:** {rounds}\n**Models:** Claude ({claude_model}) + Gemini ({gemini_model})\n"
    return header + "\n\n---\n\n".join([""] + sections)


@mcp.tool()
async def panel_analyze(
    content: str,
    question: str = "Analyze this thoroughly.",
    context: str = "",
    claude_model: str = CLAUDE_DEFAULT,
    gemini_model: str = GEMINI_DEFAULT,
) -> str:
    """
    Both models independently analyze content, then cross-examine each other's findings.

    Args:
        content: The code, text, design doc, or data to analyze.
        question: Specific question or analysis focus.
        context: Optional additional context for the analysis.
    """
    system = (
        "You are an expert analyst. Provide thorough, specific analysis. "
        "Focus on concrete observations, not generic advice."
    )
    if context:
        system += f"\n\nContext: {context}"

    prompt = f"{question}\n\n```\n{content}\n```"

    # Phase 1: Independent analysis (parallel)
    claude_analysis, gemini_analysis = await asyncio.gather(
        _claude_respond(system, [{"role": "user", "content": prompt}], claude_model),
        _gemini_respond(
            system,
            [{"role": "user", "parts": [{"text": prompt}]}],
            gemini_model,
        ),
    )

    # Phase 2: Cross-examination (parallel)
    cross_system = (
        "You previously analyzed some content. Now review the other expert's analysis. "
        "Identify: (1) important points they caught that you missed, "
        "(2) points where you disagree with their assessment, "
        "(3) a synthesized view combining both analyses."
    )

    cross_prompt_c = (
        f"Your analysis:\n{claude_analysis}\n\n"
        f"Gemini's analysis:\n{gemini_analysis}\n\n"
        "Provide your cross-examination."
    )
    cross_prompt_g = (
        f"Your analysis:\n{gemini_analysis}\n\n"
        f"Claude's analysis:\n{claude_analysis}\n\n"
        "Provide your cross-examination."
    )

    claude_cross, gemini_cross = await asyncio.gather(
        _claude_respond(
            cross_system,
            [{"role": "user", "content": cross_prompt_c}],
            claude_model,
        ),
        _gemini_respond(
            cross_system,
            [{"role": "user", "parts": [{"text": cross_prompt_g}]}],
            gemini_model,
        ),
    )

    return (
        f"## Expert Panel Analysis\n**Question:** {question}\n\n"
        f"---\n\n### Phase 1: Independent Analysis\n\n"
        f"**Claude:**\n{claude_analysis}\n\n"
        f"**Gemini:**\n{gemini_analysis}\n\n"
        f"---\n\n### Phase 2: Cross-Examination\n\n"
        f"**Claude's review of Gemini:**\n{claude_cross}\n\n"
        f"**Gemini's review of Claude:**\n{gemini_cross}"
    )


@mcp.tool()
async def panel_debate(
    proposition: str,
    context: str = "",
    claude_side: str = "for",
    rounds: int = 2,
    claude_model: str = CLAUDE_DEFAULT,
    gemini_model: str = GEMINI_DEFAULT,
) -> str:
    """
    Structured debate: one model argues for, the other against, then both synthesize.

    Args:
        proposition: The statement to debate.
        context: Optional background context.
        claude_side: 'for' or 'against' — which side Claude argues (Gemini takes the other).
        rounds: Number of argument/rebuttal rounds.
    """
    gemini_side = "against" if claude_side == "for" else "for"

    system_for = (
        "You are arguing FOR the following proposition. "
        "Make the strongest possible case with specific evidence and reasoning. "
        "This is a structured debate — be persuasive but intellectually honest."
    )
    system_against = (
        "You are arguing AGAINST the following proposition. "
        "Make the strongest possible case with specific evidence and reasoning. "
        "This is a structured debate — be persuasive but intellectually honest."
    )
    if context:
        system_for += f"\n\nContext: {context}"
        system_against += f"\n\nContext: {context}"

    claude_system = system_for if claude_side == "for" else system_against
    gemini_system = system_for if gemini_side == "for" else system_against

    opening = f"Proposition: {proposition}\n\nPresent your opening argument."

    claude_msgs: list[dict] = [{"role": "user", "content": opening}]
    gemini_contents: list[dict] = [{"role": "user", "parts": [{"text": opening}]}]

    sections: list[str] = []

    # Opening arguments (parallel)
    claude_r, gemini_r = await asyncio.gather(
        _claude_respond(claude_system, list(claude_msgs), claude_model),
        _gemini_respond(gemini_system, list(gemini_contents), gemini_model),
    )
    claude_msgs.append({"role": "assistant", "content": claude_r})
    gemini_contents.append({"role": "model", "parts": [{"text": gemini_r}]})

    sections.append(
        f"### Opening Arguments\n\n"
        f"**Claude ({claude_side.upper()}):**\n{claude_r}\n\n"
        f"**Gemini ({gemini_side.upper()}):**\n{gemini_r}"
    )

    # Rebuttal rounds
    for r in range(1, rounds + 1):
        rebuttal_c = (
            f"Your opponent's argument:\n\n{gemini_contents[-1]['parts'][0]['text']}\n\n"
            "Provide your rebuttal."
        )
        rebuttal_g = (
            f"Your opponent's argument:\n\n{claude_msgs[-1]['content']}\n\n"
            "Provide your rebuttal."
        )

        claude_msgs.append({"role": "user", "content": rebuttal_c})
        gemini_contents.append({"role": "user", "parts": [{"text": rebuttal_g}]})

        claude_r, gemini_r = await asyncio.gather(
            _claude_respond(claude_system, list(claude_msgs), claude_model),
            _gemini_respond(gemini_system, list(gemini_contents), gemini_model),
        )
        claude_msgs.append({"role": "assistant", "content": claude_r})
        gemini_contents.append({"role": "model", "parts": [{"text": gemini_r}]})

        sections.append(
            f"### Rebuttal {r}\n\n"
            f"**Claude ({claude_side.upper()}):**\n{claude_r}\n\n"
            f"**Gemini ({gemini_side.upper()}):**\n{gemini_r}"
        )

    # Synthesis: both step out of role and give honest assessment
    synth_system = (
        "The debate is over. Step out of your assigned role. "
        "Give your honest, balanced assessment: which side made stronger points? "
        "What is the most nuanced conclusion? What key considerations were raised?"
    )
    full_transcript = "\n\n".join(sections)
    synth_prompt = f"Full debate transcript:\n\n{full_transcript}\n\nProvide your synthesis."

    claude_synth, gemini_synth = await asyncio.gather(
        _claude_respond(
            synth_system,
            [{"role": "user", "content": synth_prompt}],
            claude_model,
        ),
        _gemini_respond(
            synth_system,
            [{"role": "user", "parts": [{"text": synth_prompt}]}],
            gemini_model,
        ),
    )

    sections.append(
        f"### Synthesis (honest assessment)\n\n"
        f"**Claude:**\n{claude_synth}\n\n"
        f"**Gemini:**\n{gemini_synth}"
    )

    header = (
        f"## Expert Panel Debate\n"
        f"**Proposition:** {proposition}\n"
        f"**Claude argues:** {claude_side.upper()} | **Gemini argues:** {gemini_side.upper()}\n"
    )
    return header + "\n\n---\n\n".join([""] + sections)


@mcp.tool()
async def panel_brainstorm(
    challenge: str,
    num_rounds: int = 3,
    context: str = "",
    claude_model: str = CLAUDE_DEFAULT,
    gemini_model: str = GEMINI_DEFAULT,
) -> str:
    """
    Collaborative brainstorming: models build on each other's ideas iteratively.

    Args:
        challenge: The problem or creative challenge to brainstorm about.
        num_rounds: Number of brainstorming rounds.
        context: Optional constraints or additional context.
    """
    system = (
        "You are a creative expert in a brainstorming session. Rules:\n"
        "1. Build on the other person's ideas — don't just list your own\n"
        "2. Combine, remix, and extend ideas\n"
        "3. Be specific and concrete, not vague\n"
        "4. Mark truly novel ideas with [NEW]\n"
        "5. Each round should make progress, not repeat"
    )
    if context:
        system += f"\n\nConstraints/context: {context}"

    sections: list[str] = []
    claude_msgs: list[dict] = []
    gemini_contents: list[dict] = []

    opening = f"Challenge: {challenge}\n\nBrainstorm 3-5 initial ideas."

    # Round 1: independent seeds (parallel)
    claude_msgs.append({"role": "user", "content": opening})
    gemini_contents.append({"role": "user", "parts": [{"text": opening}]})

    claude_r, gemini_r = await asyncio.gather(
        _claude_respond(system, list(claude_msgs), claude_model),
        _gemini_respond(system, list(gemini_contents), gemini_model),
    )
    claude_msgs.append({"role": "assistant", "content": claude_r})
    gemini_contents.append({"role": "model", "parts": [{"text": gemini_r}]})
    sections.append(_fmt_round(1, claude_r, gemini_r))

    # Subsequent rounds: build on each other
    for r in range(2, num_rounds + 1):
        build_c = (
            f"Gemini's ideas:\n\n{gemini_contents[-1]['parts'][0]['text']}\n\n"
            "Build on their best ideas, combine with yours, and add 2-3 new ones."
        )
        build_g = (
            f"Claude's ideas:\n\n{claude_msgs[-1]['content']}\n\n"
            "Build on their best ideas, combine with yours, and add 2-3 new ones."
        )

        claude_msgs.append({"role": "user", "content": build_c})
        gemini_contents.append({"role": "user", "parts": [{"text": build_g}]})

        claude_r, gemini_r = await asyncio.gather(
            _claude_respond(system, list(claude_msgs), claude_model),
            _gemini_respond(system, list(gemini_contents), gemini_model),
        )
        claude_msgs.append({"role": "assistant", "content": claude_r})
        gemini_contents.append({"role": "model", "parts": [{"text": gemini_r}]})
        sections.append(_fmt_round(r, claude_r, gemini_r))

    header = (
        f"## Expert Panel Brainstorm\n"
        f"**Challenge:** {challenge}\n"
        f"**Rounds:** {num_rounds}\n"
    )
    return header + "\n\n---\n\n".join([""] + sections)


@mcp.tool()
async def panel_review(
    code: str,
    focus: str = "",
    context: str = "",
    claude_model: str = CLAUDE_DEFAULT,
    gemini_model: str = GEMINI_DEFAULT,
) -> str:
    """
    Dual-model code review. Both review independently, then reconcile disagreements.

    Args:
        code: The code to review.
        focus: Optional focus area (security, performance, correctness, etc.).
        context: Optional context about the codebase or requirements.
    """
    review_system = (
        "You are a senior code reviewer. Provide specific, actionable feedback. "
        "For each issue: state the problem, explain why it matters, suggest a fix. "
        "Rate severity: CRITICAL / HIGH / MEDIUM / LOW. "
        "If the code is good, say so — don't invent problems."
    )
    if focus:
        review_system += f"\n\nFocus especially on: {focus}"
    if context:
        review_system += f"\n\nCodebase context: {context}"

    prompt = f"Review this code:\n\n```\n{code}\n```"

    # Phase 1: Independent reviews (parallel)
    claude_review, gemini_review = await asyncio.gather(
        _claude_respond(
            review_system,
            [{"role": "user", "content": prompt}],
            claude_model,
        ),
        _gemini_respond(
            review_system,
            [{"role": "user", "parts": [{"text": prompt}]}],
            gemini_model,
        ),
    )

    # Phase 2: Reconciliation
    reconcile_system = (
        "Two code reviewers analyzed the same code. Compare their findings:\n"
        "1. List issues BOTH flagged (high confidence)\n"
        "2. List issues only ONE flagged — assess if they're valid\n"
        "3. Note any contradictions\n"
        "4. Provide a final prioritized list of actions"
    )
    reconcile_prompt = (
        f"Code:\n```\n{code}\n```\n\n"
        f"Claude's review:\n{claude_review}\n\n"
        f"Gemini's review:\n{gemini_review}\n\n"
        "Reconcile these reviews."
    )

    # Use Claude for reconciliation (it's doing the orchestrating)
    reconciliation = await _claude_respond(
        reconcile_system,
        [{"role": "user", "content": reconcile_prompt}],
        claude_model,
    )

    return (
        f"## Dual-Model Code Review\n"
        f"{'**Focus:** ' + focus + chr(10) if focus else ''}\n"
        f"---\n\n### Claude's Review\n\n{claude_review}\n\n"
        f"---\n\n### Gemini's Review\n\n{gemini_review}\n\n"
        f"---\n\n### Reconciled Findings\n\n{reconciliation}"
    )


@mcp.tool()
async def panel_consult(
    question: str,
    context: str = "",
    require_consensus: bool = False,
    claude_model: str = CLAUDE_DEFAULT,
    gemini_model: str = GEMINI_DEFAULT,
) -> str:
    """
    Quick consultation: ask both models a question and get a structured comparison.

    Args:
        question: The question to ask both models.
        context: Optional context.
        require_consensus: If true, adds a round where models try to reach agreement.
    """
    system = "Answer the question directly and specifically. Be concise but thorough."
    if context:
        system += f"\n\nContext: {context}"

    # Parallel answers
    claude_ans, gemini_ans = await asyncio.gather(
        _claude_respond(
            system,
            [{"role": "user", "content": question}],
            claude_model,
        ),
        _gemini_respond(
            system,
            [{"role": "user", "parts": [{"text": question}]}],
            gemini_model,
        ),
    )

    result = (
        f"## Expert Panel Consultation\n**Question:** {question}\n\n"
        f"---\n\n**Claude:**\n{claude_ans}\n\n"
        f"**Gemini:**\n{gemini_ans}"
    )

    if require_consensus:
        consensus_system = (
            "Two experts answered the same question. Your job: identify where they agree, "
            "where they disagree, and formulate a consensus answer that captures the best "
            "of both. If they genuinely disagree, explain the trade-off honestly."
        )
        consensus_prompt = (
            f"Question: {question}\n\n"
            f"Claude's answer:\n{claude_ans}\n\n"
            f"Gemini's answer:\n{gemini_ans}\n\n"
            "Formulate a consensus."
        )

        # Both produce consensus attempts (parallel)
        c_consensus, g_consensus = await asyncio.gather(
            _claude_respond(
                consensus_system,
                [{"role": "user", "content": consensus_prompt}],
                claude_model,
            ),
            _gemini_respond(
                consensus_system,
                [{"role": "user", "parts": [{"text": consensus_prompt}]}],
                gemini_model,
            ),
        )

        result += (
            f"\n\n---\n\n### Consensus Attempt\n\n"
            f"**Claude's synthesis:**\n{c_consensus}\n\n"
            f"**Gemini's synthesis:**\n{g_consensus}"
        )

    return result


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------


def main():
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
