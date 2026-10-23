"""The generator prompt states every constraint the validator enforces on what it writes.

Weather attempt 3 (cycle 1b) lost both specs to ``CALIBRATION:calibration.trades_per_cluster
1.9 is not an int >= 1`` (and 3.35): the prompt listed ``"rho", "trades_per_cluster"`` with
no type, the third time in a row the prompt fell behind the validator. This file closes the
class, not the instance:

1. the prompt carries ONE complete worked example, extracted here from the committed prompt
   and driven through the FULL generator-stage validator (``hunt_spec`` V1-V9), the cycle's
   n floor (``hunt_cycle.power_floor_check``), the catalog binding
   (``hunt_rules.rule_for``) and a real TRAIN sandbox (kill query + population gate);
2. a table-driven sweep: every type/range check V5-V7 run on a generator-written field, and
   every ``hunt.*_ok`` predicate over one, is a row (field, the check with file:line, the
   phrase the addendum must contain, a mutation of the example the check refuses);
3. attempt 3's own two specs, verbatim but for ``trades_per_cluster`` rounded, pass the
   same validator over a fake index holding exactly the ids they cite.
"""

from __future__ import annotations

import copy
import json
import math
import re
from collections.abc import Callable, Iterable, Mapping
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from sibyl.research import hunt, hunt_rules
from sibyl.research import hunt_cycle as hc
from sibyl.research import hunt_spec as hs
from sibyl.research.hunt_sandbox import TrainSandbox

from .test_hunt_cycle import build_packet

FIXTURE = Path(__file__).parent / "fixtures" / "hunt_weather_w43_attempt3" / "specs.json"
#: The ids the worked example cites (the cycle fixture packet's cards hold them too).
EXAMPLE_IDS = frozenset({"P001", "P002", "T001"})
#: The worked example claims data seen up to this day (the cycle fixture packet's train_end).
EXAMPLE_AS_OF = date(2026, 10, 11)


class _Index:
    """A one-domain ``PacketIndexLike`` holding exactly ``ids`` (cf. test_hunt_spec._Packets)."""

    def __init__(self, ids: Iterable[str], domain: str = "weather") -> None:
        self._ids = frozenset(ids)
        self._domain = domain
        self.terms_unverified = {domain: False}
        self.sandbox_tables = frozenset({"wx_quotes", "wx_verdicts"})

    def has(self, cite_id: str, domain: str | None = None) -> bool:
        return cite_id in self._ids and domain in (None, self._domain)

    def domain_of(self, cite_id: str) -> str | None:
        return self._domain if cite_id in self._ids else None


class _Graveyard:
    fingerprints: frozenset[str] = frozenset()
    mechanism_keys: Mapping[str, str] = {}


def _addendum() -> str:
    return hs.load_prompt("generator").split(hs.ADDENDUM_MARKER, 1)[1]


def _flat() -> str:
    return " ".join(_addendum().split())


def example() -> dict[str, Any]:
    """The worked example, parsed by the cycle's own output parser from the committed prompt."""
    (spec,) = hs.parse_generator_output(_addendum())
    return spec


def generator_problems(
    spec: Mapping[str, Any], packets: Any = None, as_of: date = EXAMPLE_AS_OF
) -> list[str]:
    """What the cycle's spec_validate refuses (V9 batch + V1-V8 per spec, as one batch of
    one), then, only for a spec V1-V8 pass (it reads type-checked fields), the n floor."""
    packets = _Index(EXAMPLE_IDS) if packets is None else packets
    problems = hs.batch_problems([spec])
    problems += hs.batch_spec_problems([spec], packets, _Graveyard(), as_of=as_of)[0]
    if not hs.refusals(problems):
        floor = hc.power_floor_check(spec)
        if floor.code is not None:
            problems.append(f"{floor.code}:{floor.detail}")
    return problems


# ── 1. the worked example ─────────────────────────────────────────────────────


def test_the_prompt_holds_exactly_one_json_example() -> None:
    whole = hs.load_prompt("generator")
    assert len(hs.parse_generator_output(whole)) == 1  # the system prompt's only json fence
    assert hs.parse_generator_output(whole) == [example()]
    assert hs.prompt_body("generator").count("```") == 0  # the example is addendum, not PLAN


def test_the_worked_example_passes_the_full_validator_and_the_n_floor() -> None:
    spec = example()
    assert hc.cited_ids(spec) == set(EXAMPLE_IDS)  # the fake index holds exactly its cites
    assert generator_problems(spec) == []
    floor = hc.power_floor_check(spec)
    assert floor.code is None and len(floor.rows) == 1
    (row,) = floor.rows
    assert row["n_for_target"] >= row["floor_n"] == hc.n_floor(45.0, 3.0, row["alpha"])
    assert math.isclose(row["alpha"], hunt.alpha_i(1), rel_tol=hs.ALPHA_REL_TOL)  # slot 1
    assert hs.CLUSTER_FLOOR_N <= spec["detectable_effect"][0]["n_clusters"]
    hunt_rules.rule_for(spec)  # its params bind to the catalog entry (no SpecRefused)
    assert spec["calibration"]["trades_per_cluster"] == 3
    assert type(spec["calibration"]["trades_per_cluster"]) is int


@pytest.mark.parametrize("tpc", [3.35, 1.9, 3.0, True, 0])
def test_red_first_a_non_integer_trades_per_cluster_refuses_the_example(tpc: Any) -> None:
    # attempt 3's exact refusal, reproduced on the worked example by the same machinery
    spec = example()
    spec["calibration"]["trades_per_cluster"] = tpc
    assert generator_problems(spec) == [
        f"CALIBRATION:calibration.trades_per_cluster {tpc!r} is not an int >= 1"
    ]


def test_the_worked_example_runs_on_a_train_sandbox_and_matches_its_rule(tmp_path: Path) -> None:
    # the cycle fixture packet (real PacketIndex, real TrainSandbox file): 60 two-sided YES
    # quotes at 48/50c, ttc_h 30, one per event, 40 settling YES
    packets, domain, sandbox_path = hc._open_packet(build_packet(tmp_path))
    spec = example()
    as_of = date.fromisoformat(packets.train_ends[domain])
    assert as_of == EXAMPLE_AS_OF
    assert generator_problems(spec, packets, as_of) == []  # its cites resolve in real cards
    with TrainSandbox.open(sandbox_path) as sandbox:
        cols, rows = sandbox.run(spec["kill_query"])
    assert list(cols) == ["killed", hc.UNITS_COLUMN, hc.ROWS_COLUMN]
    assert rows == [(0, 60, 60)]
    assert hc.kill_decision(cols, rows) == (False, "killed=0, n_units=60", None)
    check = hc.train_check(domain, spec, sandbox_path, cols, rows[0])
    assert check.code is None, check.detail  # population matched, target under the cap
    assert (check.rule_rows, check.rule_clusters) == (60, 60)
    assert check.cap_c is not None and spec["target_effect_c"] <= check.cap_c


# ── 2. the predicate sweep ────────────────────────────────────────────────────


def _set(path: str, value: Any) -> Callable[[dict[str, Any]], None]:
    """A mutation setting the dotted ``path`` of the example (``detectable_effect.0.alpha``)."""

    def apply(spec: dict[str, Any]) -> None:
        *head, last = path.split(".")
        node: Any = spec
        for key in head:
            node = node[int(key)] if isinstance(node, list) else node[key]
        if isinstance(node, list):
            node[int(last)] = value
        else:
            node[last] = value

    return apply


def _drop(path: str) -> Callable[[dict[str, Any]], None]:
    def apply(spec: dict[str, Any]) -> None:
        *head, last = path.split(".")
        node: Any = spec
        for key in head:
            node = node[int(key)] if isinstance(node, list) else node[key]
        del node[last]

    return apply


HS = "src/sibyl/research/hunt_spec.py"
HU = "src/sibyl/research/hunt.py"

#: (field, the check that enforces it at file:line, the phrase the addendum must contain,
#: a mutation of the worked example, the refusal code that mutation must produce). Every
#: type/range check V5-V7 run on a generator-written field, and every hunt.*_ok predicate
#: over one (hunt.cluster_sizes_ok reads TRAIN's fills, never a spec field: not a row).
SWEEP: list[tuple[str, str, str, Callable[[dict[str, Any]], None], str]] = [
    # V5
    ("target_effect_c", f"{HS}:604 _target_problems (TARGET_CAP)",
     "a JSON number, cents per contract, > 0 and <= 5.0",
     _set("target_effect_c", 5.01), "TARGET_CAP"),
    ("target_effect_c", f"{HS}:613 _target_problems (TARGET_INFEASIBLE)",
     "<= 100 - p_max - fee/size - slippage_c",
     _set("calibration.price_band", [41, 97]), "TARGET_INFEASIBLE"),
    ("calibration.price_band", f"{HS}:544 _band (required)",
     '`calibration` (required): {"price_band": [lo, hi]',
     _drop("calibration.price_band"), "CALIBRATION"),
    ("calibration.price_band", f"{HS}:552 _band",
     "integer cents with 1 <= lo <= hi <= 99",
     _set("calibration.price_band", [60, 41]), "CALIBRATION"),
    ("calibration.rho", f"{HS}:588 _simulation_input_problems -> {HU}:845 rho_ok",
     '"rho": a number in [0, 1]',
     _set("calibration.rho", 1.2), "CALIBRATION"),
    ("calibration.trades_per_cluster",
     f"{HS}:591 _simulation_input_problems -> {HU}:850 trades_per_cluster_ok",
     '"trades_per_cluster": an INTEGER >= 1',
     _set("calibration.trades_per_cluster", 3.35), "CALIBRATION"),
    ("calibration.trades_per_cluster", f"{HU}:850 trades_per_cluster_ok (whole number)",
     "Round measured fills per cluster to a whole number, never a decimal",
     _set("calibration.trades_per_cluster", 1.9), "CALIBRATION"),
    ("trade_rule", f"{HS}:560 _trade_rule + {HU}:860 spec_mapping_ok",
     "`trade_rule`: an object", _set("trade_rule", "buy"), "TRADE_RULE"),
    ("trade_rule.size", f"{HS}:564 _trade_rule",
     '"size" (integer >= 1)', _set("trade_rule.size", 0), "TRADE_RULE"),
    ("trade_rule.slippage_c", f"{HS}:569 _trade_rule",
     '"slippage_c" (integer cents >= 1', _set("trade_rule.slippage_c", 0.5), "TRADE_RULE"),
    # V6
    ("detectable_effect", f"{HS}:649 _effect_problems",
     "a non-empty list of rows", _set("detectable_effect", []), "DETECTABLE_EFFECT"),
    ("detectable_effect[i]", f"{HS}:624 _row_column_problems (columns)",
     "each carrying ALL of", _drop("detectable_effect.0.date_reached"), "DETECTABLE_EFFECT"),
    ("detectable_effect[i].n_clusters", f"{HS}:627 _row_column_problems",
     '"n_clusters" (integer)', _set("detectable_effect.0.n_clusters", 1700.0),
     "DETECTABLE_EFFECT"),
    ("detectable_effect[i].n_for_target", f"{HS}:629 _row_column_problems",
     '"n_for_target" (integer)', _set("detectable_effect.0.n_for_target", 1700.5),
     "DETECTABLE_EFFECT"),
    ("detectable_effect[i].sd_c", f"{HS}:631 _row_column_problems",
     '"sd_c" (a number > 0)', _set("detectable_effect.0.sd_c", 0), "DETECTABLE_EFFECT"),
    ("detectable_effect[i].alpha", f"{HS}:633 _row_column_problems",
     '"alpha" (a number strictly between 0 and 1)', _set("detectable_effect.0.alpha", 1),
     "DETECTABLE_EFFECT"),
    ("detectable_effect[i].date_reached", f"{HS}:635 _row_column_problems",
     '"date_reached" (YYYY-MM-DD)', _set("detectable_effect.0.date_reached", "June 2027"),
     "DETECTABLE_EFFECT"),
    ("detectable_effect[i].decidable", f"{HS}:637 _row_column_problems",
     '"decidable" (true or false)', _set("detectable_effect.0.decidable", "yes"),
     "DETECTABLE_EFFECT"),
    ("detectable_effect[i].alpha", f"{HS}:659 _effect_problems (SLOT_ALPHA)",
     "must be one of these slot levels (within 0.1% relative)",
     _set("detectable_effect.0.alpha", 0.05), "SLOT_ALPHA"),
    ("detectable_effect", f"{HS}:668 _effect_problems (one decidable)",
     'at least one row with "decidable": true',
     _set("detectable_effect.0.decidable", False), "DETECTABLE_EFFECT"),
    ("detectable_effect[i].n_clusters / n_for_target", f"{HS}:666 _effect_problems",
     "every decidable row has n_clusters >= 50 and n_for_target >= 50",
     _set("detectable_effect.0.n_clusters", 49), "CLUSTER_FLOOR"),
    # V7
    ("spec_version", f"{HS}:747 _identity_problems",
     '`spec_version`: "hunt-spec-1"', _set("spec_version", "hunt-spec-2"), "SPEC_VERSION"),
    ("domain", f"{HS}:749 _identity_problems",
     '`domain`: one of "nfl"', _set("domain", "nba"), "DOMAIN"),
    ("signal", f"{HS}:751 _identity_problems + {HU}:860 spec_mapping_ok",
     "(never a bare string)", _set("signal", "band_ttc_side"), "SIGNAL_NOT_MAPPING"),
    ("signal.rule_ref", f"{HS}:782 _freeze_parity_v7_problems (non-empty string)",
     "`rule_ref` is one entry of the input's RULE CATALOG block",
     _set("signal.rule_ref", ""), "RULE_REF"),
    ("signal.rule_ref", f"{HS}:735/738 _rule_ref_problems (catalog)",
     'written exactly as listed ("sibyl.research.hunt_rules:<name>")',
     _set("signal.rule_ref", "sibyl.research.hunt_rules:nope"), "RULE_REF"),
    ("decision_time", f"{HU}:1052 decision_time_problems (mapping) + {HU}:860 spec_mapping_ok",
     '`decision_time`: {"anchor", "offset_s", "quote_max_age_s"}',
     _set("decision_time", "T-2h"), "DECISION_TIME"),
    ("decision_time keys", f"{HU}:1057 decision_time_problems",
     "no other keys are allowed", _set("decision_time.fill_at", "ask"), "DECISION_TIME"),
    ("decision_time.quote_max_age_s",
     f"{HU}:1061 decision_time_problems (int > 0) + {HU}:855 quote_max_age_ok",
     "`quote_max_age_s` is > 0", _set("decision_time.quote_max_age_s", 0), "DECISION_TIME"),
    ("decision_time.quote_max_age_s", f"{HU}:1061 decision_time_problems (int)",
     "JSON integers (seconds, never a decimal or a string)",
     _set("decision_time.quote_max_age_s", 120.0), "DECISION_TIME"),
    ("decision_time.quote_max_age_s", f"{HU}:1074 decision_time_problems (trigger bound)",
     "within the block's bound for the domain",
     _set("decision_time.quote_max_age_s", hunt.TRIGGER_MAX_AGE_S + 1), "DECISION_TIME"),
    ("decision_time.anchor", f"{HU}:1069 decision_time_problems",
     "the exact per-domain values in the DECISION TIME AND FILL block",
     _set("decision_time.anchor", "close_ts"), "DECISION_TIME"),
    ("decision_time.offset_s", f"{HU}:1072 decision_time_problems",
     "the exact per-domain values in the DECISION TIME AND FILL block",
     _set("decision_time.offset_s", 0.0), "DECISION_TIME"),
    ("trade_rule.fill_mode", f"{HU}:1079 decision_time_problems",
     "plus the domain's \"fill_mode\" when the DECISION TIME AND FILL block requires one",
     _drop("trade_rule.fill_mode"), "DECISION_TIME"),
    ("trade_rule.size", f"{HU}:1082 decision_time_problems (fill_mode implies 1)",
     "the size is one contract", _set("trade_rule.size", 2), "DECISION_TIME"),
    ("trade_rule.legs", f"{HS}:706 _trade_terms_problems",
     "legs, exit and fee take exactly these values",
     _set("trade_rule.legs", [{"side": "YES", "price": "ask"}]), "TRADE_LEGS"),
    ("trade_rule.exit", f"{HS}:709 _trade_terms_problems",
     "legs and exit are required", _drop("trade_rule.exit"), "TRADE_EXIT"),
    ("trade_rule.fee", f"{HS}:712 _trade_terms_problems",
     '"fee": "kalshi_fee_cents(ask,size)"', _set("trade_rule.fee", "0"), "TRADE_FEE"),
    ("trade_rule.min_net_margin_c", f"{HS}:716 _trade_terms_problems",
     'there is no "min_net_margin_c"', _set("trade_rule.min_net_margin_c", 1),
     "TRADE_MIN_NET_MARGIN"),
    ("bar", f"{HS}:679 _bar_problems", "`bar` (required)", _drop("bar"), "BAR_MISSING"),
    ("bar", f"{HS}:683 _bar_problems",
     'a `bar` holding any of the keys "incumbent", "vs_model" or "baseline_model" is refused',
     _set("bar.vs_model", "v7"), "BAR_INCUMBENT"),
    ("bar.test", f"{HS}:686 _bar_problems",
     'exactly ONE of "bootstrap_t" or "exact_binomial_failure_bound"',
     _set("bar.test", "bootstrap_t+exact"), "BAR_TEST"),
    ("bar.lb_gt_c", f"{HS}:689 _bar_problems",
     '"lb_gt_c" (required: a finite number >= 0', _set("bar.lb_gt_c", -1), "BAR_LB"),
    ("bar.lb_gt_c", f"{HS}:691 _bar_problems",
     'exactly 0 when the test is "exact_binomial_failure_bound"',
     lambda s: s["bar"].update(test=hs.EXACT_TEST, lb_gt_c=0.5), "BAR_LB"),
    ("venue_terms_checked", f"{HS}:767 _identity_problems",
     "each must exist in THIS domain's terms card", _set("venue_terms_checked", ["T999"]),
     "VENUE_TERMS_UNVERIFIED"),
    # hunt.spec_mapping_ok's remaining fields (freeze; refused at the generator stage by V3/V4)
    ("unit", f"{HU}:860 spec_mapping_ok (+ {HS}:523 V4)",
     '`unit`: {"stat": "ratio_per_contract"', _set("unit", "event_ticker"), "UNIT_STAT"),
    ("provenance", f"{HU}:860 spec_mapping_ok (+ {HS}:501 V3)",
     '`provenance`: {"generator", "parents", "inspired_by_data_seen"',
     _set("provenance", "seen"), "SEEN_NOT_A_RANGE"),
]  # fmt: skip


@pytest.mark.parametrize(
    ("field", "check", "phrase", "mutate", "code"),
    SWEEP,
    ids=[f"{i:02d}-{row[0]}-{row[4]}" for i, row in enumerate(SWEEP)],
)
def test_the_addendum_names_every_constraint_the_validator_enforces(
    field: str, check: str, phrase: str, mutate: Callable[[dict[str, Any]], None], code: str
) -> None:
    assert " ".join(phrase.split()) in _flat(), (field, check)
    # the row is backed by a live check: the mutation of the passing example refuses
    spec = copy.deepcopy(example())
    mutate(spec)
    problems = generator_problems(spec)
    assert code in {hs.problem_code(p) for p in hs.refusals(problems)}, (field, problems)


def test_the_sweep_cites_real_lines() -> None:
    root = Path(__file__).resolve().parents[3]
    for _field, check, _phrase, _mutate, code in SWEEP:
        for path, line in re.findall(r"(src/\S+\.py):(\d+)", check):
            text = (root / path).read_text(encoding="utf-8").splitlines()[int(line) - 1]
            assert not text.strip().startswith("#"), check  # code, never a comment
            assert any(t in text for t in (code, "_ok", "append(", "return", 'f"')), check
    spec_mapping_fields = {row[0] for row in SWEEP if "spec_mapping_ok" in row[1]}
    assert spec_mapping_fields == set(hunt._SPEC_MAPPINGS)


def test_the_addendum_states_the_2672_design_accurately() -> None:
    flat = _flat()
    for phrase in (
        "Since #2672, freeze and preflight simulate each cluster's trade count drawn from "
        "your rule's OWN TRAIN cluster sizes (its settled TRAIN fills per cluster), never "
        "from this field, so `trades_per_cluster` is a declared summary only",
        "which models `rho` and your rule's TRAIN cluster sizes (not `trades_per_cluster`)",
    ):
        assert phrase in flat
    assert "models `rho` and `trades_per_cluster`" not in flat
    # what the prose claims, in the code: freeze keys every TRAIN-sized check on the
    # spec's train_cluster_sizes, and a one-point distribution IS the fixed design
    assert hunt.DESIGN_TRAIN_SIZES == "train_sizes"
    key = hunt.calibration_key(example(), cluster_sizes=((1, 3), (4, 2)))
    assert key.design == hunt.DESIGN_TRAIN_SIZES


# ── 3. attempt 3's own specs, rounded ─────────────────────────────────────────


def _fixture() -> dict[str, Any]:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


@pytest.mark.parametrize("sid", ["G1", "G2"])
def test_attempt3_specs_pass_once_trades_per_cluster_is_an_int(sid: str) -> None:
    fx = _fixture()
    spec = fx["specs"][sid]
    index = _Index(fx["cited_ids"])
    assert hc.cited_ids(spec) <= set(fx["cited_ids"])
    as_of = date.fromisoformat(fx["train_end"])
    assert generator_problems(spec, index, as_of) == []
    assert hc.power_floor_check(spec).code is None
    hunt_rules.rule_for(spec)
    # red: the generator's own value is attempt 3's verbatim refusal
    orig = fx["original_trades_per_cluster"][sid]
    spec["calibration"]["trades_per_cluster"] = orig
    assert generator_problems(spec, index, as_of) == [
        f"CALIBRATION:calibration.trades_per_cluster {orig!r} is not an int >= 1"
    ]


def test_attempt3_fixture_index_holds_exactly_the_ids_the_specs_cite() -> None:
    fx = _fixture()
    cited = set().union(*(hc.cited_ids(s) for s in fx["specs"].values()))
    assert cited == set(fx["cited_ids"])
    assert {k: s["calibration"]["trades_per_cluster"] for k, s in fx["specs"].items()} == {
        "G1": 2, "G2": 3,
    }  # fmt: skip
