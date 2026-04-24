"""Overnight LLM batch-job utilities.

This subpackage contains the shared scaffolding used by Sibyl's nightly /
weekly batch LLM scripts (see ``scripts/overnight_*.py``,
``scripts/weekly_pm_letter.py``, ``scripts/kalshi_reindex.py``). Jobs run
on the GMK mini-PC against the local Ollama 70B model; tokens/s is
irrelevant so the runner iterates serially by default.

Public surface:
    ``run_batch`` — iterate items through a prompt template and return
    parsed JSON (or raw text) records.
"""

from sibyl.llm.batch_jobs.llm_batch_runner import BatchResult, run_batch

__all__ = ["BatchResult", "run_batch"]
