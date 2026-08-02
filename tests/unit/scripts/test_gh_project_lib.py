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


def test_run_graphql_prepends_gh_api_graphql(monkeypatch):
    captured = {}

    def _capture(args, **kwargs):
        captured["args"] = args
        result = MagicMock()
        result.returncode = 0
        result.stdout = '{"data": {"ok": true}}'
        result.stderr = ""
        return result

    monkeypatch.setattr(subprocess, "run", _capture)
    data = gh_lib.run_graphql(
        "query { viewer { login } }", str_vars={"owner": "sibyl-o"}, int_vars={"number": 6}
    )
    assert captured["args"][:3] == ["gh", "api", "graphql"]
    assert "-f" in captured["args"] and "owner=sibyl-o" in captured["args"]
    assert "-F" in captured["args"] and "number=6" in captured["args"]
    assert data == {"ok": True}


def test_run_graphql_raises_on_nonzero_exit(monkeypatch):
    monkeypatch.setattr(
        subprocess, "run", _fake_run(1, stderr="missing required scopes [read:project]")
    )
    with pytest.raises(gh_lib.GhCommandError):
        gh_lib.run_graphql("query { viewer { login } }")


def test_run_graphql_raises_on_graphql_errors_even_with_exit_0(monkeypatch):
    """A GraphQL response can carry `errors` alongside HTTP 200 / exit 0 —
    e.g. a field-level permission error. Treat that the same as a hard `gh`
    failure rather than letting callers read an empty `data` as "not found"."""
    body = '{"data": null, "errors": [{"message": "Resource not accessible"}]}'
    monkeypatch.setattr(subprocess, "run", _fake_run(0, stdout=body))
    with pytest.raises(gh_lib.GhCommandError) as exc_info:
        gh_lib.run_graphql("query { viewer { login } }")
    assert "Resource not accessible" in str(exc_info.value)


def _mock_graphql(monkeypatch, mapping):
    """monkeypatch gh_lib.run_graphql to return mapping[query] (keyed by the
    exact query/mutation string), ignoring the variables passed."""

    def _fake(query, str_vars=None, int_vars=None):
        if query not in mapping:
            raise AssertionError(f"unexpected graphql query: {query!r}")
        return mapping[query]

    monkeypatch.setattr(gh_lib, "run_graphql", _fake)


def test_find_project_by_title_matches(monkeypatch):
    _mock_graphql(
        monkeypatch,
        {
            gh_lib._PROJECTS_QUERY: {
                "organization": {
                    "projectsV2": {
                        "nodes": [
                            {"number": 1, "id": "PVT_1", "title": "Measurement"},
                            {"number": 2, "id": "PVT_2", "title": "Release Ladder"},
                        ]
                    }
                }
            }
        },
    )
    result = gh_lib.find_project_by_title("sibyl-o", "Release Ladder")
    assert result == {"number": 2, "id": "PVT_2", "title": "Release Ladder"}


def test_find_project_by_title_no_match_returns_none(monkeypatch):
    _mock_graphql(
        monkeypatch,
        {gh_lib._PROJECTS_QUERY: {"organization": {"projectsV2": {"nodes": []}}}},
    )
    assert gh_lib.find_project_by_title("sibyl-o", "Nope") is None


def test_find_field_by_name_matches(monkeypatch):
    _mock_graphql(
        monkeypatch,
        {
            gh_lib._FIELDS_QUERY: {
                "organization": {
                    "projectV2": {
                        "fields": {
                            "nodes": [
                                {"__typename": "ProjectV2Field", "id": "F_1", "name": "Title"},
                                {
                                    "__typename": "ProjectV2SingleSelectField",
                                    "id": "F_2",
                                    "name": "Gate Status",
                                    "options": [
                                        {"id": "OPT_PASS", "name": "PASS"},
                                        {"id": "OPT_FAIL", "name": "FAIL"},
                                    ],
                                },
                            ]
                        }
                    }
                }
            }
        },
    )
    result = gh_lib.find_field_by_name("sibyl-o", 2, "Gate Status")
    assert result["id"] == "F_2"
    assert result["options"][0]["name"] == "PASS"


def test_find_field_by_name_no_match_returns_none(monkeypatch):
    _mock_graphql(
        monkeypatch,
        {gh_lib._FIELDS_QUERY: {"organization": {"projectV2": {"fields": {"nodes": []}}}}},
    )
    assert gh_lib.find_field_by_name("sibyl-o", 2, "Nope") is None


_GATE_FIELD = {
    "id": "F_2",
    "name": "Gate Status",
    "options": [{"id": "OPT_PASS", "name": "PASS"}, {"id": "OPT_FAIL", "name": "FAIL"}],
}
_FIELDS_RESPONSE = {
    "organization": {
        "projectV2": {
            "fields": {"nodes": [{"__typename": "ProjectV2SingleSelectField", **_GATE_FIELD}]}
        }
    }
}


def test_require_field_returns_field_when_found(monkeypatch):
    _mock_graphql(monkeypatch, {gh_lib._FIELDS_QUERY: _FIELDS_RESPONSE})
    result = gh_lib.require_field("sibyl-o", 2, "Gate Status")
    assert result["id"] == "F_2"
    assert result["options"] == _GATE_FIELD["options"]


def test_require_field_raises_when_missing(monkeypatch):
    """The guarded replacement for `find_field_by_name(...)["id"]`, which
    raised an opaque `TypeError: 'NoneType' object is not subscriptable`."""
    _mock_graphql(
        monkeypatch,
        {
            gh_lib._FIELDS_QUERY: {
                "organization": {
                    "projectV2": {
                        "fields": {
                            "nodes": [
                                {"__typename": "ProjectV2Field", "id": "F_1", "name": "Title"}
                            ]
                        }
                    }
                }
            }
        },
    )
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


def _item_node(item_id, title, url="...", field_values=None):
    return {
        "id": item_id,
        "content": {"__typename": "Issue", "title": title, "url": url},
        "fieldValues": {"nodes": field_values or []},
    }


def test_find_item_by_content_title_matches(monkeypatch):
    _mock_graphql(
        monkeypatch,
        {
            gh_lib._ITEMS_QUERY: {
                "organization": {
                    "projectV2": {
                        "items": {
                            "nodes": [
                                _item_node("ITEM_1", "Release Gate: v1.0"),
                                _item_node("ITEM_2", "Release Gate: v1.1"),
                            ]
                        }
                    }
                }
            }
        },
    )
    result = gh_lib.find_item_by_content_title("sibyl-o", 2, "Release Gate: v1.1")
    assert result["id"] == "ITEM_2"
    assert result["content"] == {"title": "Release Gate: v1.1", "url": "..."}


def test_find_item_by_content_title_reshapes_field_values(monkeypatch):
    """GraphQL field values come back typed (text/singleSelect/date) keyed by
    field name — reshaped so `item_field_value` can read them the same way it
    reads the old `gh project item-list` JSON shape."""
    node = _item_node(
        "ITEM_2",
        "Release Gate: v1.1",
        field_values=[
            {
                "__typename": "ProjectV2ItemFieldSingleSelectValue",
                "name": "FAIL",
                "field": {"name": "Gate Status"},
            },
            {
                "__typename": "ProjectV2ItemFieldTextValue",
                "text": "M1  FAIL  no look yet",
                "field": {"name": "Criteria Detail"},
            },
            {
                "__typename": "ProjectV2ItemFieldDateValue",
                "date": "2026-08-01",
                "field": {"name": "Last Synced"},
            },
        ],
    )
    _mock_graphql(
        monkeypatch,
        {gh_lib._ITEMS_QUERY: {"organization": {"projectV2": {"items": {"nodes": [node]}}}}},
    )
    result = gh_lib.find_item_by_content_title("sibyl-o", 2, "Release Gate: v1.1")
    assert gh_lib.item_field_value(result, "Gate Status") == "FAIL"
    assert gh_lib.item_field_value(result, "Criteria Detail") == "M1  FAIL  no look yet"
    assert gh_lib.item_field_value(result, "Last Synced") == "2026-08-01"


def test_find_item_by_content_title_no_match_returns_none(monkeypatch):
    _mock_graphql(
        monkeypatch,
        {gh_lib._ITEMS_QUERY: {"organization": {"projectV2": {"items": {"nodes": []}}}}},
    )
    assert gh_lib.find_item_by_content_title("sibyl-o", 2, "Nope") is None


def test_set_item_single_select_sends_option_id(monkeypatch):
    captured = {}
    monkeypatch.setattr(
        gh_lib,
        "run_graphql",
        lambda query, str_vars=None, int_vars=None: captured.update(query=query, str_vars=str_vars),
    )
    gh_lib.set_item_single_select("PVT_1", "ITEM_1", "F_GATE", "OPT_FAIL")
    assert captured["query"] == gh_lib._SET_SINGLE_SELECT_MUTATION
    assert captured["str_vars"] == {
        "projectId": "PVT_1",
        "itemId": "ITEM_1",
        "fieldId": "F_GATE",
        "optionId": "OPT_FAIL",
    }


def test_set_item_text_sends_text(monkeypatch):
    captured = {}
    monkeypatch.setattr(
        gh_lib,
        "run_graphql",
        lambda query, str_vars=None, int_vars=None: captured.update(query=query, str_vars=str_vars),
    )
    gh_lib.set_item_text("PVT_1", "ITEM_1", "F_DETAIL", "M1  FAIL  x")
    assert captured["query"] == gh_lib._SET_TEXT_MUTATION
    assert captured["str_vars"]["text"] == "M1  FAIL  x"


def test_set_item_date_sends_date(monkeypatch):
    captured = {}
    monkeypatch.setattr(
        gh_lib,
        "run_graphql",
        lambda query, str_vars=None, int_vars=None: captured.update(query=query, str_vars=str_vars),
    )
    gh_lib.set_item_date("PVT_1", "ITEM_1", "F_SYNCED", "2026-08-02")
    assert captured["query"] == gh_lib._SET_DATE_MUTATION
    assert captured["str_vars"]["date"] == "2026-08-02"
