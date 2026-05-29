"""Sibyl optimization harness — the reusable ``evolve → constraint-gate → draft-PR`` shape.

This package generalizes three pieces Sibyl already had scattered:

* the ``kill_switch_investigator`` PR-generation flow (branch → apply → commit →
  push → ``gh pr create --draft`` → restore HEAD),
* the fail-closed gate idiom (``hedger_gate`` / ``adr005_gate``: ``(passed,
  reason, detail)`` + env bypass), and
* headless ``claude`` invocation (``claude_print_invoker`` / ``llm.factory``),

into an artifact-agnostic harness whose first consumer is a GEPA-style reflective
prompt optimizer. The harness mutates an :class:`~sibyl.optim.artifact.Artifact`
against an externally-supplied reward (walk-forward Rank IC for the equity
analyst), runs a hard gate stack, and opens a **human-review draft PR** — never
auto-merge.

Public surface is re-exported lazily as each module lands; see the per-module
docstrings (``artifact``, ``candidate``, ``mutator``, ``evaluator``, ``loop``,
``gates``, ``pr_writer``, ``pr_step``, ``registry``, ``rewards``).
"""

from __future__ import annotations

from sibyl.optim.pr_writer import PRResult, draft_pr_from_diff

__all__ = ["PRResult", "draft_pr_from_diff"]
