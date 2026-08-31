#!/usr/bin/env python3
"""Who writes this shared state, and is that writer reachable for MY domain?

Five times a consumer has shipped in this repo against shared state whose only
writers were scoped to a different domain, and every time it was dead on arrival.
The most recent (PR #2014, 2026-08-30): the weather observation recorder read
``PaperMarketClient.quote_quality``, which is populated only by ``update_quote``
— whose three call sites are all crypto-scoped. Zero rows would ever have been
written. Eighteen tests passed, because every one of them injected the producer's
state directly.

Neither review nor tests catch this class:

* review reads the CONSUMER, and the consumer is correct;
* a test that injects the collaborator proves the function works GIVEN the
  collaborator, and says nothing about whether production can supply one.

So this asks the question mechanically. ``producer_census.toml`` declares, for
each piece of shared state, its producer and the domains that must be able to
reach it. This walks the producer's call sites, works out which domains each one
can serve, and fails when a declared domain is served by none of them.

THE SIGNATURE IT DETECTS: a domain-gated producer with a domain-agnostic
consumer. In this repo the gate is usually literal and greppable — an
``if "crypto" in domain_names`` guard, or an import from ``sibyl.domains.<x>``.

WHAT IT CANNOT SEE: a gate further up the call chain than a call site's own
function or its class's construction sites. A call site with no visible
restriction is therefore read as serving every domain, which is the honest
default (it genuinely can) and means this check UNDER-reports rather than crying
wolf. It is a tripwire for one recurring shape, not a proof of reachability.
"""

from __future__ import annotations

import argparse
import ast
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SRC = _REPO_ROOT / "src" / "sibyl"
_REGISTRY = Path(__file__).resolve().parent / "producer_census.toml"


#: The domain names a scope can be restricted to. Read from the tree so a new
#: domain plugin joins automatically rather than being silently unrecognised —
#: an unknown domain would read as "no evidence", i.e. serves everything, which
#: is the direction that makes this check vacuous.
def known_domains() -> set[str]:
    d = _SRC / "domains"
    if not d.is_dir():
        return set()
    return {p.name for p in d.iterdir() if p.is_dir() and not p.name.startswith("_")}


@dataclass(frozen=True)
class CensusEntry:
    """One piece of shared state and the domains that must be able to reach it."""

    name: str
    producer: str
    domains: set[str]
    consumers: list[str]
    note: str = ""
    #: ``module:callable`` that IS the routing decision for this state. Called
    #: with ``[domain]``; a truthy result is positive evidence the domain is
    #: wired. Without one, an entry can only ever be checked for domain-GATING.
    attested_by: str = ""


@dataclass
class CallSite:
    path: str
    line: int
    #: Domains this site is visibly restricted to. EMPTY means unrestricted —
    #: it can serve anything — not "serves nothing".
    domains: set[str] = field(default_factory=set)


@dataclass
class Verdict:
    entry: CensusEntry
    ok: bool
    sites: list[CallSite]
    uncovered: set[str]
    message: str


def _guard_domains(tree: ast.AST, line: int, domains: set[str]) -> set[str]:
    """Domains named in the tests of ``if`` blocks whose BODY contains ``line``.

    Control flow, not proximity: a domain named in a sibling branch, or anywhere
    else in the function, says nothing about this call. The first cut of this
    check unioned every enclosing scope and marked a call in a long function as
    serving every domain mentioned in it — a site that serves everything passes
    the census vacuously, so precision here is what keeps the check honest.
    """
    found: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.If):
            continue
        inside = any(
            getattr(s, "lineno", 0) <= line <= (getattr(s, "end_lineno", 0) or 0) for s in node.body
        )
        if not inside:
            continue
        for sub in ast.walk(node.test):
            if not isinstance(sub, ast.Constant) or sub.value not in domains:
                continue
            # POLARITY MATTERS. Crediting every mention as coverage means
            # `if "weather" not in domain_names:` reads as "serves weather" — the
            # census passing BECAUSE the domain is excluded. One line, no exotic
            # structure, and a false pass in the exact class this exists to catch.
            if _positively_selects(node.test, str(sub.value)):
                found.add(str(sub.value))
    return found


def _positively_selects(test: ast.AST, domain: str) -> bool:
    """True only for a test that plainly SELECTS ``domain``.

    Recognised: ``"d" in xs`` and ``x == "d"``. Everything else — ``not in``,
    ``!=``, a ``not`` wrapper — is UNVERIFIABLE and returns False, so the site
    contributes no coverage rather than false coverage.
    """
    for node in ast.walk(test):
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            if any(isinstance(c, ast.Constant) and c.value == domain for c in ast.walk(node)):
                return False
    for node in ast.walk(test):
        if not isinstance(node, ast.Compare):
            continue
        if not any(isinstance(c, ast.Constant) and c.value == domain for c in ast.walk(node)):
            continue
        if any(isinstance(op, (ast.NotIn, ast.NotEq)) for op in node.ops):
            return False
        if any(isinstance(op, (ast.In, ast.Eq)) for op in node.ops):
            return True
    return False


def _attested_domains(entry: "CensusEntry") -> set[str]:
    """Domains a declared registry symbol positively resolves for.

    The static walk can only ever say "this site is not domain-GATED". It cannot
    say "weather is served" once the gate is replaced by a data lookup — which is
    exactly what fixing the original defect does, and why the check went
    un-failable the moment it passed.

    So an entry may name a callable that IS the routing decision, e.g.
    ``sibyl.execution.quote_feed:quote_feed_prefixes``. The census imports it and
    calls it with each declared domain; a non-empty result is positive evidence
    that the domain is wired. That restores failability against the mutation the
    static walk misses — deleting a domain from the producer's own registry.
    """
    if not entry.attested_by:
        return set()
    module_name, _, attr = entry.attested_by.partition(":")
    try:
        import importlib

        fn = getattr(importlib.import_module(module_name), attr)
    except Exception:
        return set()
    served: set[str] = set()
    for domain in entry.domains:
        try:
            if fn([domain]):
                served.add(domain)
        except Exception:
            continue
    return served


def _innermost_function(tree: ast.AST, line: int) -> ast.AST | None:
    best = None
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.lineno <= line <= (node.end_lineno or 0):
                if best is None or node.lineno > best.lineno:
                    best = node
    return best


def _import_domains(scope: ast.AST | None, domains: set[str]) -> set[str]:
    """Domains whose packages this scope imports from.

    A function that pulls its data out of ``sibyl.domains.crypto`` is serving
    crypto, whatever its name suggests.
    """
    if scope is None:
        return set()
    found: set[str] = set()
    for node in ast.walk(scope):
        if isinstance(node, ast.ImportFrom) and node.module and ".domains." in node.module:
            part = node.module.split(".domains.", 1)[1].split(".")[0]
            if part in domains:
                found.add(part)
    return found


def _enclosing_class(tree: ast.AST, line: int) -> str | None:
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.lineno <= line <= (node.end_lineno or 0):
            return node.name
    return None


def _construction_domains(
    trees: dict[str, ast.AST], cls: str, domains: set[str]
) -> set[str] | None:
    """Domains guarding every site that constructs ``cls``, or None if any is open.

    The gate is often a scope away from the code it governs: a method body can be
    perfectly domain-agnostic while its class is only ever built inside an
    ``if "crypto" in domain_names``. One unguarded construction means the class
    can serve anything, so the honest answer there is None rather than the union
    of the guarded ones.
    """
    scoped: set[str] = set()
    seen = False
    for tree in trees.values():
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)):
                continue
            if node.func.id != cls:
                continue
            seen = True
            guards = _guard_domains(tree, node.lineno, domains)
            if not guards:
                return None
            scoped |= guards
    return scoped if seen else None


def call_site_domains(
    trees: dict[str, ast.AST], producer: str, domains: set[str] | None = None
) -> list[CallSite]:
    """Every call site of ``producer``, with the domains it can serve."""
    domains = known_domains() if domains is None else domains
    sites: list[CallSite] = []
    for path, tree in trees.items():
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = (
                func.attr
                if isinstance(func, ast.Attribute)
                else (func.id if isinstance(func, ast.Name) else None)
            )
            if name != producer:
                continue
            scope = _innermost_function(tree, node.lineno)
            found = _guard_domains(tree, node.lineno, domains) | _import_domains(scope, domains)
            if not found:
                cls = _enclosing_class(tree, node.lineno)
                if cls:
                    via_ctor = _construction_domains(trees, cls, domains)
                    if via_ctor:
                        found = via_ctor
            sites.append(CallSite(path=path, line=node.lineno, domains=found))
    return sites


def check_entry(entry: CensusEntry, trees: dict[str, ast.AST]) -> Verdict:
    domains = known_domains() or entry.domains
    sites = call_site_domains(trees, entry.producer, domains)

    if not sites:
        return Verdict(
            entry,
            False,
            sites,
            set(entry.domains),
            f"{entry.name}: no call sites for `{entry.producer}` — nothing writes this "
            f"state at all, so every consumer of it is dead. "
            f"Consumers: {', '.join(entry.consumers)}",
        )

    # NOT "an unrestricted site serves everything". That rule made this check
    # vacuous: after any refactor removing a literal domain guard, every site
    # reads as unscoped and the entry becomes UN-FAILABLE. It was verified
    # vacuous by mutation — dropping a domain from the producer's own registry
    # left the census green — and then explained away as a design property
    # rather than treated as the gate failing open.
    #
    # A site the analysis cannot scope is UNVERIFIABLE: it contributes no
    # coverage. Coverage must come from POSITIVE evidence — a guard that plainly
    # selects the domain, or an attestation the entry names.
    covered: set[str] = set(_attested_domains(entry))
    for s in sites:
        covered |= s.domains
    uncovered = set(entry.domains) - covered
    if not uncovered:
        return Verdict(entry, True, sites, set(), f"{entry.name}: OK")

    detail = "\n".join(f"      {s.path}:{s.line}  serves {sorted(s.domains)}" for s in sites)
    return Verdict(
        entry,
        False,
        sites,
        uncovered,
        f"{entry.name}: NO producer reaches {sorted(uncovered)}\n"
        f"    `{entry.producer}` is called from {len(sites)} place(s), every one of them "
        f"scoped to {sorted(covered)}:\n{detail}\n"
        f"    but these consumers need it: {', '.join(entry.consumers)}"
        + (f"\n    {entry.note}" if entry.note else ""),
    )


def load_registry(path: Path | None = None) -> list[CensusEntry]:
    raw = tomllib.loads((path or _REGISTRY).read_text())
    return [
        CensusEntry(
            name=e["name"],
            producer=e["producer"],
            domains=set(e["domains"]),
            consumers=list(e["consumers"]),
            note=e.get("note", ""),
            attested_by=e.get("attested_by", ""),
        )
        for e in raw.get("shared_state", [])
    ]


def load_source_trees(root: Path | None = None) -> dict[str, ast.AST]:
    """Parse every non-test source file once."""
    root = root or _SRC
    trees: dict[str, ast.AST] = {}
    for p in sorted(root.rglob("*.py")):
        try:
            trees[str(p.relative_to(_REPO_ROOT))] = ast.parse(p.read_text())
        except (SyntaxError, UnicodeDecodeError):
            continue
    return trees


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--check", action="store_true", help="exit non-zero on a gap")
    args = ap.parse_args(argv)

    entries = load_registry()
    trees = load_source_trees()
    verdicts = [check_entry(e, trees) for e in entries]
    failed = [v for v in verdicts if not v.ok]

    for v in verdicts:
        if v.ok:
            print(f"  ok   {v.entry.name} ({len(v.sites)} producer call site(s))")
    for v in failed:
        print(f"\n  FAIL {v.message}")

    if failed:
        print(
            f"\nproducer census: {len(failed)} of {len(verdicts)} declared producers "
            f"cannot reach a domain that consumes them.\n"
            "A consumer whose producer is unreachable for its domain is dead on "
            "arrival, and its tests will not say so — they inject the state the\n"
            "producer was supposed to write. Wire the producer, or correct the\n"
            "declared domains in scripts/producer_census.toml."
        )
        return 1 if args.check else 0
    print(
        f"\n✓ producer census: {len(verdicts)} declared producer(s) reach "
        "every domain that consumes them."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
