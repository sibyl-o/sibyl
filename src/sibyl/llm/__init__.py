"""Sibyl LLM backend abstractions.

This package provides pluggable LLM clients that mimic the ``anthropic``
SDK's ``messages.create()`` shape so callers can swap backends via
environment variables without code changes. See ``factory.get_llm_client``.
"""
