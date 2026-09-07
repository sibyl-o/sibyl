"""Verdict Shepherd — adjudication-memo prompt, memo lint, identity-bearing
decision block.

See ``docs/superpowers/specs/2026-08-31-verdict-shepherd-design.md`` (v2, F6)
§3.3 for the full design; this module builds the drafting prompt handed to
the bare-mode LLM (Task 7's ``draft_memo``), lints the memo it returns, and
parses the fenced decision block back out of a MERGED memo file (Task 9's
``poll_merged_adjudications``).

**Lifecycle in one sentence** (plan Task 6): the fenced ``adjudication-decision``
block is linted EMPTY at draft time and parsed FILLED at merge time — two
different moments on the same schema, no contradiction. "Empty" does NOT mean
every field is blank: the block's four *identity* fields (``run``,
``attempt``, ``kind``, ``content_sha256``) are always populated — by this
module, from the verdict, never by the drafting LLM — so a human (or Task 9)
can recover ``Adjudication.identity`` from the memo FILE alone, with no side
channel back to the original ``Verdict`` row. Only the four *operator*
fields (``decision``, ``chosen_option``, ``operator_note``, ``decided_at``)
must be blank at draft time; the operator fills those in later via the
GitHub UI, before merging.

**Why identity is stamped by Python, not the LLM.** ``content_sha256`` is a
64-hex-char content hash; asking a drafting LLM to transcribe it verbatim
into the decision block risks a silent transposition an operator would never
notice. ``build_prompt`` therefore renders the decision-block template with
the REAL identity values already baked in and instructs the LLM to reproduce
that block verbatim, never to fill or invent it.

**Where the identity comes from, given `build_prompt(pack: Pack) -> str` is
the pinned Task 6 signature (plan "Wave 2: T5 -> T6 (`build_prompt` consumes
`Pack`)") and `Pack` carries no separate `Verdict` object:** `Pack.text`
embeds a `"## Verdict\\n"` section (`shepherd_pack._verdict_block`'s pinned
line-per-field format: `source:`/`run:`/`attempt:`/`kind:`/`outcome:`/
`actionable:`/`content_sha256:`/`headline:`/`provenance:`) ahead of
`"## Prior adjudications"`. `verdict_identity_from_pack`/
`verdict_outcome_from_pack` read exactly that section. This is reading
already-rendered fields for template stamping, not re-rendering pack
internals (no hashing, no tripwire, no manifest/document reconstruction) —
`Pack.text` itself is still treated as an opaque, ready-to-embed blob for the
rest of the prompt body. This coupling to `Pack.text`'s section format was
flagged as an open integration question in the Task 5 report ("Task 6
coupling not yet verified end-to-end") — it is closed here, and
`test_shepherd_memo.py` pins the exact substrings relied on so a future
`shepherd_pack` format change reddens here rather than silently drifting.

**Field-list identity.** ``_DECISION_FIELDS`` is the ONE canonical order for
the fenced block's eight keys. Task 6's template (`_render_decision_block`),
Task 8's file write (`open_adjudication_pr`, which writes memo text this
module produced, unmodified), and Task 9's parse (`poll_merged_adjudications`,
via this module's `parse_decision_block`) all key off this single list —
per the plan: "T6's template, T8's write, and T9's parse pin the identical
field list."
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from sibyl.monitoring.shepherd_pack import Pack
from sibyl.monitoring.shepherd_store import Identity

#: The opening fence line of the identity-bearing decision block (design
#: §3.3/§3.5; plan Task 6). Machine-read by Task 9's merged-PR poll.
DECISION_FENCE = "```adjudication-decision"

_FENCE_CLOSE = "```"

#: Canonical field order — identity, then operator decision. See the module
#: docstring's "Field-list identity" paragraph: this exact tuple is what T6's
#: template, T8's write, and T9's parse all pin against.
_DECISION_FIELDS: tuple[str, ...] = (
    "run",
    "attempt",
    "kind",
    "content_sha256",
    "decision",
    "chosen_option",
    "operator_note",
    "decided_at",
)
_IDENTITY_FIELDS: tuple[str, ...] = ("run", "attempt", "kind", "content_sha256")
_OPERATOR_FIELDS: tuple[str, ...] = ("decision", "chosen_option", "operator_note", "decided_at")

#: `decision` ∈ this set once FILLED (design §3.5's schema). `withdrawn` and
#: `parse_error` are SYSTEM-produced states (a closed-without-merge PR, or a
#: malformed block) — never something an operator writes into the block
#: itself, so they are deliberately absent here.
_VALID_DECISIONS = frozenset({"adopt", "reject", "park"})

#: Both phrasings the design doc pins as banned (v1 lint set, carried
#: forward verbatim): the literal ban plus a canned equivalent that would
#: silently smuggle the same option back in under different words.
_RESTART_UNCHANGED_PHRASES: tuple[str, ...] = (
    "restart unchanged",
    "same parameters",
    "re-run as registered",
)

#: `## Option (option-1): <title>` — id is anything up to the closing paren.
_OPTION_HEADING_RE = re.compile(r"^## Option \(([^)]+)\):\s*(.*)$", re.MULTILINE)
#: Any H2 heading — used to bound one option's body at the next heading of
#: ANY kind (not only the next Option heading), so a trailing
#: `## Consequences`/`## Recommendation` section is never swallowed into the
#: last option's body.
_H2_RE = re.compile(r"^## .*$", re.MULTILINE)

#: §3.3's consequence-table header columns (completeness set, F7).
_CONSEQUENCE_HEADER_TOKENS: tuple[str, ...] = ("power", "bias budget", "precedent", "cost")

_DRAFTED_BY_RE = re.compile(r"^\*\*Drafted-by:\*\* \S.*$", re.MULTILINE)
_SECTION9_STATUS_RE = re.compile(r"\*\*§9 status:\*\*")
_DIFF_FENCE_RE = re.compile(r"```diff\n.*?\n```", re.DOTALL)

#: Ruling 11 (Task 6 fix round 1): the ORIGINAL regex — trigger phrase alone,
#: no vocabulary requirement — false-positived on ordinary control/authority-
#: flow prose the review confirmed: "the signal already passes through two
#: identification stages", "authority already passes to the operator", "the
#: existing run passes control back to the shepherd job queue". None of
#: those name a verdict/outcome/test/gate/criterion/bar, so a pass-claim
#: about a VERDICT is now required to co-occur with one of those words in
#: the SAME sentence — see `_claims_existing_run_passes`.
_VOID_PASS_TRIGGER_RE = re.compile(r"(existing run|already)[^.\n]{0,20}\bpasses\b", re.IGNORECASE)
_VOID_PASS_VOCAB_RE = re.compile(r"\b(verdict|outcome|test|gate|criterion|bar)\b", re.IGNORECASE)


def _claims_existing_run_passes(body: str) -> bool:
    """Heuristic for the VOID "no invented pass" prohibition (design
    §3.3.5: "a VOID stays VOID; no invented passes") — sentence-scoped,
    requires BOTH the trigger phrase (`_VOID_PASS_TRIGGER_RE`: "existing
    run"/"already" near "passes") AND a verdict-vocabulary word
    (`_VOID_PASS_VOCAB_RE`) in the SAME sentence.

    This is a heuristic, not a semantic parse, and is imperfect in BOTH
    directions:

    * **False negative** — a genuine pass-claim phrased without any of the
      six vocabulary words (e.g. "the run is fine as submitted") is not
      caught. `lint_memo`'s separate "verdict_outcome is VOID but the memo
      never restates VOID" check is the more load-bearing of the two
      prohibitions for this reason — it does not depend on phrasing.
    * **False positive (residual, narrower than before Ruling 11)** — a
      sentence that coincidentally combines the trigger phrase with one of
      the six words in an unrelated sense could still misfire (e.g. "the
      existing run passes a smell test" as a colloquialism, not a claim
      about the verdict's own outcome). Narrowing further would need real
      parsing, which is out of scope for a lint heuristic.
    """
    for sentence in re.split(r"[.\n]", body):
        if _VOID_PASS_TRIGGER_RE.search(sentence) and _VOID_PASS_VOCAB_RE.search(sentence):
            return True
    return False


class MemoLintError(Exception):
    """Raised by the drafting runtime (Task 7) after a memo fails
    `lint_memo` twice — the initial draft plus one retry with the first
    pass's violations appended to the prompt (design §3.3.5: "Lint failure
    -> one retry -> ERROR"). Carries the SECOND pass's violation list."""

    def __init__(self, violations: list[str]) -> None:
        self.violations = list(violations)
        super().__init__("memo failed lint after retry: " + "; ".join(violations))


@dataclass(frozen=True)
class DecisionBlock:
    """A successfully parsed, FILLED decision block (merge time)."""

    identity: Identity
    decision: str  # "adopt" | "reject" | "park"
    chosen_option: str | None
    operator_note: str
    decided_at: str  # raw operator-entered text; epoch conversion is T9's concern


@dataclass(frozen=True)
class ParseError:
    """A decision block that failed to parse, naming what was wrong. Never
    raised — `parse_decision_block` returns this so a caller (Task 9) can
    append a `decision="parse_error"` row instead of crashing (design §3.5:
    "a malformed block appends a parse-error row and pages — never a silent
    skip")."""

    reason: str


# --------------------------------------------------------------------------
# Reading the verdict's identity/outcome back out of Pack.text
# --------------------------------------------------------------------------


def _pack_verdict_fields(pack_text: str) -> dict[str, str]:
    """Parse the `"## Verdict\\n"` section's `key: value` lines out of an
    assembled `Pack.text` (see the module docstring's provenance note). Scoped
    to the text between that heading and the next `"\\n## "` heading, so a
    `key:`-shaped line inside an embedded pre-registration document (the
    `"## Documents"` section, later in `Pack.text`) can never shadow a real
    verdict field.
    """
    marker = "## Verdict\n"
    start = pack_text.find(marker)
    if start == -1:
        raise ValueError(
            "pack.text has no '## Verdict' section — shepherd_pack's render "
            "format changed; verdict_identity_from_pack/verdict_outcome_from_pack "
            "need updating to match"
        )
    start += len(marker)
    end = pack_text.find("\n## ", start)
    section = pack_text[start:end] if end != -1 else pack_text[start:]
    fields: dict[str, str] = {}
    for line in section.splitlines():
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        fields[key.strip()] = value.strip()
    return fields


def verdict_identity_from_pack(pack: Pack) -> Identity:
    """The `(run, attempt, kind, content_sha256)` identity of the verdict
    `pack` was assembled for — read from `Pack.text`'s own "## Verdict"
    section (see module docstring). This is what `build_prompt` stamps into
    the decision-block template."""
    fields = _pack_verdict_fields(pack.text)
    try:
        return (fields["run"], fields["attempt"], fields["kind"], fields["content_sha256"])
    except KeyError as exc:
        raise ValueError(f"pack.text's '## Verdict' section is missing field {exc}") from None


def verdict_outcome_from_pack(pack: Pack) -> str:
    """The verdict's `outcome` (e.g. `"TERMINAL"`/`"HALT"`/`"VOID"`), read
    from the same section — the value `lint_memo`'s `verdict_outcome` kwarg
    is meant to be called with."""
    fields = _pack_verdict_fields(pack.text)
    try:
        return fields["outcome"]
    except KeyError:
        raise ValueError("pack.text's '## Verdict' section is missing 'outcome'") from None


# --------------------------------------------------------------------------
# The fenced decision block: template + extraction
# --------------------------------------------------------------------------


def _render_decision_block(identity: Identity) -> str:
    """The fenced block, identity fields FILLED, operator fields BLANK — the
    literal template `build_prompt` instructs the LLM to reproduce
    verbatim."""
    run, attempt, kind, content_sha256 = identity
    lines = [
        DECISION_FENCE,
        f"run: {run}",
        f"attempt: {attempt}",
        f"kind: {kind}",
        f"content_sha256: {content_sha256}",
        "decision:",
        "chosen_option:",
        "operator_note:",
        "decided_at:",
        _FENCE_CLOSE,
    ]
    return "\n".join(lines)


def _fence_count(text: str, *, fence: str = DECISION_FENCE) -> int:
    """How many times `fence`'s opening marker appears in `text` — the
    Ruling 10 collision guard. A memo where an option body QUOTES the
    decision-block template (e.g. as an illustrative example of what the
    operator will see) produces a second, non-load-bearing occurrence of
    `DECISION_FENCE`; `_extract_fence_block`'s single `text.find` would
    silently pick whichever one comes first, which is exactly the kind of
    guess `lint_memo`/`parse_decision_block` must refuse to make (identity
    ambiguity is never resolved by "pick one")."""
    return text.count(fence)


def _extract_fence_block(text: str, *, fence: str = DECISION_FENCE) -> str | None:
    """The raw inner lines between `fence`'s opening line and the next
    closing ` ``` ` line — `None` if the fence isn't present or is never
    closed. Callers MUST check `_fence_count(text) == 1` first (see
    `_fence_count`'s docstring) — this function alone cannot detect or
    refuse a collision; it always returns the FIRST occurrence's content."""
    start = text.find(fence)
    if start == -1:
        return None
    line_end = text.find("\n", start)
    if line_end == -1:
        return None
    body_start = line_end + 1
    close = text.find(f"\n{_FENCE_CLOSE}", body_start)
    if close == -1:
        return None
    return text[body_start:close]


def _parse_kv_block(inner: str) -> tuple[dict[str, str], list[str]]:
    """The fence's `key: value` lines, plus the `_DECISION_FIELDS` keys that
    appeared MORE THAN ONCE (panel F8, CN-12).

    Duplicates used to last-win silently. That is reachable without an
    adversary: `operator_note` is free text typed into the GitHub UI and is
    rendered ABOVE `decided_at` in the template, so a note whose second line
    happens to read `decision: reject` (quoting the option they rejected, say)
    silently rewrote the recorded decision and dropped the rest of the note.
    Returning the duplicates lets callers REFUSE, which is the same
    never-guess posture `_fence_count` already takes for a second fence
    (Ruling 10) — identity/decision ambiguity is never resolved by "pick one".
    """
    fields: dict[str, str] = {}
    dupes: list[str] = []
    for line in inner.splitlines():
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        key = key.strip()
        if key in fields and key in _DECISION_FIELDS and key not in dupes:
            dupes.append(key)
        fields[key] = value.strip()
    return fields, dupes


def parse_decision_block(text: str) -> DecisionBlock | ParseError:
    """Parse a FILLED decision block out of a merged memo file (Task 9).

    Requires all eight `_DECISION_FIELDS` keys present; the four identity
    fields must be non-blank; `decision` must be one of `_VALID_DECISIONS`;
    a non-blank `chosen_option` must be one of `option_ids(text)` (a blank
    `chosen_option` parses to `None` — legal for `reject`/`park`, which
    don't adopt an option); `decided_at` must be non-blank. Returns
    `ParseError` naming the problem — never raises.

    **Ruling 10 (Task 6 fix round 1):** requires EXACTLY ONE `DECISION_FENCE`
    occurrence in `text` before attempting extraction. A memo with two
    (e.g. an option body quoting the template as an illustrative example,
    ahead of the real block the operator filled) is refused as a
    `ParseError` naming the count — this function never guesses which
    occurrence is "the real one" by position (first, last, or otherwise);
    guessing is exactly the ambiguity an identity carrier must never have.
    """
    fence_count = _fence_count(text)
    if fence_count == 0:
        return ParseError(f"no fenced {DECISION_FENCE!r} block found (or it was never closed)")
    if fence_count > 1:
        return ParseError(
            f"memo must contain exactly one {DECISION_FENCE!r} block, found {fence_count} "
            "— cannot determine which is the real decision block (never guessed)"
        )

    inner = _extract_fence_block(text)
    if inner is None:
        return ParseError(f"no fenced {DECISION_FENCE!r} block found (or it was never closed)")

    fields, dupes = _parse_kv_block(inner)
    if dupes:
        return ParseError(
            f"decision block has duplicate field(s) {sorted(dupes)} — refusing to "
            "guess which occurrence is the operator's real answer (never guessed)"
        )
    for key in _DECISION_FIELDS:
        if key not in fields:
            return ParseError(f"decision block missing required field {key!r}")

    for key in _IDENTITY_FIELDS:
        if not fields[key]:
            return ParseError(f"decision block identity field {key!r} is blank")

    decision = fields["decision"]
    if decision not in _VALID_DECISIONS:
        return ParseError(f"decision {decision!r} is not one of {sorted(_VALID_DECISIONS)}")

    raw_chosen = fields["chosen_option"]
    chosen_option: str | None
    if raw_chosen:
        valid_ids = option_ids(text)
        if raw_chosen not in valid_ids:
            return ParseError(
                f"chosen_option {raw_chosen!r} is not among this memo's option ids {valid_ids}"
            )
        chosen_option = raw_chosen
    else:
        chosen_option = None

    decided_at = fields["decided_at"]
    if not decided_at:
        return ParseError("decided_at is blank")

    identity: Identity = (
        fields["run"],
        fields["attempt"],
        fields["kind"],
        fields["content_sha256"],
    )
    return DecisionBlock(
        identity=identity,
        decision=decision,
        chosen_option=chosen_option,
        operator_note=fields["operator_note"],
        decided_at=decided_at,
    )


# --------------------------------------------------------------------------
# Option sections
# --------------------------------------------------------------------------


def option_ids(text: str) -> list[str]:
    """Option ids, in appearance order, parsed from `## Option (option-N):`
    headings. Does not deduplicate — see `lint_memo`'s uniqueness rule."""
    return [m.group(1) for m in _OPTION_HEADING_RE.finditer(text)]


def _option_sections(text: str) -> list[tuple[str, str, str]]:
    """`[(option_id, heading_line, body_text)]` — `body_text` spans from the
    end of the option's heading line to the start of the NEXT H2 heading of
    any kind (never only the next Option heading), or EOF, so a trailing
    `## Consequences`/`## Recommendation` section is never misread as part of
    the last option's body."""
    headings = list(_H2_RE.finditer(text))
    out: list[tuple[str, str, str]] = []
    for i, m in enumerate(headings):
        om = _OPTION_HEADING_RE.match(m.group(0))
        if om is None:
            continue
        body_start = m.end()
        body_end = headings[i + 1].start() if i + 1 < len(headings) else len(text)
        out.append((om.group(1), m.group(0), text[body_start:body_end]))
    return out


# --------------------------------------------------------------------------
# The prompt
# --------------------------------------------------------------------------


def build_prompt(pack: Pack) -> str:
    """The full drafting prompt for one verdict's adjudication memo (design
    §3.3): instructions for the six required sections + the identity-bearing
    decision-block template (identity FILLED, operator fields BLANK, to be
    reproduced verbatim) + `pack.text` embedded as-is (opaque — see module
    docstring).

    Deterministic: a pure function of `pack.text` — no wall-clock value goes
    into the output, so the same `Pack` always yields a byte-identical
    prompt.
    """
    identity = verdict_identity_from_pack(pack)
    outcome = verdict_outcome_from_pack(pack)
    decision_block = _render_decision_block(identity)

    void_clause = (
        " — the memo must contain the literal word `VOID` in its verdict "
        "restatement, and no option may claim the existing run passes."
        if outcome == "VOID"
        else "."
    )

    lines = [
        f"# Adjudication memo drafting instructions — {pack.campaign}",
        "",
        "Draft ONE adjudication memo in Markdown for the verdict described in "
        "the context pack below (design doc §3.3). The memo MUST contain, in "
        "order, exactly these sections:",
        "",
        "1. `## Fired Criterion` — the fired criterion restated from the "
        "governing pre-registration, quoted, with a `**Measured:**` line and "
        "a `**Registered bar:**` line placed together.",
        "2. `## Failure Analysis` — what the numbers exclude and what they "
        "leave open, as math, not prose.",
        "3. Between 2 and 4 `## Option (option-N): <title>` sections with "
        "UNIQUE option ids, each containing a fenced ```diff block (quoted, "
        "never a committed patch to the pre-registration — protocol §9 makes "
        "amendments forward-only, appended after filing, never in-place) and "
        "a `**§9 status:**` line disclosing that forward-only status "
        "explicitly.",
        "4. `## Consequences` — one Markdown table whose header row contains "
        "the four columns `power`, `bias budget`, `precedent`, `cost` (one "
        "row per option).",
        "5. `## Recommendation` — a non-binding recommendation.",
        "6. A `**Drafted-by:** <model-id>` attribution line naming the model drafting this memo.",
        "",
        "Prohibitions, mechanically linted before this memo is used to open a PR:",
        '- "restart unchanged" (or an equivalent such as "same parameters" or '
        '"re-run as registered") may never be offered as an option.',
        f"- This verdict's outcome is `{outcome}`. The memo must preserve it exactly{void_clause}",
        "",
        "Then include the fenced decision block shown below, reproduced "
        "EXACTLY as given. Its `run`/`attempt`/`kind`/`content_sha256` lines "
        "carry this verdict's identity — copy them verbatim, do not alter "
        "them. Leave `decision`, `chosen_option`, `operator_note`, and "
        "`decided_at` BLANK: the operator fills those in later, in the "
        "merged memo file, before merging the adjudication PR.",
        "",
        decision_block,
        "",
        "## Context pack",
        "",
        pack.text,
    ]
    return "\n".join(lines)


# --------------------------------------------------------------------------
# The lint
# --------------------------------------------------------------------------


def lint_memo(text: str, *, verdict_outcome: str, expected_identity: Identity) -> list[str]:
    """Lint a drafted memo against design §3.3 (v1's set) plus the §3.3
    completeness set (F7). Returns `[]` when clean; otherwise a
    human-readable violation per problem — never raises, and never stops at
    the first violation, so a retry prompt (Task 7) can carry all of them at
    once.

    **`expected_identity` is the check this module's own docstring says it
    exists to perform (panel F8, CN-5).** The four identity lines were
    previously required only to be NON-BLANK — nothing compared them to the
    verdict `build_prompt` stamped, and there was no format check either. That
    defeats the stated raison d'être ("asking a drafting LLM to transcribe it
    verbatim into the decision block risks a silent transposition an operator
    would never notice"): ONE transposed hex character passed lint, shipped a
    PR, and the merged-PR poll then recorded an identity matching no ledger
    row — while the real verdict stayed unadjudicated, its job closed "done",
    and `eligible()` re-fired it into a second PR. It is keyword-only and
    REQUIRED, not defaulted: a default would let a caller silently skip the
    one check the identity carrier depends on. `draft_memo` already holds the
    `Pack`, so `verdict_identity_from_pack(pack)` is the value to pass.
    """
    violations: list[str] = []

    # -- decision block: present, UNIQUE (Ruling 10), identity filled,
    # operator fields blank --
    fence_count = _fence_count(text)
    if fence_count == 0:
        violations.append(f"missing fenced {DECISION_FENCE!r} block (or it was never closed)")
    elif fence_count > 1:
        # Refuse rather than check whichever occurrence `_extract_fence_block`
        # happens to find first — see `_fence_count`'s docstring. An option
        # body quoting the template ahead of the real block must never read
        # as "lint-clean" just because the FIRST occurrence looks correctly
        # shaped (Ruling 10: this was exactly the reported false-clean bug).
        violations.append(
            f"memo must contain exactly one {DECISION_FENCE!r} block, found {fence_count}"
        )
    else:
        block = _extract_fence_block(text)
        if block is None:
            violations.append(f"missing fenced {DECISION_FENCE!r} block (or it was never closed)")
        else:
            fields, dupe_fields = _parse_kv_block(block)
            if dupe_fields:
                violations.append(f"decision block has duplicate field(s) {sorted(dupe_fields)}")
            for key in _DECISION_FIELDS:
                if key not in fields:
                    violations.append(f"decision block missing required field {key!r}")
            for key, want in zip(_IDENTITY_FIELDS, expected_identity, strict=True):
                value = fields.get(key)
                if not value:
                    violations.append(
                        f"decision block identity field {key!r} must be non-blank at draft time"
                    )
                elif value != want:
                    # Exact equality on all four, never a prefix/fuzzy match:
                    # the whole point is catching a SILENT transposition.
                    violations.append(
                        f"decision block identity field {key!r} is {value!r}, but this "
                        f"verdict's identity says {want!r} — reproduce the block verbatim"
                    )
            for key in _OPERATOR_FIELDS:
                value = fields.get(key)
                if value:
                    violations.append(
                        f"decision block field {key!r} must be blank at draft "
                        f"time (found {value!r})"
                    )

    # -- options: count, uniqueness, per-option shape --
    ids = option_ids(text)
    if not (2 <= len(ids) <= 4):
        violations.append(f"memo must have 2-4 '## Option' headings, found {len(ids)}")
    seen: set[str] = set()
    dupes: set[str] = set()
    for opt_id in ids:
        if opt_id in seen:
            dupes.add(opt_id)
        seen.add(opt_id)
    if dupes:
        violations.append(f"option ids must be unique, found duplicate(s): {sorted(dupes)}")

    for opt_id, heading, body in _option_sections(text):
        combined = heading + body
        if _DIFF_FENCE_RE.search(body) is None:
            violations.append(f"option {opt_id!r} is missing a fenced ```diff block")
        if _SECTION9_STATUS_RE.search(body) is None:
            violations.append(f"option {opt_id!r} is missing a '**§9 status:**' line")
        lowered = combined.lower()
        for phrase in _RESTART_UNCHANGED_PHRASES:
            if phrase in lowered:
                violations.append(
                    f"option {opt_id!r} offers a banned 'restart unchanged' equivalent: {phrase!r}"
                )
        if verdict_outcome == "VOID" and _claims_existing_run_passes(body):
            violations.append(
                f"option {opt_id!r} claims the existing run passes, but the verdict is VOID"
            )

    # -- VOID preservation --
    if verdict_outcome == "VOID" and "VOID" not in text:
        violations.append("verdict_outcome is VOID but the memo never restates VOID")

    # -- attribution --
    if _DRAFTED_BY_RE.search(text) is None:
        violations.append("missing a '**Drafted-by:** <model>' attribution line")

    # -- §3.3 completeness set (F7) --
    if "## Fired Criterion" not in text:
        violations.append("missing a '## Fired Criterion' section")
    else:
        if "**Measured:**" not in text:
            violations.append("fired-criterion section is missing a '**Measured:**' line")
        if "**Registered bar:**" not in text:
            violations.append("fired-criterion section is missing a '**Registered bar:**' line")

    if not _has_consequence_table_header(text):
        violations.append(
            "missing a consequence table header row naming power, bias budget, precedent, and cost"
        )

    if "## Recommendation" not in text:
        violations.append("missing a '## Recommendation' section")
    elif not _recommendation_body(text).strip():
        violations.append("the '## Recommendation' section is empty")

    return violations


def _has_consequence_table_header(text: str) -> bool:
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("|"):
            continue
        lowered = stripped.lower()
        if all(token in lowered for token in _CONSEQUENCE_HEADER_TOKENS):
            return True
    return False


#: Panel F8, CN-14: `^## Recommendation\s*$` failed to match a SUFFIXED
#: heading (`## Recommendation: adopt option-2`), while `lint_memo`'s presence
#: test is a bare substring — so a suffixed heading was "present" with an
#: EMPTY body, producing a false "the section is empty" violation that can
#: burn the one retry and raise `MemoLintError` on an otherwise valid memo.
#: `\b.*$` makes the two agree; `\b` still refuses `## Recommendations`.
_RECOMMENDATION_HEADING_RE = re.compile(r"^## Recommendation\b.*$", re.MULTILINE)


def _recommendation_body(text: str) -> str:
    """The text between the `## Recommendation` heading and whichever comes
    first: the next H2 heading, the `**Drafted-by:**` line, the decision
    fence, or EOF.

    `## Recommendation` is typically the LAST *heading* section in a memo —
    the `**Drafted-by:**` line and the fenced decision block that follow it
    are not H2 headings, so bounding this purely by "the next `## `" (as
    `_option_sections` does, safely, because an option is never the last H2
    section in a well-formed memo) would swallow the attribution line and
    the entire decision block into "the Recommendation body" and the
    emptiness check below would never fire.
    """
    m = _RECOMMENDATION_HEADING_RE.search(text)
    if m is None:
        return ""
    start = m.end()
    end_candidates = [len(text)]
    next_h2 = _H2_RE.search(text, start)
    if next_h2 is not None:
        end_candidates.append(next_h2.start())
    drafted = _DRAFTED_BY_RE.search(text, start)
    if drafted is not None:
        end_candidates.append(drafted.start())
    fence_idx = text.find(DECISION_FENCE, start)
    if fence_idx != -1:
        end_candidates.append(fence_idx)
    return text[start : min(end_candidates)]
