"""LLM backend factory — routes callers to the configured backend.

Reads ``SIBYL_LLM_BACKEND`` to pick one of three targets:

- ``ollama`` → local Ollama server (``OllamaClient``). Base URL from
  ``OLLAMA_URL`` (default ``http://localhost:11434``).
- ``claude_api`` → per-call billed anthropic SDK.
- ``claude_cli`` (or unset / any other value) → subscription-billed
  Claude Code CLI via ``sibyl.claude_cli.Anthropic``.

Back-compat: if ``SIBYL_LLM_BACKEND`` is unset but the legacy
``SIBYL_CLAUDE_BACKEND=api`` is set, route to ``claude_api`` so
existing operator muscle memory keeps working.
"""

from __future__ import annotations

import os
from typing import Any


def get_llm_client(api_key: str | None = None, **kwargs: Any) -> Any:
    """Return an LLM client configured via environment variables.

    Parameters
    ----------
    api_key:
        Passed through to the underlying client. Ignored by ``OllamaClient``
        and by ``ClaudeCliClient`` (both authenticate out-of-band), but
        required by the anthropic SDK in API mode.
    """
    backend = os.environ.get("SIBYL_LLM_BACKEND", "").strip().lower()

    # Back-compat: fall through to legacy env var if new one is unset.
    if not backend:
        legacy = os.environ.get("SIBYL_CLAUDE_BACKEND", "").strip().lower()
        if legacy == "api":
            backend = "claude_api"
        elif legacy == "cli":
            backend = "claude_cli"
        else:
            backend = "claude_cli"  # default

    if backend == "ollama":
        from sibyl.llm.local_client import OllamaClient

        base_url = os.environ.get("OLLAMA_URL", "http://localhost:11434")
        return OllamaClient(base_url=base_url, api_key=api_key, **kwargs)

    if backend == "claude_api":
        # claude_cli.Anthropic honors SIBYL_CLAUDE_BACKEND internally;
        # force API routing regardless of the legacy env var state.
        os.environ["SIBYL_CLAUDE_BACKEND"] = "api"
        from sibyl.claude_cli import Anthropic

        return Anthropic(api_key=api_key, **kwargs)

    # Default: Claude Code CLI (subscription-billed).
    os.environ["SIBYL_CLAUDE_BACKEND"] = "cli"
    from sibyl.claude_cli import Anthropic

    return Anthropic(api_key=api_key, **kwargs)
