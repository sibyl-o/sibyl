"""``hunt-spec-1`` for PR3's generator stage: constants, fingerprint, parser, validator.

This module imports from the harness (``sibyl.research.hunt``), never the reverse (pinned
by ``tests/unit/research/test_hunt_fill_modes.py``): the canonical
``hunt.decision_time_problems``, the slot schedule ``hunt.alpha_i`` and its slot maxima,
and the decision-time constants the generator's shape block is rendered from. The
constants declared below under "shared with the PR1 harness" (``SPEC_VERSION``,
``HUNT_DOMAINS``, ``TESTS``, ``TARGET_CAP_C``, ``TRADE_FIELDS``, ...) predate that import;
``tests/unit/research/test_hunt_spec.py`` pins them equal to hunt's, and pins
``hunt.freeze_problems`` as a subset of :func:`spec_problems`.

:func:`spec_problems` is the generator-stage refusal list. It is a superset of the
harness's ``freeze_problems`` (minus the checks that need the rule function or the window
card) plus the PR3 rules below. Each problem is ``"<CODE>:<detail>"``; a code starting
``WARN_`` is reported but does not refuse (:func:`refusals`).

- **Fields** ``UNKNOWN_FIELD``: the top-level field set is closed (:data:`ALLOWED_FIELDS`,
  the addendum's schema). An unknown field is refused, never ignored: an unscanned field
  is where an uncited number would hide.
- **V1** ``UNCITED_NUMBER`` / ``UNRESOLVED_CITE``. Three kinds of text are scanned:
  the top-level :data:`PROSE_FIELDS` (any JSON value, scanned as its JSON text); every
  STRING leaf, at any depth, of the :data:`STRUCTURED_FIELDS`, except a leaf whose key is
  exempt — under a :data:`TRADE_FIELDS` field the keys in :data:`STRUCTURED_EXEMPT_KEYS`
  (rule expressions, filters, identifiers, dates: the trade's parameters, in the
  fingerprint, not empirical claims), under any other structured field only its ids and
  dates (:data:`NON_TRADE_EXEMPT_KEYS`) — a list leaf takes its parent's key; every
  string KEY of a structured mapping, at any depth; and the structured ``numbers`` list.
  Numeric (int/float) leaves of structured fields are exempt, and so are the
  :data:`UNSCANNED_FIELDS` (identifiers, SQL, the cite list, ``target_effect_c``). A
  number is a digit literal (``24``,
  ``2,305``, ``2.5``, ``.5``, ``70`` in ``high-70s``, ``40`` and ``60`` in ``40-60``) or a
  spelled-out number word of :data:`NUMBER_WORDS` (case-insensitive, whole word). A number
  is cited when its sentence (split on ``.;!?`` + whitespace, or a newline) holds a
  ``P###``/``T###`` id (3+ digits, word-bounded) that resolves in the spec's domain
  (:meth:`PacketIndexLike.has` with the domain). Digits glued to an identifier are not
  numbers: after a word character, ``#``, ``§`` or ``.`` (``KXHIGHCHI``, ``v1.2``,
  ``B75.5``, ``#12``, ``§3``, ``P001``), or after a hyphen that follows an UPPERCASE letter
  (``ADR-031``, ``T-2h``, ``KXHIGHCHI-26OCT12``). A whole Kalshi ticker token (``KX`` +
  uppercase/digits, then hyphenated uppercase/digit/``.`` segments, no whitespace,
  case-sensitive) is an identifier: no digit or number word inside it is a number
  (``KXNFLPASSYDS-26OCT22NECHI-CHICWILLIAMS18-175``); a number beside it still is. Every cite
  that does not resolve is itself a problem. Every ``numbers`` item needs a string ``cite``
  that is one resolving id.
- **V2** ``GRAVEYARD_FINGERPRINT`` refuses an exact fingerprint in the graveyard;
  ``WARN_GRAVEYARD_MECHANISM`` reports a mechanism whose :func:`mechanism_key` matches a
  graveyard row. ``DUPLICATE_IN_BATCH`` (:func:`batch_spec_problems`) refuses the second
  and later spec of one generator output with an already-seen fingerprint.
- **V3** ``SEEN_NOT_A_RANGE``: ``provenance.inspired_by_data_seen`` is a list of
  ``{start, end}`` ``YYYY-MM-DD`` dates with :data:`SEEN_EARLIEST` <= start <= end <=
  ``as_of``. Bare strings fail closed; the harness silently ignored them once (M14).
- **V4** ``UNIT_STAT`` (``unit.stat`` must be ``ratio_per_contract``, SUM_VS_MEAN) and
  ``UNIT_CLUSTER`` (``unit.cluster`` a non-empty string).
- **V5** ``TARGET_CAP``: ``target_effect_c`` in (0, 5.0]. ``CALIBRATION``:
  ``calibration.price_band`` is required (the harness's ``calibration_key`` refuses without
  it) and is ``[lo, hi]`` integer cents with 1 <= lo <= hi <= 99. ``TRADE_RULE``:
  ``trade_rule`` (absent: the harness defaults) is a mapping whose ``size`` (default 1) is
  a positive int and whose ``slippage_c`` (default 1) is an int >= 1 (e2 ``freeze_problems``
  cf9177088). ``TARGET_INFEASIBLE``: target <= 100 - hi - fee/size - slippage_c (ADR-032
  §6), ``fee = kalshi_fee_cents(hi, size)``; and target <= the harness's own float margin
  (:func:`max_net_margin_c`), which can round one ulp below the exact cap. Freeze parity
  (audit #12, the predicates ``hunt.freeze_problems`` itself calls): ``CALIBRATION`` also
  refuses ``calibration.rho`` (default 0) that is not a finite number in [0, 1] and
  ``calibration.trades_per_cluster`` (default 1) that is not an int >= 1. A bad
  ``decision_time.quote_max_age_s`` is V7's ``DECISION_TIME`` (``hunt.decision_time_problems``).
- **V6** ``DETECTABLE_EFFECT``: every row has :data:`EFFECT_COLUMNS` with sane types, and at
  least one row has ``decidable is True``. ``CLUSTER_FLOOR``: every decidable row has
  ``n_for_target >= 50`` and ``n_clusters >= 50`` (ADR-032 §6). ``n_clusters`` is required
  beyond DESIGN's list because the harness judges at the first decidable row's
  ``n_clusters`` (``hunt.declared_n``), so a floor on ``n_for_target`` alone fails open.
  ``SLOT_ALPHA``: every row's ``alpha`` (in (0, 1)) is a slot level ``hunt.alpha_i(i)``,
  i in 1..max(``MAX_VALIDATES_PER_WINDOW``, ``MAX_FORWARD_PER_SEASON``), within
  :data:`ALPHA_REL_TOL` relative (PLAN §20 #13: a stated ``0.0304`` is alpha_1, rounded).
- **V7** ``SPEC_VERSION``, ``DOMAIN``, ``BAR_MISSING``, ``BAR_INCUMBENT``, ``BAR_TEST``
  (exactly one value of :data:`TESTS`, never compound), ``BAR_LB`` (``bar.lb_gt_c`` is
  required, a finite number >= 0, and exactly 0 for :data:`EXACT_TEST`, whose bound is per
  cluster; the harness passes on LB > lb_gt_c, so a negative bar fails open, and its
  ``freeze_problems`` refuses a missing one, ADR-032 A5/A24), ``SIGNAL_NOT_MAPPING``
  (``signal`` is a mapping), ``RULE_REF`` in two steps with one problem per spec: the
  freeze-parity step below refuses a ``signal.rule_ref`` that is not a non-empty string,
  and only a well-typed one goes on to the catalog step, which refuses one that is not
  ``sibyl.research.hunt_rules:<name>`` of a :func:`hunt_rules.lookup` entry
  (``signal.params`` are bound by the cycle's train_check through
  :func:`hunt_rules.rule_for`), ``VENUE_TERMS_UNVERIFIED`` (``venue_terms_checked`` is
  literal ``True`` or a non-empty list of ``T###`` ids that resolve in the spec's domain,
  AND the domain's terms card is not [UNVERIFIED]). Freeze parity (audit #12):
  ``RULE_REF`` (``signal.rule_ref`` is a non-empty string; presence and type only); a
  non-mapping ``decision_time`` is ``DECISION_TIME``; ``CRYPTO_HOLDOUT_STEERING``: a crypto
  spec's canonical text names the crypto holdout (``hunt_crypto_steering.freeze_problems``,
  the check freeze runs first).
  ``DECISION_TIME``: whatever ``hunt.decision_time_problems`` returns (the ONE check;
  freeze runs it too).
  ``TRADE_LEGS`` / ``TRADE_EXIT`` / ``TRADE_FEE``: ``trade_rule.legs`` is exactly
  :data:`TRADE_LEGS`, ``trade_rule.exit`` exactly :data:`TRADE_EXIT` and ``trade_rule.fee``
  the harness's own fee model :data:`TRADE_FEE` (PLAN §20 #8: the harness reads none of
  them, so another value would be fingerprinted but never run). legs and exit are required;
  an absent fee is the harness's model, which ``hunt.run_rule`` applies regardless.
  ``TRADE_MIN_NET_MARGIN``: ``trade_rule.min_net_margin_c`` is refused outright: the harness
  applies no per-trade margin floor (its one margin is freeze's feasibility cap,
  ``hunt.freeze_problems``, mirrored here as ``TARGET_INFEASIBLE``).
- **V8** ``KILL_QUERY``: one ``SELECT`` (or leading ``WITH ... SELECT``), at most one
  trailing ``;``, no comments, no write/PRAGMA/ATTACH keyword ANYWHERE in the text (string
  literals included: fail closed), and the query tokenised (strings, quoted names,
  parentheses) so that every FROM/JOIN source and every comma-joined source after a
  subquery, alias or ``[NOT] INDEXED`` is screened: each is a name (no function call, no
  quoted-string or bracket/backtick source) that is a leading-``WITH`` CTE of the query or
  a table of the spec's domain's sandbox, and at least one is a real sandbox table (a
  query over constants or CTEs alone cannot be falsified by TRAIN data). This is a
  screen, not the enforcement: the sandbox's read-only authorizer is the boundary. The
  result shape (one row, an integer ``killed`` column) is checked by the cycle runner.
- **V9** ``TOO_MANY_SPECS`` (:func:`batch_problems`): at most 5 specs per generator output.

The packet and graveyard indexes are typed as Protocols so this module never imports
``hunt_packets``.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import unicodedata
from collections.abc import Iterator, Mapping, Sequence
from collections.abc import Set as AbstractSet
from datetime import UTC, date, datetime
from fractions import Fraction
from pathlib import Path
from typing import Any, Protocol, TypeGuard, runtime_checkable

from sibyl.civil import Basis, civil_day
from sibyl.learning.alpha_event_ledger import kalshi_fee_cents
from sibyl.research import hunt, hunt_rules
from sibyl.research.hunt import (
    DECISION_TIME_KEYS,
    DECISION_TIME_SHAPES,
    MAX_FORWARD_PER_SEASON,
    MAX_VALIDATES_PER_WINDOW,
    TRIGGER_MAX_AGE_S,
    SpecRefused,
    alpha_i,
    decision_time_problems,
    max_net_margin_c,
    rho_ok,
    trades_per_cluster_ok,
)
from sibyl.research.hunt import QUOTE_MAX_AGE_S_DEFAULT as _HUNT_QUOTE_MAX_AGE_S
from sibyl.research.hunt import (
    real_number as real_number,  # re-exported: the predicates' own primitive
)
from sibyl.research.verdicts import HUNT_SUBJECT_KIND as HUNT_SUBJECT_KIND  # re-exported

# ── constants shared with the PR1 harness (pinned equal by test) ──────────────

SPEC_VERSION = "hunt-spec-1"
#: ADR-032 A6: the closed domain set. NFL props are ``nfl``.
HUNT_DOMAINS = frozenset(
    {"nfl", "crypto", "economics", "mlb", "nhl", "weather", "equities", "futures"}
)
BOOTSTRAP_TEST = "bootstrap_t"
EXACT_TEST = "exact_binomial_failure_bound"
TESTS = frozenset({BOOTSTRAP_TEST, EXACT_TEST})
#: SUM_VS_MEAN: R = sum T_g / sum m_g, cents per contract, with a cluster bootstrap-t.
RATIO_STAT = "ratio_per_contract"
#: ADR-032 §6: a spec's target is capped at 5 cents per contract.
TARGET_CAP_C = 5.0
QUOTE_MAX_AGE_S_DEFAULT = 120
#: The spec fields that can change a trade; prose is excluded from the fingerprint.
TRADE_FIELDS = ("domain", "population", "decision_time", "signal", "trade_rule", "unit", "bar")
#: The harness's day basis (``hunt.HUNT_DAY_BASIS``): the default ``as_of`` is today on it.
HUNT_DAY_BASIS = Basis.KALSHI_ET

# ── PR3 constants ─────────────────────────────────────────────────────────────

#: V1: the top-level prose fields whose numbers must carry a cite.
PROSE_FIELDS = (
    "mechanism", "counterparty", "why_not_arbitraged", "second_cell_prediction", "falsifier",
    "rationale",
)  # fmt: skip
#: V1: top-level structured fields; their string leaves are scanned like prose unless the
#: leaf's key is in STRUCTURED_EXEMPT_KEYS. Numeric leaves are exempt.
STRUCTURED_FIELDS = (
    "population", "decision_time", "signal", "trade_rule", "unit", "bar", "calibration",
    "detectable_effect", "provenance", "tail_bound",
)  # fmt: skip
#: V1: top-level fields never scanned: identifiers, SQL, the cite list, numerics. (Each is
#: checked by its own rule; ``kill_query`` is SQL and its literals are the query's.)
UNSCANNED_FIELDS = (
    "spec_version", "name", "rank", "lens", "domain", "venue_series", "venue_terms_checked",
    "target_effect_c", "numbers", "kill_query",
)  # fmt: skip
#: The closed top-level field set: the addendum's schema. Anything else is UNKNOWN_FIELD.
ALLOWED_FIELDS = frozenset(PROSE_FIELDS + STRUCTURED_FIELDS + UNSCANNED_FIELDS)
#: V1: keys whose string leaves inside a TRADE field (:data:`TRADE_FIELDS`) are
#: expressions, identifiers or dates (the trade's parameters, in the fingerprint), not prose
#: claims. Applied ONLY under the trade fields: the non-trade structured fields use
#: :data:`NON_TRADE_EXEMPT_KEYS` instead.
STRUCTURED_EXEMPT_KEYS = frozenset(
    {
        "view", "filter", "anchor", "kind", "rule_ref", "rule_digest",
        "logic", "fee", "side", "price", "exit", "stat", "cluster", "zero_trade_cluster",
        "name", "test", "start", "end", "date_reached", "generator", "parents",
    }
)  # fmt: skip
#: V1: the exempt keys of each NON-trade structured field (ids and dates only, never a
#: ``name`` or a ``test``): a ``tail_bound`` or ``calibration`` string is always prose.
NON_TRADE_EXEMPT_KEYS: dict[str, frozenset[str]] = {
    "calibration": frozenset(),
    "detectable_effect": frozenset({"date_reached"}),
    "provenance": frozenset({"generator", "parents", "start", "end"}),
    "tail_bound": frozenset(),
}
#: V1: spelled-out numbers that need a cite like digits do (whole words, any case;
#: "per cent" matches any whitespace between the two words).
NUMBER_WORDS = (
    "zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten",
    "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen",
    "eighteen", "nineteen", "twenty", "thirty", "forty", "fifty", "sixty", "seventy",
    "eighty", "ninety", "hundred", "thousand", "million", "billion",
    "percent", "per cent", "percentage", "pct",
)  # fmt: skip
#: V6: the columns every detectable_effect row carries.
EFFECT_COLUMNS = ("n_clusters", "sd_c", "alpha", "n_for_target", "date_reached", "decidable")
#: V6: ADR-032 §6's floor of independent units.
CLUSTER_FLOOR_N = 50
#: V9: specs per generator output.
MAX_SPECS_PER_BATCH = 5
#: V5: the default and floor of ``trade_rule.slippage_c`` (e2's SLIPPAGE_BUFFER_CENTS); the
#: feasibility cap's buffer is the spec's declared slippage_c.
FEASIBILITY_BUFFER_C = 1
#: V6 ``SLOT_ALPHA`` (PLAN §20 #13): the levels a charge can commit, the harness's own
#: schedule ``hunt.alpha_i`` over every validate slot i and forward slot j (beta_j has the
#: same form). Freeze reads the slot from the ledger and re-sizes n at its alpha, so the
#: generator stage checks membership, not the slot.
SLOT_ALPHAS: tuple[float, ...] = tuple(
    alpha_i(i) for i in range(1, max(MAX_VALIDATES_PER_WINDOW, MAX_FORWARD_PER_SEASON) + 1)
)
#: V6: a stated alpha matches a slot level within this relative tolerance (tau, PLAN §20:
#: 0.0304 vs alpha_1 = 0.030396 is the same level; an exact float compare refused it).
ALPHA_REL_TOL = 1e-3
#: V7 (PLAN §20 #8): the ONE leg shape the harness runs. The rule picks each trade's side
#: (``hunt.SIDES``) and it fills at that side's ask (``hunt.run_rule``); no fixed side or
#: other price exists. ``hunt`` checks neither legs nor exit, so they are declared here.
TRADE_LEGS: tuple[dict[str, str], ...] = ({"side": "rule", "price": "ask"},)
#: V7: every fill is held to settlement (``hunt.trade_pnl_cents``).
TRADE_EXIT = "settlement"
#: V7: the harness's one fee model, ``kalshi_fee_cents(ask, size)`` per order aggregate
#: (``hunt.run_rule`` builds every Fill with it); compared in fingerprint canonical form.
TRADE_FEE = f"{kalshi_fee_cents.__name__}(ask,size)"
#: V7: a trade_rule key the harness never reads or applies; refused when present.
UNAPPLIED_TRADE_KEYS = ("min_net_margin_c",)
#: The sentence that makes the rendered decision-time block override every other shape
#: the generator may have seen (PLAN §3's prose, an older example).
DECISION_TIME_OVERRIDE = (
    "These shapes REPLACE every other decision_time shape (any PLAN §3 text, any older"
    " example such as offset or fill_at): decision_time has exactly the keys {keys}, and"
    " no other keys are allowed."
)
#: V3: no venue data a generator could have seen predates this.
SEEN_EARLIEST = date(2020, 1, 1)
INCUMBENT_KEYS = ("incumbent", "vs_model", "baseline_model")
WARN_PREFIX = "WARN_"
ADDENDUM_MARKER = "## ADDENDUM (PR3, not PLAN text)"
PROMPT_NAMES = ("generator", "redteam", "adjudicator")
_PROMPT_DIR = Path(__file__).resolve().parent / "hunt_prompts"


# ── the indexes the validator reads (Owner B's classes satisfy these) ─────────


@runtime_checkable
class PacketIndexLike(Protocol):
    """One cycle's packets: which ``P###``/``T###`` ids exist, and in which domain.

    ``has(id, domain)`` resolves within one domain (ids are numbered per domain, so the
    same id can exist in two); ``domain_of`` is None for an id in zero or several domains.
    An index may also carry ``sandbox_tables_by_domain``; V8 then screens against the
    spec's own domain's tables.
    """

    def has(self, cite_id: str, domain: str | None = None) -> bool: ...

    def domain_of(self, cite_id: str) -> str | None: ...

    @property
    def terms_unverified(self) -> Mapping[str, bool]: ...

    @property
    def sandbox_tables(self) -> AbstractSet[str]: ...


@runtime_checkable
class GraveyardIndexLike(Protocol):
    """Prior specs: exact fingerprints, and mechanism keys mapped to their row id."""

    @property
    def fingerprints(self) -> AbstractSet[str]: ...

    @property
    def mechanism_keys(self) -> Mapping[str, str]: ...


class GeneratorOutputError(ValueError):
    """The generator's text holds no single parseable spec list."""


def problem_code(problem: str) -> str:
    """``"UNCITED_NUMBER:40"`` -> ``"UNCITED_NUMBER"``."""
    return problem.split(":", 1)[0]


def refusals(problems: Sequence[str]) -> list[str]:
    """The problems that refuse the spec (every one not prefixed ``WARN_``)."""
    return [p for p in problems if not p.startswith(WARN_PREFIX)]


# ── canonical JSON, fingerprint, mechanism key ────────────────────────────────


def canonical_spec_json(spec: Mapping[str, Any]) -> str:
    """Sorted keys, compact separators, UTF-8 kept: the bytes a spec is stored as."""
    return json.dumps(spec, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


#: The fingerprint canonical form, owned by the harness (audit gap 11; one body, no copy).
_canonical_value = hunt.generator_canonical_value


def fingerprint_definition(
    spec: Mapping[str, Any], *, window_id: str | None = None, season_id: str | None = None
) -> dict[str, Any]:
    """:func:`hunt.generator_fingerprint_definition` (its owner since audit gap 11): the
    harness's fingerprint definition MINUS ``rule_ast``, canonicalised.

    It is NOT a mirror of the harness's ``hunt.fingerprint_definition(spec, card, rule,
    kind)``, which is scoped to the card's window and season and hashes the rule's AST.
    This one carries ``window_id`` / ``season_id`` only as given, and every caller that keys
    the graveyard passes neither: the generator key is WINDOW-AGNOSTIC (tau 2026-10-23,
    ruling c). The ledger's charge rows carry exactly that key
    (``reason_detail.generator_fingerprint``), so a charged spec is buried at V2.
    """
    return hunt.generator_fingerprint_definition(spec, window_id=window_id, season_id=season_id)


def spec_fingerprint(
    spec: Mapping[str, Any], *, window_id: str | None = None, season_id: str | None = None
) -> str:
    """:func:`hunt.generator_fingerprint`: ``verdicts.subject_fingerprint`` of
    :func:`fingerprint_definition` (prose excluded)."""
    return hunt.generator_fingerprint(spec, window_id=window_id, season_id=season_id)


def mechanism_key(text: str) -> str:
    """sha256 of the mechanism text after NFKC, casefold, and every run of characters
    outside ``[0-9a-z]`` collapsed to one space (then stripped). DESIGN puts the owner of
    this key in ``hunt_packets.mechanism_key``; this copy must stay byte-identical to it
    (pinned by test) because this module may not import ``hunt_packets``."""
    norm = unicodedata.normalize("NFKC", text).casefold()
    norm = re.sub(r"[^0-9a-z]+", " ", norm).strip()
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()


# ── fields ────────────────────────────────────────────────────────────────────


def _field_problems(spec: Mapping[str, Any]) -> list[str]:
    return [f"UNKNOWN_FIELD:{k}" for k in sorted(map(str, spec)) if k not in ALLOWED_FIELDS]


# ── V1: numbers and cites ─────────────────────────────────────────────────────

_CITE_RE = re.compile(r"\b[PT]\d{3,}\b")
_CITE_FULL_RE = re.compile(r"[PT]\d{3,}")
# A number not glued to an identifier: not after a word char, '#', '§' or '.', and not
# after a hyphen that follows an UPPERCASE letter (ADR-031, T-2h). A lone minus sign, and a
# hyphen after a lowercase word or a digit (high-70s, 40-60, covid-19), are not glue.
_NUMBER_RE = re.compile(r"(?<![\w#§.])(?<![A-Z]-)(?:\d+(?:,\d{3})*(?:\.\d+)?|\.\d+)")
_NUMBER_WORD_RE = re.compile(
    r"\b(?:"
    + "|".join(w.replace(" ", r"\s+") for w in sorted(NUMBER_WORDS, key=len, reverse=True))
    + r")\b",
    re.IGNORECASE,
)
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.;!?])\s+|\n+")
# A whole Kalshi ticker token is an identifier (audit #6): the series prefix ``KX`` +
# uppercase/digits, then its hyphenated UPPERCASE/digit/'.' segments, with no whitespace,
# ending at a non-word char. Case-sensitive (venue tickers are uppercase). It covers the NFL
# threshold suffix after a jersey digit (``...WILLIAMS18-175``) that the hyphen rule cannot.
_TICKER_TOKEN_RE = re.compile(r"(?<![\w-])KX[A-Z0-9]+(?:-[A-Z0-9.]+)*(?!\w)")


def _outside_tickers(pattern: re.Pattern[str], sentence: str) -> list[str]:
    """``pattern``'s matches in ``sentence`` that do not lie inside a ticker token."""
    spans = [m.span() for m in _TICKER_TOKEN_RE.finditer(sentence)]
    return [
        m.group()
        for m in pattern.finditer(sentence)
        if not any(s <= m.start() and m.end() <= e for s, e in spans)
    ]


def _resolves(cite: str, domain: str, packets: PacketIndexLike) -> bool:
    return packets.has(cite, domain) and packets.domain_of(cite) in (domain, None)


def _prose_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, default=str)


def _structured_leaves(value: Any, exempt: frozenset[str], key: str | None = None) -> Iterator[str]:
    """Every string leaf of a structured field whose key is not in ``exempt`` (a list item
    takes its parent's key), and every string KEY of a mapping at any depth (a key is text
    too: ``{"wins 93 percent of days": true}`` is a claim)."""
    if isinstance(value, str):
        if key not in exempt:
            yield value
    elif isinstance(value, Mapping):
        for k, v in value.items():
            if isinstance(k, str):
                yield k
            yield from _structured_leaves(v, exempt, str(k))
    elif isinstance(value, list | tuple):
        for v in value:
            yield from _structured_leaves(v, exempt, key)


def _exempt_keys(field: str) -> frozenset[str]:
    return STRUCTURED_EXEMPT_KEYS if field in TRADE_FIELDS else NON_TRADE_EXEMPT_KEYS[field]


def _text_problems(text: str, domain: str, packets: PacketIndexLike) -> list[str]:
    problems: list[str] = []
    for sentence in _SENTENCE_SPLIT_RE.split(text):
        # A ticker's T-cell (``KXHIGHPHX-26JUL12-T105``) is part of an identifier, not a cite.
        cites = _outside_tickers(_CITE_RE, sentence)
        bad = [c for c in cites if not _resolves(c, domain, packets)]
        problems.extend(f"UNRESOLVED_CITE:{c}" for c in bad)
        if len(bad) == len(cites):
            problems.extend(f"UNCITED_NUMBER:{n}" for n in _outside_tickers(_NUMBER_RE, sentence))
            problems.extend(
                f"UNCITED_NUMBER:{w}" for w in _outside_tickers(_NUMBER_WORD_RE, sentence)
            )
    return problems


def _citation_problems(spec: Mapping[str, Any], domain: str, packets: PacketIndexLike) -> list[str]:
    problems: list[str] = []
    for field in PROSE_FIELDS:
        if field in spec:
            problems += _text_problems(_prose_text(spec[field]), domain, packets)
    for field in STRUCTURED_FIELDS:
        for leaf in _structured_leaves(spec.get(field), _exempt_keys(field)):
            problems += _text_problems(leaf, domain, packets)
    numbers = spec.get("numbers", [])
    if not isinstance(numbers, list):
        return [*problems, "UNCITED_NUMBER:numbers is not a list"]
    for item in numbers:
        if not isinstance(item, Mapping):
            problems.append(f"UNCITED_NUMBER:{item!r} is not a {{value, cite}} mapping")
            continue
        cite = item.get("cite")
        if not cite:
            problems.append(f"UNCITED_NUMBER:{item.get('value')}")
        elif not (
            isinstance(cite, str)
            and _CITE_FULL_RE.fullmatch(cite)
            and _resolves(cite, domain, packets)
        ):
            problems.append(f"UNRESOLVED_CITE:{cite}")
    return problems


# ── V3: date ranges ───────────────────────────────────────────────────────────

_ISO_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _iso_date(value: Any) -> date | None:
    if not isinstance(value, str) or not _ISO_DATE_RE.fullmatch(value):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _seen_problems(spec: Mapping[str, Any], as_of: date) -> list[str]:
    prov = spec.get("provenance")
    seen = prov.get("inspired_by_data_seen") if isinstance(prov, Mapping) else None
    if not isinstance(seen, list):
        return ["SEEN_NOT_A_RANGE:provenance.inspired_by_data_seen is not a list"]
    problems: list[str] = []
    for i, item in enumerate(seen):
        start = _iso_date(item.get("start")) if isinstance(item, Mapping) else None
        end = _iso_date(item.get("end")) if isinstance(item, Mapping) else None
        if start is None or end is None or start > end:
            problems.append(f"SEEN_NOT_A_RANGE:item {i} {item!r}")
        elif start < SEEN_EARLIEST or end > as_of:
            problems.append(
                f"SEEN_NOT_A_RANGE:item {i} {start}..{end} is outside [{SEEN_EARLIEST}, {as_of}]"
            )
    return problems


# ── V4: unit ──────────────────────────────────────────────────────────────────


#: weather's ONE unit: the sandbox column the packet builder stamps (hunt_clusters)
WEATHER_CLUSTER = "cluster_key"


def _unit_problems(spec: Mapping[str, Any]) -> list[str]:
    unit = spec.get("unit")
    unit = unit if isinstance(unit, Mapping) else {}
    problems: list[str] = []
    if unit.get("stat") != RATIO_STAT:
        problems.append(f"UNIT_STAT:{unit.get('stat')!r} is not {RATIO_STAT!r}")
    cluster = unit.get("cluster")
    if not isinstance(cluster, str) or not cluster.strip():
        problems.append(f"UNIT_CLUSTER:{cluster!r} is not a non-empty cluster key")
    elif spec.get("domain") == "weather" and cluster != WEATHER_CLUSTER:
        # the harness counts the sandbox's cluster_key (hunt_weather.build_view), so a
        # weather spec declaring any other unit would name a count nothing checks
        problems.append(f"UNIT_CLUSTER:weather's cluster is {WEATHER_CLUSTER!r}, not {cluster!r}")
    return problems


# ── V5: calibration band, trade rule, target caps ─────────────────────────────


def _is_number(value: Any) -> TypeGuard[int | float]:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _is_int(value: Any) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _band(spec: Mapping[str, Any]) -> tuple[tuple[int, int] | None, list[str]]:
    cal = spec.get("calibration")
    if not isinstance(cal, Mapping) or "price_band" not in cal:
        return None, ["CALIBRATION:calibration.price_band [lo, hi] is required"]
    band = cal["price_band"]
    if not (
        isinstance(band, list)
        and len(band) == 2
        and all(_is_int(b) for b in band)
        and 1 <= band[0] <= band[1] <= 99
    ):
        return None, [f"CALIBRATION:price_band {band!r} is not [lo, hi] cents in 1..99"]
    return (band[0], band[1]), []


def _trade_rule(spec: Mapping[str, Any]) -> tuple[int | None, int | None, list[str]]:
    """``(size, slippage_c, problems)``; an absent trade_rule takes the harness defaults."""
    rule = spec.get("trade_rule", {})
    if not isinstance(rule, Mapping):
        return None, None, [f"TRADE_RULE:trade_rule {rule!r} is not a mapping"]
    problems: list[str] = []
    size = rule.get("size", 1)
    if not _is_int(size) or size < 1:
        problems.append(f"TRADE_RULE:trade_rule.size {size!r} is not a positive int")
        size = None
    slip = rule.get("slippage_c", FEASIBILITY_BUFFER_C)
    if not _is_int(slip) or slip < FEASIBILITY_BUFFER_C:
        problems.append(
            f"TRADE_RULE:trade_rule.slippage_c {slip!r} is not an int >= {FEASIBILITY_BUFFER_C}"
        )
        slip = None
    return size, slip, problems


# ── freeze parity (audit #12): predicates hunt.freeze_problems calls too ──────
# real_number, rho_ok, trades_per_cluster_ok and max_net_margin_c are hunt's own (imported
# above): the direction is hunt_spec -> hunt. decision_time is decision_time_problems' alone.


def _simulation_input_problems(spec: Mapping[str, Any]) -> list[str]:
    """V5 freeze parity: the rho and trades_per_cluster checks of
    ``hunt._calibration_problems``, same predicates and defaults. A non-mapping
    ``calibration`` is refused by :func:`_band`."""
    problems: list[str] = []
    cal = spec.get("calibration")
    if isinstance(cal, Mapping):
        rho = cal.get("rho", 0.0)
        if not rho_ok(rho):
            problems.append(f"CALIBRATION:calibration.rho {rho!r} is not a number in [0, 1]")
        tpc = cal.get("trades_per_cluster", 1)
        if not trades_per_cluster_ok(tpc):
            problems.append(
                f"CALIBRATION:calibration.trades_per_cluster {tpc!r} is not an int >= 1"
            )
    return problems


def _target_problems(spec: Mapping[str, Any]) -> list[str]:
    band, problems = _band(spec)
    size, slip, rule_problems = _trade_rule(spec)
    problems += rule_problems
    target = spec.get("target_effect_c")
    if not _is_number(target) or not 0 < target <= TARGET_CAP_C:
        return [*problems, f"TARGET_CAP:{target!r} is not in (0, {TARGET_CAP_C}]"]
    if band is None or size is None or slip is None:
        return problems  # each already refused; no cap to compute
    hi = band[1]
    cap = Fraction(100 - hi - slip) - Fraction(kalshi_fee_cents(hi, size), size)
    # audit #12: the harness compares to its FLOAT margin, which can be one ulp below.
    bound = min(float(cap), max_net_margin_c(hi, size, slip))
    if target > bound:
        problems.append(
            f"TARGET_INFEASIBLE:{target} > {bound} = 100 - {hi} - fee - slippage {slip}"
        )
    return problems


# ── V6: detectable effect ─────────────────────────────────────────────────────


def _row_column_problems(i: int, row: Mapping[str, Any]) -> list[str]:
    missing = [c for c in EFFECT_COLUMNS if c not in row]
    if missing:
        return [f"DETECTABLE_EFFECT:row {i} misses {missing}"]
    bad: list[str] = []
    if not _is_int(row["n_clusters"]):
        bad.append("n_clusters")
    if not _is_int(row["n_for_target"]):
        bad.append("n_for_target")
    if not _is_number(row["sd_c"]) or not row["sd_c"] > 0:
        bad.append("sd_c")
    if not _is_number(row["alpha"]) or not 0 < row["alpha"] < 1:
        bad.append("alpha")
    if _iso_date(row["date_reached"]) is None:
        bad.append("date_reached")
    if not isinstance(row["decidable"], bool):
        bad.append("decidable")
    return [f"DETECTABLE_EFFECT:row {i} bad {bad}"] if bad else []


def _is_slot_alpha(alpha: float) -> bool:
    """``alpha`` is one of :data:`SLOT_ALPHAS` within :data:`ALPHA_REL_TOL` relative."""
    return any(math.isclose(alpha, a, rel_tol=ALPHA_REL_TOL) for a in SLOT_ALPHAS)


def _effect_problems(spec: Mapping[str, Any]) -> list[str]:
    rows = spec.get("detectable_effect")
    if not isinstance(rows, list) or not rows:
        return ["DETECTABLE_EFFECT:detectable_effect is not a non-empty list of rows"]
    problems: list[str] = []
    decidable = 0
    for i, row in enumerate(rows):
        if not isinstance(row, Mapping):
            problems.append(f"DETECTABLE_EFFECT:row {i} is not a mapping")
            continue
        problems.extend(_row_column_problems(i, row))
        alpha = row.get("alpha")
        if _is_number(alpha) and 0 < alpha < 1 and not _is_slot_alpha(alpha):
            problems.append(f"SLOT_ALPHA:row {i} alpha={alpha!r} is not a slot level alpha_i")
        if row.get("decidable") is not True:
            continue
        decidable += 1
        for col in ("n_for_target", "n_clusters"):
            n = row.get(col)
            if _is_int(n) and n < CLUSTER_FLOOR_N:
                problems.append(f"CLUSTER_FLOOR:row {i} {col}={n} < {CLUSTER_FLOOR_N}")
    if decidable == 0:
        problems.append("DETECTABLE_EFFECT:no row has decidable: true")
    return problems


# ── V7: identity, signal, bar, venue terms ────────────────────────────────────


def _bar_problems(spec: Mapping[str, Any]) -> list[str]:
    problems: list[str] = []
    bar = spec.get("bar")
    if not isinstance(bar, Mapping) or not bar:
        problems.append("BAR_MISSING:no bar mapping")
        bar = {}
    incumbent = [k for k in INCUMBENT_KEYS if k in bar]
    if incumbent:
        problems.append(f"BAR_INCUMBENT:the bar is compared against {incumbent}")
    test = bar.get("test")
    if not isinstance(test, str) or test not in TESTS:
        problems.append(f"BAR_TEST:{test!r} is not exactly one of {sorted(TESTS)}")
    lb = bar.get("lb_gt_c")
    if not _is_number(lb) or not math.isfinite(lb) or lb < 0:
        problems.append(f"BAR_LB:bar.lb_gt_c {lb!r} is not a finite number >= 0")
    elif test == EXACT_TEST and lb != 0:
        problems.append(f"BAR_LB:bar.lb_gt_c must be 0 for {EXACT_TEST} (its bound is per cluster)")
    return problems


def _trade_terms_problems(spec: Mapping[str, Any]) -> list[str]:
    """``trade_rule.{legs, exit, fee}`` against the one value the harness runs, and the keys it
    never applies (PLAN §20 #8). The harness reads none of them, so another value would be
    fingerprinted but never run: refused, never ignored. legs and exit are required; an
    absent fee is the harness's own model (``hunt.run_rule`` applies it regardless)."""
    rule = spec.get("trade_rule", {})
    if not isinstance(rule, Mapping):
        return []  # TRADE_RULE (V5) already refuses it
    problems: list[str] = []
    legs = rule.get("legs")
    if legs != list(TRADE_LEGS):
        problems.append(f"TRADE_LEGS:trade_rule.legs {legs!r} is not {list(TRADE_LEGS)!r}")
    exit_ = rule.get("exit")
    if exit_ != TRADE_EXIT:
        problems.append(f"TRADE_EXIT:trade_rule.exit {exit_!r} is not {TRADE_EXIT!r}")
    fee = rule.get("fee", TRADE_FEE)  # absent: the harness applies its own model anyway
    if not isinstance(fee, str) or _canonical_value(fee) != _canonical_value(TRADE_FEE):
        problems.append(f"TRADE_FEE:trade_rule.fee {fee!r} is not the harness's {TRADE_FEE!r}")
    for key in UNAPPLIED_TRADE_KEYS:
        if key in rule:
            problems.append(
                f"TRADE_MIN_NET_MARGIN:trade_rule.{key} {rule[key]!r} is never applied by the"
                " harness (its one margin is freeze's feasibility cap: TARGET_INFEASIBLE)"
            )
    return problems


def _rule_ref_problems(signal: Any) -> list[str]:
    """``RULE_REF`` (:data:`hunt_rules.PROBLEM_CODE`), the catalog step: a well-typed
    ``signal.rule_ref`` must name a :func:`hunt_rules.lookup` catalog entry
    (``hunt_rules:<name>``). A missing or non-string (or blank) rule_ref is the presence step's
    (:func:`_freeze_parity_v7_problems`) alone, so a spec gets ONE RULE_REF problem;
    ``signal.params`` are bound by the cycle's ``train_check``."""
    if not isinstance(signal, Mapping):
        return []
    ref, prefix = signal.get("rule_ref"), f"{hunt_rules.MODULE}:"
    if not isinstance(ref, str) or not ref.strip():
        return []  # the presence step refuses it
    if not (isinstance(ref, str) and ref.startswith(prefix)):
        return [
            f"{hunt_rules.PROBLEM_CODE}:signal.rule_ref {ref!r} is not {hunt_rules.MODULE}:<name>"
        ]
    try:
        hunt_rules.lookup(ref[len(prefix) :])
    except SpecRefused as exc:
        return [str(exc)]
    return []


def _identity_problems(spec: Mapping[str, Any], domain: str, packets: PacketIndexLike) -> list[str]:
    problems: list[str] = []
    if spec.get("spec_version") != SPEC_VERSION:
        problems.append(f"SPEC_VERSION:{spec.get('spec_version')!r} is not {SPEC_VERSION}")
    if domain not in HUNT_DOMAINS:
        problems.append(f"DOMAIN:{spec.get('domain')!r} is not in the closed domain set")
    if not isinstance(spec.get("signal"), Mapping):
        problems.append(f"SIGNAL_NOT_MAPPING:signal {spec.get('signal')!r} is not a mapping")
    problems += _rule_ref_problems(spec.get("signal"))
    problems += [f"DECISION_TIME:{p}" for p in decision_time_problems(spec)]
    problems += _trade_terms_problems(spec)
    problems += _bar_problems(spec)
    checked = spec.get("venue_terms_checked")
    cites_ok = (
        isinstance(checked, list)
        and len(checked) > 0
        and all(
            isinstance(c, str) and c.startswith("T") and _CITE_FULL_RE.fullmatch(c)
            and _resolves(c, domain, packets)
            for c in checked
        )
    )  # fmt: skip
    if checked is not True and not cites_ok:
        problems.append(f"VENUE_TERMS_UNVERIFIED:venue_terms_checked {checked!r}")
    if packets.terms_unverified.get(domain, True) is not False:
        problems.append(f"VENUE_TERMS_UNVERIFIED:the {domain!r} terms card is [UNVERIFIED]")
    return problems


def _freeze_parity_v7_problems(spec: Mapping[str, Any]) -> list[str]:
    """V7 freeze parity (audit #12): ``hunt.freeze_problems`` refuses a missing
    ``signal.rule_ref``. Presence and type only: which rules exist is the hunt_rules
    catalog's check, not this one."""
    problems: list[str] = []
    signal = spec.get("signal")
    if isinstance(signal, Mapping):  # a non-mapping is SIGNAL_NOT_MAPPING
        ref = signal.get("rule_ref")
        if not isinstance(ref, str) or not ref.strip():
            problems.append(f"RULE_REF:signal.rule_ref {ref!r} is not a non-empty string")
    return problems


def _steering_problems(spec: Mapping[str, Any]) -> list[str]:
    """V7 freeze parity (PR #2758 fold 2): ``hunt.freeze_problems`` refuses a crypto spec
    whose canonical text names the crypto holdout (``CRYPTO_HOLDOUT_STEERING``,
    :mod:`sibyl.research.hunt_crypto_steering`), so the spec is refused here, before any
    kill query or red team. The spec only: the generator writes no card."""
    from sibyl.research import hunt_crypto_steering  # noqa: PLC0415 — crypto-side, lazy

    return hunt_crypto_steering.freeze_problems(spec, {}, canonical=hunt._canonical)


def _exact_test_domain_problems(spec: Mapping[str, Any]) -> list[str]:
    """V7 freeze parity (#2744's mirror): ``hunt.freeze_problems`` refuses
    ``bar.test == exact_binomial_failure_bound`` in every :data:`hunt.KAPPA_DOMAINS` domain
    (crypto: a charge is inflated by its cluster map's variance inflation, and the exact
    failure bound has no SE to inflate), so the spec is refused here, before any freeze:
    a crypto spec uses ``bootstrap_t``."""
    bar = spec.get("bar")
    domain = spec.get("domain")
    if isinstance(bar, Mapping) and bar.get("test") == EXACT_TEST and domain in hunt.KAPPA_DOMAINS:
        return [f"BAR_TEST_DOMAIN:bar.test {EXACT_TEST!r} is refused for {domain}: its charge is"
                f" inflated by the cluster map's variance inflation, which the exact bound"
                f" cannot carry; use {BOOTSTRAP_TEST!r}"]  # fmt: skip
    return []


# ── V8: kill query ────────────────────────────────────────────────────────────

_FORBIDDEN_SQL_RE = re.compile(
    r"\b(PRAGMA|ATTACH|DETACH|INSERT|UPDATE|DELETE|CREATE|DROP|ALTER|VACUUM|REINDEX|"
    r"ANALYZE|TRUNCATE|GRANT|COPY)\b|\bREPLACE\s+INTO\b",
    re.IGNORECASE,
)
_SQL_TOKEN_RE = re.compile(
    r"""(?P<str>'(?:[^']|'')*')
      |(?P<qid>"(?:[^"]|"")*")
      |(?P<bid>\[[^\]]*\]|`(?:[^`]|``)*`)
      |(?P<word>[A-Za-z_][A-Za-z0-9_$]*)
      |(?P<num>\d+(?:\.\d*)?(?:[eE][+-]?\d+)?|\.\d+(?:[eE][+-]?\d+)?)
      |(?P<ws>\s+)
      |(?P<op>.)""",
    re.VERBOSE | re.DOTALL,
)
#: A keyword that ends a FROM clause's source list at its parenthesis depth.
_FROM_END = frozenset(
    {
        "WHERE", "GROUP", "ORDER", "LIMIT", "HAVING", "WINDOW", "UNION", "INTERSECT",
        "EXCEPT", "SELECT", "VALUES", "RETURNING",
    }
)  # fmt: skip
_SUBQUERY_START = frozenset({"SELECT", "WITH", "VALUES"})
_NAME_KINDS = ("word", "qid")
_Token = tuple[str, str]


def _sql_tokens(sql: str) -> list[_Token] | None:
    """(kind, text) tokens without whitespace; None for an unterminated quote or bracket."""
    tokens: list[_Token] = []
    for m in _SQL_TOKEN_RE.finditer(sql):
        kind = m.lastgroup or "op"
        if kind == "ws":
            continue
        if kind == "op" and m.group(0) in "'\"[]`":
            return None
        tokens.append((kind, m.group(0)))
    return tokens


def _unquote(name: str) -> str:
    return name[1:-1].replace('""', '"') if name.startswith('"') else name


def _word(tokens: Sequence[_Token], i: int) -> str:
    return tokens[i][1].upper() if i < len(tokens) and tokens[i][0] == "word" else ""


def _text(tokens: Sequence[_Token], i: int) -> str:
    return tokens[i][1] if i < len(tokens) else ""


def _after_parens(tokens: Sequence[_Token], i: int) -> int | None:
    """The index after the ``)`` matching the ``(`` at ``i``."""
    depth = 0
    for j in range(i, len(tokens)):
        if tokens[j][1] == "(":
            depth += 1
        elif tokens[j][1] == ")":
            depth -= 1
            if depth == 0:
                return j + 1
    return None


def _cte_names(tokens: Sequence[_Token]) -> set[str]:
    """The CTE names of a LEADING ``WITH`` (lowercased, unquoted). A nested WITH's names
    are not collected, so a source that names one is screened as a table (fail closed)."""
    names: set[str] = set()
    if _word(tokens, 0) != "WITH":
        return names
    i = 2 if _word(tokens, 1) == "RECURSIVE" else 1
    while i < len(tokens) and tokens[i][0] in _NAME_KINDS:
        name = _unquote(tokens[i][1]).lower()
        i += 1
        if _text(tokens, i) == "(":  # a column list
            nxt = _after_parens(tokens, i)
            if nxt is None:
                break
            i = nxt
        if _word(tokens, i) != "AS":
            break
        i += 1
        if _word(tokens, i) == "NOT":
            i += 1
        if _word(tokens, i) == "MATERIALIZED":
            i += 1
        body_end = _after_parens(tokens, i) if _text(tokens, i) == "(" else None
        if body_end is None:
            break
        names.add(name)
        i = body_end
        if _text(tokens, i) != ",":
            break
        i += 1
    return names


def _query_sources(tokens: Sequence[_Token]) -> tuple[list[str], str | None]:
    """Every FROM/JOIN source name, including every comma-joined one at the FROM list's
    depth (after a subquery, an alias of any quoting, or ``[NOT] INDEXED``), and the first
    reason the source list cannot be screened (None: all screened)."""
    names: list[str] = []
    depth = 0
    in_from: dict[int, bool] = {0: False}
    expect = False
    i = 0
    while i < len(tokens):
        kind, text = tokens[i]
        if expect:
            expect = False
            if text == "(":
                depth += 1
                in_from[depth] = _word(tokens, i + 1) not in _SUBQUERY_START
                expect = in_from[depth]  # a parenthesised join list: its first source
                i += 1
                continue
            if kind not in _NAME_KINDS:
                return names, f"source {text!r} is not a table name or subquery"
            parts = [_unquote(text)]
            i += 1
            while _text(tokens, i) == "." and i + 1 < len(tokens):
                if tokens[i + 1][0] not in _NAME_KINDS:
                    return names, f"source {'.'.join(parts)!r} has a bad qualifier"
                parts.append(_unquote(tokens[i + 1][1]))
                i += 2
            if _text(tokens, i) == "(":
                return names, f"source {'.'.join(parts)!r} is a function call"
            names.append(".".join(parts))
            continue
        upper = text.upper() if kind == "word" else ""
        if text == "(":
            depth += 1
            in_from[depth] = False
        elif text == ")":
            in_from.pop(depth, None)
            depth -= 1
            if depth < 0:
                return names, "unbalanced parentheses"
        elif text == ",":
            expect = in_from.get(depth, False)
        elif upper in ("FROM", "JOIN"):
            in_from[depth] = True
            expect = True
        elif upper in _FROM_END:
            in_from[depth] = False
        i += 1
    if depth != 0:
        return names, "unbalanced parentheses"
    if expect:
        return names, "a FROM/JOIN or comma without a source"
    return names, None


def _sandbox_tables(packets: PacketIndexLike, domain: str) -> AbstractSet[str]:
    by_domain = getattr(packets, "sandbox_tables_by_domain", None)
    if isinstance(by_domain, Mapping):
        tables: AbstractSet[str] = by_domain.get(domain, frozenset())
        return tables
    return packets.sandbox_tables


def _kill_query_problems(
    spec: Mapping[str, Any], domain: str, packets: PacketIndexLike
) -> list[str]:
    query = spec.get("kill_query")
    if not isinstance(query, str) or not query.strip():
        return ["KILL_QUERY:no kill_query string"]
    sql = query.strip()
    if sql.endswith(";"):
        sql = sql[:-1].strip()
    if ";" in sql:
        return ["KILL_QUERY:more than one statement"]
    if "--" in sql or "/*" in sql:
        return ["KILL_QUERY:comments are not allowed"]
    tokens = _sql_tokens(sql)
    if not tokens:
        return ["KILL_QUERY:an unterminated quote or bracket"]
    first = _word(tokens, 0)
    if first not in ("SELECT", "WITH"):
        return [f"KILL_QUERY:starts with {tokens[0][1]!r}, not SELECT/WITH"]
    forbidden = _FORBIDDEN_SQL_RE.search(sql)
    if forbidden:
        return [f"KILL_QUERY:forbidden keyword {forbidden.group(0)!r}"]
    sources, why = _query_sources(tokens)
    if why is not None:
        return [f"KILL_QUERY:{why}"]
    ctes = _cte_names(tokens)
    tables = {t.lower() for t in _sandbox_tables(packets, domain)}
    outside = sorted({s for s in sources if s.lower() not in tables | ctes})
    if outside:
        return [f"KILL_QUERY:tables not in the {domain!r} TRAIN sandbox {outside}"]
    if not any(s.lower() in tables and s.lower() not in ctes for s in sources):
        return ["KILL_QUERY:reads no TRAIN sandbox table"]
    return []


# ── the validator ─────────────────────────────────────────────────────────────


def hunt_today() -> date:
    """Today on :data:`HUNT_DAY_BASIS` (the default ``as_of``)."""
    return civil_day(datetime.now(UTC), HUNT_DAY_BASIS)


def spec_problems(
    spec: Mapping[str, Any],
    packets: PacketIndexLike,
    graveyard: GraveyardIndexLike,
    *,
    window_id: str | None = None,
    season_id: str | None = None,
    as_of: date | None = None,
) -> list[str]:
    """Every field and V1-V8 problem with one spec (empty: it may go to the kill query and
    red team). ``WARN_`` entries do not refuse; see :func:`refusals`. ``as_of`` is the last
    day whose data a spec may claim to have seen (default: :func:`hunt_today`); the cycle
    passes the packet's ``train_end``, because the generator is shown TRAIN data only."""
    raw_domain = spec.get("domain")
    domain = raw_domain if isinstance(raw_domain, str) else ""
    problems: list[str] = _field_problems(spec)
    problems += _citation_problems(spec, domain, packets)  # V1
    fp = spec_fingerprint(spec, window_id=window_id, season_id=season_id)
    if fp in graveyard.fingerprints:  # V2
        problems.append(f"GRAVEYARD_FINGERPRINT:{fp}")
    mechanism = spec.get("mechanism")
    if isinstance(mechanism, str) and mechanism.strip():
        row = graveyard.mechanism_keys.get(mechanism_key(mechanism))
        if row is not None:
            problems.append(f"{WARN_PREFIX}GRAVEYARD_MECHANISM:{row}")
    problems += _seen_problems(spec, hunt_today() if as_of is None else as_of)  # V3
    problems += _unit_problems(spec)  # V4
    problems += _target_problems(spec)  # V5
    problems += _simulation_input_problems(spec)  # V5 freeze parity (audit #12)
    problems += _effect_problems(spec)  # V6
    problems += _identity_problems(spec, domain, packets)  # V7
    problems += _freeze_parity_v7_problems(spec)  # V7 freeze parity (audit #12)
    problems += _exact_test_domain_problems(spec)  # V7 freeze parity (#2744's mirror)
    problems += _steering_problems(spec)  # V7 freeze parity (fold 2: the crypto steering ban)
    problems += _kill_query_problems(spec, domain, packets)  # V8
    return problems


def batch_spec_problems(
    specs: Sequence[Mapping[str, Any]],
    packets: PacketIndexLike,
    graveyard: GraveyardIndexLike,
    *,
    window_id: str | None = None,
    season_id: str | None = None,
    as_of: date | None = None,
) -> list[list[str]]:
    """:func:`spec_problems` for each spec of one generator output, plus
    ``DUPLICATE_IN_BATCH:G<k> <fp>`` on every spec whose fingerprint an earlier spec (``G<k>``,
    1-based) of the same output already has: one trade is one spec, never two."""
    first: dict[str, int] = {}
    out: list[list[str]] = []
    for i, spec in enumerate(specs):
        problems = spec_problems(
            spec, packets, graveyard, window_id=window_id, season_id=season_id, as_of=as_of
        )
        fp = spec_fingerprint(spec, window_id=window_id, season_id=season_id)
        if fp in first:
            problems.append(f"DUPLICATE_IN_BATCH:G{first[fp] + 1} {fp}")
        else:
            first[fp] = i
        out.append(problems)
    return out


def batch_problems(specs: Sequence[Any]) -> list[str]:
    """V9: the batch-level refusal (the whole generator output is refused)."""
    if len(specs) > MAX_SPECS_PER_BATCH:
        return [f"TOO_MANY_SPECS:{len(specs)} > {MAX_SPECS_PER_BATCH}"]
    return []


# ── the generator's output ────────────────────────────────────────────────────

#: Only a ```json fence is a spec fence; the body ends at the FIRST closing ``` after it.
_JSON_FENCE_RE = re.compile(r"```json[ \t]*\n(.*?)\n?```", re.DOTALL)


def parse_generator_output(text: str) -> list[dict[str, Any]]:
    """The spec list from the generator's text: the one ```json fence (or the whole text
    when there is none) holding ``{"specs": [...]}`` or a bare list of objects. Fences
    tagged anything else (```sql, ```text, a bare ```) are prose. Anything else, including
    two json fences, raises :class:`GeneratorOutputError`. The count is NOT capped here;
    :func:`batch_problems` does that."""
    fences = _JSON_FENCE_RE.findall(text)
    if len(fences) > 1:
        raise GeneratorOutputError(f"{len(fences)} json fences; expected exactly one")
    raw = fences[0] if fences else text.strip()
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise GeneratorOutputError(f"not JSON: {exc}") from exc
    if isinstance(data, Mapping):
        data = data.get("specs")
    if not isinstance(data, list) or not all(isinstance(s, dict) for s in data):
        raise GeneratorOutputError("expected {'specs': [objects]} or a list of objects")
    return data


# ── committed prompts ─────────────────────────────────────────────────────────


def load_prompt(name: str) -> str:
    """The committed prompt text (PLAN §3 verbatim + the PR3 addendum)."""
    if name not in PROMPT_NAMES:
        raise ValueError(f"unknown prompt {name!r}; expected one of {PROMPT_NAMES}")
    return (_PROMPT_DIR / f"{name}.md").read_text(encoding="utf-8")


def prompt_body(name: str) -> str:
    """The PLAN §3 verbatim part of a prompt (everything before the addendum)."""
    text = load_prompt(name)
    return text[: text.index("\n" + ADDENDUM_MARKER)]


def canonical_trade_examples() -> dict[str, dict[str, Any]]:
    """Per domain with a decision_time shape (``hunt.DECISION_TIME_SHAPES``), one example
    ``{"decision_time", "trade_rule"}`` built from hunt's constants: the anchor, offset_s and
    fill mode of the shape, the freshness cap at its bound (``hunt.TRIGGER_MAX_AGE_S`` for a
    trigger-quote fill, else ``hunt.QUOTE_MAX_AGE_S_DEFAULT``), and the trade terms V7 reads.
    A fill mode implies size 1 (``hunt.decision_time_problems``)."""
    out: dict[str, dict[str, Any]] = {}
    for domain, (anchor, offset_s, mode) in sorted(DECISION_TIME_SHAPES.items()):
        age = TRIGGER_MAX_AGE_S if mode is not None else _HUNT_QUOTE_MAX_AGE_S
        trade: dict[str, Any] = {"size": 1}
        if mode is not None:
            trade["fill_mode"] = mode
        if domain in hunt.PICK_ONE_DOMAINS:
            trade["pick_one"] = hunt.PICK_ONE_MODES[0]
        trade.update(legs=list(TRADE_LEGS), exit=TRADE_EXIT, fee=TRADE_FEE)
        out[domain] = {
            "decision_time": {"anchor": anchor, "offset_s": offset_s, "quote_max_age_s": age},
            "trade_rule": trade,
        }
    return out


#: The line prefix of each rendered example (``- <domain> example: <json>``).
EXAMPLE_PREFIX = "- {domain} example: "


def decision_time_block() -> str:
    """The generator's DECISION TIME AND FILL block (the cycle appends it to the generator's
    user text), rendered from hunt's constants so it cannot drift from what
    ``hunt.decision_time_problems`` and V7 accept. It overrides any other shape the prompt
    shows (:data:`DECISION_TIME_OVERRIDE`)."""
    keys = ", ".join(sorted(DECISION_TIME_KEYS))
    lines = [
        "DECISION TIME AND FILL (rendered from the harness, sibyl.research.hunt; the generator"
        " prompt's `decision_time` and `trade_rule` lines point here):",
        DECISION_TIME_OVERRIDE.format(keys=keys),
    ]
    for domain, ex in canonical_trade_examples().items():
        dt, trade = ex["decision_time"], ex["trade_rule"]
        mode = trade.get("fill_mode")
        if mode is not None:
            bound = f"an int in 1..{TRIGGER_MAX_AGE_S}"
            fill = (
                f"fills at the TRIGGERING quote's ask; trade_rule.fill_mode {mode!r} and"
                " trade_rule.size 1 are both required"
            )
        else:
            bound = "an int > 0"
            fill = "fills at the NEXT snapshot's ask; trade_rule has no fill_mode key"
        if domain in hunt.PICK_ONE_DOMAINS:
            fill += (
                f"; trade_rule.pick_one, one of {list(hunt.PICK_ONE_MODES)}, is required: the"
                " one rung the harness keeps when the rule names several rungs of one event,"
                " and at most one trade per event (the first decision that fills)"
            )
        lines.append(
            f"- {domain}: anchor {dt['anchor']!r}, offset_s {dt['offset_s']} (exactly),"
            f" quote_max_age_s {bound}; {fill}."
        )
        lines.append(EXAMPLE_PREFIX.format(domain=domain) + json.dumps(ex, ensure_ascii=False))
    lines.append(
        f"- every domain: trade_rule.legs is exactly {json.dumps(list(TRADE_LEGS))},"
        f" trade_rule.exit is exactly {json.dumps(TRADE_EXIT)} (both required),"
        f" trade_rule.fee is exactly {json.dumps(TRADE_FEE)}, and trade_rule has no"
        f" {', '.join(UNAPPLIED_TRADE_KEYS)} (the harness never applies it)."
    )
    lines.append(
        f"Any other domain has no decision_time shape (only {sorted(DECISION_TIME_SHAPES)})"
        " and cannot be specced."
    )
    return "\n".join(lines) + "\n"


def prompt_digest(name: str) -> str:
    """sha256 of the whole committed prompt file, for a spec's provenance."""
    return hashlib.sha256(load_prompt(name).encode("utf-8")).hexdigest()
