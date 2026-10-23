"""The generator prompt states every constraint the validator enforces on what it writes.

Weather attempt 3 (cycle 1b) lost both specs to ``CALIBRATION:calibration.trades_per_cluster
1.9 is not an int >= 1`` (and 3.35): the prompt listed ``"rho", "trades_per_cluster"`` with
no type, the third time in a row the prompt fell behind the validator. This file closes the
class, not the instance:

1. the prompt carries ONE complete worked FORMAT example (not a thesis: its params are
   ones no real spec should use, and the cycle refuses a copy as ``EXAMPLE_COPY``),
   extracted here by the cycle's own reader (``hunt_cycle.format_example``) and driven
   through the FULL generator-stage validator (``hunt_spec`` V1-V9), the cycle's n floor
   (``hunt_cycle.power_floor_check``), the catalog binding (``hunt_rules.rule_for``) and a
   real TRAIN sandbox (kill query shape + the population gate on its one fixture row);
2. a table-driven sweep: every type/range check V5-V7 run on a generator-written field,
   every ``hunt.*_ok`` predicate over one, and the TRAIN-stage calendar gate, is a row
   (field, the check with file:line, the phrase the addendum must contain, a mutation of
   the example the check refuses);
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

from .test_hunt_cycle import _graveyard_rows, build_packet, generator_text, run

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
    """The worked example, read by the cycle's own reader (the one EXAMPLE_COPY uses)."""
    return hc.format_example()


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
    assert hs.parse_generator_output(_addendum()) == [example()]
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
    # and at a rate it can reach, the calendar gate passes it too (the sweep's base)
    assert _calendar_problems(spec) == []


# ── 1b. a format example, not a thesis: EXAMPLE_COPY ──────────────────────────

FORMAT_LABEL = "a format example, not a thesis: proposing its rule_ref with these params is refused"


def test_the_example_is_labelled_a_format_example_on_a_rule_other_than_band_ttc_side() -> None:
    assert FORMAT_LABEL in _flat()
    names = [e["name"] for e in hunt_rules.catalog()]
    assert "tail_geometry_side" in names
    spec = example()
    assert spec["signal"]["rule_ref"] == "sibyl.research.hunt_rules:tail_geometry_side"
    # the old thesis-shaped example (band_ttc_side YES 41-60, ttc [24, 48)) is gone
    assert "band_ttc_side" not in json.dumps(spec)
    assert spec["signal"]["params"]["ask_lo_c"] == spec["signal"]["params"]["ask_hi_c"]


def test_example_copy_refuses_the_example_which_has_zero_hunt_spec_problems() -> None:
    spec = example()
    assert generator_problems(spec) == []  # hunt_spec (+ the floor) has no problem with it
    problem = hc.example_copy_problem(spec, hc.format_example())
    assert problem is not None and hs.problem_code(problem) == hc.EXAMPLE_COPY == "EXAMPLE_COPY"
    assert spec["signal"]["rule_ref"] in problem


@pytest.mark.parametrize(
    ("key", "value"),
    [("side", "YES"), ("ask_lo_c", 12), ("ask_hi_c", 14), ("require_two_sided", False)],
)
def test_example_copy_does_not_refuse_the_same_rule_with_one_param_changed(
    key: str, value: Any
) -> None:
    spec = example()
    spec["signal"]["params"][key] = value
    assert hc.example_copy_problem(spec, hc.format_example()) is None
    other = example()
    other["signal"]["rule_ref"] = "sibyl.research.hunt_rules:band_ttc_side"
    assert hc.example_copy_problem(other, hc.format_example()) is None
    assert hc.example_copy_problem({"signal": "tail_geometry_side"}, example()) is None


def test_the_cycle_refuses_the_example_as_example_copy_unburied(tmp_path: Path) -> None:
    copied = example()
    changed = copy.deepcopy(copied)
    changed["name"] = "one-param-changed"
    changed["signal"]["params"]["ask_hi_c"] = 14
    res, llm, rt = run(tmp_path, gen=generator_text([copied, changed]))
    validation = json.loads((res.run_dir / "generate" / "validation.json").read_text())
    by_id = {v["id"]: v for v in validation["specs"]}
    assert by_id["G1"]["refused"] is True
    assert [hs.problem_code(p) for p in by_id["G1"]["problems"]] == ["EXAMPLE_COPY"]
    assert by_id["G2"]["refused"] is False  # one param changed: not a copy
    rows = _graveyard_rows(res.run_dir)
    g1 = rows[copied["name"]]
    assert (g1["stage"], g1["reason_code"]) == ("spec_validate", "EXAMPLE_COPY")
    assert g1["fingerprint"] is None and g1["unburied_fingerprint"]  # never buried
    report = (res.run_dir / "report.md").read_text()
    assert f"- G1 {copied['name']}: spec_validate EXAMPLE_COPY" in report
    assert "  - EXAMPLE_COPY:signal.rule_ref 'sibyl.research.hunt_rules:tail_geometry_side'" in (
        report
    )
    assert "- Refused at validation: 1 of 2" in report
    assert rt.calls == []  # G2 ran on and died at its kill query (one fixture cluster)


@pytest.mark.parametrize("tpc", [3.35, 1.9, 3.0, True, 0])
def test_red_first_a_non_integer_trades_per_cluster_refuses_the_example(tpc: Any) -> None:
    # attempt 3's exact refusal, reproduced on the worked example by the same machinery
    spec = example()
    spec["calibration"]["trades_per_cluster"] = tpc
    assert generator_problems(spec) == [
        f"CALIBRATION:calibration.trades_per_cluster {tpc!r} is not an int >= 1"
    ]


def test_the_worked_example_runs_on_a_train_sandbox_and_matches_its_rule(tmp_path: Path) -> None:
    # The cycle fixture packet (real PacketIndex, real TrainSandbox file) holds ONE
    # threshold-strike quote (KXHIGHCHI-26OCT05-T76 at 87/89c: NO ask 13, two-sided) and no
    # verdict for it: the format example's population is that one row. So the kill query's
    # shape and the population gate (rule fills == the query's rows/clusters) are checked;
    # the survive / R_train / cap sub-check of the old example is dropped (1 cluster is
    # below the 50-cluster floor, and nothing settles).
    packets, domain, sandbox_path = hc._open_packet(build_packet(tmp_path))
    spec = example()
    as_of = date.fromisoformat(packets.train_ends[domain])
    assert as_of == EXAMPLE_AS_OF
    assert generator_problems(spec, packets, as_of) == []  # its cites resolve in real cards
    with TrainSandbox.open(sandbox_path) as sandbox:
        cols, rows = sandbox.run(spec["kill_query"])
    assert list(cols) == ["killed", hc.UNITS_COLUMN, hc.ROWS_COLUMN]
    assert rows == [(0, 1, 1)]
    assert hc.kill_decision(cols, rows).code == hc.KQ_BELOW_FLOOR
    check = hc.train_check(domain, spec, sandbox_path, cols, rows[0])
    assert (check.rule_rows, check.rule_clusters) == (1, 1)  # population matched
    assert check.code == hc.R_TRAIN_NONE, check.detail  # past the gate; nothing settles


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
HC = "src/sibyl/research/hunt_cycle.py"

#: The calendar row's rate and run date: 30 matched TRAIN clusters over 1 day, from
#: 2026-10-23 (80 days before 2027-01-11). The example's n 1700 lands +57 days; 2500, +84.
SWEEP_CLUSTERS, SWEEP_TRAIN_DAYS, SWEEP_RUN_DATE = 30, 1, date(2026, 10, 23)


def _calendar_problems(spec: Mapping[str, Any]) -> list[str]:
    """The TRAIN-stage calendar gate at the sweep's fixed rate (the floor's rows feed it,
    as in the cycle)."""
    cal = hc.calendar_check(
        hc.power_floor_check(spec).rows, SWEEP_CLUSTERS, SWEEP_TRAIN_DAYS, SWEEP_RUN_DATE
    )
    return [] if cal.code is None else [f"{cal.code}:{cal.detail}"]


#: (field, the check that enforces it at file:line, the phrase the addendum must contain,
#: a mutation of the worked example, the refusal code that mutation must produce). Every
#: type/range check V5-V7 run on a generator-written field, and every hunt.*_ok predicate
#: over one (hunt.cluster_sizes_ok reads TRAIN's fills, never a spec field: not a row).
SWEEP: list[tuple[str, str, str, Callable[[dict[str, Any]], None], str]] = [
    # V5
    ("target_effect_c", f"{HS}:634 _target_problems (TARGET_CAP)",
     "a JSON number, cents per contract, > 0 and <= 5.0",
     _set("target_effect_c", 5.01), "TARGET_CAP"),
    ("target_effect_c", f"{HS}:643 _target_problems (TARGET_INFEASIBLE)",
     "<= 100 - p_max - fee/size - slippage_c",
     _set("calibration.price_band", [41, 97]), "TARGET_INFEASIBLE"),
    ("calibration.price_band", f"{HS}:574 _band (required)",
     '`calibration` (required): {"price_band": [lo, hi]',
     _drop("calibration.price_band"), "CALIBRATION"),
    ("calibration.price_band", f"{HS}:582 _band",
     "integer cents with 1 <= lo <= hi <= 99",
     _set("calibration.price_band", [60, 41]), "CALIBRATION"),
    ("calibration.rho", f"{HS}:618 _simulation_input_problems -> {HU}:853 rho_ok",
     '"rho": a number in [0, 1]',
     _set("calibration.rho", 1.2), "CALIBRATION"),
    ("calibration.trades_per_cluster",
     f"{HS}:621 _simulation_input_problems -> {HU}:858 trades_per_cluster_ok",
     '"trades_per_cluster": an INTEGER >= 1',
     _set("calibration.trades_per_cluster", 3.35), "CALIBRATION"),
    ("calibration.trades_per_cluster", f"{HU}:858 trades_per_cluster_ok (whole number)",
     "Round measured fills per cluster to a whole number, never a decimal",
     _set("calibration.trades_per_cluster", 1.9), "CALIBRATION"),
    ("trade_rule", f"{HS}:590 _trade_rule + {HU}:868 spec_mapping_ok",
     "`trade_rule`: an object", _set("trade_rule", "buy"), "TRADE_RULE"),
    ("trade_rule.size", f"{HS}:594 _trade_rule",
     '"size" (integer >= 1)', _set("trade_rule.size", 0), "TRADE_RULE"),
    ("trade_rule.slippage_c", f"{HS}:599 _trade_rule",
     '"slippage_c" (integer cents >= 1', _set("trade_rule.slippage_c", 0.5), "TRADE_RULE"),
    # V6
    ("detectable_effect", f"{HS}:679 _effect_problems",
     "a non-empty list of rows", _set("detectable_effect", []), "DETECTABLE_EFFECT"),
    ("detectable_effect[i]", f"{HS}:654 _row_column_problems (columns)",
     "each carrying ALL of", _drop("detectable_effect.0.date_reached"), "DETECTABLE_EFFECT"),
    ("detectable_effect[i].n_clusters", f"{HS}:657 _row_column_problems",
     '"n_clusters" (integer)', _set("detectable_effect.0.n_clusters", 1700.0),
     "DETECTABLE_EFFECT"),
    ("detectable_effect[i].n_for_target", f"{HS}:659 _row_column_problems",
     '"n_for_target" (integer)', _set("detectable_effect.0.n_for_target", 1700.5),
     "DETECTABLE_EFFECT"),
    ("detectable_effect[i].sd_c", f"{HS}:661 _row_column_problems",
     '"sd_c" (a number > 0)', _set("detectable_effect.0.sd_c", 0), "DETECTABLE_EFFECT"),
    ("detectable_effect[i].alpha", f"{HS}:663 _row_column_problems",
     '"alpha" (a number strictly between 0 and 1)', _set("detectable_effect.0.alpha", 1),
     "DETECTABLE_EFFECT"),
    ("detectable_effect[i].date_reached", f"{HS}:665 _row_column_problems",
     '"date_reached" (YYYY-MM-DD)', _set("detectable_effect.0.date_reached", "June 2027"),
     "DETECTABLE_EFFECT"),
    ("detectable_effect[i].decidable", f"{HS}:667 _row_column_problems",
     '"decidable" (true or false)', _set("detectable_effect.0.decidable", "yes"),
     "DETECTABLE_EFFECT"),
    ("detectable_effect[i].alpha", f"{HS}:689 _effect_problems (SLOT_ALPHA)",
     "must be one of these slot levels (within 0.1% relative)",
     _set("detectable_effect.0.alpha", 0.05), "SLOT_ALPHA"),
    ("detectable_effect", f"{HS}:698 _effect_problems (one decidable)",
     'at least one row with "decidable": true',
     _set("detectable_effect.0.decidable", False), "DETECTABLE_EFFECT"),
    ("detectable_effect[i].n_clusters / n_for_target", f"{HS}:696 _effect_problems",
     "every decidable row has n_clusters >= 50 and n_for_target >= 50",
     _set("detectable_effect.0.n_clusters", 49), "CLUSTER_FLOOR"),
    # V7
    ("spec_version", f"{HS}:777 _identity_problems",
     '`spec_version`: "hunt-spec-1"', _set("spec_version", "hunt-spec-2"), "SPEC_VERSION"),
    ("domain", f"{HS}:779 _identity_problems",
     '`domain`: one of "nfl"', _set("domain", "nba"), "DOMAIN"),
    ("signal", f"{HS}:781 _identity_problems + {HU}:868 spec_mapping_ok",
     "(never a bare string)", _set("signal", "tail_geometry_side"), "SIGNAL_NOT_MAPPING"),
    ("signal.rule_ref", f"{HS}:812 _freeze_parity_v7_problems (non-empty string)",
     "`rule_ref` is one entry of the input's RULE CATALOG block",
     _set("signal.rule_ref", ""), "RULE_REF"),
    ("signal.rule_ref", f"{HS}:765/738 _rule_ref_problems (catalog)",
     'written exactly as listed ("sibyl.research.hunt_rules:<name>")',
     _set("signal.rule_ref", "sibyl.research.hunt_rules:nope"), "RULE_REF"),
    ("decision_time", f"{HU}:1060 decision_time_problems (mapping) + {HU}:868 spec_mapping_ok",
     '`decision_time`: {"anchor", "offset_s", "quote_max_age_s"}',
     _set("decision_time", "T-2h"), "DECISION_TIME"),
    ("decision_time keys", f"{HU}:1065 decision_time_problems",
     "no other keys are allowed", _set("decision_time.fill_at", "ask"), "DECISION_TIME"),
    ("decision_time.quote_max_age_s",
     f"{HU}:1069 decision_time_problems (int > 0) + {HU}:863 quote_max_age_ok",
     "`quote_max_age_s` is > 0", _set("decision_time.quote_max_age_s", 0), "DECISION_TIME"),
    ("decision_time.quote_max_age_s", f"{HU}:1069 decision_time_problems (int)",
     "JSON integers (seconds, never a decimal or a string)",
     _set("decision_time.quote_max_age_s", 120.0), "DECISION_TIME"),
    ("decision_time.quote_max_age_s", f"{HU}:1082 decision_time_problems (trigger bound)",
     "within the block's bound for the domain",
     _set("decision_time.quote_max_age_s", hunt.TRIGGER_MAX_AGE_S + 1), "DECISION_TIME"),
    ("decision_time.anchor", f"{HU}:1077 decision_time_problems",
     "the exact per-domain values in the DECISION TIME AND FILL block",
     _set("decision_time.anchor", "close_ts"), "DECISION_TIME"),
    ("decision_time.offset_s", f"{HU}:1080 decision_time_problems",
     "the exact per-domain values in the DECISION TIME AND FILL block",
     _set("decision_time.offset_s", 0.0), "DECISION_TIME"),
    ("trade_rule.fill_mode", f"{HU}:1087 decision_time_problems",
     "plus the domain's \"fill_mode\" when the DECISION TIME AND FILL block requires one",
     _drop("trade_rule.fill_mode"), "DECISION_TIME"),
    ("trade_rule.size", f"{HU}:1090 decision_time_problems (fill_mode implies 1)",
     "the size is one contract", _set("trade_rule.size", 2), "DECISION_TIME"),
    ("trade_rule.legs", f"{HS}:736 _trade_terms_problems",
     "legs, exit and fee take exactly these values",
     _set("trade_rule.legs", [{"side": "YES", "price": "ask"}]), "TRADE_LEGS"),
    ("trade_rule.exit", f"{HS}:739 _trade_terms_problems",
     "legs and exit are required", _drop("trade_rule.exit"), "TRADE_EXIT"),
    ("trade_rule.fee", f"{HS}:742 _trade_terms_problems",
     '"fee": "kalshi_fee_cents(ask,size)"', _set("trade_rule.fee", "0"), "TRADE_FEE"),
    ("trade_rule.min_net_margin_c", f"{HS}:746 _trade_terms_problems",
     'there is no "min_net_margin_c"', _set("trade_rule.min_net_margin_c", 1),
     "TRADE_MIN_NET_MARGIN"),
    ("bar", f"{HS}:709 _bar_problems", "`bar` (required)", _drop("bar"), "BAR_MISSING"),
    ("bar", f"{HS}:713 _bar_problems",
     'a `bar` holding any of the keys "incumbent", "vs_model" or "baseline_model" is refused',
     _set("bar.vs_model", "v7"), "BAR_INCUMBENT"),
    ("bar.test", f"{HS}:716 _bar_problems",
     'exactly ONE of "bootstrap_t" or "exact_binomial_failure_bound"',
     _set("bar.test", "bootstrap_t+exact"), "BAR_TEST"),
    ("bar.lb_gt_c", f"{HS}:719 _bar_problems",
     '"lb_gt_c" (required: a finite number >= 0', _set("bar.lb_gt_c", -1), "BAR_LB"),
    ("bar.lb_gt_c", f"{HS}:721 _bar_problems",
     'exactly 0 when the test is "exact_binomial_failure_bound"',
     lambda s: s["bar"].update(test=hs.EXACT_TEST, lb_gt_c=0.5), "BAR_LB"),
    ("venue_terms_checked", f"{HS}:797 _identity_problems",
     "each must exist in THIS domain's terms card", _set("venue_terms_checked", ["T999"]),
     "VENUE_TERMS_UNVERIFIED"),
    # hunt.spec_mapping_ok's remaining fields (freeze; refused at the generator stage by V3/V4)
    ("unit", f"{HU}:868 spec_mapping_ok (+ {HS}:549 V4)",
     '`unit`: {"stat": "ratio_per_contract"', _set("unit", "event_ticker"), "UNIT_STAT"),
    ("provenance", f"{HU}:868 spec_mapping_ok (+ {HS}:523 V3)",
     '`provenance`: {"generator", "parents", "inspired_by_data_seen"',
     _set("provenance", "seen"), "SEEN_NOT_A_RANGE"),
    # the TRAIN-stage calendar gate (the operator's forward-PASS date, hunt_cycle's constant)
    ("detectable_effect[i].n_for_target", f"{HC}:1216 calendar_check (CALENDAR_INFEASIBLE)",
     "n_floor ÷ the population's TRAIN clusters per day, counted from the run date, must "
     "land by 2027-01-11",
     _set("detectable_effect.0.n_for_target", 2500), "CALENDAR_INFEASIBLE"),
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
    if not hs.refusals(problems):  # only a spec the generator stage passes reaches TRAIN
        problems += _calendar_problems(spec)
    assert code in {hs.problem_code(p) for p in hs.refusals(problems)}, (field, problems)


def test_the_addendum_states_the_calendar_deadline_from_the_constant() -> None:
    flat = _flat()
    deadline = hc.TIMEBOX_DECISION_DATE.isoformat()
    assert deadline == "2027-01-11"
    prose = flat.split("Worked example:", 1)[0]
    # outside the example, every 2027 date is the constant's (a moved date fails here)
    assert set(re.findall(r"2027-\d\d-\d\d", prose)) == {deadline}
    for phrase in (
        f"the operator's criterion is a forward PASS by {deadline}",
        hc.CALENDAR_INFEASIBLE,
        "the harness takes the SMALLEST `n_for_target` among your decidable rows",
        f"(landing on {deadline} passes)",
        "Prefer populations with MORE clusters per day: pool across many series and cities, "
        "trade both sides where a catalog rule allows it, use wider ask bands, and use a "
        "larger `target_effect_c` (a smaller n_floor) only where R_train supports it (the "
        "cap is min(5, 0.5 × R_train))",
    ):
        assert phrase in flat, phrase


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
    # attempt 3 predates the cluster key (tau 2026-10-23): its verbatim unit is refused,
    # and with the one unit weather now has it is the trades_per_cluster case below
    assert spec["unit"]["cluster"] == "event_ticker"
    assert "UNIT_CLUSTER" in {p.split(":", 1)[0] for p in generator_problems(
        spec, index, date.fromisoformat(fx["train_end"]))}  # fmt: skip
    spec["unit"]["cluster"] = hs.WEATHER_CLUSTER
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


def test_the_addendum_points_at_the_calendar_budget_with_arithmetic_only() -> None:
    flat = _flat()
    para = flat.split("- Calendar budget (weather):", 1)[1].split(" - Fill model", 1)[0]
    assert (
        "- Calendar budget (weather):"
        not in hs.load_prompt("generator").split(hs.ADDENDUM_MARKER, 1)[0]
    )  # outside the sha-pinned PLAN body
    # every card key it names is one calendar_budget emits
    card = hc.calendar_budget(
        [{"cluster_key": "k", "quote_observed_at": "2026-10-07T15:00:00Z"}], "nws",
        "2026-10-23T00:00:00Z",
    )  # fmt: skip
    other = {"calendar_budget", "cluster_key", "target_effect_c", "n_for_target", "numbers"}
    named = set(re.findall(r"`([a-z_]+)`", para)) - other
    assert named == {"clusters", "train_days", "clusters_per_day", "from_date", "deadline",
                     "days", "max_n"}  # fmt: skip
    assert named <= set(card)
    for phrase in (
        "`max_n` is an UPPER BOUND",
        "`target_effect_c` <= min(5, 0.5 × R_train)",
        "CALENDAR_INFEASIBLE",
        "n_for_target ≈ ((z(1 - alpha) + z(0.80)) × sd_c ÷ target_effect_c)²",
    ):
        assert phrase in para, phrase
    # arithmetic only: no example value that could point at a thesis or a population
    assert set(re.findall(r"\d+(?:\.\d+)?", para)) == {"5", "0.5", "1", "0.80"}
