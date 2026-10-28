"""The calibration cache key is docstring-blind (#2713, tau 2026-10-27).

Every code digest a cache key carries (``statistic_code_digest``, ``design_code_digest``,
``count_code_digest`` and ``payoff_digest``'s fee and P&L sources) hashed
``inspect.getsource`` text, so a doc or comment edit to any of the 43 functions they read
voided every warm cache: the next freeze sized n cold, single-process, for days (the dev
canary's 10-25 certify was a 15 h warm). Each now hashes the same docstring-blind AST text
as the rule identity (#2715): a doc or comment edit leaves the digest, a code edit moves it.

Each case edits ONE function's real source and hands it to the digest through
``inspect.getsource``, which is what the digest reads.
"""

from __future__ import annotations

import ast
import inspect
import textwrap
from collections.abc import Callable
from typing import Any

import pytest

from sibyl.learning import alpha_event_ledger as ael
from sibyl.research import hunt
from sibyl.research import weather_paired_gate as _wpg


def _payoff() -> str:
    return hunt.payoff_digest((55, 85), 1, 3)


#: digest -> (the digest, the functions it hashes). Written out: a function added to a
#: digest without a case here is caught by test_every_hashed_function_has_a_case.
DIGESTS: dict[str, tuple[Callable[[], str], list[tuple[Any, str]]]] = {
    "statistic": (hunt.statistic_code_digest, [
        (_wpg, "own_bootstrap_t_lb"), (_wpg, "_studentized"), (_wpg, "_quantile"),
        (hunt, "bootstrap_t_lb"), (hunt, "ratio_bootstrap_t_lb"),
        (hunt, "clopper_pearson_upper"), (hunt, "exact_failure_bound"), (hunt, "live_bound"), (hunt, "inflated_live_bound"),
        (hunt, "simulate_cluster_gains"), (hunt, "breakeven_p"), (hunt, "size_check"),
        (hunt, "power_check"), (hunt, "_simulated_rate"), (hunt, "size_limit"),
        (hunt, "size_reps"),
    ]),
    "design": (hunt.design_code_digest, [
        (hunt, n) for n in ("cluster_sizes_ok", "as_cluster_sizes", "cluster_sizes_digest",
                            "simulate_sized_cluster_gains", "_sized_rate", "sized_size_check",
                            "sized_power_check", "sized_size_method", "sized_count_k")
    ]),
    "count": (hunt.count_code_digest, [
        (hunt, n) for n in ("count_k", "size_method", "near_tie_k", "count_sums",
                            "count_bound_lb", "is_near_tie", "se_near_tol", "counts_rejects",
                            "_count_rep", "_count_chunk", "_count_rate",
                            "multinomial_size_check", "sized_count_k", "sized_size_method",
                            "count_ratio_lb", "_sized_count_rep",
                            "sized_multinomial_size_check")
    ]),
    "payoff": (_payoff, [(ael, "kalshi_fee_cents"), (hunt, "trade_pnl_cents")]),
}  # fmt: skip
CASES = [(d, mod, name) for d, (_, fns) in DIGESTS.items() for mod, name in fns]
REAL_GETSOURCE = inspect.getsource


def _fn_node(source: str) -> ast.FunctionDef:
    node = ast.parse(textwrap.dedent(source)).body[0]
    assert isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
    return node  # type: ignore[return-value]


def _comment(source: str) -> str:
    """A full-line comment before the body's first statement, and a trailing one."""
    lines = source.splitlines(keepends=True)
    i = _fn_node(source).body[0].lineno - 1
    lines.insert(i, "# a comment edit: the digest must not see it\n")
    return "".join(lines).rstrip("\n") + "  # and a trailing one\n"


def _docstring(source: str) -> str:
    """The docstring's text edited, or a docstring added where the function has none."""
    lines = source.splitlines(keepends=True)
    first = _fn_node(source).body[0]
    i = first.lineno - 1
    if (isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant)
            and isinstance(first.value.value, str)):  # fmt: skip
        line = lines[i]
        q = min(j for j in (line.find('"""'), line.find("'''")) if j >= 0)
        lines[i] = line[: q + 3] + "EDITED. " + line[q + 3 :]
    else:
        lines.insert(i, " " * first.col_offset + '"""An added docstring."""\n')
    return "".join(lines)


def _code(source: str) -> str:
    """The same function with one more statement: code, not documentation."""
    tree = ast.parse(textwrap.dedent(source))
    fn = tree.body[0]
    assert isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef)
    fn.body.insert(len(fn.body) - 1, ast.Expr(ast.Constant(0)))
    return ast.unparse(ast.fix_missing_locations(tree)) + "\n"


def _digest_with(monkeypatch: pytest.MonkeyPatch, digest: str, fn: Any, source: str) -> str:
    def getsource(obj: Any) -> str:
        return source if obj is fn else REAL_GETSOURCE(obj)

    monkeypatch.setattr(inspect, "getsource", getsource)
    try:
        return DIGESTS[digest][0]()
    finally:
        monkeypatch.setattr(inspect, "getsource", REAL_GETSOURCE)


@pytest.mark.parametrize("edit", [_comment, _docstring], ids=["comment", "docstring"])
@pytest.mark.parametrize(("digest", "mod", "name"), CASES,
                         ids=[f"{d}:{n}" for d, _, n in CASES])  # fmt: skip
def test_a_doc_or_comment_edit_leaves_the_digest(
    monkeypatch: pytest.MonkeyPatch, digest: str, mod: Any, name: str, edit: Any
) -> None:
    fn = getattr(mod, name)
    base = DIGESTS[digest][0]()
    source = REAL_GETSOURCE(fn)
    edited = edit(source)
    assert edited != source
    assert _digest_with(monkeypatch, digest, fn, edited) == base


@pytest.mark.parametrize(("digest", "mod", "name"), CASES,
                         ids=[f"{d}:{n}" for d, _, n in CASES])  # fmt: skip
def test_a_code_edit_moves_the_digest(
    monkeypatch: pytest.MonkeyPatch, digest: str, mod: Any, name: str
) -> None:
    fn = getattr(mod, name)
    base = DIGESTS[digest][0]()
    assert _digest_with(monkeypatch, digest, fn, _code(REAL_GETSOURCE(fn))) != base


@pytest.mark.parametrize("digest", sorted(DIGESTS))
def test_every_hashed_function_has_a_case(monkeypatch: pytest.MonkeyPatch, digest: str) -> None:
    """The digest reads exactly the functions listed above, no more and no fewer."""
    seen: list[Any] = []

    def getsource(obj: Any) -> str:
        seen.append(obj)
        return REAL_GETSOURCE(obj)

    monkeypatch.setattr(inspect, "getsource", getsource)
    DIGESTS[digest][0]()
    monkeypatch.setattr(inspect, "getsource", REAL_GETSOURCE)
    assert [getattr(m, n) for m, n in DIGESTS[digest][1]] == seen


#: The four digests, re-pinned ONCE when they became docstring-blind (#2713, 2026-10-27):
#: the raw-source values (statistic 8a3ba5aa…, design 80298ed0…, count 0be9c7dc…, payoff
#: 9d112f12… for (55, 85)/1/3) were retired with the warm caches they keyed, none of which
#: was needed. From here a value moves only with CODE: update it in the PR that changes it.
#: ``ast.dump`` is stable within a Python minor; gmk and the Mac are both 3.13.
#: Moved with CODE in #2744 (2026-10-28, tau's review): the (c)/(d) simulations run the
#: crypto inflated live test (``inflated_live_bound``, now hashed), so statistic 36a47565… ->
#: 0f813101… and design 2b219a7a… -> 86948a40…; count and payoff are unchanged (an inflated
#: key runs the index path). Every key's text carries the statistic digest, so EVERY cached
#: entry misses once, index AND count path: each certified weather spec re-certifies once,
#: with byte-identical results (tau's probe: ran=5, cached=0). No verdict moves (at I = 1
#: every check is exactly the uninflated test, test_hunt_kappa_consumption), and nothing
#: keeps the old entries warm (as #2720 retired caches; 0 hunt charges on gmk, 19:42Z).
PINNED = {
    "statistic": "0f81310106f2877aa4bccbd5bc976d28d4622a1599ad0ef9359bfdece18c6ec1",
    "design": "86948a408adeb174bc8b6d455f9fed73f18491de44bac4e4fdbf0c5533aab1d0",
    "count": "cd75abdfccc35cb298706020d6c19734625115bbe27d51be45a388b5e68c9fc3",
    "payoff": "55b5fd95414c17b0f779e022b20136ba9145c85ff33ac8267b4a3f8365b4d94a",
}


@pytest.mark.parametrize("digest", sorted(PINNED))
def test_the_digests_are_pinned(digest: str) -> None:
    assert DIGESTS[digest][0]() == PINNED[digest]
