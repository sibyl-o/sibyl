"""Tests for sibyl.llm.factory.get_llm_client env var routing."""

from __future__ import annotations

import pytest

from sibyl.claude_cli import ClaudeCliClient
from sibyl.llm.factory import get_llm_client
from sibyl.llm.local_client import OllamaClient


class TestLLMFactoryRouting:
    def test_unset_defaults_to_claude_cli(self, monkeypatch):
        monkeypatch.delenv("SIBYL_LLM_BACKEND", raising=False)
        monkeypatch.delenv("SIBYL_CLAUDE_BACKEND", raising=False)
        client = get_llm_client(api_key="ignored")
        assert isinstance(client, ClaudeCliClient)

    def test_ollama_backend_returns_ollama_client(self, monkeypatch):
        monkeypatch.setenv("SIBYL_LLM_BACKEND", "ollama")
        monkeypatch.setenv("OLLAMA_URL", "http://localhost:11434")
        client = get_llm_client()
        assert isinstance(client, OllamaClient)

    def test_ollama_honors_custom_url(self, monkeypatch):
        monkeypatch.setenv("SIBYL_LLM_BACKEND", "ollama")
        monkeypatch.setenv("OLLAMA_URL", "http://192.168.1.5:11434")
        client = get_llm_client()
        assert isinstance(client, OllamaClient)
        assert client._base_url == "http://192.168.1.5:11434"

    def test_claude_cli_explicit(self, monkeypatch):
        monkeypatch.setenv("SIBYL_LLM_BACKEND", "claude_cli")
        monkeypatch.delenv("SIBYL_CLAUDE_BACKEND", raising=False)
        client = get_llm_client(api_key="ignored")
        assert isinstance(client, ClaudeCliClient)

    def test_claude_api_backend_routes_to_sdk(self, monkeypatch):
        pytest.importorskip("anthropic")
        monkeypatch.setenv("SIBYL_LLM_BACKEND", "claude_api")
        import anthropic as real_sdk

        client = get_llm_client(api_key="sk-test")
        assert isinstance(client, real_sdk.Anthropic)

    def test_legacy_claude_backend_api_falls_through(self, monkeypatch):
        """Back-compat: SIBYL_CLAUDE_BACKEND=api maps to claude_api."""
        pytest.importorskip("anthropic")
        monkeypatch.delenv("SIBYL_LLM_BACKEND", raising=False)
        monkeypatch.setenv("SIBYL_CLAUDE_BACKEND", "api")
        import anthropic as real_sdk

        client = get_llm_client(api_key="sk-test")
        assert isinstance(client, real_sdk.Anthropic)

    def test_unknown_backend_defaults_to_cli(self, monkeypatch):
        monkeypatch.setenv("SIBYL_LLM_BACKEND", "mystery_backend")
        monkeypatch.delenv("SIBYL_CLAUDE_BACKEND", raising=False)
        client = get_llm_client(api_key="ignored")
        assert isinstance(client, ClaudeCliClient)
