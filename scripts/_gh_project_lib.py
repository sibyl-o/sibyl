"""Shared `gh` CLI wrapper for the GH Projects/Milestones dev dashboard.

Used by scripts/setup_gh_dashboard.py (one-time idempotent creation) and
scripts/sync_release_gate.py (recurring criteria sync). All GitHub-side
mutations in this dashboard go through the `gh` CLI, never a raw GraphQL/REST
client — this module is the single subprocess boundary so callers can be
unit-tested by monkeypatching subprocess.run instead of mocking network I/O.

Design spec: docs/superpowers/specs/2026-08-01-gh-projects-dev-dashboard-design.md

**Why the read/write project helpers below go through `gh api graphql`
instead of `gh project <subcommand>` (2026-08-02):** `gh project list` /
`field-list` / `item-list` / `item-edit` do a CLIENT-SIDE preflight check for
the classic `read:project` OAuth scope, read off the `X-OAuth-Scopes`
response header. Fine-grained PATs never populate that header — they use a
per-resource permission model, not classic scopes — so `gh project *`
rejects a fine-grained token outright with `missing required scopes
[read:project]` even when the token's Projects permission is correctly set
to Read-and-write (known gh CLI limitation, cli/cli#9403, still open). The CI
`PROJECTS_SYNC_TOKEN` is necessarily fine-grained (see the design spec §5's
permission table), so the sync workflow's very first scheduled run failed on
this. `gh api graphql` has no such preflight — the request goes straight to
GitHub's GraphQL API, which evaluates the fine-grained PAT's actual
permissions correctly. `setup_gh_dashboard.py`'s one-time `gh project
create/field-create/item-add` calls are NOT touched here: that script runs
interactively under the owner's own `gh auth` session (classic scopes,
refreshed per spec §5), which isn't subject to this bug, and porting its
larger one-time-setup surface isn't needed to unblock the recurring CI sync.

**Query design notes (post-panel-review hardening, 2026-08-02):**
- Every list query requests `pageInfo { hasNextPage endCursor }` and the
  three lookup functions page through it — the Release Ladder project has
  ~7 items/~10 fields today, but a `first: 100` cap with no follow-up would
  silently truncate (and read as a false "not found") the moment any of
  projects/fields/items crosses 100.
- Every list query asks for BOTH `organization(login: $owner)` and
  `user(login: $owner)` — a login can't be both, so exactly one resolves —
  restoring the owner-type auto-detection `gh project list --owner` used to
  do. The old code hardcoded `organization(...)` only, which silently reads
  as "not found" rather than "wrong owner type" for a personal-account owner.
- The items query's `fieldValues` selection covers all 13 members of
  GitHub's `ProjectV2ItemFieldValue` union (verified against GitHub's public
  `schema.docs.graphql`, not just the 3 custom-field types this dashboard
  currently uses), so an item field of a type this reader doesn't have a
  first-class case for is still visible (a labeled placeholder string) —
  never a value that silently vanishes with no signal at all.
"""

from __future__ import annotations

import json
import subprocess
from typing import Any


class GhLookupError(RuntimeError):
    """A required GH Project field or field option could not be found."""


class GhCommandError(RuntimeError):
    """A `gh` invocation exited non-zero, or returned a malformed/error response."""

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


def _is_owner_resolution_error(error: dict) -> bool:
    """True for the specific, EXPECTED "wrong owner type" GraphQL error —
    e.g. `{"type":"NOT_FOUND","path":["user"],"message":"Could not resolve
    to a User with the login of 'sibyl-o'."}` when `sibyl-o` is really an
    Organization. Every query below asks for BOTH `organization(login:)` and
    `user(login:)` in one request (a login can't be both) so it never needs
    to know the owner's type up front; GitHub reports the non-matching side
    as a NOT_FOUND error on exactly that root field, alongside genuine `data`
    for whichever side DID resolve. Verified live 2026-08-02 against both
    directions (querying `organization()` for a User login, and `user()` for
    an Organization login) — same shape either way.
    """
    path = error.get("path") or []
    return (
        error.get("type") == "NOT_FOUND" and len(path) == 1 and path[0] in ("organization", "user")
    )


def run_graphql(
    query: str, str_vars: dict[str, str] | None = None, int_vars: dict[str, int] | None = None
) -> dict:
    """Run a GraphQL query/mutation via `gh api graphql`, returning `data`.

    `str_vars` become `-f name=value` (sent as GraphQL string scalars);
    `int_vars` become `-F name=value` (sent as typed/numeric scalars — needed
    for e.g. a project `number: Int!` variable, since `-f` always sends a
    JSON string).

    Calls `subprocess.run` directly rather than going through `run_gh`:
    `gh api graphql` exits non-zero whenever the response body carries ANY
    `errors` entry, even when `data` still carries a fully-usable result for
    another field in the same query (confirmed live 2026-08-02) — exactly
    what happens on every owner-scoped query here, since one of
    `organization`/`user` is EXPECTED to NOT_FOUND every single call. Going
    through `run_gh` would discard that usable `data` the moment `gh` set a
    non-zero exit code, for an "error" that isn't actually one.

    Raises GhCommandError if: stdout isn't valid JSON at all, or isn't a JSON
    object (a genuine transport failure — no `data` to salvage); the response
    carries any GraphQL error OTHER than the expected owner-resolution one
    (checked directly against the body rather than trusting gh's exit code
    alone, so a real logical error — bad permissions, a malformed query — can
    never be mistaken for an empty-but-successful result); or `gh` exited
    non-zero with NO GraphQL `errors` at all (not even a tolerated
    owner-resolution one) — that combination means the failure wasn't a
    GraphQL-level error in the first place, e.g. an HTTP 401/403 whose
    REST-shaped error body (`{"message": "Bad credentials", ...}`) happens to
    parse as JSON but carries neither `errors` nor real `data`. Left
    unguarded (2026-08-02 panel-review finding), that reads as an
    empty-but-successful response and gets misdiagnosed three call frames up
    as "project not found" — hours of debugging in the wrong direction for
    what was actually a revoked/rate-limited token.
    """
    args = ["api", "graphql", "-f", f"query={query}"]
    for key, value in (str_vars or {}).items():
        args += ["-f", f"{key}={value}"]
    for key, value in (int_vars or {}).items():
        args += ["-F", f"{key}={value}"]
    result = subprocess.run(["gh", *args], capture_output=True, text=True, check=False)
    try:
        parsed = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        stderr_or_stdout = result.stderr or result.stdout
        raise GhCommandError(
            args, result.returncode, f"non-JSON stdout ({exc}): {stderr_or_stdout}"
        ) from exc
    if not isinstance(parsed, dict):
        raise GhCommandError(
            args, result.returncode or 1, f"non-object JSON stdout: {result.stdout[:500]}"
        )
    errors = parsed.get("errors") or []
    hard_errors = [e for e in errors if not _is_owner_resolution_error(e)]
    if hard_errors:
        raise GhCommandError(args, result.returncode or 1, json.dumps(hard_errors))
    if result.returncode != 0 and not errors:
        raise GhCommandError(args, result.returncode, result.stderr or result.stdout)
    return parsed.get("data") or {}


def _owner_root(data: dict) -> dict | None:
    """Pick whichever of `organization`/`user` resolved for $owner — a login
    can't be both, so this is exactly the auto-detection `gh project list
    --owner` used to do. None if neither resolved (owner doesn't exist)."""
    return data.get("organization") or data.get("user")


_PROJECTS_QUERY = """
query($owner: String!, $after: String) {
  organization(login: $owner) { ...ProjectsPage }
  user(login: $owner) { ...ProjectsPage }
}

fragment ProjectsPage on ProjectV2Owner {
  projectsV2(first: 100, after: $after) {
    nodes { id number title }
    pageInfo { hasNextPage endCursor }
  }
}
"""

_FIELDS_QUERY = """
query($owner: String!, $number: Int!, $after: String) {
  organization(login: $owner) { projectV2(number: $number) { ...FieldsPage } }
  user(login: $owner) { projectV2(number: $number) { ...FieldsPage } }
}

fragment FieldsPage on ProjectV2 {
  fields(first: 100, after: $after) {
    nodes {
      __typename
      ... on ProjectV2Field { id name }
      ... on ProjectV2SingleSelectField { id name options { id name } }
      ... on ProjectV2MultiSelectField { id name options: multiSelectOptions { id name } }
      ... on ProjectV2IterationField { id name }
    }
    pageInfo { hasNextPage endCursor }
  }
}
"""

_ITEMS_QUERY = """
query($owner: String!, $number: Int!, $after: String) {
  organization(login: $owner) { projectV2(number: $number) { ...ItemsPage } }
  user(login: $owner) { projectV2(number: $number) { ...ItemsPage } }
}

fragment ItemsPage on ProjectV2 {
  items(first: 100, after: $after) {
    nodes {
      id
      content {
        __typename
        ... on Issue { title url }
        ... on PullRequest { title url }
        ... on DraftIssue { title }
      }
      fieldValues(first: 100) { nodes { ...ItemFieldValue } }
    }
    pageInfo { hasNextPage endCursor }
  }
}

fragment FieldName on ProjectV2FieldConfiguration {
  ... on ProjectV2FieldCommon { name }
}

# The labels/pullRequests/reviewers/users sub-connections below cap at
# first:20 with no pagination — deliberately unpaginated (unlike
# projects/fields/items/fieldValues above): these are display/change-
# detection collapses of built-in GitHub metadata fields this dashboard
# never reads today, not the 3 custom fields it actually syncs. A 21st
# label/reviewer/etc. would silently drop from the joined string.
fragment ItemFieldValue on ProjectV2ItemFieldValue {
  __typename
  ... on ProjectV2ItemFieldTextValue { text field { ...FieldName } }
  ... on ProjectV2ItemFieldSingleSelectValue { name field { ...FieldName } }
  ... on ProjectV2ItemFieldDateValue { date field { ...FieldName } }
  ... on ProjectV2ItemFieldNumberValue { number field { ...FieldName } }
  ... on ProjectV2ItemFieldMultiSelectValue { value field { ...FieldName } }
  ... on ProjectV2ItemFieldIterationValue { title field { ...FieldName } }
  ... on ProjectV2ItemFieldLabelValue {
    labels(first: 20) { nodes { name } }
    field { ...FieldName }
  }
  ... on ProjectV2ItemFieldMilestoneValue {
    milestone { title }
    field { ...FieldName }
  }
  ... on ProjectV2ItemFieldPullRequestValue {
    pullRequests(first: 20) { nodes { number } }
    field { ...FieldName }
  }
  ... on ProjectV2ItemFieldRepositoryValue {
    repository { nameWithOwner }
    field { ...FieldName }
  }
  ... on ProjectV2ItemFieldReviewerValue {
    reviewers(first: 20) {
      nodes {
        __typename
        ... on User { login }
        ... on Team { name }
      }
    }
    field { ...FieldName }
  }
  ... on ProjectV2ItemFieldUserValue {
    users(first: 20) { nodes { login } }
    field { ...FieldName }
  }
  ... on ProjectV2ItemIssueFieldValue { field { ...FieldName } }
}
"""


_MAX_PAGES = 50  # 50 * first:100 = 5000 nodes/page-source; see _paginate_owner_scoped


def _paginate_owner_scoped(query, connection_path, owner, match, int_vars=None, transform=None):
    """Page through an owner-scoped (organization/user dual-root) GraphQL list
    query, returning the first node for which `match(candidate)` is true
    (after `transform`, if given), or None.

    `connection_path` walks from `_owner_root(data)` down to the
    `{nodes, pageInfo}` connection (e.g. `["projectsV2"]` or
    `["projectV2", "fields"]`) — any missing/null key along the way (owner
    doesn't exist, or a numbered project doesn't exist) returns None
    immediately, distinct from "connection exists but has zero matches."

    Bounded at `_MAX_PAGES` pages, and — the 2026-08-02 panel-review finding,
    independently caught by every reviewer that returned an answer —
    terminates if `hasNextPage: true` arrives with a missing/empty
    `endCursor`: without that guard, the next request omits `after`
    entirely, silently re-fetches page 1, and loops forever (a contract
    violation GitHub shouldn't ever produce, but the cost of getting this
    wrong is a hung nightly CI job burning Actions minutes until timeout, so
    it's guarded regardless).
    """
    after = None
    for _ in range(_MAX_PAGES):
        str_vars = {"owner": owner}
        if after is not None:
            str_vars["after"] = after
        data = run_graphql(query, str_vars=str_vars, int_vars=int_vars)
        connection = _owner_root(data)
        for key in connection_path:
            connection = (connection or {}).get(key)
            if connection is None:
                return None
        for node in connection.get("nodes") or []:
            if node is None:
                continue
            candidate = transform(node) if transform else node
            if match(candidate):
                return candidate
        page_info = connection.get("pageInfo") or {}
        if not page_info.get("hasNextPage"):
            return None
        after = page_info.get("endCursor")
        if not after:
            return None
    return None


def find_project_by_title(owner: str, title: str) -> dict | None:
    """Look up a GH Project (v2) by exact title. None if no match."""
    return _paginate_owner_scoped(
        _PROJECTS_QUERY, ["projectsV2"], owner, lambda p: p.get("title") == title
    )


def find_field_by_name(owner: str, project_number: int, name: str) -> dict | None:
    """Look up a custom field on a Project by exact name. None if no match."""
    return _paginate_owner_scoped(
        _FIELDS_QUERY,
        ["projectV2", "fields"],
        owner,
        lambda f: f.get("name") == name,
        int_vars={"number": project_number},
    )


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


def _field_value_scalar(field_value: dict) -> Any:
    """Reduce one typed `ProjectV2ItemFieldValue` node to a single value.

    Covers all 13 real union members (verified against GitHub's public
    schema, not just the 3 custom-field types — Text/SingleSelect/Date —
    this dashboard currently tracks). Connection-typed values (labels,
    users, reviewers, linked PRs) collapse to a comma-joined string: good
    enough for change-detection (`item_field_value`/`_gate_changed`) and
    human-readable comment text, and none of these represent a field this
    dashboard actually writes. A union member with no case below (including
    any GitHub adds in the future) still surfaces `field.name` via the
    `FieldName` fragment above, so it reaches `item[field_name]` as a
    labeled placeholder — visibly present, never a silent drop.
    """
    typename = field_value.get("__typename")
    if typename == "ProjectV2ItemFieldTextValue":
        return field_value.get("text")
    if typename == "ProjectV2ItemFieldSingleSelectValue":
        return field_value.get("name")
    if typename == "ProjectV2ItemFieldDateValue":
        return field_value.get("date")
    if typename == "ProjectV2ItemFieldNumberValue":
        return field_value.get("number")
    if typename == "ProjectV2ItemFieldMultiSelectValue":
        return field_value.get("value")
    if typename == "ProjectV2ItemFieldIterationValue":
        return field_value.get("title")
    if typename == "ProjectV2ItemFieldLabelValue":
        names = [n.get("name") for n in (field_value.get("labels") or {}).get("nodes") or [] if n]
        return ", ".join(names)
    if typename == "ProjectV2ItemFieldMilestoneValue":
        return (field_value.get("milestone") or {}).get("title")
    if typename == "ProjectV2ItemFieldPullRequestValue":
        numbers = [
            n.get("number") for n in (field_value.get("pullRequests") or {}).get("nodes") or [] if n
        ]
        return ", ".join(f"#{n}" for n in numbers)
    if typename == "ProjectV2ItemFieldRepositoryValue":
        return (field_value.get("repository") or {}).get("nameWithOwner")
    if typename == "ProjectV2ItemFieldReviewerValue":
        names = []
        for n in (field_value.get("reviewers") or {}).get("nodes") or []:
            if n:
                names.append(n.get("login") or n.get("name"))
        return ", ".join(n for n in names if n)
    if typename == "ProjectV2ItemFieldUserValue":
        logins = [n.get("login") for n in (field_value.get("users") or {}).get("nodes") or [] if n]
        return ", ".join(logins)
    # ProjectV2ItemIssueFieldValue, or any future union member gh adds:
    # opaque but visible, not silently dropped.
    return f"<unparsed {typename} field value>"


def _item_from_node(node: dict) -> dict:
    """Reshape one GraphQL project-item node into the flat dict callers use:
    `item["id"]`, `item["content"]["title"/"url"]`, and each field's CURRENT
    value keyed by its own field name (read back via `item_field_value`,
    which already does case/whitespace-insensitive matching — no need to
    replicate `gh`'s undocumented key-casing quirk here, only to feed it a
    value under a reasonably-matching key).
    """
    content = node.get("content") or {}
    item: dict[str, Any] = {
        "id": node.get("id"),
        "content": {"title": content.get("title"), "url": content.get("url")},
    }
    for field_value in (node.get("fieldValues") or {}).get("nodes") or []:
        if field_value is None:
            continue
        field_name = (field_value.get("field") or {}).get("name")
        if not field_name:
            continue
        item[field_name] = _field_value_scalar(field_value)
    return item


def find_item_by_content_title(owner: str, project_number: int, title: str) -> dict | None:
    """Look up a Project item by its content's (issue/PR) exact title."""
    return _paginate_owner_scoped(
        _ITEMS_QUERY,
        ["projectV2", "items"],
        owner,
        lambda item: item["content"].get("title") == title,
        int_vars={"number": project_number},
        transform=_item_from_node,
    )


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


def _check_mutation_result(data: dict, mutation: str) -> None:
    """A `data.updateProjectV2ItemFieldValue: null` response with no GraphQL
    `errors` (so `run_graphql` didn't already raise) reads as a successful
    no-op — e.g. a token that can read Projects but not write to them,
    which GitHub doesn't always surface as a hard error. Turn that into a
    named failure instead of a silently-skipped write."""
    if not (data or {}).get("updateProjectV2ItemFieldValue"):
        raise GhCommandError(
            ["api", "graphql", "-f", f"query={mutation}"],
            1,
            "updateProjectV2ItemFieldValue returned null with no GraphQL errors "
            "— the write may not have taken effect (check the token's Projects "
            "write access)",
        )


def set_item_single_select(project_id: str, item_id: str, field_id: str, option_id: str) -> None:
    """Set a single-select field (e.g. `Gate Status`) on a Project item."""
    data = run_graphql(
        _SET_SINGLE_SELECT_MUTATION,
        str_vars={
            "projectId": project_id,
            "itemId": item_id,
            "fieldId": field_id,
            "optionId": option_id,
        },
    )
    _check_mutation_result(data, _SET_SINGLE_SELECT_MUTATION)


def set_item_text(project_id: str, item_id: str, field_id: str, text: str) -> None:
    """Set a text field (e.g. `Criteria Detail`) on a Project item."""
    data = run_graphql(
        _SET_TEXT_MUTATION,
        str_vars={"projectId": project_id, "itemId": item_id, "fieldId": field_id, "text": text},
    )
    _check_mutation_result(data, _SET_TEXT_MUTATION)


def set_item_date(project_id: str, item_id: str, field_id: str, date: str) -> None:
    """Set a date field (e.g. `Last Synced`) on a Project item. `date` is an
    ISO-8601 string (e.g. `datetime.date.today().isoformat()`)."""
    data = run_graphql(
        _SET_DATE_MUTATION,
        str_vars={"projectId": project_id, "itemId": item_id, "fieldId": field_id, "date": date},
    )
    _check_mutation_result(data, _SET_DATE_MUTATION)
