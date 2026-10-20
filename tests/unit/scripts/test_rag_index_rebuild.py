"""scripts/rag_index_rebuild.py: a rebuild that skips too many docs must exit non-zero.

On 2026-10-19 sibyl-rag-rebuild skipped 183 documents (Ollama HTTP 500 "the
input length exceeds the context length") and the unit still logged
"Deactivated successfully". These tests drive the script's ``main`` (the typer
app the systemd unit runs) with the corpus and the embedder replaced.
"""

from __future__ import annotations

import importlib.util
import logging
import sys
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from typing import Any

import numpy as np
import pytest
from typer.testing import CliRunner

import sibyl.research.rag_index as ri
from sibyl.research.rag_index import Document, RAGIndex

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "rag_index_rebuild.py"


@pytest.fixture
def mod() -> Iterator[ModuleType]:
    spec = importlib.util.spec_from_file_location("rag_index_rebuild", _SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["rag_index_rebuild"] = module
    spec.loader.exec_module(module)
    try:
        yield module
    finally:
        sys.modules.pop("rag_index_rebuild", None)


def _vec(text: str) -> np.ndarray:
    v = np.zeros(16, dtype=np.float32)
    for ch in text:
        v[ord(ch) % 16] += 1.0
    n = float(np.linalg.norm(v))
    return v / n if n else v


def _corpus(n_ok: int, n_bad: int) -> list[Document]:
    docs = [Document(id=f"ok{i}", source_type="commit", text=f"fine {i}") for i in range(n_ok)]
    docs += [Document(id=f"bad{i}", source_type="report", text=f"POISON {i}") for i in range(n_bad)]
    return docs


def _drive(
    mod: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    docs: list[Document],
    *extra: str,
) -> tuple[int, Path]:
    """Run the typer app the unit runs, with a fake corpus and a fake Ollama."""

    def fake_embed_one(text: str, **_: Any) -> np.ndarray:
        if "POISON" in text:
            raise RuntimeError("Failed to embed text via Ollama after 3 attempts: 500")
        return _vec(text)

    monkeypatch.setattr(mod, "build_corpus", lambda **_: docs)
    monkeypatch.setattr(ri, "_embed_one", fake_embed_one)
    out = tmp_path / "rag" / "v1.pkl"
    result = CliRunner().invoke(mod.app, ["--output", str(out), *extra])
    if result.exception and not isinstance(result.exception, SystemExit):
        raise result.exception
    return result.exit_code, out


def test_main_exits_nonzero_when_skips_exceed_two_percent_and_still_saves(
    mod: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    rc, out = _drive(mod, monkeypatch, tmp_path, _corpus(47, 3))
    assert rc == 1
    assert out.is_file()  # the 47 good docs are kept for tomorrow's incremental run
    assert len(RAGIndex.load(out)) == 47
    assert "Skipped 3 of 50 candidate documents" in caplog.text


def test_main_exits_zero_with_no_skips(
    mod: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    rc, out = _drive(mod, monkeypatch, tmp_path, _corpus(50, 0))
    assert rc == 0
    assert len(RAGIndex.load(out)) == 50
    assert "Skipped 0 of 50 candidate documents" in caplog.text


@pytest.mark.parametrize(
    ("n_ok", "n_bad", "expected_rc"),
    [
        (49, 1, 0),  # 1 of 50 = exactly 2.0%: not MORE than the threshold
        (48, 2, 1),  # 2 of 50 = 4%
        (48, 1, 1),  # 1 of 49 = 2.04%: just over
        (0, 0, 0),  # nothing to embed is not a failure
        (0, 1, 1),  # Ollama down: every candidate skipped
    ],
)
def test_threshold_boundary(
    mod: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    n_ok: int,
    n_bad: int,
    expected_rc: int,
) -> None:
    rc, _ = _drive(mod, monkeypatch, tmp_path, _corpus(n_ok, n_bad))
    assert rc == expected_rc


def test_max_skip_share_flag_moves_the_threshold(
    mod: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    rc, _ = _drive(mod, monkeypatch, tmp_path, _corpus(47, 3), "--max-skip-share", "0.10")
    assert rc == 0


def test_incremental_denominator_is_new_candidates_not_the_whole_index(
    mod: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Already-indexed docs are not candidates: 1 bad of 2 new docs is 50%, not 1 of 102."""
    rc, out = _drive(mod, monkeypatch, tmp_path, _corpus(100, 0))
    assert rc == 0
    caplog.clear()
    caplog.set_level(logging.INFO)
    docs = _corpus(100, 0) + [
        Document(id="new_ok", source_type="commit", text="new"),
        Document(id="new_bad", source_type="commit", text="POISON new"),
    ]
    rc, out = _drive(mod, monkeypatch, tmp_path, docs, "--incremental")
    assert rc == 1
    assert "Skipped 1 of 2 candidate documents" in caplog.text
    assert len(RAGIndex.load(out)) == 101


def test_long_report_is_indexed_end_to_end(
    mod: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The real failure shape: a server that refuses inputs over the window."""

    def window_limited(text: str, **_: Any) -> np.ndarray:
        if len(text) > ri.DEFAULT_CHUNK_CHARS:
            raise ri.ContextLengthExceeded("the input length exceeds the context length")
        return _vec(text)

    docs = [
        Document(id="report:autopilot_retro.md", source_type="report", text="retro line\n" * 2000),
        Document(id="commit:x", source_type="commit", text="short"),
    ]
    monkeypatch.setattr(mod, "build_corpus", lambda **_: docs)
    monkeypatch.setattr(ri, "_embed_one", window_limited)
    out = tmp_path / "v1.pkl"
    result = CliRunner().invoke(mod.app, ["--output", str(out)])
    assert result.exit_code == 0, result.output
    assert RAGIndex.load(out).doc_ids == ["report:autopilot_retro.md", "commit:x"]


@pytest.mark.parametrize("share", ["-0.01", "1.01", "2"])
def test_max_skip_share_outside_zero_one_is_rejected(
    mod: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, share: str
) -> None:
    """``--max-skip-share 2`` (meaning 2%) would disable the gate; refuse it before embedding."""
    rc, out = _drive(mod, monkeypatch, tmp_path, _corpus(47, 3), "--max-skip-share", share)
    assert rc == 2  # typer usage error, before any embedding
    assert not out.exists()


@pytest.mark.parametrize("share", [0.0, 1.0])
def test_max_skip_share_bounds_are_accepted(
    mod: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, share: float
) -> None:
    out = tmp_path / "v1.pkl"
    docs = _corpus(2, 0)
    rc = mod.run_rebuild(docs, out, incremental=False, max_skip_share=share, embed_fn=_vec)
    assert rc == 0


def test_run_rebuild_rejects_a_share_outside_zero_one(mod: ModuleType, tmp_path: Path) -> None:
    out = tmp_path / "v1.pkl"
    with pytest.raises(ValueError, match="max_skip_share"):
        mod.run_rebuild(_corpus(2, 0), out, incremental=False, max_skip_share=1.5, embed_fn=_vec)
    assert not out.exists()


def test_verdict_line_reports_truncated_docs(
    mod: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A doc cut at MAX_DOC_CHARS loses its tail; the run's one summary line must say so."""
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(ri, "MAX_DOC_CHARS", 10)
    docs = [Document(id="long", source_type="commit", text="x" * 11)] + _corpus(1, 0)
    rc, _ = _drive(mod, monkeypatch, tmp_path, docs)
    assert rc == 0
    assert "1 truncated at 10 chars" in caplog.text
