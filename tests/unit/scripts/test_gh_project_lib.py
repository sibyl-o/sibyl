"""Tests for scripts/_gh_project_lib.py — the shared `gh` CLI wrapper.

Every function here shells out to the real `gh` binary in production; tests
never do that — they monkeypatch subprocess.run and assert on the argv gh
would have received, plus on how stdout/stderr/returncode get turned into
either a return value or a GhCommandError.
"""

from __future__ import annotations

import importlib.util
import json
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


def test_run_graphql_raises_on_non_json_stdout(monkeypatch):
    """A genuine transport failure (empty/garbled stdout) — nothing to salvage."""
    monkeypatch.setattr(
        subprocess, "run", _fake_run(1, stderr="missing required scopes [read:project]")
    )
    with pytest.raises(gh_lib.GhCommandError) as exc_info:
        gh_lib.run_graphql("query { viewer { login } }")
    assert "missing required scopes" in str(exc_info.value)


def test_run_graphql_raises_on_graphql_errors_even_with_exit_0(monkeypatch):
    """A GraphQL response can carry `errors` alongside HTTP 200 / exit 0 —
    e.g. a field-level permission error. Treat that the same as a hard `gh`
    failure rather than letting callers read an empty `data` as "not found"."""
    body = '{"data": null, "errors": [{"message": "Resource not accessible"}]}'
    monkeypatch.setattr(subprocess, "run", _fake_run(0, stdout=body))
    with pytest.raises(gh_lib.GhCommandError) as exc_info:
        gh_lib.run_graphql("query { viewer { login } }")
    assert "Resource not accessible" in str(exc_info.value)


def test_run_graphql_tolerates_owner_type_not_found_alongside_real_data(monkeypatch):
    """Every owner-scoped query here asks for BOTH organization(login:) and
    user(login:) in one request, since a login can't be both. `gh` exits
    non-zero and the body carries a NOT_FOUND error for whichever side
    DIDN'T match — verified live against the real API 2026-08-02 — but the
    OTHER side's `data` is real and usable. That specific error shape must
    not be treated as a hard failure."""
    body = json.dumps(
        {
            "data": {"organization": {"id": "O_1"}, "user": None},
            "errors": [
                {
                    "type": "NOT_FOUND",
                    "path": ["user"],
                    "message": "Could not resolve to a User with the login of 'sibyl-o'.",
                }
            ],
        }
    )
    monkeypatch.setattr(subprocess, "run", _fake_run(1, stdout=body))
    data = gh_lib.run_graphql("query($owner: String!) { organization(login: $owner) { id } }")
    assert data == {"organization": {"id": "O_1"}, "user": None}


def test_run_graphql_still_raises_on_other_not_found_errors(monkeypatch):
    """A NOT_FOUND on some OTHER path (not the owner-resolution root fields)
    must still raise — only the specific organization/user shape is tolerated."""
    body = json.dumps(
        {
            "data": {"organization": {"projectV2": None}},
            "errors": [{"type": "NOT_FOUND", "path": ["organization", "repository"]}],
        }
    )
    monkeypatch.setattr(subprocess, "run", _fake_run(1, stdout=body))
    with pytest.raises(gh_lib.GhCommandError):
        gh_lib.run_graphql('query { organization(login: "x") { repository(name: "y") { id } } }')


def test_run_graphql_raises_on_nonzero_exit_with_no_graphql_errors(monkeypatch):
    """2026-08-02 panel-review finding: `gh api` prints an HTTP-error response
    body (e.g. a 401 "Bad credentials") to stdout, and that body is
    REST-shaped JSON with no `errors` key and no `data` key. Unguarded, that
    parses fine, `errors or []` is empty, `hard_errors` is empty, and
    `parsed.get("data") or {}` silently returns `{}` — indistinguishable
    from a real empty-but-successful response. A revoked/rate-limited token
    must not be misdiagnosed as "project not found"."""
    body = json.dumps(
        {"message": "Bad credentials", "documentation_url": "https://docs.github.com"}
    )
    monkeypatch.setattr(subprocess, "run", _fake_run(1, stdout=body))
    with pytest.raises(gh_lib.GhCommandError) as exc_info:
        gh_lib.run_graphql("query { viewer { login } }")
    assert "Bad credentials" in str(exc_info.value)


def test_run_graphql_raises_on_non_dict_json_body(monkeypatch):
    """`json.loads` succeeding doesn't mean the body is a GraphQL response
    shape — a bare `null`/array must not reach `parsed.get(...)` and crash
    with an unguarded AttributeError."""
    monkeypatch.setattr(subprocess, "run", _fake_run(0, stdout="null"))
    with pytest.raises(gh_lib.GhCommandError, match="non-object JSON"):
        gh_lib.run_graphql("query { viewer { login } }")


def _mock_graphql(monkeypatch, mapping):
    """monkeypatch gh_lib.run_graphql to return mapping[query] (keyed by the
    exact query/mutation string), ignoring the variables passed. Fixtures
    that omit `pageInfo` are treated as a single page (hasNextPage is falsy),
    which is what every non-pagination-specific test below wants."""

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


def test_find_project_by_title_owner_not_found_returns_none(monkeypatch):
    """Neither organization nor user resolved (owner doesn't exist at all) —
    a real, distinct condition from "owner exists, project doesn't"."""
    _mock_graphql(monkeypatch, {gh_lib._PROJECTS_QUERY: {}})
    assert gh_lib.find_project_by_title("no-such-owner", "Anything") is None


def test_find_project_by_title_falls_back_to_user_root(monkeypatch):
    """organization(login:) resolves to null (owner is a personal account,
    not an org) — the user(login:) side of the same response is used instead."""
    _mock_graphql(
        monkeypatch,
        {
            gh_lib._PROJECTS_QUERY: {
                "organization": None,
                "user": {"projectsV2": {"nodes": [{"number": 9, "id": "PVT_9", "title": "Solo"}]}},
            }
        },
    )
    result = gh_lib.find_project_by_title("torvalds", "Solo")
    assert result == {"number": 9, "id": "PVT_9", "title": "Solo"}


def test_find_project_by_title_skips_null_nodes_in_list(monkeypatch):
    """GraphQL connections can null-propagate an individual nodes[] entry —
    must not crash iterating past it."""
    _mock_graphql(
        monkeypatch,
        {
            gh_lib._PROJECTS_QUERY: {
                "organization": {
                    "projectsV2": {
                        "nodes": [None, {"number": 2, "id": "PVT_2", "title": "Release Ladder"}]
                    }
                }
            }
        },
    )
    result = gh_lib.find_project_by_title("sibyl-o", "Release Ladder")
    assert result == {"number": 2, "id": "PVT_2", "title": "Release Ladder"}


def test_find_project_by_title_paginates(monkeypatch):
    """A match on page 2 is found, and the second call carries `after` set
    to page 1's endCursor."""
    calls = []
    pages = [
        {
            "organization": {
                "projectsV2": {
                    "nodes": [{"number": 1, "id": "PVT_1", "title": "Measurement"}],
                    "pageInfo": {"hasNextPage": True, "endCursor": "CURSOR_1"},
                }
            }
        },
        {
            "organization": {
                "projectsV2": {
                    "nodes": [{"number": 2, "id": "PVT_2", "title": "Release Ladder"}],
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                }
            }
        },
    ]

    def _fake(query, str_vars=None, int_vars=None):
        calls.append(dict(str_vars or {}))
        return pages[len(calls) - 1]

    monkeypatch.setattr(gh_lib, "run_graphql", _fake)
    result = gh_lib.find_project_by_title("sibyl-o", "Release Ladder")
    assert result == {"number": 2, "id": "PVT_2", "title": "Release Ladder"}
    assert len(calls) == 2
    assert "after" not in calls[0]
    assert calls[1]["after"] == "CURSOR_1"


def test_find_project_by_title_terminates_on_missing_endcursor(monkeypatch):
    """2026-08-02 panel-review finding (independently caught by every
    external reviewer that returned): `hasNextPage: true` with a missing/
    null `endCursor` is a GraphQL contract violation, but if it ever
    happens, the next request would omit `after` entirely, silently
    re-fetch page 1, and loop forever. Must terminate instead of hanging."""
    calls = []
    poisoned_page = {
        "organization": {
            "projectsV2": {
                "nodes": [{"number": 1, "id": "PVT_1", "title": "Measurement"}],
                "pageInfo": {"hasNextPage": True, "endCursor": None},
            }
        }
    }

    def _fake(query, str_vars=None, int_vars=None):
        calls.append(dict(str_vars or {}))
        return poisoned_page

    monkeypatch.setattr(gh_lib, "run_graphql", _fake)
    result = gh_lib.find_project_by_title("sibyl-o", "Release Ladder")
    assert result is None
    assert len(calls) == 1  # terminated after the first page, did not loop


def test_paginate_owner_scoped_stops_at_max_pages(monkeypatch):
    """A pathological or adversarial API that always claims hasNextPage with
    a real (changing) cursor must still be bounded — not an unbounded loop
    burning Actions minutes."""
    calls = []

    def _fake(query, str_vars=None, int_vars=None):
        calls.append(dict(str_vars or {}))
        cursor = f"CURSOR_{len(calls)}"
        return {
            "organization": {
                "projectsV2": {
                    "nodes": [],
                    "pageInfo": {"hasNextPage": True, "endCursor": cursor},
                }
            }
        }

    monkeypatch.setattr(gh_lib, "run_graphql", _fake)
    result = gh_lib.find_project_by_title("sibyl-o", "Never Matches")
    assert result is None
    assert len(calls) == gh_lib._MAX_PAGES


def test_find_field_by_name_paginates(monkeypatch):
    """Same pagination contract as find_project_by_title, exercised through
    the extra projectV2 nesting level — a copy/nesting regression here
    wouldn't be caught by testing find_project_by_title alone."""
    calls = []
    pages = [
        {
            "organization": {
                "projectV2": {
                    "fields": {
                        "nodes": [{"id": "F_1", "name": "Title"}],
                        "pageInfo": {"hasNextPage": True, "endCursor": "CURSOR_1"},
                    }
                }
            }
        },
        {
            "organization": {
                "projectV2": {
                    "fields": {
                        "nodes": [{"id": "F_2", "name": "Gate Status"}],
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                    }
                }
            }
        },
    ]

    def _fake(query, str_vars=None, int_vars=None):
        calls.append(dict(str_vars or {}))
        return pages[len(calls) - 1]

    monkeypatch.setattr(gh_lib, "run_graphql", _fake)
    result = gh_lib.find_field_by_name("sibyl-o", 2, "Gate Status")
    assert result == {"id": "F_2", "name": "Gate Status"}
    assert len(calls) == 2
    assert calls[1]["after"] == "CURSOR_1"


def test_find_item_by_content_title_paginates(monkeypatch):
    """Same pagination contract, exercised through find_item_by_content_title
    (which also applies the `transform=_item_from_node` reshape)."""
    calls = []
    pages = [
        {
            "organization": {
                "projectV2": {
                    "items": {
                        "nodes": [_item_node("ITEM_1", "Release Gate: v1.0")],
                        "pageInfo": {"hasNextPage": True, "endCursor": "CURSOR_1"},
                    }
                }
            }
        },
        {
            "organization": {
                "projectV2": {
                    "items": {
                        "nodes": [_item_node("ITEM_2", "Release Gate: v1.1")],
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                    }
                }
            }
        },
    ]

    def _fake(query, str_vars=None, int_vars=None):
        calls.append(dict(str_vars or {}))
        return pages[len(calls) - 1]

    monkeypatch.setattr(gh_lib, "run_graphql", _fake)
    result = gh_lib.find_item_by_content_title("sibyl-o", 2, "Release Gate: v1.1")
    assert result["id"] == "ITEM_2"
    assert len(calls) == 2
    assert calls[1]["after"] == "CURSOR_1"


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


def test_find_field_by_name_project_not_found_returns_none(monkeypatch):
    """`projectV2: null` (the numbered project doesn't exist) is a distinct
    condition from "project exists, has zero matching fields" — both return
    None, but this is the branch that was previously untested."""
    _mock_graphql(
        monkeypatch,
        {gh_lib._FIELDS_QUERY: {"organization": {"projectV2": None}}},
    )
    assert gh_lib.find_field_by_name("sibyl-o", 999, "Gate Status") is None


def test_find_field_by_name_skips_null_nodes_in_list(monkeypatch):
    _mock_graphql(
        monkeypatch,
        {
            gh_lib._FIELDS_QUERY: {
                "organization": {
                    "projectV2": {
                        "fields": {
                            "nodes": [
                                None,
                                {"__typename": "ProjectV2Field", "id": "F_1", "name": "Title"},
                            ]
                        }
                    }
                }
            }
        },
    )
    result = gh_lib.find_field_by_name("sibyl-o", 2, "Title")
    assert result["id"] == "F_1"


def test_find_field_by_name_finds_multiselect_field_with_options(monkeypatch):
    """ProjectV2MultiSelectField (previously unhandled by the query's inline
    fragments — the review's finding #3). `multiSelectOptions` is aliased to
    `options` in the query itself, so the response shape here matches
    SingleSelectField's — no separate Python-side handling needed."""
    _mock_graphql(
        monkeypatch,
        {
            gh_lib._FIELDS_QUERY: {
                "organization": {
                    "projectV2": {
                        "fields": {
                            "nodes": [
                                {
                                    "__typename": "ProjectV2MultiSelectField",
                                    "id": "F_TAGS",
                                    "name": "Tags",
                                    "options": [{"id": "OPT_A", "name": "A"}],
                                }
                            ]
                        }
                    }
                }
            }
        },
    )
    result = gh_lib.find_field_by_name("sibyl-o", 2, "Tags")
    assert result["id"] == "F_TAGS"
    assert gh_lib.option_id_for(result, "A") == "OPT_A"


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


def test_find_item_by_content_title_reshapes_every_field_value_union_member(monkeypatch):
    """Covers all 13 real ProjectV2ItemFieldValue union members (verified
    against GitHub's public schema.docs.graphql), not just the 3 custom-field
    types this dashboard currently writes — the review's finding #4: an
    unhandled type must never silently vanish."""
    node = _item_node(
        "ITEM_3",
        "Some Item",
        field_values=[
            {
                "__typename": "ProjectV2ItemFieldNumberValue",
                "number": 42.5,
                "field": {"name": "Score"},
            },
            {
                "__typename": "ProjectV2ItemFieldMultiSelectValue",
                "value": "a, b",
                "field": {"name": "Tags"},
            },
            {
                "__typename": "ProjectV2ItemFieldIterationValue",
                "title": "Sprint 3",
                "field": {"name": "Iteration"},
            },
            {
                "__typename": "ProjectV2ItemFieldLabelValue",
                "labels": {"nodes": [{"name": "bug"}, {"name": "release-gate"}]},
                "field": {"name": "Labels"},
            },
            {
                "__typename": "ProjectV2ItemFieldMilestoneValue",
                "milestone": {"title": "v1.1"},
                "field": {"name": "Milestone"},
            },
            {
                "__typename": "ProjectV2ItemFieldPullRequestValue",
                "pullRequests": {"nodes": [{"number": 1645}, {"number": 1622}]},
                "field": {"name": "Linked PRs"},
            },
            {
                "__typename": "ProjectV2ItemFieldRepositoryValue",
                "repository": {"nameWithOwner": "sibyl-o/sibyl"},
                "field": {"name": "Repository"},
            },
            {
                "__typename": "ProjectV2ItemFieldReviewerValue",
                "reviewers": {"nodes": [{"__typename": "User", "login": "raold"}]},
                "field": {"name": "Reviewers"},
            },
            {
                "__typename": "ProjectV2ItemFieldUserValue",
                "users": {"nodes": [{"login": "raold"}]},
                "field": {"name": "Assignees"},
            },
            {
                "__typename": "ProjectV2ItemIssueFieldValue",
                "field": {"name": "Some Future Field"},
            },
        ],
    )
    _mock_graphql(
        monkeypatch,
        {gh_lib._ITEMS_QUERY: {"organization": {"projectV2": {"items": {"nodes": [node]}}}}},
    )
    result = gh_lib.find_item_by_content_title("sibyl-o", 2, "Some Item")
    assert gh_lib.item_field_value(result, "Score") == 42.5
    assert gh_lib.item_field_value(result, "Tags") == "a, b"
    assert gh_lib.item_field_value(result, "Iteration") == "Sprint 3"
    assert gh_lib.item_field_value(result, "Labels") == "bug, release-gate"
    assert gh_lib.item_field_value(result, "Milestone") == "v1.1"
    assert gh_lib.item_field_value(result, "Linked PRs") == "#1645, #1622"
    assert gh_lib.item_field_value(result, "Repository") == "sibyl-o/sibyl"
    assert gh_lib.item_field_value(result, "Reviewers") == "raold"
    assert gh_lib.item_field_value(result, "Assignees") == "raold"
    # No case for this type: still visible (field.name IS captured), never
    # a silent None indistinguishable from "field never set".
    unparsed = gh_lib.item_field_value(result, "Some Future Field")
    assert unparsed is not None
    assert "ProjectV2ItemIssueFieldValue" in unparsed


def test_find_item_by_content_title_skips_null_field_value_and_node_entries(monkeypatch):
    node = _item_node(
        "ITEM_4",
        "Null-guard item",
        field_values=[
            None,
            {
                "__typename": "ProjectV2ItemFieldTextValue",
                "text": "ok",
                "field": {"name": "Criteria Detail"},
            },
        ],
    )
    _mock_graphql(
        monkeypatch,
        {gh_lib._ITEMS_QUERY: {"organization": {"projectV2": {"items": {"nodes": [None, node]}}}}},
    )
    result = gh_lib.find_item_by_content_title("sibyl-o", 2, "Null-guard item")
    assert result["id"] == "ITEM_4"
    assert gh_lib.item_field_value(result, "Criteria Detail") == "ok"


def test_find_item_by_content_title_no_match_returns_none(monkeypatch):
    _mock_graphql(
        monkeypatch,
        {gh_lib._ITEMS_QUERY: {"organization": {"projectV2": {"items": {"nodes": []}}}}},
    )
    assert gh_lib.find_item_by_content_title("sibyl-o", 2, "Nope") is None


def test_find_item_by_content_title_project_not_found_returns_none(monkeypatch):
    _mock_graphql(monkeypatch, {gh_lib._ITEMS_QUERY: {"organization": {"projectV2": None}}})
    assert gh_lib.find_item_by_content_title("sibyl-o", 999, "Anything") is None


_MUTATION_SUCCESS = {"updateProjectV2ItemFieldValue": {"projectV2Item": {"id": "ITEM_1"}}}


def _mock_mutation(monkeypatch, result=None):
    captured = {}

    def _fake(query, str_vars=None, int_vars=None):
        captured.update(query=query, str_vars=str_vars)
        return _MUTATION_SUCCESS if result is None else result

    monkeypatch.setattr(gh_lib, "run_graphql", _fake)
    return captured


def test_set_item_single_select_sends_option_id(monkeypatch):
    captured = _mock_mutation(monkeypatch)
    gh_lib.set_item_single_select("PVT_1", "ITEM_1", "F_GATE", "OPT_FAIL")
    assert captured["query"] == gh_lib._SET_SINGLE_SELECT_MUTATION
    assert captured["str_vars"] == {
        "projectId": "PVT_1",
        "itemId": "ITEM_1",
        "fieldId": "F_GATE",
        "optionId": "OPT_FAIL",
    }


def test_set_item_text_sends_text(monkeypatch):
    captured = _mock_mutation(monkeypatch)
    gh_lib.set_item_text("PVT_1", "ITEM_1", "F_DETAIL", "M1  FAIL  x")
    assert captured["query"] == gh_lib._SET_TEXT_MUTATION
    assert captured["str_vars"]["text"] == "M1  FAIL  x"


def test_set_item_date_sends_date(monkeypatch):
    captured = _mock_mutation(monkeypatch)
    gh_lib.set_item_date("PVT_1", "ITEM_1", "F_SYNCED", "2026-08-02")
    assert captured["query"] == gh_lib._SET_DATE_MUTATION
    assert captured["str_vars"]["date"] == "2026-08-02"


def test_set_item_single_select_raises_on_null_mutation_result(monkeypatch):
    """A null updateProjectV2ItemFieldValue with no GraphQL errors reads as
    a successful no-op unless explicitly checked — e.g. a token that can
    read Projects but not write to them."""
    _mock_mutation(monkeypatch, result={"updateProjectV2ItemFieldValue": None})
    with pytest.raises(gh_lib.GhCommandError, match="returned null"):
        gh_lib.set_item_single_select("PVT_1", "ITEM_1", "F_GATE", "OPT_FAIL")


def test_set_item_text_raises_on_null_mutation_result(monkeypatch):
    _mock_mutation(monkeypatch, result={"updateProjectV2ItemFieldValue": None})
    with pytest.raises(gh_lib.GhCommandError, match="returned null"):
        gh_lib.set_item_text("PVT_1", "ITEM_1", "F_DETAIL", "x")


def test_set_item_date_raises_on_null_mutation_result(monkeypatch):
    _mock_mutation(monkeypatch, result={"updateProjectV2ItemFieldValue": None})
    with pytest.raises(gh_lib.GhCommandError, match="returned null"):
        gh_lib.set_item_date("PVT_1", "ITEM_1", "F_SYNCED", "2026-08-02")
