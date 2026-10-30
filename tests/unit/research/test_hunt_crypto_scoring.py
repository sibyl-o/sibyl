"""Every site that scores a spec routes its fills through ``hunt.rule_fills`` (tau ruling
2026-10-28, B1): a crypto spec is scored as ONE exposure unit per event (``hunt_crypto``'s
``exposure_rule``: ``pick_one`` per decision, at most one trade per event) at freeze's TRAIN
checks, controls (a)/(b), VALIDATE, FORWARD and the forward readiness census, never as one
fill per matching rung.

* A static (AST) pin: the ONLY reference to the name ``run_rule`` in ``src/`` and
  ``scripts/`` (a call, a bare name, an attribute, an import alias, a ``getattr`` literal, a
  ``functools.partial``) is the call inside ``hunt.rule_fills``; under ``tests/`` only the
  listed files exercise the bare harness; and each scoring site calls ``rule_fills``. So
  ``hunt.EXPOSURE_SCORING_DOMAINS`` can only be true while the wiring is real. It is the
  capability flag the crypto FORWARD source (#2740, open) will read; on main
  ``scripts/hunt/look_reader.py`` reads weather only and reads neither the flag nor
  ``hunt_crypto``.
* ``domain`` is a REQUIRED keyword of ``judge``, ``controls_ab`` and ``rule_fills`` (no
  default: an omitted domain was silently scored per rung).
* A behavioural pin per site: one crypto event, three in-population rungs quoted at every
  decision, a rule that buys every rung it is shown: exactly ONE fill at each site.
"""

from __future__ import annotations

import ast
import inspect
import json
from pathlib import Path
from typing import Any

import pytest

from sibyl.research import hunt, hunt_crypto
from unit.research import _source_scan as ss
from unit.research.test_hunt import _Db
from unit.research.test_hunt import _spec as _hunt_spec
from unit.research.test_hunt_crypto import DT, EV1, POP, _view

REPO = Path(__file__).resolve().parents[3]
HUNT = REPO / "src/sibyl/research/hunt.py"
#: The functions that score a spec, each of which must call ``rule_fills`` (B1).
SCORING_SITES = ("judge", "_train_fills", "_judge_once", "forward_readiness")
DAY = "2026-10-25"  # the fixture event's ET day (KXBTC-26OCT2512 closes 16:00Z)
TRUTH = {f"{EV1}-{s}": ("YES" if s == "B80550" else "NO") for s in POP}


def _calls(tree: ast.AST, name: str) -> list[tuple[ast.Call, list[str]]]:
    """Every call of ``name`` (a bare name or an attribute) with its enclosing def chain."""
    out: list[tuple[ast.Call, list[str]]] = []

    def walk(node: ast.AST, chain: list[str]) -> None:
        for child in ast.iter_child_nodes(node):
            here = chain
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                here = [*chain, child.name]
            if isinstance(child, ast.Call):
                f = child.func
                called = f.id if isinstance(f, ast.Name) else f.attr if isinstance(
                    f, ast.Attribute) else None  # fmt: skip
                if called == name:
                    out.append((child, here))
            walk(child, here)

    walk(tree, [])
    return out


#: The one reference to ``run_rule`` the scoring code may hold: the call in ``rule_fills``.
ALLOWED_RUN_RULE = [("src/sibyl/research/hunt.py", "call", ("rule_fills",))]
#: Test files that exercise the bare harness (``hunt.run_rule``) directly, by name. Any
#: other file under ``tests/`` that references ``run_rule`` fails the pin.
RUN_RULE_TEST_FILES = frozenset({
    "tests/unit/research/test_hunt.py",
    "tests/unit/research/test_hunt_crypto.py",
    "tests/unit/research/test_hunt_crypto_scoring.py",
    "tests/unit/research/test_hunt_fill_modes.py",
    "tests/unit/research/test_hunt_weather.py",
    "tests/unit/scripts/test_hunt_run_spec.py",
})  # fmt: skip


def _names_run_rule(node: ast.AST) -> bool:
    return (isinstance(node, ast.Name) and node.id == "run_rule") or (
        isinstance(node, ast.Attribute) and node.attr == "run_rule"
    )


def run_rule_references(source: str) -> list[tuple[int, str, tuple[str, ...]]]:
    """:func:`run_rule_index_references` of a source string."""
    return run_rule_index_references(ss.index(source))


def run_rule_index_references(ix: ss.SourceIndex) -> list[tuple[int, str, tuple[str, ...]]]:
    """Every reference to the NAME ``run_rule`` in ``source`` as (line, form, enclosing def
    chain). Forms: ``call`` (``run_rule(...)`` / ``x.run_rule(...)``), ``partial``
    (``partial`` / ``functools.partial`` whose first argument is it), ``name`` (any other
    bare name: an alias, a store, an argument), ``attribute`` (any other ``x.run_rule``),
    ``import`` (an import alias naming it, as the name or the ``as`` name) and ``string``
    (the literal ``"run_rule"``: ``getattr(hunt, "run_rule")``, ``vars(hunt)["run_rule"]``).
    A ``def run_rule`` is not a reference (``hunt_crypto.run_rule`` is a view runner)."""
    out: list[tuple[int, str, tuple[str, ...]]] = []
    seen: set[int] = set()
    # ix.nodes is the pre-order of a recursive ast.iter_child_nodes walk (a Call before its
    # func and arguments, so ``seen`` is filled before they are judged); the root is a Module
    for child, here in zip(ix.nodes, ix.chains, strict=True):
        if isinstance(child, ast.Call):
            f = child.func
            if _names_run_rule(f):
                out.append((child.lineno, "call", here))
                seen.add(id(f))
            partial = (isinstance(f, ast.Name) and f.id == "partial") or (
                isinstance(f, ast.Attribute) and f.attr == "partial")  # fmt: skip
            if partial and child.args and _names_run_rule(child.args[0]):
                out.append((child.lineno, "partial", here))
                seen.add(id(child.args[0]))
        if isinstance(child, ast.Name) and child.id == "run_rule" and id(child) not in seen:
            out.append((child.lineno, "name", here))
        if (isinstance(child, ast.Attribute) and child.attr == "run_rule"
                and id(child) not in seen):  # fmt: skip
            out.append((child.lineno, "attribute", here))
        if isinstance(child, ast.alias) and (
            child.name.rsplit(".", 1)[-1] == "run_rule" or child.asname == "run_rule"
        ):
            out.append((child.lineno, "import", here))
        if isinstance(child, ast.Constant) and child.value == "run_rule":
            out.append((child.lineno, "string", here))
    return out


_CODE = ("src", "scripts")
_TESTS = ("tests",)
ss.register("run_rule", run_rule_index_references, _CODE + _TESTS)


@pytest.mark.parametrize("k", range(ss.SHARDS))
def test_the_only_run_rule_reference_in_src_and_scripts_is_rule_fills_call(k: int) -> None:
    """Widened (#2742 follow-up): not only calls, but ANY reference to the name
    (an alias, an import ``as``, ``getattr`` by a literal, ``functools.partial``). Sharded:
    each shard's sites are the allowlist's entries in that shard."""
    rels = ss.shard(_CODE, k)
    sites = [(rel, form, chain)
             for rel in rels
             for _, form, chain in ss.findings(rel, "run_rule")]  # fmt: skip
    assert sites == [a for a in ALLOWED_RUN_RULE if a[0] in rels], sites


def test_the_allowlisted_run_rule_site_is_found_by_the_scan() -> None:
    """Must-survive control: the scan's own path finds rule_fills' call, and the allowlist
    names a real file (the sharded equality above then covers every file)."""
    assert ALLOWED_RUN_RULE == [
        ("src/sibyl/research/hunt.py", form, chain)
        for _, form, chain in ss.findings("src/sibyl/research/hunt.py", "run_rule")
    ]


@pytest.mark.parametrize("k", range(ss.SHARDS))
def test_only_the_listed_test_files_reference_run_rule(k: int) -> None:
    rels = ss.shard(_TESTS, k)
    files = {rel for rel in rels if ss.findings(rel, "run_rule")}
    assert files == RUN_RULE_TEST_FILES & set(rels)


def test_every_listed_run_rule_test_file_exists() -> None:
    """With the sharded equality above, the listed files are exactly the referencing ones."""
    assert RUN_RULE_TEST_FILES <= set(ss.files(*_TESTS))


EVASIONS = {
    "call": "from sibyl.research import hunt\nhunt.run_rule(r, b)\n",
    "partial": "import functools\nfrom sibyl.research import hunt\n"
               "f = functools.partial(hunt.run_rule, quote_max_age_s=1)\n",
    "name": "from sibyl.research import hunt\nscore = [run_rule][0]\n",
    "attribute": "from sibyl.research import hunt\nscore = hunt.run_rule\nscore(r, b)\n",
    "import": "from sibyl.research.hunt import run_rule as score\nscore(r, b)\n",
    "string": "from sibyl.research import hunt\nscore = getattr(hunt, 'run_rule')\n",
}  # fmt: skip


@pytest.mark.parametrize("form", sorted(EVASIONS))
def test_the_pin_flags_each_evasion_form(form: str) -> None:
    forms = [f for _, f, _ in run_rule_references(EVASIONS[form])]
    assert form in forms, forms


def test_the_pin_flags_a_bare_partial_and_a_dict_lookup() -> None:
    src = ("from functools import partial\nfrom sibyl.research.hunt import run_rule\n"
           "f = partial(run_rule)\ng = vars(hunt)['run_rule']\n")  # fmt: skip
    assert [f for _, f, _ in run_rule_references(src)] == ["import", "partial", "string"]


def test_the_pin_allows_the_def_and_scopes_the_rule_fills_call() -> None:
    """Must-survive controls: a ``def run_rule`` and prose naming it are not references,
    and the call is reported with its enclosing def (the allowlist keys on it)."""
    src = ('def run_rule(x):\n    """Calls run_rule() in prose only."""\n\n'
           "def rule_fills():\n    return run_rule(1)\n")  # fmt: skip
    assert run_rule_references(src) == [(5, "call", ("rule_fills",))]


@pytest.mark.parametrize("site", SCORING_SITES)
def test_every_scoring_site_calls_rule_fills(site: str) -> None:
    tree = ast.parse(HUNT.read_text(encoding="utf-8"))
    chains = [chain for _, chain in _calls(tree, "rule_fills")]
    assert any(chain and chain[0] == site for chain in chains), (site, chains)


@pytest.mark.parametrize("fn", ["judge", "controls_ab", "rule_fills"])
def test_domain_is_a_required_keyword(fn: str) -> None:
    """#2742 follow-up (tau): no default, so an omitted domain is a TypeError, never a
    silent per-rung score."""
    p = inspect.signature(getattr(hunt, fn)).parameters["domain"]
    assert (p.kind, p.default) == (inspect.Parameter.KEYWORD_ONLY, inspect.Parameter.empty)
    book, kw = _book(), {"quote_max_age_s": 120, "pick_one": "nearest_mid"}
    calls = {
        "judge": lambda: hunt.judge(buy_every_rung, book, TRUTH, test="bootstrap_t",
                                    alpha=0.05, b=200, lb_gt_c=0.0, **kw),
        "controls_ab": lambda: hunt.controls_ab(book, TRUTH, test="bootstrap_t", b=200, **kw),
        "rule_fills": lambda: hunt.rule_fills(buy_every_rung, book, census={}, **kw),
    }  # fmt: skip
    with pytest.raises(TypeError, match="domain"):
        calls[fn]()


@pytest.mark.parametrize("fn", ["judge", "controls_ab", "rule_fills"])
@pytest.mark.parametrize("domain", [None, "", "Crypto", "polymarket"])
def test_a_domain_outside_hunt_domains_refuses(fn: str, domain) -> None:
    """Review of #2743 (tau): an EXPLICIT domain=None (or any non-hunt domain) refuses,
    never a silent per-rung score."""
    book, kw = _book(), {"quote_max_age_s": 120, "pick_one": "nearest_mid", "domain": domain}
    calls = {
        "judge": lambda: hunt.judge(buy_every_rung, book, TRUTH, test="bootstrap_t",
                                    alpha=0.05, b=200, lb_gt_c=0.0, **kw),
        "controls_ab": lambda: hunt.controls_ab(book, TRUTH, test="bootstrap_t", b=200, **kw),
        "rule_fills": lambda: hunt.rule_fills(buy_every_rung, book, census={}, **kw),
    }  # fmt: skip
    with pytest.raises(hunt.SpecRefused, match="not a hunt domain"):
        calls[fn]()


def test_every_hunt_domain_passes_the_domain_gate() -> None:
    """The other side of the bound: no listed domain is refused by the gate itself."""
    for d in sorted(hunt.HUNT_DOMAINS):
        try:
            hunt.rule_fills(buy_every_rung, _book(), census={}, quote_max_age_s=120, domain=d,
                            pick_one="nearest_mid")  # fmt: skip
        except hunt.SpecRefused as exc:
            assert "not a hunt domain" not in str(exc), d


def test_the_exposure_flag_is_every_pick_one_domain() -> None:
    assert frozenset({"crypto"}) == hunt.EXPOSURE_SCORING_DOMAINS
    # a domain that must declare pick_one is a domain scored one exposure unit per event
    assert hunt.EXPOSURE_SCORING_DOMAINS == hunt.PICK_ONE_DOMAINS


# ── one crypto event, three rungs: ONE fill at every site ───────────────────────


def buy_every_rung(rows):
    """Buys YES on every rung it is shown (a crypto look scored per rung fills each)."""
    return [(r.ticker, "YES", 1) for r in rows]


def _spec(**over: Any) -> dict[str, Any]:
    trade = {"size": 1, "fill_mode": "size_unverified", "pick_one": "nearest_mid"}
    return _hunt_spec(domain="crypto", decision_time=dict(DT), trade_rule=trade, **over)


@pytest.fixture()
def fills_seen(monkeypatch: pytest.MonkeyPatch) -> list[list[hunt.Fill]]:
    """Every list of fills ``hunt.rule_fills`` returns, in call order."""
    seen: list[list[hunt.Fill]] = []
    real = hunt.rule_fills

    def spy(*a: Any, **k: Any) -> list[hunt.Fill]:
        fills = real(*a, **k)
        seen.append(list(fills))
        return fills

    monkeypatch.setattr(hunt, "rule_fills", spy)
    return seen


def _book() -> hunt.Book:
    book = _view().book
    # the fixture this pin needs: every decision shows all three rungs, each fillable
    assert book.decisions and all(len(d.tickers) == 3 for d in book.decisions)
    return book


def _one_event(fills: list[hunt.Fill]) -> None:
    assert len(fills) == 1, fills
    assert fills[0].ticker.rsplit("-", 1)[0] == EV1


def test_the_rung_scored_rule_fills_every_rung_without_the_adapter() -> None:
    """The control: the same rule through the bare harness fills every rung of every
    decision, so the ONE fill below is the adapter's doing."""
    book = _book()
    raw = hunt.run_rule(buy_every_rung, book, quote_max_age_s=120, census={},
                        size_unverified=True, fill_at_trigger=True)  # fmt: skip
    assert len(raw) == 3 * len(book.decisions)


def test_a_weather_spec_through_rule_fills_is_the_bare_harness() -> None:
    """Must-survive control: no exposure branch outside EXPOSURE_SCORING_DOMAINS."""
    book = _book()
    kw = {"quote_max_age_s": 120, "size_unverified": True, "fill_at_trigger": True}
    assert hunt.rule_fills(buy_every_rung, book, census={}, domain="weather", **kw) == (
        hunt.run_rule(buy_every_rung, book, census={}, **kw)
    )


def test_train_fills_score_one_exposure_unit(fills_seen) -> None:
    fills = hunt._train_fills(_spec(), buy_every_rung, _book())
    _one_event(fills)
    assert fills_seen == [fills]


def test_the_train_estimate_counts_one_fill(fills_seen) -> None:
    book = _book()
    r = hunt.train_estimate(_spec(), buy_every_rung, book, TRUTH)
    (fills,) = fills_seen
    _one_event(fills)
    (f,) = fills
    assert r == hunt.trade_pnl_cents(f, TRUTH[f.ticker]) / f.size


def test_controls_a_and_b_score_one_exposure_unit(fills_seen) -> None:
    a, b = hunt.controls_ab(_book(), TRUTH, quote_max_age_s=120, test="bootstrap_t", b=200,
                            size_unverified=True, fill_at_trigger=True, domain="crypto",
                            pick_one="nearest_mid")  # fmt: skip
    assert a.detail.startswith("0 trades")
    assert b.detail.startswith("1 trades over 1 clusters"), b.detail
    assert [len(f) for f in fills_seen] == [0, 1]


def _receipt(spec: dict[str, Any], card: dict[str, Any], rule: Any, kind: str):
    return hunt.FreezeReceipt(kind, hunt.spec_digest(spec, card, rule),
                              hunt.spec_fingerprint(spec, card, rule, kind), 1, 0.05, 1, [],
                              [])  # fmt: skip


#: What a real crypto charge records of its cluster map (``hunt._cluster_detail``: only a
#: certified map is charged, and it records the inflation the look judges at). 1.0 keeps
#: these tests on exactly the uninflated bound.
CHARGED_PARTITION = {"name": "crypto_block", "file": "crypto_blocks.json", "sha256": "0" * 64,
                     "kappa": 1.0, "de_ub": 1.0, "variance_inflation": 1.0}  # fmt: skip


def _crypto_db(stage: str, fp: str, detail: dict[str, Any], bar: dict[str, Any]) -> _Db:
    db = _Db(season=None, window=None)
    detail = {"alpha": 0.05, "n": 1, "cluster_partition": CHARGED_PARTITION, **detail}
    db.add(domain="crypto", stage=stage, outcome="INSUFFICIENT",
           reason_code="BUDGET_CHARGED_PRE_READ", subject_fingerprint=fp,
           reason_detail=json.dumps(detail), bar=json.dumps(bar))  # fmt: skip
    return db


CARD = {"window_id": "c-1", "season_id": "c", "holdout": {"start": DAY, "end": DAY},
        "numbers": []}  # fmt: skip


def test_validate_scores_one_exposure_unit(fills_seen, monkeypatch: pytest.MonkeyPatch) -> None:
    spec, rule = _spec(), buy_every_rung
    r = _receipt(spec, CARD, rule, "validate")
    db = _crypto_db(hunt.STAGE_CHARGE, r.fingerprint, {"window": "c-1"},
                    {"window": {"start": DAY, "end": DAY}})  # fmt: skip
    # crypto takes its holdout only as a minted hunt_crypto.holdout_reader (#2758 B1): its
    # load_holdout is stubbed to mint this test's view (the test names the private mint) as
    # load_holdout does since fold 2 (tau m4): stamped during the call, its read record
    # naming the reader's window and charge
    view = hunt_crypto.CryptoView(_book(), dict(TRUTH))

    def minted(*_a: Any, **_k: Any) -> hunt_crypto.HoldoutLoad:
        hunt_crypto._LOAD_STAMP[0] += 1
        read = {"window_id": "c-1", "charge_verdict_id": r.charge_verdict_id}
        out = hunt_crypto.HoldoutLoad(view, read, hunt_crypto._MINT, hunt_crypto._LOAD_STAMP[0])
        hunt_crypto._MINTED.add(out)
        return out

    monkeypatch.setattr(hunt_crypto, "load_holdout", minted)
    reader = hunt_crypto.holdout_reader("c-1", r.charge_verdict_id, db, k_bands=1,
                                        cadence_s=300, spec=spec)  # fmt: skip
    hunt.validate(spec, CARD, rule, r, holdout=reader, db=db)
    (fills,) = fills_seen
    _one_event(fills)
    (row,) = [x for x in db.rows if x["stage"] == hunt.STAGE_VALIDATE]
    assert row["domain"] == "crypto"


def _forward_db(fp: str) -> _Db:
    return _crypto_db(hunt.STAGE_FWD_CHARGE, fp,
                      {"registered_at": "2026-10-25T14:00:00+00:00", "clock_end": "2026-10-31"},
                      {"span": {"start": DAY, "end": "2026-10-31"}})  # fmt: skip


def test_forward_scores_one_exposure_unit(fills_seen) -> None:
    spec, rule = _spec(), buy_every_rung
    r = _receipt(spec, CARD, rule, "forward")
    db = _forward_db(r.fingerprint)
    hunt.forward_look(spec, CARD, rule, r, book=_book(), read_outcomes=lambda: TRUTH, db=db)
    (fills,) = fills_seen
    _one_event(fills)
    (row,) = [x for x in db.rows if x["stage"] == hunt.STAGE_FORWARD]
    detail = json.loads(row["reason_detail"])
    assert detail["pnl_computed"] is True and detail["n_trades"] == 1


def test_forward_readiness_scores_one_exposure_unit(fills_seen) -> None:
    spec, rule = _spec(), buy_every_rung
    r = _receipt(spec, CARD, rule, "forward")
    out = hunt.forward_readiness(spec, CARD, rule, r, book=_book(),
                                 settled=frozenset(TRUTH), db=_forward_db(r.fingerprint))  # fmt: skip
    (fills,) = fills_seen
    _one_event(fills)
    assert (out["clusters_filled"], out["clusters_settled"]) == (1, 1)


def test_the_crypto_view_runner_is_the_same_scoring() -> None:
    """``hunt_crypto.run_rule`` is ``rule_fills`` at the spec's terms: one path, one answer."""
    v = _view()
    spec = _spec()
    assert hunt_crypto.run_rule(spec, buy_every_rung, v, census={}) == hunt._train_fills(
        spec, buy_every_rung, v.book
    )


def test_a_crypto_spec_without_pick_one_refuses_at_scoring() -> None:
    with pytest.raises(hunt.SpecRefused, match="pick_one"):
        hunt.rule_fills(buy_every_rung, _book(), census={}, quote_max_age_s=120,
                        size_unverified=True, fill_at_trigger=True, domain="crypto")  # fmt: skip


def test_a_decision_id_without_its_event_refuses() -> None:
    """The exposure unit is read off the decision (``<event>@<instant>``, the view's id): a
    book whose decision ids do not name their event cannot be scored per event."""
    book = _book()
    bad = hunt.Book([hunt.Decision("no-at-sign", d.decision_ts, d.cluster, d.tickers,
                                   d.features, d.features_as_of)
                     for d in book.decisions[:1]], book.snapshots)  # fmt: skip
    with pytest.raises(hunt.SpecRefused, match="PARTITION_EXPOSURE"):
        hunt.rule_fills(buy_every_rung, bad, census={}, quote_max_age_s=120, domain="crypto",
                        pick_one="nearest_mid", size_unverified=True, fill_at_trigger=True)  # fmt: skip


def test_a_pick_one_domain_missing_from_the_flag_refuses_never_scores_per_rung(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fail closed: a domain that needs one exposure unit per event but is not in
    EXPOSURE_SCORING_DOMAINS refuses at scoring; it is never scored per rung."""
    monkeypatch.setattr(hunt, "EXPOSURE_SCORING_DOMAINS", frozenset())
    with pytest.raises(hunt.SpecRefused, match="needs one exposure unit per event"):
        hunt._train_fills(_spec(), buy_every_rung, _book())
