"""``hunt_crypto_terms.ROWSET_FIELDS`` / ``VD_ROWSET_FIELDS`` are exactly the row keys their
readers read (PR #2758 Part B2): an AST scan of the reader functions.

The constants stay the source of truth (``rows_sha256`` binds them); this test derives the
same sets from the readers' code and asserts equality both ways, so a new field read
without updating the constant fails, and so does a constant field no reader reads.

THE SCAN, precisely. For each function in :data:`READERS` (its module, its name) and each
side (``"row"``: a backfill market row or the venue market object ``_market`` returns,
which is the row itself when there is no ``raw_json``; ``"vd"``: a ``venue_determination``
row), the declaration names the function's identifiers that hold ONE row of that side
(:data:`READERS` ``rows``) and those whose subscript ``x[i]`` is one row (``lists``). A
ROW EXPRESSION is such a name, or a subscript of a ``lists`` name. Walking the function's
body (annotations excluded), a READ is:

* ``E.get(K, ...)`` - a call of attribute ``get`` on a row expression ``E``;
* ``E[K]`` - a subscript of a row expression in a load context;
* ``K in E`` / ``K not in E`` - a membership test against a row expression.

A string-constant ``K`` is collected for every side the row expression's name is declared
on. A ``K`` that is a name bound by a comprehension over a literal tuple of strings is
resolved to those strings (``rules_template``'s ``{k: market.get(k) for k in (...)}``).
Any other ``K`` is DYNAMIC and must be listed in :data:`DYNAMIC` with the literals it can
take (each verified at its call sites) and why. Fail-closed checks around the scan:

* any OTHER attribute of a row expression (``.items()``, ``.keys()``, ``.values()``...)
  is an unclassified whole-row read: the test fails;
* a string-constant read on a receiver that is NOT a row expression must be listed in
  :data:`NOT_ROW_READS` (so a new, undeclared row variable cannot hide a read);
* a row (or row-list) name passed as a call argument must go to another reader in
  :data:`READERS` or to a sink in :data:`SINKS` (so a row cannot escape to an unscanned
  function);
* every declared name occurs in its function (no stale declaration).

``rows_sha256`` itself is NOT a reader: it is the binder, and reads exactly the constant.

KNOWN LIMITS (not seen by the scan or by the completeness check; probed at fold 3 of
#2758): a key read inside a module-level ``lambda`` (only top-level ``def`` and class
methods are walked); ``x.pop("k")`` and ``x.setdefault("k")`` (only ``.get`` / ``[]`` /
``in`` / ``not in`` are reads); ``operator.itemgetter("k")``; a ``match`` / ``case``
mapping pattern ``{"k": v}``; and a key held in a module constant (``_V = "volume"``, then
``row[_V]``: a non-literal key). A reader written in one of these shapes must be added to
:data:`READERS` by hand.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from sibyl.research import hunt_crypto_terms as hct

REPO = Path(__file__).resolve().parents[3]
TERMS = "src/sibyl/research/hunt_crypto_terms.py"
CRYPTO = "src/sibyl/research/hunt_crypto.py"
CTD = "src/sibyl/research/crypto_train_determinations.py"
ROW, VD = "row", "vd"


@dataclass(frozen=True)
class Reader:
    path: str
    name: str
    #: side -> identifiers holding one row of that side
    rows: dict[str, frozenset[str]] = field(default_factory=dict)
    #: side -> identifiers whose subscript is one row of that side
    lists: dict[str, frozenset[str]] = field(default_factory=dict)


def _r(path: str, name: str, rows: dict[str, set[str]],
       lists: dict[str, set[str]] | None = None) -> Reader:  # fmt: skip
    return Reader(path, name, {k: frozenset(v) for k, v in rows.items()},
                  {k: frozenset(v) for k, v in (lists or {}).items()})  # fmt: skip


#: Every function that reads a row field R1-R3, the guard, or the terms card read
#: (``hunt_packets.build_crypto_terms`` reads no row key itself: it calls ``term_items``
#: and ``rows_sha256``). Pass-through functions (``guard_rows``, ``template_sha256``,
#: ``reality_contact``) are listed so a row passed to them is not an escape.
READERS: tuple[Reader, ...] = (
    _r(TERMS, "close_et_date", {ROW: {"row"}, VD: {"row"}}),
    _r(TERMS, "guard_rows", {ROW: {"row"}, VD: {"row"}}),
    _r(TERMS, "_by_event", {ROW: {"r"}, VD: {"r"}}),
    _r(TERMS, "check_r1", {ROW: {"r"}}),
    _r(TERMS, "_latest_vd", {VD: {"r", "have"}}),
    _r(TERMS, "check_r2", {ROW: {"r"}, VD: {"v"}}),
    _r(TERMS, "rules_template", {ROW: {"market"}}),
    _r(TERMS, "template_sha256", {ROW: {"market"}}),
    _r(TERMS, "_market", {ROW: {"row"}}),
    _r(TERMS, "check_r3", {ROW: {"r"}}),
    _r(TERMS, "reality_contact", {}),
    _r(TERMS, "is_daily_slot", {ROW: {"row"}}),
    _r(TERMS, "term_items", {ROW: {"r", "ex", "m"}}, {ROW: {"members", "hit"}}),
    _r(CRYPTO, "assert_train_only", {ROW: {"row"}, VD: {"row"}}),
    # #2760: R2 binds its vd_source label to the rows; train_files go through the TRAIN
    # determination records' one validation (its reads decide refuse-or-run, so they are bound)
    _r(TERMS, "_bind_vd_source", {VD: {"r"}}),
    _r(CTD, "train_rows_from_records", {VD: {"rec"}}),
)

#: (function, receiver source) -> (side -> the literals it reads, why). Verified below.
DYNAMIC: dict[tuple[str, str], tuple[dict[str, frozenset[str]], str]] = {
    ("_by_event", "r.get(key, '')"): (
        {ROW: frozenset({"ticker"}), VD: frozenset({"requested_ticker"})},
        "the event's fallback key: every call passes a literal ``key`` (checked below):"
        " 'ticker' for backfill rows, 'requested_ticker' for venue_determination rows",
    ),
}

#: (function, receiver source, key) -> why it is not a row field.
NOT_ROW_READS: dict[tuple[str, str, str], str] = {
    (
        "term_items",
        "ex.get('custom_strike') or {}",
        "round_digits",
    ): "a key inside the custom_strike VALUE (custom_strike itself is the field read)",
}

#: Callees a row or row list may be passed to without escaping the scan: builtins that
#: neither read a key nor keep the row past the call, the binder, and list/dict growth.
SINKS = frozenset({"sorted", "list", "len", "enumerate", "rows_sha256", "append",
                   # train_rows_from_records (#2760): isinstance reads no key; set(rec) is the
                   # COLUMN-SET check against the TRAIN_COLUMNS constant (key names, never a
                   # value); dict(rec) is the returned copy, read downstream only by READERS
                   "isinstance", "set", "dict"})  # fmt: skip

_READER_NAMES = frozenset(r.name for r in READERS)


@dataclass
class Scan:
    keys: dict[str, set[str]] = field(default_factory=lambda: {ROW: set(), VD: set()})
    problems: list[str] = field(default_factory=list)
    dynamic_seen: set[tuple[str, str]] = field(default_factory=set)
    not_row_seen: set[tuple[str, str, str]] = field(default_factory=set)


def _functions(path: str) -> dict[str, ast.FunctionDef]:
    tree = ast.parse((REPO / path).read_text())
    return {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}


def _body_nodes(fn: ast.FunctionDef) -> list[ast.AST]:
    """Every node of ``fn``'s body, annotation subtrees excluded."""
    skip: set[int] = set()
    for n in ast.walk(fn):
        ann = getattr(n, "annotation", None) if isinstance(n, ast.AnnAssign | ast.arg) else None
        if ann is not None:
            skip |= {id(x) for x in ast.walk(ann)}
    out: list[ast.AST] = []
    for stmt in fn.body:
        out += [n for n in ast.walk(stmt) if id(n) not in skip]
    return out


def _literal_tuple_vars(nodes: list[ast.AST]) -> dict[str, frozenset[str]]:
    """Names bound by a comprehension generator over a tuple of string constants."""
    out: dict[str, frozenset[str]] = {}
    for n in nodes:
        if (isinstance(n, ast.comprehension) and isinstance(n.target, ast.Name)
                and isinstance(n.iter, ast.Tuple)
                and all(isinstance(e, ast.Constant) and isinstance(e.value, str)
                        for e in n.iter.elts)):  # fmt: skip
            out[n.target.id] = frozenset(e.value for e in n.iter.elts)  # type: ignore[attr-defined]
    return out


def scan_reader(reader: Reader, fn: ast.FunctionDef, scan: Scan) -> None:
    nodes = _body_nodes(fn)
    sides_of: dict[str, set[str]] = {}
    for side, names in reader.rows.items():
        for name in names:
            sides_of.setdefault(name, set()).add(side)
    list_sides: dict[str, set[str]] = {}
    for side, names in reader.lists.items():
        for name in names:
            list_sides.setdefault(name, set()).add(side)
    resolved = _literal_tuple_vars(nodes)
    where = f"{reader.name}"

    def row_sides(e: ast.expr) -> set[str]:
        if isinstance(e, ast.Name) and e.id in sides_of:
            return sides_of[e.id]
        if isinstance(e, ast.Subscript) and isinstance(e.value, ast.Name):
            return list_sides.get(e.value.id, set())
        return set()

    def read(recv: ast.expr, key: ast.expr, line: int) -> None:
        sides = row_sides(recv)
        lit = key.value if isinstance(key, ast.Constant) and isinstance(key.value, str) else None
        if not sides:
            if lit is not None:
                k3 = (reader.name, ast.unparse(recv), lit)
                if k3 in NOT_ROW_READS:
                    scan.not_row_seen.add(k3)
                else:
                    scan.problems.append(f"{where}:{line} unclassified literal read {lit!r} on"
                                         f" {ast.unparse(recv)!r} (a row? declare it)")  # fmt: skip
            return
        if lit is not None:
            for s in sides:
                scan.keys[s].add(lit)
        elif isinstance(key, ast.Name) and key.id in resolved:
            for s in sides:
                scan.keys[s] |= resolved[key.id]
        else:
            dyn_key = (reader.name, current_src[0])
            if dyn_key in DYNAMIC:
                scan.dynamic_seen.add(dyn_key)
                for s in sides:
                    scan.keys[s] |= DYNAMIC[dyn_key][0].get(s, frozenset())
            else:
                scan.problems.append(f"{where}:{line} dynamic read {current_src[0]!r} not in"
                                     " DYNAMIC")  # fmt: skip

    current_src = [""]
    used: set[str] = set()
    for n in nodes:
        if isinstance(n, ast.Name):
            used.add(n.id)
        elif isinstance(n, ast.arg):
            used.add(n.arg)
    for a in fn.args.args + fn.args.kwonlyargs:
        used.add(a.arg)
    for name in set(sides_of) | set(list_sides):
        if name not in used:
            scan.problems.append(f"{where}: declared name {name!r} does not occur")
    for n in nodes:
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute):
            if row_sides(n.func.value):
                if n.func.attr == "get" and n.args:
                    current_src[0] = ast.unparse(n)
                    read(n.func.value, n.args[0], n.lineno)
            elif n.func.attr == "get" and n.args:
                k = n.args[0]
                if isinstance(k, ast.Constant) and isinstance(k.value, str):
                    current_src[0] = ast.unparse(n)
                    read(n.func.value, k, n.lineno)
        if isinstance(n, ast.Attribute) and row_sides(n.value) and n.attr != "get":
            scan.problems.append(f"{where}:{n.lineno} whole-row access .{n.attr} on"
                                 f" {ast.unparse(n.value)!r}")  # fmt: skip
        if isinstance(n, ast.Subscript) and isinstance(n.ctx, ast.Load):
            if row_sides(n.value):
                current_src[0] = ast.unparse(n)
                read(n.value, n.slice, n.lineno)
            elif isinstance(n.slice, ast.Constant) and isinstance(n.slice.value, str):
                current_src[0] = ast.unparse(n)
                read(n.value, n.slice, n.lineno)
        if isinstance(n, ast.Compare):
            left = n.left
            for op, right in zip(n.ops, n.comparators, strict=True):
                if isinstance(op, ast.In | ast.NotIn) and (
                    row_sides(right)
                    or (isinstance(left, ast.Constant) and isinstance(left.value, str))
                ):  # fmt: skip
                    current_src[0] = ast.unparse(n)
                    read(right, left, n.lineno)
                left = right
        if isinstance(n, ast.Call):
            callee = (n.func.id if isinstance(n.func, ast.Name)
                      else n.func.attr if isinstance(n.func, ast.Attribute) else "?")  # fmt: skip
            for a in [*n.args, *(k.value for k in n.keywords)]:
                is_row = bool(row_sides(a)) or (
                    isinstance(a, ast.Name)
                    and (a.id in list_sides or a.id in _ROW_LISTS.get(reader.name, ()))
                )
                if is_row and callee not in _READER_NAMES | SINKS:
                    scan.problems.append(f"{where}:{n.lineno} row {ast.unparse(a)!r} escapes"
                                         f" to {callee}()")  # fmt: skip


#: Per reader: the identifiers holding a LIST of rows (iterated, never indexed into a row
#: here): checked only for escapes (a row list passed to an unscanned function).
_ROW_LISTS: dict[str, frozenset[str]] = {
    "guard_rows": frozenset({"rows", "out"}),
    "_by_event": frozenset({"rows"}),
    "check_r1": frozenset({"rows", "got", "members"}),
    "_latest_vd": frozenset({"rows"}),
    "check_r2": frozenset({"backfill_rows", "vd_rows", "bf_rows"}),
    "check_r3": frozenset({"rows", "got"}),
    "reality_contact": frozenset({"backfill_rows", "vd_rows"}),
    "term_items": frozenset({"rows", "got", "members", "hit"}),
    "assert_train_only": frozenset({"rows"}),
    "_bind_vd_source": frozenset({"vd_rows", "rows"}),
    "train_rows_from_records": frozenset({"records", "rows"}),
}


def run_scan() -> Scan:
    scan = Scan()
    fns = {p: _functions(p) for p in {r.path for r in READERS}}
    for reader in READERS:
        fn = fns[reader.path].get(reader.name)
        if fn is None:
            scan.problems.append(f"{reader.path}: no function {reader.name}")
            continue
        scan_reader(reader, fn, scan)
    for k in set(DYNAMIC) - scan.dynamic_seen:
        scan.problems.append(f"DYNAMIC entry {k} is not in the code (stale)")
    for k in set(NOT_ROW_READS) - scan.not_row_seen:
        scan.problems.append(f"NOT_ROW_READS entry {k} is not in the code (stale)")
    return scan


@pytest.fixture(scope="module")
def scan() -> Scan:
    return run_scan()


def test_the_scan_is_clean(scan: Scan) -> None:
    assert scan.problems == []


def test_rowset_fields_are_exactly_what_the_readers_read(scan: Scan) -> None:
    got, want = scan.keys[ROW], set(hct.ROWSET_FIELDS)
    assert (sorted(got - want), sorted(want - got)) == ([], [])
    assert len(hct.ROWSET_FIELDS) == len(want)  # no duplicate in the constant


def test_vd_rowset_fields_are_exactly_what_the_readers_read(scan: Scan) -> None:
    got, want = scan.keys[VD], set(hct.VD_ROWSET_FIELDS)
    assert (sorted(got - want), sorted(want - got)) == ([], [])
    assert len(hct.VD_ROWSET_FIELDS) == len(want)


def test_every_by_event_call_passes_a_literal_key_of_its_side() -> None:
    """The DYNAMIC entry's literals: ``_by_event(rows, "<key>")`` at every call site."""
    keys = set()
    for fn in _functions(TERMS).values():
        for n in ast.walk(fn):
            if (
                isinstance(n, ast.Call)
                and isinstance(n.func, ast.Name)
                and n.func.id == "_by_event"
            ):
                (_, k) = n.args
                assert isinstance(k, ast.Constant) and isinstance(k.value, str), ast.unparse(n)
                keys.add(k.value)
    want = DYNAMIC[("_by_event", "r.get(key, '')")][0]
    assert keys == set().union(*want.values())


# ── the scan catches what it must (each form, on a synthetic reader) ───────────────


def _scan_src(src: str, rows: dict[str, set[str]], lists: dict[str, set[str]] | None = None,
              name: str = "check_r1") -> Scan:  # fmt: skip
    fn = ast.parse(src).body[0]
    assert isinstance(fn, ast.FunctionDef)
    scan = Scan()
    scan_reader(_r("x.py", name, rows, lists), fn, scan)
    return scan


@pytest.mark.parametrize("src,key", [
    ("def check_r1(rows):\n    for r in rows:\n        r.get('volume')\n", "volume"),
    ("def check_r1(rows):\n    for r in rows:\n        r['volume']\n", "volume"),
    ("def check_r1(rows):\n    for r in rows:\n        'volume' in r\n", "volume"),
    ("def check_r1(rows):\n    for r in rows:\n        x = 'volume' not in r\n", "volume"),
])  # fmt: skip
def test_a_new_literal_read_is_collected(src: str, key: str) -> None:
    s = _scan_src(src, {ROW: {"r"}})
    assert key in s.keys[ROW] and s.problems == []


@pytest.mark.parametrize("src", [
    "def check_r1(rows):\n    for row2 in rows:\n        row2.get('volume')\n",  # undeclared
    "def check_r1(rows):\n    for r in rows:\n        r.get(k)\n",  # dynamic
    "def check_r1(rows):\n    for r in rows:\n        r.items()\n",  # whole row
    "def check_r1(rows):\n    for r in rows:\n        helper(r)\n",  # escape
    "def check_r1(rows):\n    helper(rows)\n",  # a row list escapes
    "def check_r1(rows):\n    return 1\n",  # declared name r does not occur
])  # fmt: skip
def test_the_scan_refuses_each_unclassified_form(src: str) -> None:
    assert _scan_src(src, {ROW: {"r"}}).problems


def test_a_list_subscript_is_a_row() -> None:
    s = _scan_src("def term_items(rows):\n    members = rows\n    members[0].get('x')\n",
                  {}, {ROW: {"members"}}, name="term_items")  # fmt: skip
    assert s.keys[ROW] == {"x"} and s.problems == []


def test_annotations_and_non_row_dynamic_reads_are_not_reads() -> None:
    """Must-survive controls: ``Mapping[str, Any]`` annotations, a dict read by a
    non-literal key on a non-row (``pins.get((s, t))``), sorted / len on a row list."""
    src = ("def check_r1(rows: list[dict[str, int]]) -> dict[str, int]:\n"
           "    out: dict[str, int] = {}\n"
           "    for r in sorted(rows):\n"
           "        out.get(r.get('ticker'))\n"
           "        pins.get((1, 2))\n"
           "    return len(rows)\n")  # fmt: skip
    s = _scan_src(src, {ROW: {"r"}})
    assert s.keys[ROW] == {"ticker"} and s.problems == []


def test_a_dynamic_entry_contributes_its_literals_per_side() -> None:
    """The DYNAMIC entry is resolved per side (``_by_event``'s ``key``): its literals are
    collected even where no other reader reads them."""
    src = "def _by_event(rows, key):\n    for r in rows:\n        r.get(key, '')\n"
    s = _scan_src(src, {ROW: {"r"}, VD: {"r"}}, name="_by_event")
    assert (s.keys[ROW], s.keys[VD]) == ({"ticker"}, {"requested_ticker"})
    assert ("_by_event", "r.get(key, '')") in s.dynamic_seen and s.problems == []


# ── completeness (PR #2758 fold 2, tau m5; fold 3: receiver-agnostic) ─────────────────


#: Functions of the readers' modules that do ANY literal-key read (``X.get("k")``,
#: ``X["k"]``, ``"k" in X``, on ANY receiver: fold 3, e2 reviewer: a row named ``hit``,
#: ``e`` or ``x`` escaped a row-like-name filter) and are NOT readers of the row-set
#: binding (:data:`READERS`), with why. A new function with such a read in neither fails
#: the test below.
EXEMPT: dict[tuple[str, str], str] = {
    (CRYPTO, "_rung"): "the view builder's rung parse of a STORE market row: the store's"
    " bytes are bound by its manifest sha (TRAIN extract / holdout MANIFEST), not by"
    " rows_sha256, which binds the terms-check (R1-R3, term_items) inputs only",
    (CRYPTO, "_events"): "the view builder's event grouping of store market rows (manifest-bound)",
    (CRYPTO, "prior_anchor"): "the view builder's prior-anchor read of store market rows"
    " (manifest-bound)",
    (CRYPTO, "old_regime_markers"): "the view builder's rules-text classification of a store"
    " market object (manifest-bound; the terms card's own rules read is term_items)",
    (CRYPTO, "_rules_market"): "the view builder's raw_json decode of a store market row"
    " (manifest-bound); it delegates to hunt_crypto_terms._market, which IS scanned",
    (CRYPTO, "_event_text_is_old"): "the view builder's per-event rules check (manifest-bound)",
    (CRYPTO, "build_view"): "the view builder: store markets, candles and verdicts"
    " (manifest-bound), never a terms-check input",
    (CRYPTO, "_first_pass_problem"): "LEDGER rows (research_verdicts), not market rows",
    (CRYPTO, "load_holdout"): "LEDGER rows (the charge, the window record) and the holdout"
    " store's market rows, read inside the look (manifest-bound)",
    # fold 3: found once the receiver filter was dropped
    (CRYPTO, "_snapshot"): "a STORE candle's quote (manifest-bound): its literal reads are"
    " the function's own local ``sides`` dict (yes_bid / yes_ask); the candle keys are"
    " f-strings and flags of _QUOTE_VALUES",
    (CRYPTO, "_writer_anchor_problem"): "a store market row's prior_anchor_band writer STAMP"
    " (manifest-bound), checked against the view's own anchor; never a terms-check input",
    (CRYPTO, "selection_stamp"): "its literal reads are the function's own ``out`` dict"
    " (selection_version / selection_rule); the store rows are read by a STAMP_KEYS loop"
    " variable (manifest-bound)",
    (CRYPTO, "check_spec"): "the SPEC's domain, not a row",
    (CRYPTO, "HoldoutReader.load"): "the minted HoldoutLoad's read RECORD (window_id,"
    " charge_verdict_id): a ledger record, not a market row",
}


def _literal_key(n: ast.AST) -> str | None:
    """The string-constant key of a literal-key read node, on ANY receiver, else None."""
    key: ast.expr | None = None
    if (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
            and n.func.attr == "get" and n.args):  # fmt: skip
        key = n.args[0]
    elif isinstance(n, ast.Subscript) and isinstance(n.ctx, ast.Load):
        key = n.slice
    elif isinstance(n, ast.Compare) and any(isinstance(o, ast.In | ast.NotIn) for o in n.ops):
        key = n.left
    if isinstance(key, ast.Constant) and isinstance(key.value, str):
        return key.value
    return None


def literal_key_reads(source: str) -> dict[str, set[str]]:
    """Per function (top level, or ``Class.method``; nested defs counted in it): the literal
    keys it reads with ``X.get("<str>")``, ``X["<str>"]`` or ``"<str>" in X`` / ``not in``,
    WHATEVER ``X`` is (a name, an attribute, a call, a subscript)."""
    fns: list[tuple[str, ast.AST]] = []
    for node in ast.parse(source).body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            fns.append((node.name, node))
        elif isinstance(node, ast.ClassDef):
            fns.extend((f"{node.name}.{m.name}", m) for m in node.body
                       if isinstance(m, ast.FunctionDef | ast.AsyncFunctionDef))  # fmt: skip
    out: dict[str, set[str]] = {}
    for name, fn in fns:
        for n in ast.walk(fn):
            key = _literal_key(n)
            if key is not None:
                out.setdefault(name, set()).add(key)
    return out


def unclassified_readers(sources: dict[str, str]) -> list[tuple[str, str]]:
    """The functions of ``sources`` (path -> text) with a literal-key read that are neither
    in :data:`READERS` nor :data:`EXEMPT`."""
    scanned = {(r.path, r.name) for r in READERS}
    found = {(path, name) for path, src in sources.items() for name in literal_key_reads(src)}
    return sorted(found - scanned - set(EXEMPT))


def _module_sources() -> dict[str, str]:
    return {path: (REPO / path).read_text() for path in (TERMS, CRYPTO)}


def test_every_literal_row_reader_is_scanned_or_exempt() -> None:
    sources = _module_sources()
    found = {(path, name) for path, src in sources.items() for name in literal_key_reads(src)}
    assert unclassified_readers(sources) == []
    assert sorted(set(EXEMPT) - found) == []  # no stale exemption
    assert set(EXEMPT).isdisjoint({(r.path, r.name) for r in READERS})


@pytest.mark.parametrize(
    "body",
    [
        "    for hit in rows:\n        hit.get('volume')\n",
        "    for e in rows:\n        e['open_interest']\n",
        "    return ['volume' in x for x in rows]\n",
        "    return [1 for x in rows if 'volume' not in x]\n",
        "    return self.cache.get('volume')\n",
        "    return load()['volume']\n",
    ],
)
def test_a_new_reader_under_any_receiver_name_fails_the_completeness_check(body: str) -> None:
    """fold 3 (e2 reviewer): a synthetic ``check_r4`` whose row is named ``hit``, ``e`` or
    ``x``, or tested with ``in``, or read off an attribute or a call, is unclassified."""
    sources = _module_sources()
    sources[TERMS] += f"\n\ndef check_r4(rows):\n{body}"
    assert unclassified_readers(sources) == [(TERMS, "check_r4")]


@pytest.mark.parametrize(
    "body",
    [
        "    for hit in rows:\n        hit.get(key)\n",  # a dynamic key: DYNAMIC's business
        "    return [x for x in rows if x]\n",  # no key read at all
        "    return 'volume'\n",  # a string constant that is not read with
    ],
)
def test_a_function_without_a_literal_key_read_is_not_found(body: str) -> None:
    """Must-survive controls: no literal-key read, no finding."""
    sources = _module_sources()
    sources[TERMS] += f"\n\ndef check_r4(rows, key=None):\n{body}"
    assert unclassified_readers(sources) == []


def test_the_completeness_scan_finds_a_new_reader() -> None:
    """Receiver-agnostic since fold 3: a read on a non-row name (``cfg``) is found too (a
    function reading only config must then be EXEMPT, with why)."""
    src = ("def new_check(rows):\n    for row in rows:\n        row.get('volume')\n"
           "def other(cfg):\n    return cfg.get('x'), cfg['y'], 'z' in cfg\n"
           "def nested(markets):\n    def f():\n        return markets[0]['ticker']\n"
           "class C:\n    def m(self, hit):\n        return hit['k']\n"
           "def dynamic(r, k):\n    return r.get(k), r[k]\n")  # fmt: skip
    assert literal_key_reads(src) == {"new_check": {"volume"}, "other": {"x", "y", "z"},
                                      "nested": {"ticker"}, "C.m": {"k"}}  # fmt: skip


def test_the_completeness_scan_sees_the_readers_it_already_scans() -> None:
    """Must-survive control: every hunt_crypto_terms reader in READERS that reads a literal
    key is found by the completeness scan too."""
    found = literal_key_reads((REPO / TERMS).read_text())
    for name in ("check_r1", "check_r2", "check_r3", "term_items", "close_et_date"):
        assert name in found, name
