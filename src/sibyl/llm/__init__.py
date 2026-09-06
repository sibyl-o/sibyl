"""Sibyl LLM backend abstractions.

This package provides pluggable LLM clients that mimic the ``anthropic``
SDK's ``messages.create()`` shape so callers can swap backends via
environment variables without code changes. See ``factory.get_llm_client``.

``LLMBackendError`` is the base class for expected backend failures (down,
timeout, model missing). Catch it to distinguish "backend is broken" from
"unexpected code bug" — see ``OllamaError`` for the Ollama-specific subclass.
"""

from sibyl.llm.local_client import LLMBackendError, OllamaReadTimeoutError

__all__ = ["LLMBackendError", "OllamaReadTimeoutError"]
