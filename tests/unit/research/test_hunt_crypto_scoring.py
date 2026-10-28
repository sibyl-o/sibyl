"""Every site that scores a spec routes its fills through ``hunt.rule_fills`` (tau ruling
2026-10-28, B1): a crypto spec is scored as ONE exposure unit per event (``hunt_crypto``'s
``exposure_rule``: ``pick_one`` per decision, at most one trade per event) at freeze's TRAIN
checks, controls (a)/(b), VALIDATE, FORWARD and the forward readiness census, never as one
fill per matching rung.

* A static (AST) pin: the ONLY call of ``run_rule`` in ``src/`` and ``scripts/`` is inside
  ``hunt.rule_fills``, and each scoring site calls ``rule_fills``. So
  ``hunt.EXPOSURE_SCORING_DOMAINS`` (which ``look_reader`` reads before it will run a crypto
  look) can only be true while the wiring is real.
* A behavioural pin per site: one crypto event, three in-population rungs quoted at every
  decision, a rule that buys every rung it is shown: exactly ONE fill at each site.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any

import pytest

from sibyl.research import hunt, hunt_crypto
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


def _py_files() -> list[Path]:
    return sorted([*(REPO / "src").rglob("*.py"), *(REPO / "scripts").rglob("*.py")])


def test_the_only_run_rule_call_in_src_and_scripts_is_inside_rule_fills() -> None:
    sites = []
    for path in _py_files():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for call, chain in _calls(tree, "run_rule"):
            sites.append((str(path.relative_to(REPO)), call.lineno, tuple(chain)))
    assert [(p, c) for p, _, c in sites] == [("src/sibyl/research/hunt.py", ("rule_fills",))], sites


@pytest.mark.parametrize("site", SCORING_SITES)
def test_every_scoring_site_calls_rule_fills(site: str) -> None:
    tree = ast.parse(HUNT.read_text(encoding="utf-8"))
    chains = [chain for _, chain in _calls(tree, "rule_fills")]
    assert any(chain and chain[0] == site for chain in chains), (site, chains)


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


def test_validate_scores_one_exposure_unit(fills_seen) -> None:
    spec, rule = _spec(), buy_every_rung
    r = _receipt(spec, CARD, rule, "validate")
    db = _crypto_db(hunt.STAGE_CHARGE, r.fingerprint, {"window": "c-1"},
                    {"window": {"start": DAY, "end": DAY}})  # fmt: skip
    hunt.validate(spec, CARD, rule, r, holdout=_book(), read_holdout_outcomes=lambda: TRUTH,
                  db=db)  # fmt: skip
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
