"""One parse and one walk per source file, shared by the static (AST) scans of ``src/``,
``scripts/`` and ``tests/`` (the holdout-root and look-internals scans in
``test_hunt_crypto_holdout_firewall``, the ``run_rule`` pin in ``test_hunt_crypto_scoring``).

A scan registers a detector (:func:`register`): a function of a :class:`SourceIndex` and the
roots it covers. :func:`findings` builds a file's index once (read, ``ast.parse``, one
pre-order traversal that also records each node's enclosing def chain and the docstring
constants), runs EVERY registered detector that covers the file on it, caches their (small)
results and drops the tree. So each file is parsed and walked once per process however many
scans read it, and the trees are never all held at once (caching every index of the ~4,000
files costs ~2 GB RSS, measured).

Each whole-tree scan runs as :data:`SHARDS` shard tests (:func:`shard`), so no single test
pays a whole root's parse (``tests/`` alone is ~5 s on an M4).

No raw-text prefilter (a cheap reason to skip a file unparsed) is used, because none is SOUND
for these detectors, each of which has a string rule judged on the PARSED value:

* the holdout scan judges a string expression's FOLDED text (``"a" + "b"``, ``%`` and
  ``.format`` on a literal template, ``"sep".join([...])``, an f-string's literal parts), so
  ``crypto_holdout`` / ``holdout_root`` can be assembled from pieces of any length
  (``'%s_%s' % ('hold' 'out', 'root')``): no substring of the needle need occur in the file;
* the look scan's text rule is equality of that same folded text (``'Lo' + 'ok'``);
* the ``run_rule`` pin's string form is a bare ``Constant`` equal to ``"run_rule"``, and
  the PARSER builds that value from adjacent literals (``"run" "_rule"`` is ONE constant,
  across lines inside brackets and around comments) and from escapes (``"run\\x5frule"``,
  ``"\\N{LOW LINE}"``); a literal's text can then lack the needle while its value has it;
* every identifier rule is judged after the parser's NFKC normalisation (a fullwidth
  ``ｒun_rule`` IS ``run_rule``), so even the name rules are not raw-text conditions in a
  non-ASCII file.

A condition sound against all of that (e.g. "the file has no string literal") holds for
almost no real file, so it would skip nothing; a ``git grep`` for the needles would miss
exactly the folded forms the evasion tests pin.
"""

from __future__ import annotations

import ast
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[3]
#: Shard tests per root group: each pays ~1/SHARDS of its root's parse and walk.
SHARDS = 4

_DOC_OWNERS = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)


@dataclass(frozen=True)
class SourceIndex:
    """One file's text, its tree (one ``ast.parse``), ``nodes`` (every node of the tree,
    the root included, in pre-order: ``ast.iter_child_nodes`` recursively, the order of
    a recursive walk; the same node set as ``ast.walk``), ``chains`` (``chains[i]`` is the
    enclosing def chain of ``nodes[i]``: the names of the ``def``/``async def`` nodes above
    it, its own name included when it is one) and ``docstrings`` (the ``id`` of every
    docstring constant: the first statement of a module, class or function body, when it is
    a ``str`` constant expression)."""

    text: str
    tree: ast.Module
    nodes: tuple[ast.AST, ...]
    chains: tuple[tuple[str, ...], ...]
    docstrings: frozenset[int]


def index(text: str) -> SourceIndex:
    """The :class:`SourceIndex` of a source string (one parse, one traversal)."""
    tree = ast.parse(text)
    nodes: list[ast.AST] = []
    chains: list[tuple[str, ...]] = []
    docs: set[int] = set()
    stack: list[tuple[ast.AST, tuple[str, ...]]] = [(tree, ())]
    while stack:
        node, chain = stack.pop()
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            chain = (*chain, node.name)
        nodes.append(node)
        chains.append(chain)
        if isinstance(node, _DOC_OWNERS):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                if isinstance(body[0].value.value, str):
                    docs.add(id(body[0].value))
        stack.extend((c, chain) for c in reversed(list(ast.iter_child_nodes(node))))
    return SourceIndex(text, tree, tuple(nodes), tuple(chains), frozenset(docs))


def files(*roots: str) -> list[str]:
    """Every ``*.py`` under ``roots`` (repo-relative POSIX paths, sorted), no ``__pycache__``."""
    return sorted(
        p.relative_to(REPO).as_posix()
        for r in roots
        for p in (REPO / r).rglob("*.py")
        if "__pycache__" not in p.parts
    )


def shard(roots: tuple[str, ...], k: int, n: int = SHARDS) -> list[str]:
    """Shard ``k`` of ``n`` of :func:`files` (every n-th file from the k-th): the shards
    partition the files."""
    return files(*roots)[k::n]


@lru_cache(maxsize=16)
def source(rel: str) -> SourceIndex:
    """The index of one repo file (a small cache: the whole-tree scans go through
    :func:`findings`, which never holds more than one tree)."""
    return index((REPO / rel).read_text(encoding="utf-8"))


Detector = Callable[[SourceIndex], Any]
_DETECTORS: dict[str, tuple[Detector, tuple[str, ...]]] = {}
_FOUND: dict[str, dict[str, Any]] = {}


def register(name: str, fn: Detector, roots: tuple[str, ...]) -> None:
    """Register a detector over the files under ``roots`` (top-level directories)."""
    if name in _DETECTORS and _DETECTORS[name][0] is not fn:
        raise ValueError(f"detector {name!r} registered twice")
    _DETECTORS[name] = (fn, roots)


def _covers(roots: tuple[str, ...], rel: str) -> bool:
    return rel.split("/", 1)[0] in roots


def findings(rel: str, name: str) -> Any:
    """Detector ``name``'s result on repo file ``rel``. The first request for a file runs
    every registered detector covering it on one index (built once, then dropped)."""
    fn, roots = _DETECTORS[name]
    if not _covers(roots, rel):
        raise ValueError(f"{rel} is outside detector {name!r}'s roots {roots}")
    done = _FOUND.setdefault(rel, {})
    if name not in done:
        ix = index((REPO / rel).read_text(encoding="utf-8"))
        for other, (ofn, oroots) in _DETECTORS.items():
            if other not in done and _covers(oroots, rel):
                done[other] = ofn(ix)
    return done[name]
