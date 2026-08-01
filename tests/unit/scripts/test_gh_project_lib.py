"""Tests for scripts/_gh_project_lib.py — the shared `gh` CLI wrapper.

Every function here shells out to the real `gh` binary in production; tests
never do that — they monkeypatch subprocess.run and assert on the argv gh
would have received, plus on how stdout/stderr/returncode get turned into
either a return value or a GhCommandError.
"""

from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "_gh_project_lib.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("_gh_project_lib", _SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


gh_lib = _load_module()


def _fake_run(returncode: int, stdout: str = "", stderr: str = ""):
    def _inner(args, input=None, capture_output=None, text=None, check=None):
        result = MagicMock()
        result.args = args
        result.returncode = returncode
        result.stdout = stdout
        result.stderr = stderr
        return result

    return _inner


def test_run_gh_returns_stdout_on_success(monkeypatch):
    monkeypatch.setattr(subprocess, "run", _fake_run(0, stdout="hello\n"))
    assert gh_lib.run_gh(["issue", "list"]) == "hello\n"


def test_run_gh_prepends_gh_binary(monkeypatch):
    captured = {}

    def _capture(args, **kwargs):
        captured["args"] = args
        result = MagicMock()
        result.returncode = 0
        result.stdout = ""
        result.stderr = ""
        return result

    monkeypatch.setattr(subprocess, "run", _capture)
    gh_lib.run_gh(["project", "list", "--owner", "sibyl-o"])
    assert captured["args"] == ["gh", "project", "list", "--owner", "sibyl-o"]


def test_run_gh_raises_on_nonzero_exit(monkeypatch):
    monkeypatch.setattr(subprocess, "run", _fake_run(1, stderr="boom"))
    with pytest.raises(gh_lib.GhCommandError) as exc_info:
        gh_lib.run_gh(["issue", "list"])
    assert exc_info.value.returncode == 1
    assert "boom" in str(exc_info.value)


def test_run_gh_passes_input_text(monkeypatch):
    captured = {}

    def _capture(args, input=None, **kwargs):
        captured["input"] = input
        result = MagicMock()
        result.returncode = 0
        result.stdout = ""
        result.stderr = ""
        return result

    monkeypatch.setattr(subprocess, "run", _capture)
    gh_lib.run_gh(["issue", "comment", "1", "--body-file", "-"], input_text="hi")
    assert captured["input"] == "hi"


def test_run_gh_json_parses_stdout(monkeypatch):
    monkeypatch.setattr(subprocess, "run", _fake_run(0, stdout='{"a": 1}'))
    assert gh_lib.run_gh_json(["project", "list", "--format", "json"]) == {"a": 1}


def _mock_json(monkeypatch, mapping):
    """monkeypatch gh_lib.run_gh_json to return mapping[tuple(args)]."""

    def _fake(args):
        key = tuple(args)
        if key not in mapping:
            raise AssertionError(f"unexpected gh args: {args}")
        return mapping[key]

    monkeypatch.setattr(gh_lib, "run_gh_json", _fake)


def test_find_project_by_title_matches(monkeypatch):
    _mock_json(
        monkeypatch,
        {
            (
                "project",
                "list",
                "--owner",
                "sibyl-o",
                "--format",
                "json",
                "-L",
                "100",
            ): {
                "projects": [
                    {"number": 1, "id": "PVT_1", "title": "Measurement"},
                    {"number": 2, "id": "PVT_2", "title": "Release Ladder"},
                ],
                "totalCount": 2,
            }
        },
    )
    result = gh_lib.find_project_by_title("sibyl-o", "Release Ladder")
    assert result == {"number": 2, "id": "PVT_2", "title": "Release Ladder"}


def test_find_project_by_title_no_match_returns_none(monkeypatch):
    _mock_json(
        monkeypatch,
        {
            (
                "project",
                "list",
                "--owner",
                "sibyl-o",
                "--format",
                "json",
                "-L",
                "100",
            ): {"projects": [], "totalCount": 0}
        },
    )
    assert gh_lib.find_project_by_title("sibyl-o", "Nope") is None


def test_find_field_by_name_matches(monkeypatch):
    _mock_json(
        monkeypatch,
        {
            (
                "project",
                "field-list",
                "2",
                "--owner",
                "sibyl-o",
                "--format",
                "json",
                "-L",
                "100",
            ): {
                "fields": [
                    {"id": "F_1", "name": "Title"},
                    {
                        "id": "F_2",
                        "name": "Gate Status",
                        "options": [
                            {"id": "OPT_PASS", "name": "PASS"},
                            {"id": "OPT_FAIL", "name": "FAIL"},
                        ],
                    },
                ]
            }
        },
    )
    result = gh_lib.find_field_by_name("sibyl-o", 2, "Gate Status")
    assert result["id"] == "F_2"
    assert result["options"][0]["name"] == "PASS"


_FIELD_LIST_ARGS = (
    "project",
    "field-list",
    "2",
    "--owner",
    "sibyl-o",
    "--format",
    "json",
    "-L",
    "100",
)
_GATE_FIELD = {
    "id": "F_2",
    "name": "Gate Status",
    "options": [{"id": "OPT_PASS", "name": "PASS"}, {"id": "OPT_FAIL", "name": "FAIL"}],
}


def test_require_field_returns_field_when_found(monkeypatch):
    _mock_json(monkeypatch, {_FIELD_LIST_ARGS: {"fields": [_GATE_FIELD]}})
    assert gh_lib.require_field("sibyl-o", 2, "Gate Status") == _GATE_FIELD


def test_require_field_raises_when_missing(monkeypatch):
    """The guarded replacement for `find_field_by_name(...)["id"]`, which
    raised an opaque `TypeError: 'NoneType' object is not subscriptable`."""
    _mock_json(monkeypatch, {_FIELD_LIST_ARGS: {"fields": [{"id": "F_1", "name": "Title"}]}})
    with pytest.raises(gh_lib.GhLookupError) as exc_info:
        gh_lib.require_field("sibyl-o", 2, "Gate Status")
    message = str(exc_info.value)
    assert "Gate Status" in message
    assert "2" in message
    assert "sibyl-o" in message


def test_option_id_for_returns_id_when_found():
    assert gh_lib.option_id_for(_GATE_FIELD, "FAIL") == "OPT_FAIL"


def test_option_id_for_raises_when_option_missing():
    """Replaces a bare `next(...)` StopIteration — e.g. syncing status=SKIP to
    a Gate Status field that was created without a SKIP option."""
    with pytest.raises(gh_lib.GhLookupError) as exc_info:
        gh_lib.option_id_for(_GATE_FIELD, "SKIP")
    assert "SKIP" in str(exc_info.value)
    assert "Gate Status" in str(exc_info.value)


def test_option_id_for_raises_on_field_with_no_options():
    with pytest.raises(gh_lib.GhLookupError):
        gh_lib.option_id_for({"id": "F_DETAIL", "name": "Criteria Detail"}, "PASS")


def test_item_field_value_reads_gh_first_char_lowered_key():
    """`gh project item-list --format json` keys custom-field values by the
    field name with only its FIRST character lowercased — verified against the
    live API 2026-08-01: `Gate Status` → `"gate Status"`."""
    item = {"id": "ITEM_1", "gate Status": "PENDING", "criteria Detail": "no scorecard"}
    assert gh_lib.item_field_value(item, "Gate Status") == "PENDING"
    assert gh_lib.item_field_value(item, "Criteria Detail") == "no scorecard"


def test_item_field_value_reads_exact_key():
    assert gh_lib.item_field_value({"Gate Status": "PASS"}, "Gate Status") == "PASS"


def test_item_field_value_falls_back_to_normalized_key():
    """Defensive: gh's key transform isn't a documented contract."""
    assert gh_lib.item_field_value({"gatestatus": "WARN"}, "Gate Status") == "WARN"


def test_item_field_value_none_when_field_unset():
    """gh omits never-set fields entirely — callers must treat that as
    unknown, not as an empty-string match."""
    assert gh_lib.item_field_value({"id": "ITEM_1", "title": "x"}, "Criteria Detail") is None


def test_find_item_by_content_title_matches(monkeypatch):
    _mock_json(
        monkeypatch,
        {
            (
                "project",
                "item-list",
                "2",
                "--owner",
                "sibyl-o",
                "--format",
                "json",
                "-L",
                "100",
            ): {
                "items": [
                    {
                        "id": "ITEM_1",
                        "title": "Release Gate: v1.0",
                        "content": {"title": "Release Gate: v1.0", "url": "..."},
                    },
                    {
                        "id": "ITEM_2",
                        "title": "Release Gate: v1.1",
                        "content": {"title": "Release Gate: v1.1", "url": "..."},
                    },
                ]
            }
        },
    )
    result = gh_lib.find_item_by_content_title("sibyl-o", 2, "Release Gate: v1.1")
    assert result["id"] == "ITEM_2"
