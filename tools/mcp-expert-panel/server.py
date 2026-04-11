"""
MCP Expert Panel — External model bridge for Claude Code.

Lets Claude Code query Gemini and OpenAI directly without separate
API credits.  Claude Code IS the Claude perspective — the MCP only
bridges to external models that Claude Code can't talk to natively.

No Anthropic API calls.  Claude Code's subscription covers Claude.

Environment variables:
    GEMINI_API_KEY  — Required for Gemini API calls (Google AI Studio, free tier)
    OPENAI_API_KEY  — Optional for OpenAI/Codex API calls

Usage (stdio, for Claude Code):
    uv run --directory /path/to/mcp-expert-panel python server.py
"""

from __future__ import annotations

import os

import httpx
from mcp.server.fastmcp import FastMCP

# ---------------------------------------------------------------------------
# Server
# ---------------------------------------------------------------------------

mcp = FastMCP(
    "expert-panel",
    instructions=(
        "External model bridge. Use these tools to get perspectives from "
        "Gemini and OpenAI/Codex. Claude Code itself provides the Claude "
        "perspective — no separate Anthropic API calls needed."
    ),
)

# ---------------------------------------------------------------------------
# Model defaults
# ---------------------------------------------------------------------------

GEMINI_DEFAULT = "gemini-2.5-flash"
GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta"

OPENAI_DEFAULT = "o3-mini"
OPENAI_API_BASE = "https://api.openai.com/v1"

# ---------------------------------------------------------------------------
# API clients
# ---------------------------------------------------------------------------


async def _gemini_respond(
    system: str,
    prompt: str,
    model: str = GEMINI_DEFAULT,
    max_tokens: int = 8192,
) -> str:
    """Call the Gemini REST API directly (no SDK dependency)."""
    api_key = os.environ.get("GEMINI_API_KEY", "")
    if not api_key:
        return "[ERROR] GEMINI_API_KEY not set"

    url = f"{GEMINI_API_BASE}/models/{model}:generateContent"
    body: dict = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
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


async def _openai_respond(
    system: str,
    prompt: str,
    model: str = OPENAI_DEFAULT,
    max_tokens: int = 8192,
) -> str:
    """Call the OpenAI Chat Completions API directly (no SDK dependency)."""
    api_key = os.environ.get("OPENAI_API_KEY", "")
    if not api_key:
        return "[ERROR] OPENAI_API_KEY not set"

    url = f"{OPENAI_API_BASE}/chat/completions"
    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})

    body = {
        "model": model,
        "messages": messages,
        "max_completion_tokens": max_tokens,
    }

    async with httpx.AsyncClient(timeout=120.0) as client:
        resp = await client.post(
            url,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json=body,
        )
        resp.raise_for_status()
        data = resp.json()

    try:
        return data["choices"][0]["message"]["content"]
    except (KeyError, IndexError):
        return f"[ERROR] Unexpected OpenAI response: {data}"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _available_models() -> list[str]:
    """Return list of configured external models."""
    models = []
    if os.environ.get("GEMINI_API_KEY"):
        models.append("gemini")
    if os.environ.get("OPENAI_API_KEY"):
        models.append("openai")
    return models


async def _query_model(
    model_name: str,
    system: str,
    prompt: str,
    gemini_model: str = GEMINI_DEFAULT,
    openai_model: str = OPENAI_DEFAULT,
) -> str:
    """Route to the appropriate model API."""
    if model_name == "gemini":
        return await _gemini_respond(system, prompt, gemini_model)
    elif model_name == "openai":
        return await _openai_respond(system, prompt, openai_model)
    else:
        return f"[ERROR] Unknown model: {model_name}"


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


@mcp.tool()
async def ask_gemini(
    prompt: str,
    system: str = "",
    model: str = GEMINI_DEFAULT,
    max_tokens: int = 8192,
) -> str:
    """
    Ask Gemini a question directly. Returns Gemini's response.

    Use this when you want a second opinion from Gemini on code,
    architecture, analysis, or any technical question. You (Claude Code)
    provide your own perspective — Gemini provides an independent one.

    Args:
        prompt: The question or content to send to Gemini.
        system: Optional system instruction for Gemini.
        model: Gemini model ID (default: gemini-2.5-flash).
        max_tokens: Maximum response tokens.
    """
    return await _gemini_respond(system, prompt, model, max_tokens)


@mcp.tool()
async def ask_openai(
    prompt: str,
    system: str = "",
    model: str = OPENAI_DEFAULT,
    max_tokens: int = 8192,
) -> str:
    """
    Ask OpenAI (GPT/Codex/o3) a question directly. Returns their response.

    Use this when you want a perspective from OpenAI models on code,
    architecture, analysis, or any technical question.

    Args:
        prompt: The question or content to send to OpenAI.
        system: Optional system instruction.
        model: OpenAI model ID (default: o3-mini).
        max_tokens: Maximum response tokens.
    """
    return await _openai_respond(system, prompt, model, max_tokens)


@mcp.tool()
async def panel_review(
    code: str,
    focus: str = "",
    context: str = "",
    gemini_model: str = GEMINI_DEFAULT,
    openai_model: str = OPENAI_DEFAULT,
) -> str:
    """
    Get code reviews from all configured external models (Gemini, OpenAI).

    Claude Code provides its own review natively — this tool gets
    independent reviews from other models. No Anthropic API credits used.

    Args:
        code: The code to review.
        focus: Optional focus area (security, performance, correctness, etc.).
        context: Optional context about the codebase or requirements.
    """
    import asyncio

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

    # Query all available models in parallel
    available = _available_models()
    if not available:
        return "[ERROR] No external models configured. Set GEMINI_API_KEY and/or OPENAI_API_KEY."

    tasks = {}
    if "gemini" in available:
        tasks["Gemini"] = _gemini_respond(review_system, prompt, gemini_model)
    if "openai" in available:
        tasks["OpenAI"] = _openai_respond(review_system, prompt, openai_model)

    results = await asyncio.gather(*tasks.values())
    reviews = dict(zip(tasks.keys(), results))

    sections = [f"## External Code Reviews\n{'**Focus:** ' + focus if focus else ''}"]
    for name, review in reviews.items():
        sections.append(f"### {name}'s Review\n\n{review}")

    sections.append(
        "\n---\n*Claude Code provides its own review natively. "
        "Compare these external reviews with your own analysis to reconcile.*"
    )

    return "\n\n---\n\n".join(sections)


@mcp.tool()
async def panel_consult(
    question: str,
    context: str = "",
    gemini_model: str = GEMINI_DEFAULT,
    openai_model: str = OPENAI_DEFAULT,
) -> str:
    """
    Quick consultation: ask all configured external models a question.

    Args:
        question: The question to ask.
        context: Optional context.
    """
    import asyncio

    system = "Answer the question directly and specifically. Be concise but thorough."
    if context:
        system += f"\n\nContext: {context}"

    available = _available_models()
    if not available:
        return "[ERROR] No external models configured. Set GEMINI_API_KEY and/or OPENAI_API_KEY."

    tasks = {}
    if "gemini" in available:
        tasks["Gemini"] = _gemini_respond(system, question, gemini_model)
    if "openai" in available:
        tasks["OpenAI"] = _openai_respond(system, question, openai_model)

    results = await asyncio.gather(*tasks.values())
    answers = dict(zip(tasks.keys(), results))

    sections = [f"## External Consultation\n**Question:** {question}"]
    for name, answer in answers.items():
        sections.append(f"**{name}:**\n{answer}")

    return "\n\n---\n\n".join(sections)


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------


def main():
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
