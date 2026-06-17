"""The weekly synthesizer prompt is grounded in the real equities catalog."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path


def _load():
    root = Path(__file__).resolve().parents[3]
    spec = importlib.util.spec_from_file_location(
        "weekly_lessons_synthesis", root / "scripts" / "weekly_lessons_synthesis.py"
    )
    m = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = m
    spec.loader.exec_module(m)
    return m


def test_prompt_lists_real_catalog_and_constrains(monkeypatch):
    mod = _load()
    monkeypatch.setattr(
        mod, "parent_features", lambda *a, **k: ["v7_alpha", "v7_beta"], raising=True
    )
    monkeypatch.setattr(
        mod, "under_used_features", lambda *a, **k: ["addable_one", "addable_two"], raising=True
    )
    p = mod._build_synthesis_prompt([], {}, max_hypotheses=3)
    # the addable + subset-eligible names appear verbatim
    assert "addable_one" in p
    assert "v7_alpha" in p
    # equities additions/subset are constrained to the lists (no inventing)
    assert "must draw" in p.lower() or "must be drawn from" in p.lower() or "only from" in p.lower()


def test_prompt_grounding_is_failsoft(monkeypatch):
    """If the catalog can't load, the prompt still builds (no equities block)."""
    mod = _load()

    def _boom(*a, **k):
        raise RuntimeError("no catalog")

    monkeypatch.setattr(mod, "parent_features", _boom, raising=True)
    monkeypatch.setattr(mod, "under_used_features", _boom, raising=True)
    p = mod._build_synthesis_prompt([], {}, max_hypotheses=3)
    assert isinstance(p, str) and "OUTPUT FORMAT" in p  # prompt still assembled
