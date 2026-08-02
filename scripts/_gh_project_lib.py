"""Shared `gh` CLI wrapper for the GH Projects/Milestones dev dashboard.

Used by scripts/setup_gh_dashboard.py (one-time idempotent creation) and
scripts/sync_release_gate.py (recurring criteria sync). All GitHub-side
mutations in this dashboard go through the `gh` CLI, never a raw GraphQL/REST
client — this module is the single subprocess boundary so callers can be
unit-tested by monkeypatching subprocess.run instead of mocking network I/O.

Design spec: docs/superpowers/specs/2026-08-01-gh-projects-dev-dashboard-design.md

**Why the read/write project helpers below go through `gh api graphql`
instead of `gh project <subcommand>` (2026-08-02):** `gh project list` /
`field-list` / `item-list` / `item-edit` do a CLIENT-SIDE preflight scope
check for the classic `read:project` OAuth scope, read off the
`X-OAuth-Scopes` response header. Fine-grained PATs never populate that
header — they use a per-resource permission model, not classic scopes — so
`gh project *` rejects a fine-grained token outright with `missing required
scopes [read:project]` even when the token's Projects permission is
correctly set to Read-and-write (known gh CLI limitation, cli/cli#9403,
still open). The CI `PROJECTS_SYNC_TOKEN` is necessarily fine-grained (see
the design spec §5's permission table), so the sync workflow's very first
scheduled run failed on this. `gh api graphql` has no such preflight — the
request goes straight to GitHub's GraphQL API, which evaluates the
fine-grained PAT's actual permissions correctly. `setup_gh_dashboard.py`'s
one-time `gh project create/field-create/item-add` calls are NOT touched
here: that script runs interactively under the owner's own `gh auth`
session (classic scopes, refreshed per spec §5), which isn't subject to
this bug, and porting its larger one-time-setup surface isn't needed to
unblock the recurring CI sync.
"""

from __future__ import annotations

import json
import subprocess
from typing import Any


class GhLookupError(RuntimeError):
    """A required GH Project field or field option could not be found."""


class GhCommandError(RuntimeError):
    """A `gh` invocation exited non-zero."""

    def __init__(self, args_list: list[str], returncode: int, stderr: str) -> None:
        self.args_list = args_list
        self.returncode = returncode
        self.stderr = stderr
        super().__init__(f"gh {' '.join(args_list)} exited {returncode}: {stderr.strip()}")


def run_gh(args: list[str], input_text: str | None = None) -> str:
    """Run `gh <args>`, returning stdout. Raises GhCommandError on failure."""
    result = subprocess.run(
        ["gh", *args],
        input=input_text,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise GhCommandError(args, result.returncode, result.stderr)
    return result.stdout


def run_gh_json(args: list[str]) -> Any:
    """Run `gh <args>` and parse stdout as JSON."""
    return json.loads(run_gh(args))


def run_graphql(
    query: str, str_vars: dict[str, str] | None = None, int_vars: dict[str, int] | None = None
) -> dict:
    """Run a GraphQL query/mutation via `gh api graphql`, returning `data`.

    `str_vars` become `-f name=value` (sent as GraphQL string scalars);
    `int_vars` become `-F name=value` (sent as typed/numeric scalars — needed
    for e.g. a project `number: Int!` variable, since `-f` always sends a
    JSON string). Raises GhCommandError if `gh` exits non-zero OR if the
    response body itself carries a GraphQL `errors` array — `gh api graphql`
    is expected to exit non-zero on the latter too, but checking the body
    directly means a logical GraphQL error can never be mistaken for an
    empty-but-successful result (e.g. "project not found" when the real
    story is a permissions error).
    """
    args = ["api", "graphql", "-f", f"query={query}"]
    for key, value in (str_vars or {}).items():
        args += ["-f", f"{key}={value}"]
    for key, value in (int_vars or {}).items():
        args += ["-F", f"{key}={value}"]
    raw = run_gh(args)
    parsed = json.loads(raw)
    if parsed.get("errors"):
        raise GhCommandError(args, 1, json.dumps(parsed["errors"]))
    return parsed.get("data") or {}


_PROJECTS_QUERY = """
query($owner: String!) {
  organization(login: $owner) {
    projectsV2(first: 100) {
      nodes { id number title }
    }
  }
}
"""

_FIELDS_QUERY = """
query($owner: String!, $number: Int!) {
  organization(login: $owner) {
    projectV2(number: $number) {
      fields(first: 100) {
        nodes {
          __typename
          ... on ProjectV2Field { id name }
          ... on ProjectV2SingleSelectField { id name options { id name } }
          ... on ProjectV2IterationField { id name }
        }
      }
    }
  }
}
"""


def find_project_by_title(owner: str, title: str) -> dict | None:
    """Look up a GH Project (v2) by exact title. None if no match."""
    data = run_graphql(_PROJECTS_QUERY, str_vars={"owner": owner})
    nodes = ((data.get("organization") or {}).get("projectsV2") or {}).get("nodes") or []
    for project in nodes:
        if project.get("title") == title:
            return project
    return None


def find_field_by_name(owner: str, project_number: int, name: str) -> dict | None:
    """Look up a custom field on a Project by exact name. None if no match."""
    data = run_graphql(
        _FIELDS_QUERY, str_vars={"owner": owner}, int_vars={"number": project_number}
    )
    project = (data.get("organization") or {}).get("projectV2")
    if project is None:
        return None
    nodes = (project.get("fields") or {}).get("nodes") or []
    for field in nodes:
        if field.get("name") == name:
            return field
    return None


def require_field(owner: str, project_number: int, name: str) -> dict:
    """find_field_by_name, but raise GhLookupError instead of returning None.

    Callers that go on to dereference `field["id"]` / `field["options"]` want a
    named failure, not a `TypeError: 'NoneType' object is not subscriptable`.
    """
    field = find_field_by_name(owner, project_number, name)
    if field is None:
        raise GhLookupError(f"field {name!r} not found on project {project_number} (owner {owner})")
    return field


def option_id_for(field: dict, option_name: str) -> str:
    """Return a SINGLE_SELECT field's option id by option name.

    Raises GhLookupError (not StopIteration) when the option is absent — e.g.
    a status the Project's field was never created with.
    """
    for option in field.get("options", []):
        if option["name"] == option_name:
            return option["id"]
    raise GhLookupError(f"option {option_name!r} not found on field {field.get('name')!r}")


def item_field_value(item: dict, field_name: str) -> Any | None:
    """Read a Project item's CURRENT value for a custom field, or None.

    `gh project item-list --format json` embeds each item's field values
    inline, keyed by the field name with only its FIRST character lowercased
    (verified against the live API 2026-08-01: the `Gate Status` field surfaces
    as the JSON key ``"gate Status"``). That transform isn't documented as
    stable, so match defensively: exact name, first-char-lowered, then a
    case/whitespace-insensitive sweep of the item's keys. Returns None when the
    field has never been set (gh omits unset fields entirely).
    """
    if field_name in item:
        return item[field_name]
    lowered = field_name[:1].lower() + field_name[1:]
    if lowered in item:
        return item[lowered]

    def _norm(text: str) -> str:
        return "".join(text.split()).lower()

    target = _norm(field_name)
    for key, value in item.items():
        if _norm(key) == target:
            return value
    return None


_ITEMS_QUERY = """
query($owner: String!, $number: Int!) {
  organization(login: $owner) {
    projectV2(number: $number) {
      items(first: 100) {
        nodes {
          id
          content {
            __typename
            ... on Issue { title url }
            ... on PullRequest { title url }
            ... on DraftIssue { title }
          }
          fieldValues(first: 50) {
            nodes {
              __typename
              ... on ProjectV2ItemFieldTextValue {
                text
                field { ... on ProjectV2FieldCommon { name } }
              }
              ... on ProjectV2ItemFieldSingleSelectValue {
                name
                field { ... on ProjectV2FieldCommon { name } }
              }
              ... on ProjectV2ItemFieldDateValue {
                date
                field { ... on ProjectV2FieldCommon { name } }
              }
            }
          }
        }
      }
    }
  }
}
"""


def _item_from_node(node: dict) -> dict:
    """Reshape one GraphQL project-item node into the flat dict callers use:
    `item["id"]`, `item["content"]["title"/"url"]`, and each custom field's
    CURRENT value keyed by its own field name (read back via
    `item_field_value`, which already does case/whitespace-insensitive
    matching — no need to replicate `gh`'s undocumented key-casing quirk
    here, only to feed it a value under a reasonably-matching key).
    """
    content = node.get("content") or {}
    item: dict[str, Any] = {
        "id": node["id"],
        "content": {"title": content.get("title"), "url": content.get("url")},
    }
    for field_value in (node.get("fieldValues") or {}).get("nodes") or []:
        field_name = (field_value.get("field") or {}).get("name")
        if not field_name:
            continue
        typename = field_value.get("__typename")
        if typename == "ProjectV2ItemFieldTextValue":
            item[field_name] = field_value.get("text")
        elif typename == "ProjectV2ItemFieldSingleSelectValue":
            item[field_name] = field_value.get("name")
        elif typename == "ProjectV2ItemFieldDateValue":
            item[field_name] = field_value.get("date")
    return item


def find_item_by_content_title(owner: str, project_number: int, title: str) -> dict | None:
    """Look up a Project item by its content's (issue/PR) exact title."""
    data = run_graphql(_ITEMS_QUERY, str_vars={"owner": owner}, int_vars={"number": project_number})
    project = (data.get("organization") or {}).get("projectV2")
    if project is None:
        return None
    for node in (project.get("items") or {}).get("nodes") or []:
        item = _item_from_node(node)
        if item["content"].get("title") == title:
            return item
    return None


_SET_SINGLE_SELECT_MUTATION = """
mutation($projectId: ID!, $itemId: ID!, $fieldId: ID!, $optionId: String!) {
  updateProjectV2ItemFieldValue(input: {
    projectId: $projectId, itemId: $itemId, fieldId: $fieldId,
    value: { singleSelectOptionId: $optionId }
  }) { projectV2Item { id } }
}
"""

_SET_TEXT_MUTATION = """
mutation($projectId: ID!, $itemId: ID!, $fieldId: ID!, $text: String!) {
  updateProjectV2ItemFieldValue(input: {
    projectId: $projectId, itemId: $itemId, fieldId: $fieldId,
    value: { text: $text }
  }) { projectV2Item { id } }
}
"""

_SET_DATE_MUTATION = """
mutation($projectId: ID!, $itemId: ID!, $fieldId: ID!, $date: Date!) {
  updateProjectV2ItemFieldValue(input: {
    projectId: $projectId, itemId: $itemId, fieldId: $fieldId,
    value: { date: $date }
  }) { projectV2Item { id } }
}
"""


def set_item_single_select(project_id: str, item_id: str, field_id: str, option_id: str) -> None:
    """Set a single-select field (e.g. `Gate Status`) on a Project item."""
    run_graphql(
        _SET_SINGLE_SELECT_MUTATION,
        str_vars={
            "projectId": project_id,
            "itemId": item_id,
            "fieldId": field_id,
            "optionId": option_id,
        },
    )


def set_item_text(project_id: str, item_id: str, field_id: str, text: str) -> None:
    """Set a text field (e.g. `Criteria Detail`) on a Project item."""
    run_graphql(
        _SET_TEXT_MUTATION,
        str_vars={"projectId": project_id, "itemId": item_id, "fieldId": field_id, "text": text},
    )


def set_item_date(project_id: str, item_id: str, field_id: str, date: str) -> None:
    """Set a date field (e.g. `Last Synced`) on a Project item. `date` is an
    ISO-8601 string (e.g. `datetime.date.today().isoformat()`)."""
    run_graphql(
        _SET_DATE_MUTATION,
        str_vars={"projectId": project_id, "itemId": item_id, "fieldId": field_id, "date": date},
    )
