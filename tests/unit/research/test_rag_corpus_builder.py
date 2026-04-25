"""Unit tests for the RAG corpus builder.

We build a fake repo layout under ``tmp_path`` with:

* ``research/categories/<cat>.json`` matching the registry shape
* ``data/audit_trail.jsonl``
* ``data/llm_reports/*.md``

Git ingestion is exercised by injecting a fake ``runner`` that
returns a hand-crafted ``git log`` payload, avoiding the need to
init a real repo (which is slow and finicky in CI).
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from sibyl.research.rag_corpus_builder import (
    build_corpus,
    load_audit_documents,
    load_commit_documents,
    load_report_documents,
    load_research_documents,
)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def fake_repo(tmp_path: Path) -> Path:
    """Lay out a minimal Sibyl-shaped repo under tmp_path."""
    cats = tmp_path / "research" / "categories"
    cats.mkdir(parents=True)
    (cats / "backtesting.json").write_text(
        json.dumps(
            {
                "cpcv-backtest": {
                    "title": "Combinatorial Purged Cross-Validation",
                    "category": "backtesting",
                    "status": "implemented",
                    "priority": 2,
                    "effort": "medium",
                    "ev_impact": "significant",
                    "notes": "CPCV with purging and embargo periods.",
                    "papers": [
                        {"title": "Backtest Overfitting in the ML Era", "authors": "Various"},
                    ],
                    "code_targets": [
                        {
                            "file": "src/sibyl/domains/shared/cpcv.py",
                            "notes": "Temporal-aware combinatorial splits",
                        },
                    ],
                    "domains": ["crypto", "nfl"],
                    "updated_at": "2026-04-01T00:00:00+00:00",
                },
            }
        )
    )
    (cats / "sizing.json").write_text(
        json.dumps(
            {
                "kelly-sizing": {
                    "title": "Kelly Criterion Position Sizing",
                    "category": "sizing",
                    "status": "implemented",
                    "priority": 1,
                    "effort": "low",
                    "ev_impact": "significant",
                    "notes": "Fractional Kelly with vol scaling.",
                    "domains": ["crypto"],
                    "updated_at": "2026-03-15T00:00:00+00:00",
                },
            }
        )
    )

    audit = tmp_path / "data" / "audit_trail.jsonl"
    audit.parent.mkdir(parents=True)
    audit.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "event_id": "e1",
                        "event_type": "kill_switch_tripped",
                        "actor": "risk",
                        "description": "vol velocity exceeded 3x",
                        "timestamp": "2026-04-10T11:22:33+00:00",
                    }
                ),
                json.dumps(
                    {
                        "event_id": "e2",
                        "event_type": "model_promoted",
                        "actor": "supervisor",
                        "details": "equities v8c -> shadow_production",
                        "timestamp": "2026-04-23T18:00:00+00:00",
                    }
                ),
                # A malformed line should be skipped, not fatal.
                "{not valid json",
            ]
        )
    )

    reports = tmp_path / "data" / "llm_reports"
    reports.mkdir(parents=True)
    (reports / "weekly_2026_w17.md").write_text(
        "# Weekly Letter 2026-W17\n\nEquities v7 IC tracking 0.13.\n"
    )

    return tmp_path


# ---------------------------------------------------------------------------
# Per-source loader tests
# ---------------------------------------------------------------------------


def test_load_research_documents(fake_repo: Path) -> None:
    docs = load_research_documents(fake_repo / "research" / "categories")
    assert len(docs) == 2
    by_id = {d.id: d for d in docs}
    cpcv = by_id["research:cpcv-backtest"]
    assert cpcv.source_type == "research"
    assert "Combinatorial" in cpcv.text
    assert "Paper:" in cpcv.text
    assert "cpcv.py" in cpcv.text
    assert cpcv.metadata["category"] == "backtesting"
    assert cpcv.metadata["status"] == "implemented"
    assert cpcv.timestamp == "2026-04-01T00:00:00+00:00"


def test_load_research_documents_missing_dir_returns_empty(tmp_path: Path) -> None:
    docs = load_research_documents(tmp_path / "nope")
    assert docs == []


def test_load_audit_documents_handles_malformed_lines(fake_repo: Path) -> None:
    docs = load_audit_documents(fake_repo / "data" / "audit_trail.jsonl")
    # Two valid events, malformed JSON line skipped.
    assert len(docs) == 2
    types = sorted(d.metadata["event_type"] for d in docs)
    assert types == ["kill_switch_tripped", "model_promoted"]
    assert all(d.id.startswith("audit:") for d in docs)


def test_load_audit_documents_missing_file_returns_empty(tmp_path: Path) -> None:
    assert load_audit_documents(tmp_path / "missing.jsonl") == []


def test_load_report_documents(fake_repo: Path) -> None:
    docs = load_report_documents(fake_repo / "data" / "llm_reports")
    assert len(docs) == 1
    doc = docs[0]
    assert doc.source_type == "report"
    assert "Equities v7" in doc.text
    assert doc.timestamp is not None


def test_load_commit_documents_with_fake_runner() -> None:
    """Inject a fake `git log` payload to exercise the parser."""
    from sibyl.research.rag_corpus_builder import _GIT_DELIM, _GIT_RECORD

    payload_records = [
        _GIT_DELIM.join(
            [
                "abc123",
                "2026-04-20 10:00:00 +0000",
                "dro",
                "implement Kelly sizing",
                "Adds vol-scaled Kelly across crypto and equities.",
            ]
        ),
        _GIT_DELIM.join(
            [
                "def456",
                "2026-04-21 12:00:00 +0000",
                "dro",
                "wire CPCV into trainers",
                "",
            ]
        ),
    ]
    fake_stdout = _GIT_RECORD.join(payload_records) + _GIT_RECORD

    def fake_runner(*args, **kwargs):
        return subprocess.CompletedProcess(args=args, returncode=0, stdout=fake_stdout, stderr="")

    docs = load_commit_documents(Path("/tmp"), runner=fake_runner)
    assert len(docs) == 2
    first = docs[0]
    assert first.id == "commit:abc123"
    assert first.source_type == "commit"
    assert "Kelly sizing" in first.text
    assert "vol-scaled" in first.text
    assert first.metadata["sha"] == "abc123"
    assert first.metadata["author"] == "dro"
    assert first.timestamp == "2026-04-20 10:00:00 +0000"

    # Subject-only commit (empty body) is still ingested.
    second = docs[1]
    assert second.text == "wire CPCV into trainers"


def test_load_commit_documents_handles_git_error() -> None:
    def failing_runner(*args, **kwargs):
        return subprocess.CompletedProcess(
            args=args, returncode=128, stdout="", stderr="not a git repo"
        )

    docs = load_commit_documents(Path("/tmp"), runner=failing_runner)
    assert docs == []


def test_load_commit_documents_handles_missing_git() -> None:
    def missing_git_runner(*args, **kwargs):
        raise FileNotFoundError("git")

    docs = load_commit_documents(Path("/tmp"), runner=missing_git_runner)
    assert docs == []


# ---------------------------------------------------------------------------
# build_corpus integration
# ---------------------------------------------------------------------------


def test_build_corpus_ingests_all_source_types(
    fake_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End-to-end: the top-level builder hits research, audit, reports and commits."""
    from sibyl.research import rag_corpus_builder
    from sibyl.research.rag_corpus_builder import _GIT_DELIM, _GIT_RECORD

    fake_stdout = (
        _GIT_DELIM.join(
            [
                "abcdef",
                "2026-04-22 09:00:00 +0000",
                "dro",
                "tighten kill switch",
                "Velocity trigger now uses 3x EWMA.",
            ]
        )
        + _GIT_RECORD
    )

    def fake_runner(*args, **kwargs):
        return subprocess.CompletedProcess(args=args, returncode=0, stdout=fake_stdout, stderr="")

    # Patch the default subprocess.run binding at module scope.
    monkeypatch.setattr(rag_corpus_builder, "subprocess", subprocess)
    # Replace load_commit_documents directly so we don't need to
    # track the runner kwarg through build_corpus.
    real_loader = rag_corpus_builder.load_commit_documents

    def patched_loader(repo_root, *, since="2 years ago", **kw):
        return real_loader(repo_root, since=since, runner=fake_runner)

    monkeypatch.setattr(rag_corpus_builder, "load_commit_documents", patched_loader)

    docs = build_corpus(repo_root=fake_repo)
    types = {d.source_type for d in docs}
    assert types == {"research", "commit", "audit", "report"}

    # ID prefixes are stable so consumers can route per-source.
    prefixes = {d.id.split(":")[0] for d in docs}
    assert prefixes == {"research", "commit", "audit", "report"}

    # Every doc has non-empty text.
    assert all(d.text.strip() for d in docs)


def test_build_corpus_tolerates_completely_empty_repo(tmp_path: Path) -> None:
    """No research dir, no audit, no reports, no git history."""
    docs = build_corpus(repo_root=tmp_path)
    # Some docs may sneak in if tmp_path is somehow inside a git
    # repo (CI), so just assert we don't crash and the result is a list.
    assert isinstance(docs, list)
