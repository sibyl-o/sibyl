"""Sibyl Architect — autonomous supervisory daemon.

Wraps the existing supervisor (watcher/retrainer/analyst) with cross-domain
awareness, a DuckDB knowledge graph, LLM reasoning chains, and causal
feedback loops.
"""

from sibyl.architect.config import ArchitectConfig

__all__ = ["ArchitectConfig"]
