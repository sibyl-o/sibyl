"""hunt_spec: the PR3 spec validator (V1-V9), fingerprint, parser and committed prompts.

Every rule has its own accept AND reject cases, and every numeric bound is pinned from
both sides (5.0 accepted / 5.01 refused; 50 accepted / 49 refused). The packet and
graveyard indexes are fakes that satisfy hunt_spec's Protocols, so this file never imports
hunt_packets.
"""

from __future__ import annotations

import ast
import copy
import hashlib
import importlib.util
import inspect
import json
import os
import re
import subprocess
import sys
from collections.abc import Mapping
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from sibyl.research import hunt, hunt_rules
from sibyl.research import hunt_spec as hs

REPO = Path(__file__).resolve().parents[3]
#: A catalog rule_ref (V7 refuses one outside the hunt_rules catalog).
RULE_REF = "sibyl.research.hunt_rules:band_ttc_side"


# ── fakes for the Protocols ───────────────────────────────────────────────────


class _Packets:
    def __init__(
        self,
        facts: Mapping[str, str] | None = None,
        terms_unverified: Mapping[str, bool] | None = None,
        sandbox_tables: frozenset[str] | None = None,
    ) -> None:
        self._facts = dict(
            facts
            if facts is not None
            else {"P001": "weather", "P002": "weather", "T001": "weather", "P101": "nfl"}
        )
        self.terms_unverified = dict(
            terms_unverified if terms_unverified is not None else {"weather": False, "nfl": True}
        )
        self.sandbox_tables = (
            sandbox_tables if sandbox_tables is not None else frozenset({"wx_train", "wx_quotes"})
        )

    def has(self, cite_id: str, domain: str | None = None) -> bool:
        return cite_id in self._facts and domain in (None, self._facts[cite_id])

    def domain_of(self, cite_id: str) -> str | None:
        return self._facts.get(cite_id)


class _MultiDomainPackets:
    """hunt_packets.PacketIndex's semantics over a week dir: ids are numbered PER domain,
    ``has(id, domain)`` resolves within one domain, ``domain_of`` is None for an id that
    exists in several domains."""

    def __init__(self, facts: set[tuple[str, str]], tables: Mapping[str, frozenset[str]]):
        self._facts = facts
        self.terms_unverified = {d: False for d, _ in facts}
        self.sandbox_tables_by_domain = dict(tables)
        self.sandbox_tables = frozenset().union(*tables.values())

    def has(self, cite_id: str, domain: str | None = None) -> bool:
        return any(i == cite_id and domain in (None, d) for d, i in self._facts)

    def domain_of(self, cite_id: str) -> str | None:
        found = [d for d, i in self._facts if i == cite_id]
        return found[0] if len(found) == 1 else None


class _Graveyard:
    def __init__(
        self,
        fingerprints: frozenset[str] = frozenset(),
        mechanism_keys: Mapping[str, str] | None = None,
    ) -> None:
        self.fingerprints = fingerprints
        self.mechanism_keys = dict(mechanism_keys or {})


PK = _Packets()
GY = _Graveyard()


def _spec(**over: Any) -> dict[str, Any]:
    """A spec that passes every rule; each test perturbs one field."""
    spec: dict[str, Any] = {
        "spec_version": "hunt-spec-1",
        "name": "wx-test-v1",
        "rank": 1,
        "lens": "microstructure",
        "domain": "weather",
        "venue_series": ["KXHIGHCHI"],
        "venue_terms_checked": ["T001"],
        "population": {"view": "wx_train", "filter": "quote_age_s <= 120"},
        # weather's canonical decision_time and fill (PLAN §20; hunt.decision_time_problems)
        "decision_time": {"anchor": "quote_observed_at", "offset_s": 0, "quote_max_age_s": 120},
        "signal": {"kind": "rule_ref", "rule_ref": RULE_REF, "logic": "running max >= floor + 2"},
        "trade_rule": {
            "size": 1,
            "fee": "kalshi_fee_cents(ask,size)",
            "slippage_c": 1,
            "fill_mode": "size_unverified",
            "legs": [{"side": "rule", "price": "ask"}],
            "exit": "settlement",
        },
        "unit": {"stat": "ratio_per_contract", "cluster": "cluster_key"},
        "bar": {"name": "venue-net-v1", "test": "bootstrap_t", "lb_gt_c": 0.0},
        "target_effect_c": 2.0,
        "calibration": {"price_band": [40, 60], "rho": 0.0, "trades_per_cluster": 1},
        "detectable_effect": [
            {
                "n_clusters": 60,
                "sd_c": 4.2,
                "alpha": 0.0304,
                "n_for_target": 55,
                "date_reached": "2026-11-30",
                "decidable": True,
            }
        ],
        "mechanism": "A stale maker quote survives 40 seconds (P001).",
        "counterparty": "A resting maker.",
        "why_not_arbitraged": "Bots compete; survival is short.",
        "second_cell_prediction": "Same sign on the less cells.",
        "falsifier": "Median survival below our latency (P002).",
        "numbers": [{"value": 40, "cite": "P001"}],
        "kill_query": "SELECT count(*) FROM wx_train WHERE quote_age_s > 120",
        "provenance": {
            "generator": "test",
            "inspired_by_data_seen": [{"start": "2026-09-01", "end": "2026-09-30"}],
        },
    }
    spec.update(over)
    return spec


def _codes(problems: list[str]) -> set[str]:
    return {hs.problem_code(p) for p in problems}


def _problems(spec: Mapping[str, Any], packets: Any = PK, graveyard: Any = GY) -> list[str]:
    return hs.spec_problems(spec, packets, graveyard)


#: The trade terms V7 requires in every domain (PLAN §20 #8): an override carries them.
TERMS = {"legs": [{"side": "rule", "price": "ask"}], "exit": "settlement"}
#: Weather's declared fill (PLAN §20) and the trade terms: a weather trade_rule override
#: carries them.
WX_TR = {"fill_mode": "size_unverified", **TERMS}
#: NFL's canonical decision_time (PLAN §20): sized, next-snapshot, no fill_mode. The V5/e2
#: checks at a size other than 1 run on NFL, since weather is size 1 only.
NFL_DT = {"anchor": "kickoff", "offset_s": -7200, "quote_max_age_s": 120}
NFL_PK = _Packets(facts={"P001": "nfl", "P002": "nfl", "T001": "nfl"},
                  terms_unverified={"nfl": False})  # fmt: skip


def _nfl_spec(**over: Any) -> dict[str, Any]:
    """The baseline in NFL's canonical shape (its trade_rule without a fill_mode)."""
    return _spec(**{"domain": "nfl", "decision_time": dict(NFL_DT),
                    "trade_rule": {"size": 1, "fee": "kalshi_fee_cents(ask,size)",
                                   "slippage_c": 1, **TERMS}, **over})  # fmt: skip


def _nfl_problems(spec: Mapping[str, Any]) -> list[str]:
    return _problems(spec, packets=NFL_PK)


def test_baseline_spec_has_no_problems() -> None:
    assert _problems(_spec()) == []


def test_fakes_satisfy_the_protocols() -> None:
    assert isinstance(PK, hs.PacketIndexLike)
    assert isinstance(GY, hs.GraveyardIndexLike)


def test_scanned_fields_and_columns_are_pinned_by_value() -> None:
    # The parametrized tests iterate these tuples; pin them here so dropping an entry
    # cannot silently drop its own test.
    assert hs.PROSE_FIELDS == (
        "mechanism", "counterparty", "why_not_arbitraged", "second_cell_prediction",
        "falsifier", "rationale",
    )  # fmt: skip
    assert hs.EFFECT_COLUMNS == (
        "n_clusters", "sd_c", "alpha", "n_for_target", "date_reached", "decidable"
    )  # fmt: skip


def test_problem_code_splits_on_first_colon() -> None:
    assert hs.problem_code("UNCITED_NUMBER:40") == "UNCITED_NUMBER"
    assert hs.problem_code("WARN_GRAVEYARD_MECHANISM:a:b") == "WARN_GRAVEYARD_MECHANISM"


def test_refusals_drop_only_warnings() -> None:
    assert hs.refusals(["WARN_GRAVEYARD_MECHANISM:x", "UNIT_STAT:y"]) == ["UNIT_STAT:y"]
    assert hs.refusals(["WARN_GRAVEYARD_MECHANISM:x"]) == []


# ── V1: every number is cited, every cite resolves in the SAME domain ─────────


@pytest.mark.parametrize("field", list(hs.PROSE_FIELDS))
def test_v1_uncited_number_in_each_prose_field_is_refused(field: str) -> None:
    problems = _problems(_spec(**{field: "Rungs crossed 24 times."}))
    assert "UNCITED_NUMBER:24" in problems


@pytest.mark.parametrize("field", list(hs.PROSE_FIELDS))
def test_v1_cited_number_in_each_prose_field_is_accepted(field: str) -> None:
    assert _problems(_spec(**{field: "Rungs crossed 24 times (P001)."})) == []


def test_v1_cite_counts_only_for_its_own_sentence() -> None:
    problems = _problems(_spec(mechanism="Rungs crossed 24 times (P001). Spread was 3 cents."))
    assert "UNCITED_NUMBER:3" in problems
    assert "UNCITED_NUMBER:24" not in problems


def test_v1_newline_ends_a_sentence() -> None:
    problems = _problems(_spec(mechanism="Rungs crossed 24 times (P001)\nSpread was 3 cents"))
    assert "UNCITED_NUMBER:3" in problems


def test_v1_semicolon_ends_a_sentence() -> None:
    problems = _problems(_spec(mechanism="Crossed 24 times (P001); spread 3 cents"))
    assert "UNCITED_NUMBER:3" in problems


def test_v1_decimal_point_does_not_split_a_sentence() -> None:
    assert _problems(_spec(mechanism="The spread is 2.5 cents (P001).")) == []
    problems = _problems(_spec(mechanism="The spread is 2.5 cents."))
    assert "UNCITED_NUMBER:2.5" in problems


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("Seen 2,305 quotes.", "2,305"),
        ("Fill rate .5 of quotes.", ".5"),
        ("A 95% bound.", "95"),
        ("Lag of -3 seconds.", "3"),
        ("Section §3 says 7 things.", "7"),
        ("Seen on 2026-10-01.", "2026"),
    ],
)
def test_v1_number_shapes_are_detected(text: str, value: str) -> None:
    assert f"UNCITED_NUMBER:{value}" in _problems(_spec(mechanism=text))


@pytest.mark.parametrize(
    "text",
    [
        "Series KXHIGHCHI and ADR-031 and rule v1.",
        "Ticker B75.5 and T-2h and H3 and x_2.",
        "Facts P001 and T001 are the record.",
        "Hash #12 is a label.",
        "See §3 for terms.",
        "Strike T74 and P12 are cells, not cites.",
    ],
)
def test_v1_identifier_digits_are_not_numbers(text: str) -> None:
    assert _problems(_spec(mechanism=text)) == []


def test_v1_unknown_cite_is_unresolved_and_does_not_cite() -> None:
    problems = _problems(_spec(mechanism="Crossed 24 times (P999)."))
    assert "UNRESOLVED_CITE:P999" in problems
    assert "UNCITED_NUMBER:24" in problems


def test_v1_cite_from_another_domain_does_not_resolve() -> None:
    problems = _problems(_spec(mechanism="Crossed 24 times (P101)."))
    assert "UNRESOLVED_CITE:P101" in problems
    assert "UNCITED_NUMBER:24" in problems


def test_v1_unresolved_cite_without_numbers_is_still_refused() -> None:
    assert "UNRESOLVED_CITE:T999" in _problems(_spec(falsifier="Terms T999 say otherwise."))


def test_v1_terms_cite_resolves() -> None:
    assert _problems(_spec(mechanism="The cap is 76 (T001).")) == []


def test_v1_non_string_prose_is_scanned_as_json() -> None:
    assert "UNCITED_NUMBER:7" in _problems(_spec(mechanism=["seven is 7"]))
    assert _problems(_spec(mechanism=["seven is 7 (P001)"])) == []


def test_v1_absent_prose_field_is_not_a_problem() -> None:
    spec = _spec()
    del spec["falsifier"]
    assert _problems(spec) == []


def test_v1_numbers_entry_without_cite_is_uncited() -> None:
    assert "UNCITED_NUMBER:40" in _problems(_spec(numbers=[{"value": 40}]))
    assert "UNCITED_NUMBER:40" in _problems(_spec(numbers=[{"value": 40, "cite": ""}]))


def test_v1_numbers_entry_with_unknown_cite_is_unresolved() -> None:
    assert "UNRESOLVED_CITE:P404" in _problems(_spec(numbers=[{"value": 40, "cite": "P404"}]))
    assert "UNRESOLVED_CITE:P101" in _problems(_spec(numbers=[{"value": 40, "cite": "P101"}]))


def test_v1_numbers_cite_must_be_a_bare_id() -> None:
    problems = _problems(_spec(numbers=[{"value": 40, "cite": "P001 and more"}]))
    assert "UNRESOLVED_CITE:P001 and more" in problems


def test_v1_two_digit_ids_are_not_cites_even_if_a_packet_had_them() -> None:
    packets = _Packets(
        facts={"P001": "weather", "P002": "weather", "T001": "weather", "P01": "weather",
               "T01": "weather"},
        terms_unverified={"weather": False},
    )  # fmt: skip
    problems = _problems(_spec(numbers=[{"value": 40, "cite": "P01"}]), packets=packets)
    assert "UNRESOLVED_CITE:P01" in problems
    problems = _problems(_spec(venue_terms_checked=["T01"]), packets=packets)
    assert "VENUE_TERMS_UNVERIFIED" in _codes(problems)
    assert _problems(_spec(), packets=packets) == []


def test_v1_numbers_not_a_list_or_item_not_a_mapping_is_refused() -> None:
    assert "UNCITED_NUMBER" in _codes(_problems(_spec(numbers={"value": 40})))
    assert "UNCITED_NUMBER" in _codes(_problems(_spec(numbers=[40])))


def test_v1_numbers_absent_is_accepted() -> None:
    spec = _spec()
    del spec["numbers"]
    assert _problems(spec) == []


def test_v1_structured_numbers_are_exempt() -> None:
    # trade_rule.size, target_effect_c, dates, quote_max_age_s and signal.logic are not
    # scanned: they are structured fields (or in the fingerprint), never prose claims.
    assert _nfl_problems(_nfl_spec(target_effect_c=4.0, trade_rule={"size": 3, **TERMS})) == []


# ── V2: graveyard fingerprint refuses; a mechanism match only warns ──────────


def test_v2_fingerprint_in_graveyard_is_refused() -> None:
    fp = hs.spec_fingerprint(_spec())
    problems = _problems(_spec(), graveyard=_Graveyard(fingerprints=frozenset({fp})))
    assert problems == [f"GRAVEYARD_FINGERPRINT:{fp}"]


def test_v2_other_fingerprint_is_accepted() -> None:
    fp = hs.spec_fingerprint(_spec(bar={"name": "x", "test": "bootstrap_t", "lb_gt_c": 0.0}))
    assert _problems(_spec(), graveyard=_Graveyard(fingerprints=frozenset({fp}))) == []


def test_v2_fingerprint_uses_window_ids_passed_through() -> None:
    fp = hs.spec_fingerprint(_spec(), window_id="wx-2026-10")
    gy = _Graveyard(fingerprints=frozenset({fp}))
    assert _problems(_spec(), graveyard=gy) == []
    problems = hs.spec_problems(_spec(), PK, gy, window_id="wx-2026-10")
    assert problems == [f"GRAVEYARD_FINGERPRINT:{fp}"]


def test_v2_mechanism_match_is_a_warning_not_a_refusal() -> None:
    key = hs.mechanism_key(_spec()["mechanism"])
    problems = _problems(_spec(), graveyard=_Graveyard(mechanism_keys={key: "hunt-h1"}))
    assert problems == ["WARN_GRAVEYARD_MECHANISM:hunt-h1"]
    assert hs.refusals(problems) == []


def test_v2_mechanism_key_normalises_case_space_and_punctuation() -> None:
    a = hs.mechanism_key("A stale  maker quote, survives!")
    assert a == hs.mechanism_key("a stale maker quote survives")
    assert a != hs.mechanism_key("a stale maker quote dies")
    assert len(a) == 64


def test_v2_mechanism_key_of_another_mechanism_does_not_warn() -> None:
    key = hs.mechanism_key("something else entirely")
    assert _problems(_spec(), graveyard=_Graveyard(mechanism_keys={key: "x"})) == []


def test_v2_fingerprint_ignores_prose_and_changes_with_trade_fields() -> None:
    base = hs.spec_fingerprint(_spec())
    assert hs.spec_fingerprint(_spec(mechanism="other", name="other")) == base
    assert hs.spec_fingerprint(_spec(target_effect_c=1.0, detectable_effect=[])) == base
    assert hs.spec_fingerprint(_spec(trade_rule={"size": 2})) != base
    assert hs.spec_fingerprint(_spec(domain="nfl")) != base
    assert hs.spec_fingerprint(_spec(), window_id="w") != base
    assert hs.spec_fingerprint(_spec(), season_id="s") != base


def test_v2_fingerprint_drops_rule_digest_and_ignores_key_order() -> None:
    base = hs.spec_fingerprint(_spec())
    sig = {"kind": "rule_ref", "rule_ref": RULE_REF, "logic": "running max >= floor + 2"}
    assert hs.spec_fingerprint(_spec(signal={**sig, "rule_digest": "ab" * 32})) == base
    reordered = dict(reversed(list(_spec().items())))
    assert hs.spec_fingerprint(reordered) == base


def test_v2_fingerprint_is_the_verdicts_subject_fingerprint() -> None:
    from sibyl.research.verdicts import subject_fingerprint

    spec = _spec()
    expected = subject_fingerprint(
        subject_kind="hunt_spec", domain="weather", definition=hs.fingerprint_definition(spec)
    )
    assert hs.spec_fingerprint(spec) == expected
    definition = hs.fingerprint_definition(spec)
    assert set(definition) == set(hs.TRADE_FIELDS) | {"window_id", "season_id", "kind"}
    # The harness's validate-kind definition (hunt.fingerprint_definition kind="validate").
    assert definition["kind"] == "validate"


# ── the generator fingerprint's owner is hunt (audit gap 11) ──────────────────────
# The ledger's charge rows carry the GENERATOR fingerprint (window-agnostic: window_id and
# season_id None) so the packet's graveyard can bury a charged idea at V2. hunt owns the
# code (the import direction is hunt_spec -> hunt); hunt_spec.spec_fingerprint delegates.
# The VALUES are pinned: computed from origin/main's bytes (92ff82e94) before the move.
_FIXTURES = Path(__file__).resolve().parent / "fixtures"


def _pinned_specs() -> dict[str, dict[str, Any]]:
    w43 = json.loads((_FIXTURES / "hunt_weather_w43_attempt3" / "specs.json").read_text())
    g1 = json.loads((_FIXTURES / "hunt_g1_train_clusters" / "clusters.json").read_text())
    g2 = json.loads((_FIXTURES / "hunt_g2_train_clusters" / "clusters.json").read_text())
    return {
        "W43_G1": w43["specs"]["G1"],
        "W43_G2": w43["specs"]["G2"],
        "G1_TRAIN": g1["spec"],
        "G2_TRAIN": g2["spec"],
    }


#: name -> (window-agnostic fp, fp at window_id="w1", season_id="s1")
GENERATOR_FP_PINS = {
    "W43_G1": (
        "68cf4770efe4a267d0e80f4a883842d779887afcc1949c59c5bfb95eecc56de5",
        "ec465b38ddcea8a445574b26014a2e5dac4ba9aacd1ef1d86f4a6f9c9c2186c3",
    ),
    "W43_G2": (
        "2d35be4cef4cecfc37c1e2d9b732cc865788eb9fb79bb4b05dcd23750c4d5cf6",
        "8e94976ffdfe67bc079d30f6b8409576a50d620f9e1c38fb98cb708f33bda03b",
    ),
    "G1_TRAIN": (
        "721aafd960c114d73c64706364b07690ae9900a789552fd12cb4b90936ca5e5d",
        "6269657d5f37662a879bb78ab5394bbfd149ae9070bbff867dfbf946324bab68",
    ),
    "G2_TRAIN": (
        "10a81acb6635ee2fa4882264ac377221ac43c5635009b08283b8899d3e1f5ec6",
        "432236c266b8df8a7e5257bb474b247014f58214d28c2365e8703105846472b3",
    ),
}


@pytest.mark.parametrize("name", sorted(GENERATOR_FP_PINS))
def test_gap11_the_generator_fingerprint_values_did_not_move(name: str) -> None:
    spec = _pinned_specs()[name]
    agnostic, scoped = GENERATOR_FP_PINS[name]
    assert hs.spec_fingerprint(spec) == agnostic
    assert hs.spec_fingerprint(spec, window_id="w1", season_id="s1") == scoped
    assert hunt.generator_fingerprint(spec) == agnostic


def _variants() -> list[dict[str, Any]]:
    base = _spec()
    return [
        base,
        *_pinned_specs().values(),
        {**base, "bar": {**base["bar"], "lb_gt_c": 3.0}},  # an integral float
        {**base, "population": {"view": "  a   <=  120 "}},  # whitespace runs
        {**base, "signal": "not a mapping"},
        {k: v for k, v in base.items() if k != "trade_rule"},
        {**base, "name": "renamed", "mechanism": "other prose"},
    ]


@pytest.mark.parametrize("i", range(len(_variants())))
@pytest.mark.parametrize("scope", [(None, None), ("w1", None), (None, "s1"), ("w1", "s1")])
def test_gap11_hunt_owns_the_generator_fingerprint(i: int, scope: tuple[Any, Any]) -> None:
    spec = _variants()[i]
    w, s = scope
    assert hunt.generator_fingerprint(spec, window_id=w, season_id=s) == hs.spec_fingerprint(
        spec, window_id=w, season_id=s
    )
    assert hunt.generator_fingerprint_definition(
        spec, window_id=w, season_id=s
    ) == hs.fingerprint_definition(spec, window_id=w, season_id=s)


_LEAF = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(-(10**6), 10**6),
    st.floats(allow_nan=False, allow_infinity=False),
    st.text(max_size=12),
)
_JSONISH = st.recursive(
    _LEAF,
    lambda inner: (
        st.lists(inner, max_size=3) | st.dictionaries(st.text(max_size=6), inner, max_size=3)
    ),
    max_leaves=12,
)


@settings(max_examples=150, deadline=None)
@given(
    fields=st.dictionaries(st.sampled_from([*hs.TRADE_FIELDS, "name", "mechanism"]), _JSONISH),
    window=st.one_of(st.none(), st.text(max_size=8)),
)
def test_gap11_hunt_and_hunt_spec_agree_on_any_spec(fields: dict[str, Any], window: Any) -> None:
    assert hunt.generator_fingerprint(fields, window_id=window) == hs.spec_fingerprint(
        fields, window_id=window
    )


def test_gap11_hunt_spec_delegates_rather_than_copies() -> None:
    """One owner: hunt_spec's fingerprint functions call hunt's (no second body to drift)."""
    src = inspect.getsource(hs.fingerprint_definition) + inspect.getsource(hs.spec_fingerprint)
    assert "hunt.generator_fingerprint" in src
    assert "TRADE_FIELDS" not in src and "_canonical_value(" not in src


def test_gap11_the_ledger_key_is_window_agnostic() -> None:
    """Ruling (c): the key the charge rows carry is the generator fingerprint at window_id
    None, season_id None, exactly what V2 checks (the cycle passes no window)."""
    spec = _spec()
    assert hunt.generator_fingerprint(spec) == hs.spec_fingerprint(spec)
    assert hunt.generator_fingerprint(spec) != hs.spec_fingerprint(spec, window_id="w1")
    assert hunt.generator_fingerprint(spec) != hs.spec_fingerprint(spec, season_id="s1")


def test_canonical_spec_json_is_sorted_compact_and_unicode() -> None:
    text = hs.canonical_spec_json({"b": 1, "a": "×"})
    assert text == '{"a":"×","b":1}'


# ── V3: inspired_by_data_seen is a list of {start, end} ISO dates ─────────────


@pytest.mark.parametrize(
    "seen",
    [
        [],
        [{"start": "2026-09-01", "end": "2026-09-01"}],
        [{"start": "2026-09-01", "end": "2026-09-30", "what": "quotes"}],
    ],
)
def test_v3_ranges_are_accepted(seen: list[Any]) -> None:
    assert _problems(_spec(provenance={"inspired_by_data_seen": seen})) == []


@pytest.mark.parametrize(
    "seen",
    [
        ["data.md §1 weather (2,305 afternoon quotes)"],
        [{"start": "2026-09-01"}],
        [{"end": "2026-09-01"}],
        [{"start": "2026-09-30", "end": "2026-09-01"}],
        [{"start": "20260901", "end": "20260930"}],
        [{"start": "2026-09-01T00:00", "end": "2026-09-30"}],
        [{"start": "2026-02-30", "end": "2026-03-01"}],
        [{"start": 20260901, "end": "2026-09-30"}],
        "2026-09-01..2026-09-30",
        {"start": "2026-09-01", "end": "2026-09-30"},
        None,
    ],
)
def test_v3_non_ranges_are_refused(seen: Any) -> None:
    assert "SEEN_NOT_A_RANGE" in _codes(
        _problems(_spec(provenance={"inspired_by_data_seen": seen}))
    )


def test_v3_missing_provenance_or_field_is_refused() -> None:
    spec = _spec()
    del spec["provenance"]
    assert "SEEN_NOT_A_RANGE" in _codes(_problems(spec))
    assert "SEEN_NOT_A_RANGE" in _codes(_problems(_spec(provenance={"generator": "x"})))
    assert "SEEN_NOT_A_RANGE" in _codes(_problems(_spec(provenance="x")))


def test_v3_one_bad_item_among_good_is_refused() -> None:
    seen = [{"start": "2026-09-01", "end": "2026-09-30"}, "bare string"]
    assert "SEEN_NOT_A_RANGE" in _codes(
        _problems(_spec(provenance={"inspired_by_data_seen": seen}))
    )


# ── V4: unit.stat is ratio_per_contract; unit.cluster is non-empty ────────────


@pytest.mark.parametrize(
    "unit",
    [
        {"stat": "net_pnl_cents_per_cluster", "cluster": "g"},
        {"stat": "mean_of_means", "cluster": "g"},
        {"cluster": "g"},
        {"stat": "RATIO_PER_CONTRACT", "cluster": "g"},
    ],
)
def test_v4_wrong_stat_is_refused(unit: dict[str, Any]) -> None:
    assert "UNIT_STAT" in _codes(_problems(_spec(unit=unit)))


@pytest.mark.parametrize("cluster", ["", "   ", None, 3])
def test_v4_empty_cluster_is_refused(cluster: Any) -> None:
    unit = {"stat": "ratio_per_contract", "cluster": cluster}
    assert _codes(_problems(_spec(unit=unit))) == {"UNIT_CLUSTER"}


def test_v4_missing_or_non_mapping_unit_is_refused() -> None:
    spec = _spec()
    del spec["unit"]
    assert {"UNIT_STAT", "UNIT_CLUSTER"} <= _codes(_problems(spec))
    assert {"UNIT_STAT", "UNIT_CLUSTER"} <= _codes(_problems(_spec(unit="ratio_per_contract")))


def test_v4_right_stat_with_cluster_is_accepted() -> None:
    assert _problems(_spec(unit={"stat": "ratio_per_contract", "cluster": "cluster_key"})) == []


@pytest.mark.parametrize("cluster", ["event_ticker", "game", "cluster_key ", "CLUSTER_KEY"])
def test_v4_a_weather_cluster_other_than_the_stamped_key_is_refused(cluster: str) -> None:
    # the harness counts wx_quotes.cluster_key (hunt_weather.build_view): any other
    # declared unit names a count nothing checks
    unit = {"stat": "ratio_per_contract", "cluster": cluster}
    assert _codes(_problems(_spec(unit=unit))) == {"UNIT_CLUSTER"}


def test_v4_the_weather_pin_is_weather_only() -> None:
    unit = {"stat": "ratio_per_contract", "cluster": "game"}
    assert "UNIT_CLUSTER" not in _codes(_problems(_spec(domain="nfl", unit=unit)))
    assert hs.WEATHER_CLUSTER == "cluster_key"


# ── V5: target_effect_c in (0, 5.0] and under the feasibility cap ─────────────


@pytest.mark.parametrize("target", [5.0, 5, 0.01, 1e-9])
def test_v5_target_inside_cap_is_accepted(target: float) -> None:
    assert _problems(_spec(target_effect_c=target)) == []


@pytest.mark.parametrize(
    "target", [5.01, 0, 0.0, -1.0, True, "2", None, float("nan"), float("inf")]
)
def test_v5_target_outside_cap_is_refused(target: Any) -> None:
    assert "TARGET_CAP" in _codes(_problems(_spec(target_effect_c=target)))


def test_v5_missing_target_is_refused() -> None:
    spec = _spec()
    del spec["target_effect_c"]
    assert "TARGET_CAP" in _codes(_problems(spec))


def _band(hi: int, lo: int = 40, size: int = 1) -> dict[str, Any]:
    return {
        "calibration": {"price_band": [lo, hi], "rho": 0.0, "trades_per_cluster": 1},
        "trade_rule": {
            "size": size,
            "fee": "kalshi_fee_cents(ask,size)",
            "slippage_c": 1,
            **(WX_TR if size == 1 else TERMS),
        },
    }


def test_v5_feasibility_cap_from_both_sides() -> None:
    # hi=94: fee = ceil(7*94*6/10000) = 1, so cap = 100 - 94 - 1 - 1 = 4.
    assert _problems(_spec(target_effect_c=4.0, **_band(94))) == []
    assert "TARGET_INFEASIBLE" in _codes(_problems(_spec(target_effect_c=4.01, **_band(94))))
    # hi=93: cap = 5, the plausibility cap binds.
    assert _problems(_spec(target_effect_c=5.0, **_band(93))) == []


def test_v5_feasibility_uses_band_top_not_bottom() -> None:
    assert "TARGET_INFEASIBLE" in _codes(_problems(_spec(target_effect_c=4.5, **_band(94, lo=10))))


def test_v5_feasibility_fee_is_per_contract_at_the_declared_size() -> None:
    # hi=50, size 1: fee = ceil(7*50*50/10000) = ceil(1.75) = 2 -> cap 47.
    # hi=96, size 10: fee = ceil(7*10*96*4/10000) = ceil(2.688) = 3 -> 0.3/contract,
    # cap = 100 - 96 - 0.3 - 1 = 2.7; at size 1 the fee is 1 and cap is 2.
    assert _nfl_problems(_nfl_spec(target_effect_c=2.7, **_band(96, size=10))) == []
    assert "TARGET_INFEASIBLE" in _codes(
        _nfl_problems(_nfl_spec(target_effect_c=2.71, **_band(96, size=10)))
    )
    assert _problems(_spec(target_effect_c=2.0, **_band(96, size=1))) == []
    assert "TARGET_INFEASIBLE" in _codes(
        _problems(_spec(target_effect_c=2.01, **_band(96, size=1)))
    )


def test_v5_missing_calibration_or_price_band_is_refused() -> None:
    # The harness's calibration_key raises "calibration.price_band [lo, hi] is required" at
    # freeze, so the generator stage refuses it first (fix_A item 7: refused, not KeyError).
    spec = _spec(target_effect_c=5.0)
    del spec["calibration"]
    assert "CALIBRATION" in _codes(_problems(spec))
    problems = _problems(_spec(calibration={"rho": 0.0, "trades_per_cluster": 1}))
    assert "CALIBRATION" in _codes(problems)
    assert "CALIBRATION" in _codes(_problems(_spec(calibration=[40, 60])))


@pytest.mark.parametrize(
    "band", [[40], [40, 60, 70], ["40", "60"], [60, 40], [0, 60], [40, 100], [True, 60], "40-60"]
)
def test_v5_malformed_price_band_is_refused(band: Any) -> None:
    cal = {"price_band": band}
    assert "CALIBRATION" in _codes(_problems(_spec(calibration=cal)))


@pytest.mark.parametrize("size", [0, -1, 1.5, True, "1"])
def test_v5_malformed_size_under_a_band_is_refused(size: Any) -> None:
    rule = {"size": size}
    assert "TRADE_RULE" in _codes(_problems(_spec(trade_rule=rule)))


def test_v5_band_edges_1_and_99_are_valid() -> None:
    assert _problems(_spec(target_effect_c=0.01, **_band(1, lo=1))) == []
    assert "TARGET_INFEASIBLE" in _codes(_problems(_spec(target_effect_c=0.01, **_band(99))))


# ── V6: detectable_effect rows; a decidable row; the 50-cluster floor ─────────


def _row(**over: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "n_clusters": 60,
        "sd_c": 4.2,
        "alpha": 0.0304,
        "n_for_target": 55,
        "date_reached": "2026-11-30",
        "decidable": True,
    }
    row.update(over)
    return row


@pytest.mark.parametrize("col", list(hs.EFFECT_COLUMNS))
def test_v6_missing_column_is_refused(col: str) -> None:
    row = _row()
    del row[col]
    assert "DETECTABLE_EFFECT" in _codes(_problems(_spec(detectable_effect=[row, _row()])))


def test_v6_floor_from_both_sides_on_n_for_target() -> None:
    assert _problems(_spec(detectable_effect=[_row(n_for_target=50)])) == []
    assert "CLUSTER_FLOOR" in _codes(_problems(_spec(detectable_effect=[_row(n_for_target=49)])))


def test_v6_floor_from_both_sides_on_n_clusters() -> None:
    assert _problems(_spec(detectable_effect=[_row(n_clusters=50, n_for_target=50)])) == []
    problems = _problems(_spec(detectable_effect=[_row(n_clusters=49, n_for_target=50)]))
    assert "CLUSTER_FLOOR" in _codes(problems)


def test_v6_floor_applies_only_to_decidable_rows() -> None:
    rows = [_row(), _row(n_for_target=10, n_clusters=10, decidable=False)]
    assert _problems(_spec(detectable_effect=rows)) == []


def test_v6_floor_on_any_decidable_row() -> None:
    rows = [_row(), _row(n_for_target=49)]
    assert "CLUSTER_FLOOR" in _codes(_problems(_spec(detectable_effect=rows)))


@pytest.mark.parametrize("decidable", [False, "marginal", "true", 1, None])
def test_v6_no_decidable_row_is_refused(decidable: Any) -> None:
    problems = _problems(_spec(detectable_effect=[_row(decidable=decidable)]))
    assert "DETECTABLE_EFFECT" in _codes(problems)


@pytest.mark.parametrize("value", [[], None, "rows", {"n_clusters": 60}])
def test_v6_empty_or_non_list_table_is_refused(value: Any) -> None:
    assert "DETECTABLE_EFFECT" in _codes(_problems(_spec(detectable_effect=value)))


def test_v6_marginal_beside_a_decidable_row_is_refused() -> None:
    # PLAN §4's example writes decidable: "marginal"; the harness reads it as not
    # decidable. The addendum asks for a bool, so a non-bool is refused, not reinterpreted.
    rows = [_row(), _row(decidable="marginal")]
    assert "DETECTABLE_EFFECT" in _codes(_problems(_spec(detectable_effect=rows)))


def test_v6_non_mapping_row_is_refused() -> None:
    assert "DETECTABLE_EFFECT" in _codes(_problems(_spec(detectable_effect=[_row(), 50])))


@pytest.mark.parametrize(
    "over",
    [
        {"n_for_target": 55.0},
        {"n_for_target": True},
        {"n_clusters": "60"},
        {"sd_c": 0},
        {"sd_c": -1.0},
        {"sd_c": "4"},
        {"alpha": 0},
        {"alpha": 1},
        {"alpha": True},
        {"date_reached": "2026-11-31"},
        {"date_reached": "Nov 30"},
        {"date_reached": 20261130},
    ],
)
def test_v6_bad_column_types_are_refused(over: dict[str, Any]) -> None:
    assert "DETECTABLE_EFFECT" in _codes(_problems(_spec(detectable_effect=[_row(**over)])))


@pytest.mark.parametrize(
    "over",
    [{"sd_c": 1e-9}, {"alpha": hunt.alpha_i(1)}, {"alpha": hs.SLOT_ALPHAS[-1]}, {"sd_c": 3}],
)
def test_v6_column_values_inside_bounds_are_accepted(over: dict[str, Any]) -> None:
    assert _problems(_spec(detectable_effect=[_row(**over)])) == []


# ── V7: domain, version, single test, no incumbent, verified venue terms ──────


@pytest.mark.parametrize("domain", sorted(hs.HUNT_DOMAINS))
def test_v7_every_closed_domain_is_known(domain: str) -> None:
    packets = _Packets(
        facts={"P001": domain, "P002": domain, "T001": domain},
        terms_unverified={domain: False},
    )
    if domain == "weather":
        assert _problems(_spec(), packets=packets) == []
    elif domain == "nfl":
        assert _problems(_nfl_spec(), packets=packets) == []
    elif domain == "crypto":
        # the weather fixture's seen-range 2026-09-01..2026-09-30 is inside the CRYPTO
        # holdout: a crypto spec naming it is refused by the steering ban (PR #2758 fold 2)
        assert _codes(_problems(_spec(domain=domain), packets=packets)) == {
            "DECISION_TIME", "CRYPTO_HOLDOUT_STEERING"}  # fmt: skip
        train = {"provenance": {"generator": "g", "parents": [], "inspired_by_data_seen": [
            {"start": "2025-09-01", "end": "2025-09-30", "what": "x"}]}}  # fmt: skip
        assert _codes(_problems(_spec(domain=domain, **train), packets=packets)) == {
            "DECISION_TIME"}  # fmt: skip
    else:  # a closed-set domain with no canonical decision_time shape (PLAN §20)
        assert _codes(_problems(_spec(domain=domain), packets=packets)) == {"DECISION_TIME"}


@pytest.mark.parametrize("domain", ["nfl_props", "meta", "", None, "Weather"])
def test_v7_unknown_domain_is_refused(domain: Any) -> None:
    assert "DOMAIN" in _codes(_problems(_spec(domain=domain)))


@pytest.mark.parametrize("version", ["hunt-spec-0", "hunt-spec-2", None, ""])
def test_v7_wrong_spec_version_is_refused(version: Any) -> None:
    assert "SPEC_VERSION" in _codes(_problems(_spec(spec_version=version)))


@pytest.mark.parametrize("test", ["bootstrap_t", "exact_binomial_failure_bound"])
def test_v7_each_single_test_is_accepted(test: str) -> None:
    bar = {"name": "venue-net-v1", "test": test, "lb_gt_c": 0.0}
    assert _problems(_spec(bar=bar)) == []


@pytest.mark.parametrize(
    "test",
    [
        "exact_binomial_failure_bound + bootstrap_t_on_margin",
        ["bootstrap_t"],
        ["bootstrap_t", "exact_binomial_failure_bound"],
        "t_test",
        None,
    ],
)
def test_v7_compound_or_unknown_test_is_refused(test: Any) -> None:
    bar = {"name": "venue-net-v1", "test": test, "lb_gt_c": 0.0}
    assert "BAR_TEST" in _codes(_problems(_spec(bar=bar)))


@pytest.mark.parametrize("bar", [{}, None, "venue-net-v1", ["bootstrap_t"]])
def test_v7_missing_bar_is_refused(bar: Any) -> None:
    assert {"BAR_MISSING", "BAR_TEST"} <= _codes(_problems(_spec(bar=bar)))


@pytest.mark.parametrize("key", ["incumbent", "vs_model", "baseline_model"])
def test_v7_incumbent_bar_is_refused(key: str) -> None:
    bar = {"name": "x", "test": "bootstrap_t", "lb_gt_c": 0.0, key: "v7"}
    assert _codes(_problems(_spec(bar=bar))) == {"BAR_INCUMBENT"}


@pytest.mark.parametrize("checked", [True, ["T001"]])
def test_v7_venue_terms_checked_true_or_resolving_t_cites_is_accepted(checked: Any) -> None:
    assert _problems(_spec(venue_terms_checked=checked)) == []


@pytest.mark.parametrize(
    "checked",
    [
        False,
        None,
        [],
        {"source": "x"},
        "T001",
        ["P001"],
        ["T999"],
        ["T001", "T999"],
        1,
    ],
)
def test_v7_venue_terms_unchecked_is_refused(checked: Any) -> None:
    assert "VENUE_TERMS_UNVERIFIED" in _codes(_problems(_spec(venue_terms_checked=checked)))


def test_v7_venue_terms_cite_from_another_domain_is_refused() -> None:
    packets = _Packets(facts={"P001": "weather", "P002": "weather", "T001": "nfl"})
    problems = _problems(_spec(venue_terms_checked=["T001"], mechanism="x"), packets=packets)
    assert "VENUE_TERMS_UNVERIFIED" in _codes(problems)


@pytest.mark.parametrize(
    "ref",
    [
        "sibyl.research.hunt_rules:no_such_rule",
        "sibyl.research.hunt_rules:",
        "sibyl.research.hunt_rules:Band_ttc_side",
        "m:f",
        "sibyl_hunt.rules.weather:certain_cell",
        "band_ttc_side",
        None,
        3,
    ],
)
def test_v7_rule_ref_outside_the_catalog_is_refused(ref: Any) -> None:
    sig = {"kind": "rule_ref", "rule_ref": ref, "logic": "x"}
    problems = _problems(_spec(signal=sig))
    assert [hs.problem_code(p) for p in problems] == ["RULE_REF"], problems


@pytest.mark.parametrize("entry", hunt_rules.catalog(), ids=lambda e: e["name"])
def test_v7_every_catalog_rule_ref_is_accepted(entry: dict[str, Any]) -> None:
    """V7 checks the name only; params (absent here) bind in the cycle's train_check."""
    sig = {"kind": "rule_ref", "rule_ref": entry["rule_ref"], "logic": "x"}
    assert _problems(_spec(signal=sig)) == []


@pytest.mark.parametrize(
    ("signal", "step"),
    [
        ({"kind": "rule_ref", "logic": "x"}, "presence"),  # missing
        ({"kind": "rule_ref", "rule_ref": None, "logic": "x"}, "presence"),  # wrong type
        ({"kind": "rule_ref", "rule_ref": 3, "logic": "x"}, "presence"),  # wrong type
        ({"kind": "rule_ref", "rule_ref": "  ", "logic": "x"}, "presence"),  # blank
        ({"kind": "rule_ref", "rule_ref": "sibyl.research.hunt_rules:no_such_rule"}, "catalog"),
        ({"kind": "rule_ref", "rule_ref": "m:f", "logic": "x"}, "catalog"),
    ],
)
def test_v7_rule_ref_is_one_check_in_two_steps_with_one_problem(
    signal: dict[str, Any], step: str
) -> None:
    """tau 00:08: the presence step (freeze parity, audit #12) runs first; only a well-typed
    rule_ref reaches the catalog step, so every bad rule_ref is exactly ONE RULE_REF."""
    problems = _problems(_spec(signal=signal))
    assert [hs.problem_code(p) for p in problems] == ["RULE_REF"], problems
    presence = "is not a non-empty string" in problems[0]
    assert presence is (step == "presence"), problems
    assert hs._rule_ref_problems(signal) == ([] if step == "presence" else problems)


def test_v7_a_catalog_rule_ref_has_zero_rule_ref_problems_and_absent_still_refuses_rule_for() -> (
    None
):
    sig = {"kind": "rule_ref", "rule_ref": "sibyl.research.hunt_rules:band_ttc_side", "logic": "x"}
    assert (
        hs._rule_ref_problems(sig) == [] and hs._freeze_parity_v7_problems(_spec(signal=sig)) == []
    )
    with pytest.raises(hunt.SpecRefused, match="^RULE_REF:"):
        hunt_rules.rule_for(_spec(signal={"kind": "rule_ref", "logic": "x"}))


def _imported_modules(module: Any) -> set[str]:
    """Every module ``module``'s source imports, anywhere in the file (function-local and
    TYPE_CHECKING imports included), parsed from its AST: ``from a import b`` yields both
    ``a`` and ``a.b``; a relative import resolves against the module's package."""
    path = Path(module.__file__)
    package = module.__name__.rpartition(".")[0]
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(), filename=str(path))):
        if isinstance(node, ast.Import):
            found |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                parent = package.rsplit(".", node.level - 1)[0]
                base = f"{parent}.{base}" if base else parent
            found.add(base)
            found |= {f"{base}.{a.name}" for a in node.names}
    return found


def test_import_graph_hunt_spec_to_hunt_rules_has_no_cycle() -> None:
    """V7 imports hunt_rules; hunt_rules must not import hunt_spec, and hunt (which both
    import) must import neither."""
    ours = _imported_modules(hs)
    assert "sibyl.research.hunt_rules" in ours  # the parser sees the edge V7 adds
    assert "sibyl.research.hunt_spec" not in _imported_modules(hunt_rules)
    theirs = _imported_modules(hunt)
    assert "sibyl.research.hunt" in _imported_modules(hunt_rules)  # control: parsed
    assert not {"sibyl.research.hunt_rules", "sibyl.research.hunt_spec"} & theirs


def test_v7_unverified_terms_card_refuses_even_when_checked() -> None:
    packets = _Packets(terms_unverified={"weather": True})
    assert "VENUE_TERMS_UNVERIFIED" in _codes(_problems(_spec(), packets=packets))


def test_v7_domain_missing_from_terms_map_is_unverified() -> None:
    packets = _Packets(terms_unverified={})
    assert "VENUE_TERMS_UNVERIFIED" in _codes(_problems(_spec(), packets=packets))


def test_v7_nfl_terms_unverified_refuses_an_nfl_spec() -> None:
    packets = _Packets(
        facts={"P001": "nfl", "P002": "nfl", "T001": "nfl"}, terms_unverified={"nfl": True}
    )
    problems = _problems(_nfl_spec(), packets=packets)
    assert _codes(problems) == {"VENUE_TERMS_UNVERIFIED"}


# ── V8: kill_query is one SELECT over sandbox tables ──────────────────────────


@pytest.mark.parametrize(
    "query",
    [
        "SELECT count(*) FROM wx_train",
        "select count(*) from WX_TRAIN;",
        "SELECT a.x FROM wx_train a JOIN wx_quotes b ON a.k = b.k",
        "SELECT a.x FROM wx_train AS a, wx_quotes AS b WHERE a.k = b.k",
        "SELECT x FROM wx_train, wx_quotes",
        "WITH t AS (SELECT * FROM wx_train) SELECT count(*) FROM t",
        "WITH t AS (SELECT * FROM wx_train), u AS (SELECT * FROM t) SELECT * FROM u",
        "SELECT * FROM (SELECT * FROM wx_train) s",
        'SELECT * FROM "wx_train"',
        "SELECT updated_at, created FROM wx_train WHERE note = 'x'",
        "  SELECT 1 FROM wx_train  ;  ",
    ],
)
def test_v8_single_select_over_sandbox_tables_is_accepted(query: str) -> None:
    assert _problems(_spec(kill_query=query)) == []


@pytest.mark.parametrize(
    "query",
    [
        "",
        "   ",
        None,
        42,
        "SELECT 1 FROM wx_train; SELECT 2 FROM wx_train",
        "SELECT 1 FROM wx_train; DROP TABLE wx_train",
        "SELECT 1 FROM wx_train;;",
        "PRAGMA table_info(wx_train)",
        "ATTACH DATABASE 'x.db' AS x",
        "SELECT * FROM pragma_table_info('wx_train')",
        "DELETE FROM wx_train",
        "INSERT INTO wx_train VALUES (1)",
        "UPDATE wx_train SET x = 1",
        "CREATE TABLE z AS SELECT * FROM wx_train",
        "WITH t AS (SELECT 1) DELETE FROM wx_train",
        "SELECT * FROM wx_train -- comment",
        "SELECT * FROM wx_train /* c */",
        "SELECT * FROM holdout_rows",
        "SELECT * FROM wx_train JOIN holdout_rows ON 1 = 1",
        "SELECT * FROM wx_train, holdout_rows",
        "SELECT * FROM main.wx_train",
        "SELECT * FROM sqlite_master",
        "design_data_first/q_h3_dead_cell.sql (to be written)",
        "VALUES (1)",
        "SELECT 1 FROM wx_train; PRAGMA writable_schema = 1",
        "SELECT * FROM wx_train WHERE x IN (SELECT y FROM holdout_rows)",
        "WITH t AS (SELECT * FROM holdout_rows) SELECT * FROM t",
        "SELECT * FROM json_each('[1]')",
        "with t as (select 1) delete from wx_train",
        "select 1 from wx_train where 1 = (select 1) union select 1 from wx_train limit 1 "
        "offset 0 returning pragma",
        "SELECT * FROM `holdout_rows`",
        "SELECT * FROM [holdout_rows]",
    ],
)
def test_v8_anything_else_is_refused(query: Any) -> None:
    assert "KILL_QUERY" in _codes(_problems(_spec(kill_query=query)))


def test_v8_missing_kill_query_is_refused() -> None:
    spec = _spec()
    del spec["kill_query"]
    assert "KILL_QUERY" in _codes(_problems(spec))


def test_v8_empty_sandbox_refuses_every_table() -> None:
    packets = _Packets(sandbox_tables=frozenset())
    assert "KILL_QUERY" in _codes(_problems(_spec(), packets=packets))


def test_v8_cte_name_shadowing_is_scoped_to_the_query() -> None:
    q = "WITH holdout_rows AS (SELECT * FROM wx_train) SELECT * FROM holdout_rows"
    assert _problems(_spec(kill_query=q)) == []


# ── V9: at most 5 specs per generator output ──────────────────────────────────


def test_v9_five_specs_are_accepted() -> None:
    assert hs.batch_problems([_spec() for _ in range(5)]) == []


def test_v9_six_specs_are_refused() -> None:
    problems = hs.batch_problems([_spec() for _ in range(6)])
    assert _codes(problems) == {"TOO_MANY_SPECS"}
    assert problems == ["TOO_MANY_SPECS:6 > 5"]


def test_v9_zero_specs_is_not_too_many() -> None:
    assert hs.batch_problems([]) == []


def test_v9_limit_constant() -> None:
    assert hs.MAX_SPECS_PER_BATCH == 5


# ── parse_generator_output ────────────────────────────────────────────────────


def test_parse_reads_the_fenced_specs_object() -> None:
    text = "Here.\n```json\n" + json.dumps({"specs": [_spec(), _spec(rank=2)]}) + "\n```\nDone."
    specs = hs.parse_generator_output(text)
    assert [s["rank"] for s in specs] == [1, 2]


def test_parse_accepts_a_bare_list_and_bare_json() -> None:
    assert hs.parse_generator_output(json.dumps([_spec()])) == [_spec()]
    assert hs.parse_generator_output("```json\n[]\n```") == []


def test_parse_does_not_cap_the_count_v9_does() -> None:
    specs = hs.parse_generator_output(json.dumps({"specs": [_spec()] * 6}))
    assert len(specs) == 6


@pytest.mark.parametrize(
    "text",
    [
        "no json here",
        "```json\n{not json}\n```",
        '```json\n{"specs": {}}\n```',
        '```json\n{"other": []}\n```',
        "```json\n[1, 2]\n```",
        "```json\n[]\n```\n```json\n[]\n```",
        '```json\n"x"\n```',
    ],
)
def test_parse_fails_closed(text: str) -> None:
    with pytest.raises(hs.GeneratorOutputError):
        hs.parse_generator_output(text)


# ── prompts: PLAN §3 verbatim + the addendum ──────────────────────────────────

# Copied 2026-10-19 from .claude/handoff/2026-10-19/rsi_hunt/PLAN.md (427 lines, sha256
# db51b688d30b8ddae85c84b2a1f82cf536895d4c80dcdba5a5d6514e34e17507), the lines strictly
# inside each §3 code fence: generator = lines 108-117, redteam = 122-126,
# adjudicator = 132-133. The digests are sha256 of `sed -n <a>,<b>p PLAN.md`.
PLAN_LINES = {"generator": (108, 117), "redteam": (122, 126), "adjudicator": (132, 133)}
PLAN_BODY_SHA256 = {
    "generator": "e02fd54248b693d94c9343b733e91c0ab5eb1bb17b1081eb15be624aedb8f90b",
    "redteam": "d8a9c9e61677bcf9983c8994ac978615a8ccf195286787cab494d95e47828bb7",
    "adjudicator": "1aa10df4e77d0efa4c9a9b2521fd213feebd405c3a5216afc5b04dbcc4192214",
}


def _plan_path() -> Path | None:
    env = os.environ.get("SIBYL_HUNT_PLAN_MD")
    candidates = [Path(env)] if env else []
    candidates.append(REPO / ".claude/handoff/2026-10-19/rsi_hunt/PLAN.md")
    return next((p for p in candidates if p.is_file()), None)


@pytest.mark.parametrize("name", sorted(PLAN_BODY_SHA256))
def test_prompt_body_is_pinned_by_sha(name: str) -> None:
    body = hs.prompt_body(name)
    assert hashlib.sha256(body.encode("utf-8")).hexdigest() == PLAN_BODY_SHA256[name]


@pytest.mark.parametrize("name", sorted(PLAN_LINES))
def test_prompt_body_is_byte_exact_against_plan(name: str) -> None:
    plan = _plan_path()
    if plan is None:
        pytest.skip("PLAN.md handoff file is not in the repo; the sha pin above covers it")
    lines = plan.read_bytes().decode("utf-8").splitlines(keepends=True)
    a, b = PLAN_LINES[name]
    assert hs.prompt_body(name) == "".join(lines[a - 1 : b])


@pytest.mark.parametrize("name", sorted(PLAN_LINES))
def test_prompt_has_one_delimited_addendum_after_the_body(name: str) -> None:
    text = hs.load_prompt(name)
    assert text.count(hs.ADDENDUM_MARKER) == 1
    body, _, addendum = text.partition("\n" + hs.ADDENDUM_MARKER)
    assert body == hs.prompt_body(name)
    assert body.endswith("\n")  # a blank line separates the PLAN block from the addendum
    assert addendum.strip()


def test_generator_addendum_names_every_field_the_validator_reads() -> None:
    addendum = hs.load_prompt("generator").split(hs.ADDENDUM_MARKER, 1)[1]
    needles = [
        "ratio_per_contract", "target_effect_c", "price_band", "detectable_effect",
        "n_for_target", "date_reached", "sd_c", "inspired_by_data_seen", "kill_query",
        "venue_terms_checked", "numbers", "lens", "bootstrap_t",
        "exact_binomial_failure_bound", "hunt-spec-1", "at most 5",
        *hs.EFFECT_COLUMNS, *hs.PROSE_FIELDS,
    ]  # fmt: skip
    missing = [n for n in needles if n not in addendum]
    assert missing == []


def test_redteam_and_adjudicator_addenda_name_their_fields() -> None:
    red = hs.load_prompt("redteam").split(hs.ADDENDUM_MARKER, 1)[1]
    for n in ("kill", "reason_code", "citation", "confirming_query", "confidence"):
        assert f"`{n}`" in red
    adj = hs.load_prompt("adjudicator").split(hs.ADDENDUM_MARKER, 1)[1]
    for n in ("CONFIRMED", "REFUTED", "INCONCLUSIVE", "quoted_result_line"):
        assert n in adj


def test_load_prompt_refuses_unknown_names() -> None:
    for bad in ("../ruff", "generator.md", "nope", ""):
        with pytest.raises(ValueError):
            hs.load_prompt(bad)


def test_prompt_digest_is_sha_of_the_whole_file() -> None:
    text = hs.load_prompt("generator")
    assert hs.prompt_digest("generator") == hashlib.sha256(text.encode("utf-8")).hexdigest()


def test_prompts_dir_is_data_not_a_module() -> None:
    d = REPO / "src/sibyl/research/hunt_prompts"
    assert sorted(p.name for p in d.iterdir()) == [
        "adjudicator.md", "generator.md", "redteam.md"
    ]  # fmt: skip


# ── e2 pin: once sibyl.research.hunt exists, constants equal and problems ⊆ ours ──

# The harness's freeze_problems message -> the hunt_spec code that must also fire.
HARNESS_TO_CODE = [
    ("spec_version is not", "SPEC_VERSION"),
    ("closed domain set", "DOMAIN"),
    ("venue_terms_checked is empty", "VENUE_TERMS_UNVERIFIED"),
    ("no bar", "BAR_MISSING"),
    ("incumbent", "BAR_INCUMBENT"),
    ("bar.test", "BAR_TEST"),
    ("unit.cluster", "UNIT_CLUSTER"),
    ("unit.stat", "UNIT_STAT"),
    ("is uncited", "UNCITED_NUMBER"),
    ("no decidable n", "DETECTABLE_EFFECT"),
    ("no decidable n", "CLUSTER_FLOOR"),
    ("target_effect_c", "TARGET_CAP"),
    ("trade_rule.slippage_c", "TRADE_RULE"),
    ("trade_rule.size", "TRADE_RULE"),
    ("inspired_by_data_seen entry", "SEEN_NOT_A_RANGE"),
    ("bar.lb_gt_c", "BAR_LB"),
    ("calibration.price_band", "CALIBRATION"),
    # hunt.decision_time_problems, which spec_validate's V7 calls (PLAN §20): its key set,
    # anchor, offset, freshness cap, domain shape, fill_mode and weather's size 1
    ("decision_time", "DECISION_TIME"),
    ("fill_mode", "DECISION_TIME"),
    ("trade_rule.pick_one", "DECISION_TIME"),  # crypto's one exposure unit per event
    # audit #12: freeze checks the validator lacked (ported into V5/V7). freeze's own
    # quote_max_age_s and non-mapping decision_time messages map to DECISION_TIME above.
    ("signal.rule_ref is required", "RULE_REF"),
    ("calibration.rho", "CALIBRATION"),
    ("calibration.trades_per_cluster", "CALIBRATION"),
    ("maximum net margin", "TARGET_INFEASIBLE"),
    # PR #2758 fold 2: freeze runs the crypto steering ban first (spec_validate's V7 too)
    ("CRYPTO_HOLDOUT_STEERING", "CRYPTO_HOLDOUT_STEERING"),
]
#: Harness problems that need the rule function itself (its digest, or the --rule the CLI
#: loaded); the generator stage has no rule, so the pin skips exactly these two. A MISSING
#: ``signal.rule_ref`` needs no rule and is pinned (V7 ``RULE_REF``, audit #12).
RULE_DEPENDENT = ("signal.rule_digest is not", "is not the rule loaded")


# PLAN §4's filled example (PLAN.md lines 145-194), with ONE correction: its
# venue_terms_checked.settlement_source says "NWS Daily Climate Report (CLI)", which is WRONG
# for the cohort window. From 2026-08-14 the venue's own rules text for every KXHIGH series
# settles "according to The Weather Company" at the CLI station (CLIMDW, CLIDEN, CLILAX,
# CLIMIA, CLINYC; terms card wx_terms.out T004-T035). The fixture carries the venue's text.
# The rule_digest placeholder names what hunt.rule_digest hashes since #2715 (PLAN's text
# said "the function source"; the digest is now docstring-blind).
PLAN_EXAMPLE_TWC: dict[str, Any] = {
    "spec_version": "hunt-spec-1",
    "name": "wx-certain-cell-latency-v1",
    "domain": "weather",
    "venue_series": ["KXHIGHCHI", "KXHIGHNY", "KXHIGHMIA", "KXHIGHAUS", "KXHIGHDEN"],
    "venue_terms_checked": {
        "source": "venue_determination.rules (per ticker)",
        "strike_type": "between [floor,cap] | less | greater; B-cells are intervals, T-cells"
        " are strict and direction is per ticker",
        "settlement_source": "The Weather Company: the maximum temperature recorded at the"
        " named CLI station (CLIMDW, CLIDEN, CLILAX, CLIMIA, CLINYC) per the venue rules"
        " text from 2026-08-14",
        "checked_at": "<ts>", "by": "<agent|operator>",
    },  # fmt: skip
    "population": {
        "view": "weather_decision_v1",
        "filter": "metar_running_max_f IS NOT NULL AND quote_age_s <= 120 AND displayed_size >= 1",
    },
    "decision_time": {"anchor": "metar_report_ts", "offset": "+0s",
                      "fill_at": "next_book_snapshot_ask", "quote_max_age_s": 120},  # fmt: skip
    "signal": {
        "kind": "rule_ref",
        "rule_ref": "sibyl_hunt.rules.weather:certain_cell",
        "rule_digest": "<sha256 of the rule's docstring-blind AST (hunt.rule_digest)>",
        "logic": "running_max_f >= floor_f + margin_f on the 'greater' tail → YES certain;"
        " running_max_f > cap_f + margin_f on a 'between'/'less' cell → NO certain",
    },
    "trade_rule": {"legs": [{"side": "certain_side", "price": "ask"}], "size": 1,
                   "fee": "kalshi_fee_cents(price, size)", "slippage_c": 1,
                   "exit": "settlement", "min_net_margin_c": 2},  # fmt: skip
    "unit": {"stat": "net_pnl_cents_per_cluster", "cluster": "series×target_date",
             "zero_trade_cluster": "excluded_and_counted"},  # fmt: skip
    "bar": {"name": "venue-net-v1 (= ADR-026 v1.2 object)",
            "test": "exact_binomial_failure_bound + bootstrap_t_on_margin", "lb_gt_c": 0.0},
    "tail_bound": {"event": "METAR running max says certain but CLI verdict disagrees",
                   "prior_source": "Mac raw/iem METAR vs CLI, May–Oct, retrospective",
                   "method": "Clopper-Pearson one-sided 95% on the wrong-direction rate"},
    "detectable_effect": [
        {"n_clusters": 40, "ub_failure_rate_if_0_fail": 0.072, "break_even_at_price_90": 0.089,
         "decidable": True},
        {"n_clusters": 300, "ub_failure_rate_if_0_fail": 0.010, "break_even_at_price_97": 0.010,
         "decidable": "marginal"},
    ],  # fmt: skip
    "mechanism": "Each rung is a separate book. After a public METAR makes a cell certain, a"
    " passive maker who has not re-quoted leaves the certain side priced below 100 minus fee.",
    "counterparty": "A resting maker quote left stale between METAR publication and its next"
    " re-quote.",
    "why_not_arbitraged": "Fast bots compete. The edge exists only if a stale quote WITH SIZE"
    " survives longer than our snapshot-to-order latency; the spec measures that survival"
    " time first.",
    "second_cell_prediction": "Same sign on the NO side of 'less' cells once the running max"
    " clears their cap (never selected in the screen).",
    "falsifier": "Median survival of a qualifying stale quote with size < our latency; OR any"
    " wrong-direction settlement whose exact bound puts expected loss ≥ margin; OR < 40"
    " qualifying clusters by the decision date.",
    "kill_query": "design_data_first/q_h3_dead_cell.sql (to be written)",
    "provenance": {"generator": "synthesis 2026-10-19",
                   "parents": ["A:H3", "B:H3", "C:H3", "trader §weather"],
                   "inspired_by_data_seen": ["data.md §1 weather (2,305 afternoon quotes)"]},
}  # fmt: skip


def test_plan_example_fixture_carries_the_venue_settlement_source() -> None:
    src = PLAN_EXAMPLE_TWC["venue_terms_checked"]["settlement_source"]
    assert "The Weather Company" in src
    assert "NWS" not in src
    for station in ("CLIMDW", "CLIDEN", "CLILAX", "CLIMIA", "CLINYC"):
        assert station in src


def test_plan_example_is_refused_for_each_of_its_known_defects() -> None:
    codes = _codes(hs.refusals(_problems(copy.deepcopy(PLAN_EXAMPLE_TWC))))
    assert {
        "VENUE_TERMS_UNVERIFIED",  # an object, not T### cites
        "UNIT_STAT",  # net_pnl_cents_per_cluster (SUM_VS_MEAN)
        "BAR_TEST",  # compound test
        "SEEN_NOT_A_RANGE",  # a bare string (M14)
        "DETECTABLE_EFFECT",  # "marginal", missing columns
        "CLUSTER_FLOOR",  # n_clusters 40 < 50
        "KILL_QUERY",  # a file path, not SQL
        "TARGET_CAP",  # no target_effect_c
        "CALIBRATION",  # no price_band
        "UNCITED_NUMBER",  # "< 40 qualifying clusters", "95%"
    } <= codes


def _harness() -> Any:
    if importlib.util.find_spec("sibyl.research.hunt") is None:
        pytest.skip("sibyl.research.hunt (PR1) is not on this tree yet")
    import sibyl.research.hunt as hunt

    return hunt


def test_e2_pin_constants_equal() -> None:
    hunt = _harness()
    assert hunt.SPEC_VERSION == hs.SPEC_VERSION
    assert set(hunt.HUNT_DOMAINS) == set(hs.HUNT_DOMAINS)
    assert set(hunt.TESTS) == set(hs.TESTS)
    assert hunt.BOOTSTRAP_TEST == hs.BOOTSTRAP_TEST
    assert hunt.EXACT_TEST == hs.EXACT_TEST
    assert hunt.TARGET_CAP_C == hs.TARGET_CAP_C
    assert tuple(hunt.TRADE_FIELDS) == tuple(hs.TRADE_FIELDS)
    assert hunt.QUOTE_MAX_AGE_S_DEFAULT == hs.QUOTE_MAX_AGE_S_DEFAULT
    if hasattr(hunt, "RATIO_STAT"):
        assert hunt.RATIO_STAT == hs.RATIO_STAT


def _corpus() -> list[dict[str, Any]]:
    plan_example = _spec(
        unit={"stat": "net_pnl_cents_per_cluster", "cluster": "series×target_date"},
        bar={"name": "v", "test": "exact_binomial_failure_bound + bootstrap_t_on_margin"},
        detectable_effect=[{"n_clusters": 40, "decidable": True}],
        provenance={"inspired_by_data_seen": ["data.md §1 weather (2,305 afternoon quotes)"]},
    )
    for k in ("target_effect_c", "calibration"):
        del plan_example[k]
    corpus = [
        _spec(),
        plan_example,
        _spec(target_effect_c=5.01),
        _spec(target_effect_c=0),
        _spec(bar={"test": "bootstrap_t + exact"}),
        _spec(bar={}),
        _spec(bar={"test": "bootstrap_t", "incumbent": "v7"}),
        _spec(venue_terms_checked={}),
        _spec(spec_version="hunt-spec-0"),
        _spec(domain="nfl_props"),
        _spec(unit={"cluster": "", "stat": "ratio_per_contract"}),
        _spec(unit={"cluster": "g", "stat": "net"}),
        _spec(detectable_effect=[_row(decidable="marginal")]),
        _spec(numbers=[{"value": 3}]),
        _spec(provenance={"inspired_by_data_seen": ["bare"]}),
        PLAN_EXAMPLE_TWC,
        # e2 cf9177088 (ADR-032 §6 at freeze): slippage_c an int >= 1, size a positive int.
        _spec(trade_rule={"size": 1, "slippage_c": 0}),
        _spec(trade_rule={"size": 1, "slippage_c": 1.5}),
        _spec(trade_rule={"size": 1, "slippage_c": "1"}),
        _spec(trade_rule={"size": 1, "slippage_c": True}),
        _spec(trade_rule={"size": 0, "slippage_c": 1}),
        _spec(trade_rule={"size": 2.0, "slippage_c": 1}),
        _spec(detectable_effect=[_row(n_clusters=49)]),
        # size is refused with NO price band too (the harness checks it unconditionally).
        _spec(trade_rule={"size": 0, "slippage_c": 1}, calibration={"rho": 0.0}),
        # PLAN §20: every non-canonical decision_time / fill shape must map to DECISION_TIME
        _spec(decision_time={"anchor": "metar_report_ts", "quote_max_age_s": 120}),
        _spec(
            decision_time={"anchor": "quote_observed_at", "offset_s": 0, "quote_max_age_s": 121}
        ),  # fmt: skip
        _spec(
            decision_time={
                "anchor": "quote_observed_at",
                "offset_s": 1,
                "quote_max_age_s": 120,
                "fill_at": "ask",
            }
        ),  # fmt: skip
        _spec(trade_rule={**WX_TR, "size": 2, "slippage_c": 1}),
        _spec(trade_rule={"size": 1, "slippage_c": 1}),
        _nfl_spec(decision_time={**NFL_DT, "offset_s": -7199}),
        _nfl_spec(trade_rule={**WX_TR, "size": 1, "slippage_c": 1}),
        _spec(domain="crypto"),
        # audit #12: specs freeze refused and spec_validate passed (ported into V5/V7).
        *(_spec(**over) for _, over, _ in FREEZE_PARITY_CASES),
    ]
    return [copy.deepcopy(c) for c in corpus]


def _harness_rule_ref(spec: Mapping[str, Any]) -> str | None:
    """The rule the harness is invoked with: the spec's own ``signal.rule_ref``.

    e2's freeze_problems refuses ``signal.rule_ref != rule_ref`` (the rule the CLI loaded).
    The generator stage loads no rule, so that identity check (and ``rule_digest``) is the
    harness's alone; the pin hands the harness the rule the spec names, so only the
    rule-independent problems are compared.
    """
    signal = spec.get("signal")
    ref = signal.get("rule_ref") if isinstance(signal, Mapping) else None
    return ref if isinstance(ref, str) else None


def test_e2_pin_harness_problems_are_a_subset_of_ours() -> None:
    hunt = _harness()

    def rule(rows: Any) -> list[Any]:
        return []

    takes_rule_ref = "rule_ref" in inspect.signature(hunt.freeze_problems).parameters
    for spec in _corpus():
        card = {
            "window_id": "wx-2026-10",
            "season_id": "wx-2026",
            "holdout": {"start": "2026-10-10", "end": "2026-10-20"},
            "numbers": spec.get("numbers") or [],
        }
        if takes_rule_ref:
            theirs = hunt.freeze_problems(spec, card, rule, rule_ref=_harness_rule_ref(spec))
        else:
            theirs = hunt.freeze_problems(spec, card, rule)
        ours = _codes(_problems(spec))
        for message in theirs:
            if any(n in message for n in RULE_DEPENDENT):
                continue  # needs the loaded rule; the harness's alone (see _harness_rule_ref)
            codes = [code for needle, code in HARNESS_TO_CODE if needle in message]
            assert codes, f"unmapped harness problem {message!r}"
            assert set(codes) & ours, (message, sorted(ours), spec)


@pytest.mark.parametrize(
    "spec",
    [
        _spec(decision_time={"anchor": "metar_report_ts", "quote_max_age_s": 120}),
        _spec(decision_time={"anchor": "quote_observed_at", "offset_s": 0,
                             "quote_max_age_s": 121}),
        _spec(trade_rule={**WX_TR, "size": 2, "slippage_c": 1}),
        _spec(trade_rule={"size": 1, "slippage_c": 1}),
        _nfl_spec(decision_time={**NFL_DT, "offset_s": -7199}),
        _spec(domain="crypto"),
    ],
    ids=["metar-anchor", "age-121", "wx-size-2", "wx-no-fill-mode", "nfl-offset", "crypto"],
)  # fmt: skip
def test_e2_pin_a_bad_decision_time_is_refused_by_both_under_decision_time(spec) -> None:
    hunt = _harness()
    harness = hunt.decision_time_problems(spec)
    assert harness, spec
    ours = [p for p in _problems(spec) if p.startswith("DECISION_TIME:")]
    assert ours == [f"DECISION_TIME:{p}" for p in harness]


# ── audit #12: spec_validate never passes what freeze_problems refuses ─────────

_BAND = [40, 60]
#: Weather's canonical decision_time (the baseline's); a case perturbs one key of it.
WX_DT = {"anchor": "quote_observed_at", "offset_s": 0, "quote_max_age_s": 120}
# hi=94, size=3, slippage 2: the exact cap 100 - 94 - 1/3 - 2 = 10/3 rounds to
# 3.3333333333333335, freeze's float margin to 3.333333333333333, so a target AT the exact
# cap is refused by freeze (UNDECIDABLE_AT_FREEZE) and passed by an exact-only V5. NFL's
# canonical shape, since weather is size 1 only (#2663).
_FLOAT_MARGIN = {
    "domain": "nfl",
    "decision_time": dict(NFL_DT),
    "calibration": {"price_band": [40, 94]},
    "trade_rule": {"size": 3, "slippage_c": 2, **TERMS},
    "target_effect_c": 3.3333333333333335,
}
#: (label, spec override, the hunt_spec code that must refuse it). Each is refused by the
#: harness's freeze_problems; on ed934d445 spec_validate passed it (or refused it only for
#: an unrelated reason: a quoted number is an UNCITED_NUMBER, not a bad simulation input).
FREEZE_PARITY_CASES: list[tuple[str, dict[str, Any], str]] = [
    ("rule_ref absent", {"signal": {"kind": "rule_ref", "logic": "x"}}, "RULE_REF"),
    ("rule_ref None", {"signal": {"kind": "rule_ref", "rule_ref": None}}, "RULE_REF"),
    ("signal empty", {"signal": {}}, "RULE_REF"),
    ("rule_ref not a string", {"signal": {"kind": "rule_ref", "rule_ref": 5}}, "RULE_REF"),
    ("rho -0.01", {"calibration": {"price_band": _BAND, "rho": -0.01}}, "CALIBRATION"),
    ("rho 1.01", {"calibration": {"price_band": _BAND, "rho": 1.01}}, "CALIBRATION"),
    ("rho 1.7", {"calibration": {"price_band": _BAND, "rho": 1.7}}, "CALIBRATION"),
    ("rho 'high'", {"calibration": {"price_band": _BAND, "rho": "high"}}, "CALIBRATION"),
    ("rho '0.5'", {"calibration": {"price_band": _BAND, "rho": "0.5"}}, "CALIBRATION"),
    ("rho nan", {"calibration": {"price_band": _BAND, "rho": float("nan")}}, "CALIBRATION"),
    ("rho True", {"calibration": {"price_band": _BAND, "rho": True}}, "CALIBRATION"),
    ("rho None", {"calibration": {"price_band": _BAND, "rho": None}}, "CALIBRATION"),
    ("tpc 0", {"calibration": {"price_band": _BAND, "trades_per_cluster": 0}}, "CALIBRATION"),
    ("tpc 1.0", {"calibration": {"price_band": _BAND, "trades_per_cluster": 1.0}}, "CALIBRATION"),
    ("tpc True", {"calibration": {"price_band": _BAND, "trades_per_cluster": True}}, "CALIBRATION"),
    # quote_max_age_s and a non-mapping decision_time are hunt.decision_time_problems'
    # (V7 DECISION_TIME, #2663); kept here so freeze parity still pins them.
    ("age 0", {"decision_time": {**WX_DT, "quote_max_age_s": 0}}, "DECISION_TIME"),
    ("age -5", {"decision_time": {**WX_DT, "quote_max_age_s": -5}}, "DECISION_TIME"),
    ("age inf", {"decision_time": {**WX_DT, "quote_max_age_s": float("inf")}},
     "DECISION_TIME"),
    ("age None", {"decision_time": {**WX_DT, "quote_max_age_s": None}}, "DECISION_TIME"),
    ("age '120'", {"decision_time": {**WX_DT, "quote_max_age_s": "120"}}, "DECISION_TIME"),
    ("age absent", {"decision_time": {"anchor": "quote_observed_at", "offset_s": 0}},
     "DECISION_TIME"),
    ("decision_time str", {"decision_time": "T-2h"}, "DECISION_TIME"),
    ("decision_time list", {"decision_time": ["a"]}, "DECISION_TIME"),
    ("float margin", _FLOAT_MARGIN, "TARGET_INFEASIBLE"),
]  # fmt: skip


def _freeze(spec: Mapping[str, Any]) -> list[str]:
    """The harness's own freeze_problems on ``spec``, loaded with the rule the spec names
    (so only the rule-independent checks can refuse)."""
    hunt = _harness()

    def rule(rows: Any) -> list[Any]:
        return []

    card = {
        "window_id": "wx-2026-10",
        "season_id": "wx-2026",
        "holdout": {"start": "2026-10-10", "end": "2026-10-20"},
        "numbers": spec.get("numbers") or [],
    }
    return list(hunt.freeze_problems(spec, card, rule, rule_ref=_harness_rule_ref(spec)))


@pytest.mark.parametrize(
    ("over", "code"),
    [pytest.param(over, code, id=label) for label, over, code in FREEZE_PARITY_CASES],
)
def test_audit12_validator_refuses_what_freeze_refuses(over: dict[str, Any], code: str) -> None:
    spec = _spec(**copy.deepcopy(over))
    assert _freeze(spec), "the case must be one freeze refuses"
    refused = hs.refusals(_problems(spec))
    assert code in _codes(refused), (code, refused)


@pytest.mark.parametrize(
    "over",
    [
        pytest.param({"calibration": {"price_band": _BAND, "rho": 0}}, id="rho 0"),
        pytest.param({"calibration": {"price_band": _BAND, "rho": 1}}, id="rho 1"),
        pytest.param({"calibration": {"price_band": _BAND, "rho": 0.0}}, id="rho 0.0"),
        pytest.param({"calibration": {"price_band": _BAND, "rho": 1.0}}, id="rho 1.0"),
        pytest.param({"calibration": {"price_band": _BAND}}, id="rho, tpc absent"),
        pytest.param({"calibration": {"price_band": _BAND, "trades_per_cluster": 1}}, id="tpc 1"),
        pytest.param({"decision_time": {**WX_DT, "quote_max_age_s": 1}}, id="age 1"),
        # any well-typed rule_ref passes freeze parity; V7 also needs a catalog entry
        pytest.param({"signal": {"kind": "rule_ref", "rule_ref": RULE_REF}}, id="rule_ref catalog"),
    ],
)
def test_audit12_boundary_values_pass_both(over: dict[str, Any]) -> None:
    spec = _spec(**copy.deepcopy(over))
    assert _freeze(spec) == []
    assert _problems(spec) == []


@pytest.mark.parametrize("ref", ["", "   "])
def test_audit12_an_empty_rule_ref_is_refused(ref: str) -> None:
    # Stricter than freeze (which compares to --rule only): a rule_ref is a non-empty string.
    spec = _spec(signal={"kind": "rule_ref", "rule_ref": ref})
    assert "RULE_REF" in _codes(_problems(spec))


def test_audit12_float_margin_boundary_from_both_sides() -> None:
    # One ulp below the float margin both accept; at the exact cap freeze refuses (above).
    below = {**_FLOAT_MARGIN, "target_effect_c": 3.333333333333333}
    assert _freeze(_spec(**copy.deepcopy(below))) == []
    assert _nfl_problems(_spec(**copy.deepcopy(below))) == []


def test_audit12_the_shared_predicates_are_freezes_own() -> None:
    # One predicate per check, called by both sides, so the two cannot drift.
    hunt = _harness()
    for name in ("real_number", "rho_ok", "trades_per_cluster_ok", "max_net_margin_c",
                 "decision_time_problems"):  # fmt: skip
        assert getattr(hunt, name) is getattr(hs, name), name


@pytest.mark.parametrize("code", ["QUOTE_MAX_AGE", "DECISION_TIME_NOT_MAPPING"])
def test_audit12_decision_time_has_one_code(code: str) -> None:
    # #2663: decision_time is hunt.decision_time_problems' alone; V5/V7 carry no twin code.
    for _, over, _ in FREEZE_PARITY_CASES:
        assert code not in _codes(_problems(_spec(**copy.deepcopy(over))))


# The import direction is hunt_spec -> hunt, never the reverse: the harness is the
# authority (PLAN §20) and hunt_spec re-exports from it.
_SRC = Path(hs.__file__).resolve().parents[2]


def _fresh_python(code: str) -> subprocess.CompletedProcess[str]:
    """``code`` in a fresh interpreter on THIS tree's src (this process's sys.modules is
    polluted by every test that already imported both modules)."""
    env = {**os.environ, "PYTHONPATH": str(_SRC)}
    return subprocess.run(
        [sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=120
    )


def test_audit12_hunt_source_never_imports_hunt_spec() -> None:
    hunt = _harness()
    tree = ast.parse(Path(hunt.__file__).read_text(encoding="utf-8"))
    bad: list[int] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            bad += [node.lineno for a in node.names if "hunt_spec" in a.name]
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if "hunt_spec" in mod or any(a.name == "hunt_spec" for a in node.names):
                bad.append(node.lineno)
    assert bad == [], f"hunt.py imports hunt_spec at line(s) {bad}"


def test_audit12_importing_hunt_does_not_load_hunt_spec() -> None:
    _harness()
    code = (
        "import sys, sibyl.research.hunt as h\n"
        f"assert h.__file__.startswith({str(_SRC)!r}), h.__file__\n"
        "print('sibyl.research.hunt_spec' in sys.modules)\n"
    )
    proc = _fresh_python(code)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "False", "importing hunt loaded hunt_spec"


@pytest.mark.parametrize(
    "order",
    [("hunt_spec", "hunt"), ("hunt", "hunt_spec")],
    ids=["hunt_spec first", "hunt first"],
)
def test_audit12_no_circular_import_either_order(order: tuple[str, str]) -> None:
    _harness()
    first, second = order
    code = (
        f"import sibyl.research.{first}\nimport sibyl.research.{second}\n"
        "import sibyl.research.hunt as h, sibyl.research.hunt_spec as s\n"
        "assert s.rho_ok is h.rho_ok\n"
    )
    proc = _fresh_python(code)
    assert proc.returncode == 0, proc.stderr


def test_e2_pin_corpus_mapping_covers_our_fixture() -> None:
    # Runs without PR1: every corpus spec except the baseline is refused by us.
    corpus = _corpus()
    assert _problems(corpus[0]) == []
    assert all(hs.refusals(_problems(s)) for s in corpus[1:])


# ── mechanism_key agrees with hunt_packets once Owner B's module exists ───────


def test_mechanism_key_matches_hunt_packets_if_present() -> None:
    if importlib.util.find_spec("sibyl.research.hunt_packets") is None:
        pytest.skip("hunt_packets not on this tree")
    import sibyl.research.hunt_packets as hp

    if not hasattr(hp, "mechanism_key"):
        pytest.skip("hunt_packets defines no mechanism_key")
    for text in ("A stale  maker quote, survives!", "Σ partition asks < payoff − fees"):
        assert hp.mechanism_key(text) == hs.mechanism_key(text)


# ── kills for mutants that survived the first sweep (one per mutant id) ───────


@pytest.mark.parametrize("seen", ["", {}])
def test_v3_empty_non_list_is_refused(seen: Any) -> None:  # V3-01
    problems = _problems(_spec(provenance={"inspired_by_data_seen": seen}))
    assert "SEEN_NOT_A_RANGE" in _codes(problems)


def test_v5_fractional_band_is_refused() -> None:  # V5-09
    cal = {"price_band": [40.5, 60]}
    assert "CALIBRATION" in _codes(_problems(_spec(calibration=cal)))


def test_v5_absent_size_defaults_to_one() -> None:  # V5-16
    # hi=96: size 1 -> fee 1 -> cap 2; size 2 would give fee 1/2 -> cap 2.5.
    cal = {"price_band": [40, 96]}
    rule = dict(TERMS)  # no size: the default 1
    problems = _nfl_problems(_nfl_spec(target_effect_c=2.4, calibration=cal, trade_rule=rule))
    assert "TARGET_INFEASIBLE" in _codes(problems)
    assert _nfl_problems(_nfl_spec(target_effect_c=2.0, calibration=cal, trade_rule=rule)) == []


@pytest.mark.parametrize("over", [{"n_clusters": 60.0}, {"alpha": "0.03"}])
def test_v6_more_bad_column_types_are_refused(over: dict[str, Any]) -> None:  # V6-12, V6-18
    assert "DETECTABLE_EFFECT" in _codes(_problems(_spec(detectable_effect=[_row(**over)])))


def test_v8_keyword_inside_a_column_name_is_not_a_keyword() -> None:  # V8-10
    q = "SELECT last_update, is_deleted, drop_count FROM wx_train"
    assert _problems(_spec(kill_query=q)) == []


def test_v8_sandbox_table_names_compare_case_insensitively() -> None:  # V8-13
    packets = _Packets(sandbox_tables=frozenset({"WX_Train"}))
    assert _problems(_spec(kill_query="select * from wx_train"), packets=packets) == []


@pytest.mark.parametrize(
    "query",
    [
        "SELECT * FROM wx_train a, holdout_rows b",  # V8-16
        "SELECT * FROM wx_train AS a, holdout_rows AS b",  # V8-16
        "select * from holdout_rows",  # V8-20
        "select * from wx_train join holdout_rows on 1 = 1",  # V8-20
        "SELECT * FROM wx_train.secret",  # V8-21
    ],
)
def test_v8_more_sources_outside_the_sandbox_are_refused(query: str) -> None:
    assert "KILL_QUERY" in _codes(_problems(_spec(kill_query=query)))


# ── fix_A: adversarial-review and mutation-sweep folds (one test per finding) ──

# 1. V1 gaps


@pytest.mark.parametrize(
    ("text", "values"),
    [
        ("Edge appears in the high-70s band.", ["70"]),
        ("Chicago highs in the mid-70s reprice 40-60 minutes late.", ["70", "40", "60"]),
        ("Mid-70s cells lag.", ["70"]),
        ("A covid-19 style shock.", ["19"]),
    ],
)
def test_v1_hyphen_glued_numbers_are_numbers(text: str, values: list[str]) -> None:
    problems = _problems(_spec(mechanism=text))
    for v in values:
        assert f"UNCITED_NUMBER:{v}" in problems


@pytest.mark.parametrize(
    "text", ["Series KXHIGHCHI-26OCT12-B70.5 and ADR-031 and T-2h.", "Strike COVID-19 is a label."]
)
def test_v1_digits_after_an_uppercase_identifier_hyphen_are_not_numbers(text: str) -> None:
    assert _problems(_spec(mechanism=text)) == []


# audit #6 (PLAN §20): a whole Kalshi ticker token is an IDENTIFIER. An NFL market ticker's
# threshold suffix follows the jersey digit (``...WILLIAMS18-175``), so the hyphen rule alone
# read ``175`` as a prose number: 76 of the fixture's 78 market tickers tripped V1.

NFL_TERMS_FIXTURE = REPO / "tests/fixtures/nfl_terms/terms_20261021T231831Z.ndjson"


def _nfl_fixture_tickers() -> tuple[list[str], list[str]]:
    rows = [json.loads(line) for line in NFL_TERMS_FIXTURE.read_text().splitlines() if line]
    return [r["ticker"] for r in rows], [r["event_ticker"] for r in rows]


def test_v1_every_nfl_fixture_ticker_in_prose_is_not_a_number() -> None:
    markets, events = _nfl_fixture_tickers()
    assert (len(markets), len(events)) == (78, 78)
    tripped = [
        (t, problems)
        for t in markets + events
        if (problems := _problems(_spec(mechanism=f"Buy {t} at the ask; {t} reprices late.")))
    ]
    assert tripped == [], f"{len(tripped)} of {len(markets) + len(events)} tripped: {tripped[:3]}"


@pytest.mark.parametrize(
    "text",
    [
        "Ticker KXNFLGAME-26OCT22TENHOU-TEN is the Tennessee side.",  # a number word in a ticker
        "Cells KXHIGHCHI-26OCT12-T74 and KXHIGHCHI-26OCT12-B75.5 lag.",
        "Series KXHIGHCHI-26OCT12-B70.5 and ADR-031 and T-2h.",
    ],
)
def test_v1_a_whole_ticker_token_is_an_identifier(text: str) -> None:
    assert _problems(_spec(mechanism=text)) == []


_PASSYDS = "KXNFLPASSYDS-26OCT22NECHI-CHICWILLIAMS18-175"


@pytest.mark.parametrize(
    ("text", "values"),
    [
        (f"Buy {_PASSYDS} at 4c.", ["4"]),  # a prose number after the ticker
        (f"Buy {_PASSYDS} 4 contracts at the ask.", ["4"]),  # a BARE number right after it
        ("Williams clears 175 yards.", ["175"]),  # no ticker at all
        (f"Buy {_PASSYDS}-4c edge.", ["4"]),  # ticker, hyphen, prose number (no space)
        (f"Buy {_PASSYDS} - 4c edge.", ["4"]),
        ("Cell KXHIGHCHI-26OCT12-T74 at 3c lags.", ["3"]),
        # Case-sensitive: Kalshi tickers are uppercase; a lowercase look-alike is prose.
        ("buy kxnflpassyds-26oct22nechi-chicwilliams18-175 now.", ["175", "26"]),
        ("Buy xKXNFLPASSYDS-26OCT22NECHI-CHICWILLIAMS18-175 now.", ["175"]),  # not a token start
    ],
)
def test_v1_numbers_beside_a_ticker_token_are_still_numbers(text: str, values: list[str]) -> None:
    problems = _problems(_spec(mechanism=text))
    for v in values:
        assert f"UNCITED_NUMBER:{v}" in problems


_PHX_T105 = "KXHIGHPHX-26JUL12-T105"  # a weather T-cell of 100+ inside a ticker


def test_v1_a_t_cell_inside_a_ticker_token_is_not_a_cite() -> None:
    # Before the ticker exemption reached cite parsing, the ``T105`` after the hyphen was
    # read as a cite and refused UNRESOLVED_CITE:T105 (tau's ruling on #2657).
    assert _problems(_spec(mechanism=f"Cell {_PHX_T105} lags.")) == []


def test_v1_a_ticker_t_cell_does_not_cover_a_number_beside_it() -> None:
    # The ticker's T105 is an identifier, not a cite, so it cannot cover the 3: the
    # sentence has a number and no cite.
    problems = _problems(_spec(mechanism=f"Cell {_PHX_T105} lags 3c."))
    assert "UNCITED_NUMBER:3" in problems
    assert "UNRESOLVED_CITE:T105" not in problems


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # A real T-cell cite beside the ticker still resolves, and still covers the 3.
        (f"Cell {_PHX_T105} lags 3c (T001).", []),
        # A real cite that does not resolve is still refused, and covers nothing.
        (f"Cell {_PHX_T105} lags 3c (T999).", ["UNRESOLVED_CITE:T999", "UNCITED_NUMBER:3"]),
    ],
)
def test_v1_a_real_cite_beside_a_ticker_token_is_still_parsed(
    text: str, expected: list[str]
) -> None:
    assert _problems(_spec(mechanism=text)) == expected


def test_v1_allowed_fields_are_pinned_by_value() -> None:
    assert hs.ALLOWED_FIELDS == frozenset(
        {
            "spec_version", "name", "rank", "lens", "domain", "venue_series",
            "venue_terms_checked", "population", "decision_time", "signal", "trade_rule",
            "unit", "bar", "target_effect_c", "calibration", "detectable_effect", "mechanism",
            "counterparty", "why_not_arbitraged", "second_cell_prediction", "falsifier",
            "rationale", "numbers", "kill_query", "provenance", "tail_bound",
        }
    )  # fmt: skip


@pytest.mark.parametrize("field", ["notes", "summary", "Mechanism", "extra_prose"])
def test_v1_unknown_top_level_field_is_refused(field: str) -> None:
    problems = _problems(_spec(**{field: "Win rate is 73% across 412 games."}))
    assert f"UNKNOWN_FIELD:{field}" in problems


def test_v1_optional_known_fields_are_accepted() -> None:
    tail = {"event": "a wrong verdict", "method": "Clopper-Pearson upper bound"}
    assert _problems(_spec(rationale="Makers lag.", tail_bound=tail)) == []


@pytest.mark.parametrize(
    "over",
    [
        {"signal": {"kind": "rule_ref", "rule_ref": RULE_REF, "logic": "x",
                    "description": "fires when the 73% YES-rate holds"}},
        {"population": {"view": "wx_train", "filter": "x", "note": "about 412 games"}},
        {"provenance": {"generator": "g", "inspired_by_data_seen": [
            {"start": "2026-09-01", "end": "2026-09-30", "what": "2,305 afternoon quotes"}]}},
        {"tail_bound": {"method": "Clopper-Pearson one-sided 95% on the wrong rate"}},
        {"trade_rule": {"size": 1, "slippage_c": 1, "legs": [{"why": "ask is 3 cents wide"}]}},
        {"bar": {"name": "b", "test": "bootstrap_t", "lb_gt_c": 0.0, "comment": "seven"}},
    ],
)  # fmt: skip
def test_v1_prose_leaves_inside_structured_fields_are_scanned(over: dict[str, Any]) -> None:
    assert "UNCITED_NUMBER" in _codes(_problems(_spec(**over)))


def test_v1_cited_prose_leaf_inside_a_structured_field_is_accepted() -> None:
    sig = {"kind": "rule_ref", "rule_ref": RULE_REF, "logic": "x",
           "description": "fires when the 73% YES-rate holds (P001)"}  # fmt: skip
    assert _problems(_spec(signal=sig)) == []
    sig["description"] = "fires when the 73% YES-rate holds (P999)"
    assert "UNRESOLVED_CITE:P999" in _problems(_spec(signal=sig))


def test_v1_structured_expression_keys_and_numeric_leaves_are_exempt() -> None:
    # Numbers in rule expressions, filters, offsets and dates are the trade's parameters
    # (in the fingerprint), not empirical claims; numeric leaves are structured numbers.
    spec = _spec(
        signal={"kind": "rule_ref", "rule_ref": "m:f2", "logic": "max >= floor + 2",
                "min_edge_c": 3},
        population={"view": "wx_train", "filter": "quote_age_s <= 120"},
        decision_time={"anchor": "quote_observed_at", "offset_s": 0, "quote_max_age_s": 120},
        trade_rule={**WX_TR, "size": 1, "slippage_c": 1, "fee": "kalshi_fee_cents(ask,size)",
                    "legs": [{"side": "rule", "price": "ask"}], "exit": "settlement"},
        provenance={"generator": "synthesis 2026-10-19", "parents": ["A:H3"],
                    "inspired_by_data_seen": [{"start": "2026-09-01", "end": "2026-09-30"}]},
    )  # fmt: skip
    # "m:f2" keeps a digit in the exempt rule_ref: only V7's catalog check refuses it.
    problems = _problems(spec)
    assert len(problems) == 1 and _codes(problems) == {"RULE_REF"}, problems


def test_v1_structured_exempt_keys_are_pinned_by_value() -> None:
    assert hs.STRUCTURED_EXEMPT_KEYS == frozenset(
        {
            "view", "filter", "anchor", "kind", "rule_ref",
            "rule_digest", "logic", "fee", "side", "price", "exit", "stat", "cluster",
            "zero_trade_cluster", "name", "test", "start", "end", "date_reached",
            "generator", "parents",
        }
    )  # fmt: skip


@pytest.mark.parametrize(
    ("text", "words"),
    [
        ("Takers overpay by about seven cents in forty percent of cases.",
         ["seven", "forty", "percent"]),
        ("One maker in a hundred re-quotes.", ["One", "hundred"]),
        ("Zero fills and twenty misses.", ["Zero", "twenty"]),
        ("A thousand quotes, ninety stale.", ["thousand", "ninety"]),
        ("Twelve of them, per cent wise.", ["Twelve", "per cent"]),
    ],
)  # fmt: skip
def test_v1_spelled_out_numbers_need_a_cite(text: str, words: list[str]) -> None:
    problems = _problems(_spec(mechanism=text))
    for w in words:
        assert f"UNCITED_NUMBER:{w}" in problems
    assert _problems(_spec(mechanism=text[:-1] + " (P001).")) == []


@pytest.mark.parametrize("text", ["Someone often bids; none lone.", "Tone and attention."])
def test_v1_number_words_inside_other_words_are_not_numbers(text: str) -> None:
    assert _problems(_spec(mechanism=text)) == []


def test_v1_number_words_are_pinned_by_value() -> None:
    assert hs.NUMBER_WORDS == (
        "zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine",
        "ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen",
        "seventeen", "eighteen", "nineteen", "twenty", "thirty", "forty", "fifty", "sixty",
        "seventy", "eighty", "ninety", "hundred", "thousand", "million", "billion",
        "percent", "per cent", "percentage", "pct",
    )  # fmt: skip


@pytest.mark.parametrize("text", ["Crossed 24 times (XP001).", "Crossed 24 times (P001a)."])
def test_v1_cite_glued_to_an_identifier_does_not_cite(text: str) -> None:
    assert "UNCITED_NUMBER:24" in _problems(_spec(mechanism=text))


def test_v1_four_digit_ids_are_cites() -> None:
    facts = {"P001": "weather", "P002": "weather", "T001": "weather", "P1001": "weather"}
    packets = _Packets(facts=facts, terms_unverified={"weather": False})
    assert _problems(_spec(mechanism="Crossed 24 times (P1001)."), packets=packets) == []
    problems = _problems(_spec(falsifier="Packet P9999 says otherwise."), packets=packets)
    assert "UNRESOLVED_CITE:P9999" in problems
    assert "UNRESOLVED_CITE:P1001" in _problems(_spec(falsifier="Packet P1001 says so."))


def test_v1_numbers_cite_must_be_a_p_or_t_id_even_if_a_packet_had_another() -> None:
    facts = {"P001": "weather", "P002": "weather", "T001": "weather", "Q001": "weather"}
    packets = _Packets(facts=facts, terms_unverified={"weather": False})
    problems = _problems(_spec(numbers=[{"value": 40, "cite": "Q001"}]), packets=packets)
    assert "UNRESOLVED_CITE:Q001" in problems


@pytest.mark.parametrize("mark", ["!", "?"])
def test_v1_bang_and_question_mark_end_a_sentence(mark: str) -> None:
    problems = _problems(_spec(mechanism=f"Crossed 24 times (P001){mark} Spread was 3 cents."))
    assert "UNCITED_NUMBER:3" in problems
    assert "UNCITED_NUMBER:24" not in problems


def test_v1_one_resolving_cite_cites_the_sentence_beside_an_unresolved_one() -> None:
    assert _problems(_spec(mechanism="Crossed 24 times (P001, P999).")) == ["UNRESOLVED_CITE:P999"]


@pytest.mark.parametrize("cite", [123, ["P001"], {"id": "P001"}, 1.5, True])
def test_v1_non_string_numbers_cite_is_unresolved_not_a_crash(cite: Any) -> None:
    problems = _problems(_spec(numbers=[{"value": 40, "cite": cite}]))
    assert f"UNRESOLVED_CITE:{cite}" in problems


def test_v1_cite_resolves_in_the_specs_domain_when_ids_repeat_across_domains() -> None:
    # PacketIndex over a week dir numbers P### per domain: P001 exists in weather AND nfl,
    # so domain_of("P001") is None. A weather spec's P001 must still resolve (in weather).
    facts = {("weather", "P001"), ("weather", "P002"), ("weather", "T001"),
             ("nfl", "P001"), ("nfl", "T001")}  # fmt: skip
    packets = _MultiDomainPackets(facts, {"weather": frozenset({"wx_train"})})
    assert _problems(_spec(), packets=packets) == []
    problems = _problems(_spec(mechanism="Crossed 24 times (P009)."), packets=packets)
    assert "UNRESOLVED_CITE:P009" in problems


# 2. V8 gaps


@pytest.mark.parametrize(
    "query",
    [
        "SELECT 0 AS killed",
        "SELECT 1 AS killed WHERE 1 = 1",
        "WITH t AS (SELECT 1 AS x) SELECT x AS killed FROM t",
        "WITH wx_train AS (SELECT 1 AS x) SELECT x AS killed FROM wx_train",
        "SELECT (SELECT 1) AS killed",
    ],
)
def test_v8_kill_query_must_read_a_sandbox_table(query: str) -> None:
    problems = _problems(_spec(kill_query=query))
    assert "KILL_QUERY" in _codes(problems), problems


@pytest.mark.parametrize(
    "query",
    [
        "SELECT count(*) AS killed FROM (SELECT 1) a, secret_tbl",
        "SELECT count(*) AS killed FROM (SELECT * FROM wx_train) a, holdout_rows",
        "SELECT * FROM wx_train a JOIN (SELECT 1) b ON 1, holdout_rows",
        "select * from wx_train NOT INDEXED, holdout_rows",
        "select * from wx_train INDEXED BY ix, holdout_rows",
        "select * from wx_train 'a', holdout_rows",
        "select * from wx_train [a], holdout_rows",
        "select * from wx_train `a`, holdout_rows",
        "select * from wx_train as [a], holdout_rows",
        "SELECT * FROM (wx_train JOIN holdout_rows)",
        "SELECT * FROM wx_train WHERE note = ', holdout_rows AS (' "
        "AND x IN (SELECT y FROM holdout_rows)",
        "SELECT * FROM (WITH holdout_rows AS (SELECT 1) SELECT * FROM holdout_rows) a, "
        "holdout_rows",
        "select * from wx_train as a, holdout_rows",
        "SELECT * FROM wx_train a, 'holdout_rows'",
        "SELECT * FROM wx_train WHERE x = 'open",
        "SELECT * FROM (SELECT * FROM wx_train",
        "SELECT * FROM wx_train)",
        "SELECT * FROM",
    ],
)
def test_v8_sources_hidden_behind_subqueries_aliases_or_strings_are_refused(query: str) -> None:
    problems = _problems(_spec(kill_query=query))
    assert "KILL_QUERY" in _codes(problems), problems


@pytest.mark.parametrize(
    "query",
    [
        "WITH t AS (SELECT 1) INSERT INTO wx_train SELECT * FROM t",
        "WITH t AS (SELECT 1) UPDATE wx_train SET x = 1",
        "WITH t AS (SELECT 1) REPLACE INTO wx_train SELECT * FROM t",
        "with t as (select 1) replace   into wx_train select * from t",
        "with t as (select 1) insert or replace into wx_train select * from t",
        # These read a sandbox table, so only the write-keyword screen can refuse them.
        "WITH t AS (SELECT * FROM wx_train) INSERT INTO wx_quotes SELECT * FROM t",
        "WITH t AS (SELECT * FROM wx_train) UPDATE wx_quotes SET x = (SELECT 1 FROM t)",
        "with t as (select * from wx_train) replace into wx_quotes select * from t",
    ],
)
def test_v8_with_prefixed_dml_is_refused(query: str) -> None:
    # The refusal must be the write screen itself, not a later screen that happens to fire
    # (a DML statement with no FROM also "reads no TRAIN sandbox table").
    problems = _problems(_spec(kill_query=query))
    assert [p for p in problems if p.startswith("KILL_QUERY:forbidden keyword")], problems


@pytest.mark.parametrize(
    ("query", "outside"),
    [
        ("SELECT count(*) AS killed FROM (SELECT 1) a, secret_tbl", "secret_tbl"),
        ("SELECT count(*) AS killed FROM (SELECT * FROM wx_train) a, holdout_rows",
         "holdout_rows"),
        ("SELECT * FROM wx_train a JOIN (SELECT 1) b ON 1, holdout_rows", "holdout_rows"),
        ("select * from wx_train as a, holdout_rows", "holdout_rows"),
        ("select * from wx_train NOT INDEXED, holdout_rows", "holdout_rows"),
        ("SELECT * FROM wx_train AS A, Holdout_Rows", "Holdout_Rows"),
    ],
)  # fmt: skip
def test_v8_hidden_outside_source_is_named_in_the_refusal(query: str, outside: str) -> None:
    # Pins WHY the query is refused: the comma-joined source is screened and named, not
    # refused by the "reads no TRAIN sandbox table" fallback after it went unseen.
    problems = _problems(_spec(kill_query=query))
    named = [p for p in problems if p.startswith("KILL_QUERY:tables not in") and outside in p]
    assert named, problems


def test_v8_replace_function_is_not_a_write() -> None:
    assert _problems(_spec(kill_query="SELECT replace(note, 'a', 'b') FROM wx_train")) == []


@pytest.mark.parametrize(
    "query",
    [
        "WITH T AS (SELECT * FROM wx_train) SELECT * FROM T",
        "WITH T AS (SELECT * FROM wx_train) SELECT * FROM t",
        'WITH "t" AS (SELECT * FROM wx_train) SELECT * FROM "t"',
        "WITH RECURSIVE t(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM t WHERE n < 3) "
        "SELECT count(*) AS killed FROM t, wx_train",
        "WITH t(a) AS (SELECT x FROM wx_train) SELECT a FROM t",
        "WITH t(a, b) AS (SELECT x, y FROM wx_train) SELECT a FROM t",
        "WITH t AS MATERIALIZED (SELECT * FROM wx_train) SELECT * FROM t",
        "WITH t AS NOT MATERIALIZED (SELECT * FROM wx_train) SELECT * FROM t",
        "with t as (select * from wx_train) select * from t",
        "WITH t AS (SELECT * FROM wx_train), u AS (SELECT * FROM t) SELECT * FROM u, t",
        "SELECT * FROM wx_train AS a, wx_quotes b WHERE a.k = b.k",
        "SELECT * FROM (SELECT * FROM wx_train) a, wx_quotes",
        "SELECT * FROM wx_train a JOIN (SELECT k FROM wx_quotes) b ON a.k = b.k, wx_quotes",
        "SELECT * FROM (wx_train JOIN wx_quotes USING (k))",
        "SELECT a, b, (SELECT max(x) FROM wx_quotes) AS m FROM wx_train ORDER BY a, b",
        "SELECT CASE WHEN count(*) = 0 THEN 1 ELSE 0 END AS killed FROM wx_train "
        "WHERE note = 'from holdout_rows, x' GROUP BY a, b LIMIT 1",
        "SELECT * FROM wx_train NOT INDEXED",
        "SELECT * FROM wx_train WHERE x = 'it''s from holdout_rows, y'",
        "SELECT x FROM wx_train UNION SELECT y FROM wx_quotes",
    ],
)
def test_v8_valid_query_forms_are_accepted(query: str) -> None:
    assert _problems(_spec(kill_query=query)) == []


def test_v8_underscore_leading_sandbox_table_is_a_name() -> None:
    packets = _Packets(sandbox_tables=frozenset({"wx_train", "_wx_quotes"}))
    assert _problems(_spec(kill_query="SELECT * FROM _wx_quotes"), packets=packets) == []


def test_v8_tables_of_another_domains_sandbox_are_refused() -> None:
    facts = {("weather", "P001"), ("weather", "P002"), ("weather", "T001")}
    tables = {"weather": frozenset({"wx_train"}), "nfl": frozenset({"nfl_games"})}
    packets = _MultiDomainPackets(facts, tables)
    assert _problems(_spec(), packets=packets) == []
    problems = _problems(_spec(kill_query="SELECT * FROM nfl_games"), packets=packets)
    assert "KILL_QUERY" in _codes(problems)


@pytest.mark.parametrize(
    "kw",
    ["PRAGMA", "ATTACH", "DETACH", "INSERT", "UPDATE", "DELETE", "CREATE", "DROP", "ALTER",
     "VACUUM", "REINDEX", "ANALYZE", "TRUNCATE", "GRANT", "COPY", "REPLACE INTO"],
)  # fmt: skip
def test_v8_forbidden_keyword_list_is_pinned(kw: str) -> None:
    q = f"SELECT * FROM wx_train WHERE x = '{kw}'"
    assert "KILL_QUERY" in _codes(_problems(_spec(kill_query=q)))
    q = f"SELECT * FROM wx_train WHERE x = '{kw.lower()}'"
    assert "KILL_QUERY" in _codes(_problems(_spec(kill_query=q)))
    q = f"SELECT {kw.split()[0].lower()}_col FROM wx_train"
    assert _problems(_spec(kill_query=q)) == []


# 3. fingerprint canonicalisation


def test_fingerprint_integral_float_equals_int() -> None:
    base = hs.spec_fingerprint(_spec())
    assert hs.spec_fingerprint(_spec(trade_rule={**_spec()["trade_rule"], "size": 1.0})) == base
    a = _spec(signal={**_spec()["signal"], "min_edge_c": 3})
    b = _spec(signal={**_spec()["signal"], "min_edge_c": 3.0})
    assert hs.spec_fingerprint(a) == hs.spec_fingerprint(b)
    gy = _Graveyard(fingerprints=frozenset({hs.spec_fingerprint(a)}))
    assert "GRAVEYARD_FINGERPRINT" in _codes(_problems(b, graveyard=gy))


def test_fingerprint_keeps_distinct_values_distinct() -> None:
    sig = _spec()["signal"]
    fp = hs.spec_fingerprint
    assert fp(_spec(signal={**sig, "m": 3})) != fp(_spec(signal={**sig, "m": 3.5}))
    assert fp(_spec(signal={**sig, "m": 1})) != fp(_spec(signal={**sig, "m": True}))
    assert fp(_spec(signal={**sig, "m": 0})) != fp(_spec(signal={**sig, "m": False}))
    assert fp(_spec(signal={**sig, "m": "3"})) != fp(_spec(signal={**sig, "m": 3}))
    assert fp(_spec(signal={**sig, "m": "a b"})) != fp(_spec(signal={**sig, "m": "ab"}))


def test_fingerprint_whitespace_is_normalised_in_structured_strings() -> None:
    base = hs.spec_fingerprint(_spec())
    pop = {"view": "  wx_train ", "filter": "quote_age_s   <=\n 120"}
    assert hs.spec_fingerprint(_spec(population=pop)) == base


@pytest.mark.parametrize("signal", ["buy YES when forecast > ask", ["x"], 3, None])
def test_signal_must_be_a_mapping(signal: Any) -> None:
    assert "SIGNAL_NOT_MAPPING" in _codes(_problems(_spec(signal=signal)))


def test_missing_signal_is_refused() -> None:
    spec = _spec()
    del spec["signal"]
    assert "SIGNAL_NOT_MAPPING" in _codes(_problems(spec))


def test_different_non_mapping_signals_do_not_collide() -> None:
    a = hs.spec_fingerprint(_spec(signal="buy YES when forecast > ask"))
    b = hs.spec_fingerprint(_spec(signal="buy NO when forecast < bid"))
    assert a != b


# 4. e2 superset: trade_rule.slippage_c, trade_rule.size, the feasibility buffer


@pytest.mark.parametrize("slip", [0, -1, 1.5, "1", True, None])
def test_e2_slippage_must_be_an_int_of_at_least_one(slip: Any) -> None:
    problems = _problems(_spec(trade_rule={**WX_TR, "size": 1, "slippage_c": slip}))
    assert "TRADE_RULE" in _codes(problems)


@pytest.mark.parametrize("slip", [1, 2, 7])
def test_e2_slippage_int_at_least_one_is_accepted(slip: int) -> None:
    assert _problems(_spec(trade_rule={**WX_TR, "size": 1, "slippage_c": slip})) == []


def test_e2_absent_slippage_defaults_to_the_one_cent_buffer() -> None:
    assert _problems(_spec(trade_rule={**WX_TR, "size": 1})) == []
    # hi=94 size 1: fee 1; default buffer 1 -> cap 4.
    cal = {"price_band": [40, 94]}
    assert (
        _problems(_spec(target_effect_c=4.0, calibration=cal, trade_rule={**WX_TR, "size": 1}))
        == []
    )
    problems = _problems(
        _spec(target_effect_c=4.01, calibration=cal, trade_rule={**WX_TR, "size": 1})
    )
    assert "TARGET_INFEASIBLE" in _codes(problems)


@pytest.mark.parametrize("size", [0, -1, 1.5, 2.0, "1", True])
def test_e2_size_must_be_a_positive_int_even_without_a_band(size: Any) -> None:
    spec = _spec(trade_rule={"size": size, "slippage_c": 1})
    spec["calibration"] = {"rho": 0.0}
    assert "TRADE_RULE" in _codes(_problems(spec))


def test_e2_feasibility_buffer_is_the_declared_slippage() -> None:
    # hi=94, size 1: fee 1. slippage_c 2 -> cap = 100 - 94 - 1 - 2 = 3.
    def s(target: float, slip: int) -> dict[str, Any]:
        b = _band(94)
        return _spec(target_effect_c=target, calibration=b["calibration"],
                     trade_rule={**WX_TR, "size": 1, "slippage_c": slip})  # fmt: skip

    assert _problems(s(3.0, 2)) == []
    assert "TARGET_INFEASIBLE" in _codes(_problems(s(3.01, 2)))
    assert _problems(s(4.0, 1)) == []
    assert "TARGET_INFEASIBLE" in _codes(_problems(s(2.01, 3)))


@pytest.mark.parametrize("rule", ["opaque", ["size", 1], 1])
def test_e2_non_mapping_trade_rule_is_refused(rule: Any) -> None:
    assert "TRADE_RULE" in _codes(_problems(_spec(trade_rule=rule)))


def test_e2_absent_trade_rule_takes_the_harness_defaults() -> None:
    # The harness reads trade_rule or {}: size 1, slippage 1, its own fee (NFL: weather must
    # declare its fill_mode, PLAN §20). legs and exit have no harness default to fall back
    # on (the harness reads neither), so V7 requires them: only they are refused.
    spec = _nfl_spec()
    del spec["trade_rule"]
    assert _codes(_nfl_problems(spec)) == {"TRADE_LEGS", "TRADE_EXIT"}
    assert _nfl_problems(_nfl_spec(trade_rule=dict(TERMS))) == []


# 5. batch duplicates


def test_batch_duplicate_fingerprint_refuses_the_second() -> None:
    a, b = _spec(), _spec(mechanism="Same trade, other words (P001).")
    out = hs.batch_spec_problems([a, b], PK, GY)
    assert out[0] == []
    assert _codes(out[1]) == {"DUPLICATE_IN_BATCH"}
    assert out[1] == [f"DUPLICATE_IN_BATCH:G1 {hs.spec_fingerprint(a)}"]


def test_batch_distinct_specs_are_not_duplicates_and_keep_their_own_problems() -> None:
    a, b = _spec(), _spec(target_effect_c=9.0, trade_rule={**WX_TR, "size": 1, "slippage_c": 2})
    out = hs.batch_spec_problems([a, b, _spec()], PK, GY)
    assert out[0] == []
    assert _codes(out[1]) == {"TARGET_CAP"}
    assert _codes(out[2]) == {"DUPLICATE_IN_BATCH"}


def test_batch_duplicates_use_the_window_ids() -> None:
    gy = _Graveyard(fingerprints=frozenset({hs.spec_fingerprint(_spec(), window_id="w")}))
    out = hs.batch_spec_problems([_spec()], PK, gy, window_id="w")
    assert _codes(out[0]) == {"GRAVEYARD_FINGERPRINT"}


# 6. bounds


@pytest.mark.parametrize("lb", [-50, -0.01, "0", True, None, float("nan")])
def test_bar_lb_must_be_a_non_negative_number(lb: Any) -> None:
    bar = {"name": "b", "test": "bootstrap_t", "lb_gt_c": lb}
    assert "BAR_LB" in _codes(_problems(_spec(bar=bar)))


@pytest.mark.parametrize("lb", [0, 0.0, 1.5])
def test_bar_lb_non_negative_is_accepted(lb: float) -> None:
    bar = {"name": "b", "test": "bootstrap_t", "lb_gt_c": lb}
    assert _problems(_spec(bar=bar)) == []


def test_bar_lb_absent_is_refused_as_the_harness_refuses_it() -> None:
    # ADR-032 A5: the harness's freeze_problems refuses a bar with no lb_gt_c, so the
    # generator stage must too (else every such spec is refused at freeze).
    assert _codes(_problems(_spec(bar={"name": "b", "test": "bootstrap_t"}))) == {"BAR_LB"}


@pytest.mark.parametrize("lb", [0.01, 1, 1.5])
def test_bar_lb_must_be_exactly_zero_for_the_exact_test(lb: float) -> None:
    # A24: the exact test's bound is per CLUSTER, not per contract.
    bar = {"name": "b", "test": "exact_binomial_failure_bound", "lb_gt_c": lb}
    assert _codes(_problems(_spec(bar=bar))) == {"BAR_LB"}


@pytest.mark.parametrize("lb", [0, 0.0])
def test_bar_lb_zero_is_accepted_for_the_exact_test(lb: float) -> None:
    bar = {"name": "b", "test": "exact_binomial_failure_bound", "lb_gt_c": lb}
    assert _problems(_spec(bar=bar)) == []


AS_OF = date(2026, 10, 19)


def _seen(start: str, end: str) -> dict[str, Any]:
    return _spec(provenance={"inspired_by_data_seen": [{"start": start, "end": end}]})


def test_v3_seen_range_ends_no_later_than_as_of() -> None:
    assert hs.spec_problems(_seen("2026-09-01", "2026-10-19"), PK, GY, as_of=AS_OF) == []
    problems = hs.spec_problems(_seen("2026-09-01", "2026-10-20"), PK, GY, as_of=AS_OF)
    assert "SEEN_NOT_A_RANGE" in _codes(problems)
    problems = hs.spec_problems(_seen("2026-01-01", "2099-12-31"), PK, GY, as_of=AS_OF)
    assert "SEEN_NOT_A_RANGE" in _codes(problems)


def test_v3_seen_range_starts_no_earlier_than_2020() -> None:
    assert hs.spec_problems(_seen("2020-01-01", "2020-01-02"), PK, GY, as_of=AS_OF) == []
    problems = hs.spec_problems(_seen("2019-12-31", "2020-01-02"), PK, GY, as_of=AS_OF)
    assert "SEEN_NOT_A_RANGE" in _codes(problems)
    problems = hs.spec_problems(_seen("0001-01-01", "2026-01-01"), PK, GY, as_of=AS_OF)
    assert "SEEN_NOT_A_RANGE" in _codes(problems)


def test_v3_seen_bounds_default_to_today() -> None:
    assert "SEEN_NOT_A_RANGE" in _codes(_problems(_seen("2026-01-01", "2099-12-31")))
    assert hs.SEEN_EARLIEST == date(2020, 1, 1)


# 7. pins by value


def test_hunt_domains_are_pinned_by_value() -> None:
    assert hs.HUNT_DOMAINS == frozenset(
        {"nfl", "crypto", "economics", "mlb", "nhl", "weather", "equities", "futures"}
    )


def test_trade_fields_are_pinned_by_value_and_each_moves_the_fingerprint() -> None:
    assert hs.TRADE_FIELDS == (
        "domain", "population", "decision_time", "signal", "trade_rule", "unit", "bar"
    )  # fmt: skip
    base = hs.spec_fingerprint(_spec())
    for over in (
        {"population": {"view": "wx_train", "filter": "quote_age_s <= 60"}},
        {"decision_time": {"anchor": "metar_report_ts", "quote_max_age_s": 60}},
        {"signal": {"kind": "rule_ref", "rule_ref": "m:g", "logic": "x"}},
        {"trade_rule": {"size": 2, "slippage_c": 1}},
        {"unit": {"stat": "ratio_per_contract", "cluster": "game"}},
        {"bar": {"name": "x", "test": "bootstrap_t", "lb_gt_c": 0.0}},
        {"domain": "nfl"},
    ):
        assert hs.spec_fingerprint(_spec(**over)) != base, over


def test_tests_are_pinned_by_value() -> None:
    assert hs.TESTS == frozenset({"bootstrap_t", "exact_binomial_failure_bound"})
    assert hs.BOOTSTRAP_TEST == "bootstrap_t"
    assert hs.EXACT_TEST == "exact_binomial_failure_bound"


@pytest.mark.parametrize(
    ("folded", "plain"),
    [("ＡＢＣ ｓｔａｌｅ", "abc stale"), ("ﬁx the ﬂow", "fix the flow"), ("Ⅻ²", "xii2")],
)
def test_mechanism_key_applies_nfkc_compatibility_folding(folded: str, plain: str) -> None:
    assert hs.mechanism_key(folded) == hs.mechanism_key(plain)


def test_blank_mechanism_never_warns() -> None:
    gy = _Graveyard(mechanism_keys={hs.mechanism_key(""): "hunt-blank"})
    assert _problems(_spec(mechanism="   "), graveyard=gy) == []


# 8. generator fences


def test_parse_ignores_non_json_fences() -> None:
    text = "Notes:\n```text\nnot json\n```\n```json\n[]\n```\n"
    assert hs.parse_generator_output(text) == []
    text = "```sql\nSELECT 1\n```\n```json\n[]\n```\n```\nplain\n```"
    assert hs.parse_generator_output(text) == []


def test_parse_fence_ends_at_the_first_closing_backticks() -> None:
    text = "```json\n[]\n```\nLater, wrap SQL in ``` fences ```."
    assert hs.parse_generator_output(text) == []


# 9. addendum: the kill-query contract and the closed field set


def test_generator_addendum_states_the_kill_query_result_shape_and_tables() -> None:
    addendum = hs.load_prompt("generator").split(hs.ADDENDUM_MARKER, 1)[1]
    needles = [
        "exactly one row", "`killed`", "1 = the TRAIN data falsifies", "0 = it does not",
        "must read at least one sandbox table", "wx_quotes", "wx_verdicts", "nfl_games",
        "nfl_snapshots", "nfl_results",
        "no other top-level field", "spelled-out", "slippage_c", "lb_gt_c",
        '"lb_gt_c" (required', "exactly 0 when the test is",
        "2020-01-01", "duplicate",
    ]  # fmt: skip
    missing = [n for n in needles if n not in addendum]
    assert missing == []
    for field in sorted(hs.ALLOWED_FIELDS):
        assert f"`{field}`" in addendum, field


def test_fingerprint_whitespace_beside_operators_is_normalised() -> None:
    # review r_fp.py: a dead spec resubmitted as "quote_age_s<=120" for "quote_age_s <= 120"
    base = hs.spec_fingerprint(_spec())
    assert hs.spec_fingerprint(_spec(population={"view": "wx_train",
                                                 "filter": "quote_age_s<=120"})) == base  # fmt: skip
    sig = {**_spec()["signal"], "logic": "running max>=floor+2"}
    assert hs.spec_fingerprint(_spec(signal=sig)) == base
    # words stay words: "a b" is not "ab"
    sig = {**_spec()["signal"], "logic": "runningmax >= floor + 2"}
    assert hs.spec_fingerprint(_spec(signal=sig)) != base


# ── fix_A: kills for mutants of the new code (ids from fix_A/mutants_fixA.json) ──


def test_v1_id_known_only_in_other_domains_does_not_resolve() -> None:  # F-V1-R2
    facts = {("weather", "P001"), ("weather", "P002"), ("weather", "T001"),
             ("nfl", "P050"), ("crypto", "P050")}  # fmt: skip
    packets = _MultiDomainPackets(facts, {"weather": frozenset({"wx_train"})})
    problems = _problems(_spec(mechanism="Crossed 24 times (P050)."), packets=packets)
    assert "UNRESOLVED_CITE:P050" in problems
    assert "UNCITED_NUMBER:24" in problems


def test_v1_list_leaves_under_an_exempt_key_stay_exempt() -> None:  # F-V1-S3
    prov = {"generator": "g", "parents": ["A:H3", "run of 2026-10-19"],
            "inspired_by_data_seen": [{"start": "2026-09-01", "end": "2026-09-30"}]}  # fmt: skip
    assert _problems(_spec(provenance=prov)) == []


def test_v1_per_cent_with_any_whitespace_is_a_number_word() -> None:  # F-V1-W4
    assert "UNCITED_NUMBER:per  cent" in _problems(_spec(mechanism="Most, per  cent wise."))


def test_fingerprint_canonicalises_inside_lists() -> None:  # F-FP-8
    sig = _spec()["signal"]
    a = hs.spec_fingerprint(_spec(signal={**sig, "steps": [3, 4.0, " a  b "]}))
    assert a == hs.spec_fingerprint(_spec(signal={**sig, "steps": [3.0, 4, "a b"]}))


def test_v3_seen_bound_uses_the_given_as_of() -> None:  # F-V3-7
    problems = hs.spec_problems(_seen("2026-09-01", "2026-09-30"), PK, GY, as_of=date(2026, 9, 15))
    assert "SEEN_NOT_A_RANGE" in _codes(problems)


@pytest.mark.parametrize(
    "query",
    [
        "SELECT * FROM (holdout_rows) JOIN wx_train ON 1",  # F-V8-S4
        "SELECT * FROM wx_train,",  # F-V8-S8
    ],
)
def test_v8_parenthesised_source_and_dangling_comma_are_refused(query: str) -> None:
    assert "KILL_QUERY" in _codes(_problems(_spec(kill_query=query)))


def test_v8_domain_without_a_sandbox_has_no_tables() -> None:  # F-V8-R5
    facts = {("weather", "P001"), ("weather", "P002"), ("weather", "T001")}
    packets = _MultiDomainPackets(facts, {"nfl": frozenset({"wx_train"})})
    assert "KILL_QUERY" in _codes(_problems(_spec(), packets=packets))


def test_batch_every_repeat_names_the_first_spec() -> None:  # F-B-4
    fp = hs.spec_fingerprint(_spec())
    out = hs.batch_spec_problems([_spec(), _spec(), _spec()], PK, GY)
    assert out[1] == out[2] == [f"DUPLICATE_IN_BATCH:G1 {fp}"]


def test_v8_query_not_starting_with_select_or_with_is_refused() -> None:  # V8-05
    # SQLite runs VALUES ... UNION SELECT; it reads a sandbox table and holds no forbidden
    # keyword, so only the first-word rule refuses it.
    q = "VALUES (1) UNION SELECT x FROM wx_train"
    assert "KILL_QUERY" in _codes(_problems(_spec(kill_query=q)))


def test_v6_non_bool_decidable_never_counts_as_decidable() -> None:  # X-V6-04
    problems = _problems(_spec(detectable_effect=[_row(decidable="marginal")]))
    assert "DETECTABLE_EFFECT:no row has decidable: true" in problems


def test_v1_number_word_prefix_of_a_longer_word_is_not_a_number() -> None:  # F-V1-W3b
    assert _problems(_spec(mechanism="Tenants weigh the seventh option.")) == []


# ── kills for the fix-round equivalents that were NOT equivalent (one per mutant id) ──


def test_v8_close_then_reopen_parenthesis_is_unbalanced() -> None:  # F-V8-S6
    # Depth goes -1 then back to 0: only the running depth < 0 check sees it.
    q = "SELECT x AS killed FROM wx_train WHERE x) > (0"
    assert "KILL_QUERY:unbalanced parentheses" in _problems(_spec(kill_query=q))


def test_v8_call_named_like_a_sandbox_table_is_a_function_call() -> None:  # F-V8-S9
    problems = _problems(_spec(kill_query="SELECT * FROM wx_train(1)"))
    assert "KILL_QUERY:source 'wx_train' is a function call" in problems


def test_batch_duplicate_names_the_windowed_fingerprint() -> None:  # F-B-1
    out = hs.batch_spec_problems([_spec(), _spec()], PK, GY, window_id="w", season_id="s")
    fp = hs.spec_fingerprint(_spec(), window_id="w", season_id="s")
    assert fp != hs.spec_fingerprint(_spec())
    assert out[1] == [f"DUPLICATE_IN_BATCH:G1 {fp}"]


def test_batch_passes_as_of_to_each_spec() -> None:  # F-B-5
    # The range ends before today but after the given as_of: only a passed as_of refuses it.
    spec = _seen("2026-09-01", "2026-10-02")
    out = hs.batch_spec_problems([spec], PK, GY, as_of=date(2026, 10, 1))
    assert _codes(out[0]) == {"SEEN_NOT_A_RANGE"}


@pytest.mark.parametrize("flag", [None, 0, "false"])
def test_v7_non_bool_terms_flag_is_unverified(flag: Any) -> None:  # V7-18, X-V7-21
    # Fail closed: only a literal False marks a terms card verified.
    packets = _Packets(terms_unverified={"weather": flag})
    assert "VENUE_TERMS_UNVERIFIED" in _codes(_problems(_spec(), packets=packets))


def test_refusals_keep_a_problem_whose_detail_says_warn() -> None:  # X-W-08
    # A WARN_ inside the DETAIL (a field or table the generator named) is not a warning.
    problems = _problems(_spec(WARN_note="x", kill_query="SELECT * FROM WARN_tbl"))
    kept = hs.refusals(problems)
    assert "UNKNOWN_FIELD:WARN_note" in kept
    assert [p for p in kept if p.startswith("KILL_QUERY:") and "WARN_tbl" in p], kept


# Mutation re-run survivors (mut2): each test kills the named mutant.


@pytest.mark.parametrize(
    "query",
    [
        "SELECT COUNT(*) AS killed FROM wx_quotes GROUP BY a, b",  # G-V8-S13
        "SELECT 1 AS killed FROM wx_quotes LIMIT 1, 2",  # G-V8-S17
        "SELECT * FROM (WITH c AS (SELECT 1) SELECT * FROM wx_quotes)",  # G-V8-S16
        "SELECT [killed] FROM wx_quotes",  # F-V8-T3
        "SELECT `killed` FROM wx_quotes",  # F-V8-T3
    ],
)
def test_v8_source_list_ends_and_quoted_identifiers_are_accepted(query: str) -> None:
    assert _problems(_spec(kill_query=query)) == []


@pytest.mark.parametrize(
    "query",
    [
        "SELECT 'abc AS killed FROM wx_quotes",
        'SELECT "abc AS killed FROM wx_quotes',
        "SELECT [abc AS killed FROM wx_quotes",
        "SELECT `abc AS killed FROM wx_quotes",
    ],
)
def test_v8_every_unterminated_quote_or_bracket_is_refused(query: str) -> None:  # G-V8-T6
    problems = _problems(_spec(kill_query=query))
    assert [p for p in problems if p.startswith("KILL_QUERY:") and "unterminated" in p], problems


def test_v1_non_ascii_digit_in_non_string_prose_is_a_number() -> None:  # F-V1-X30
    assert "UNCITED_NUMBER:\u0663" in _problems(_spec(mechanism=["it took \u0663 tries"]))
    assert "UNCITED_NUMBER:\uff15" in _problems(_spec(mechanism=["it took \uff15 tries"]))
    assert _problems(_spec(mechanism=["it took \u0663 tries (P001)"])) == []


def test_v1_every_unresolved_cite_in_a_sentence_is_reported() -> None:  # G-V1-C3
    problems = _problems(_spec(mechanism="Thin cells lag (P998) and (P999)."))
    assert "UNRESOLVED_CITE:P998" in problems and "UNRESOLVED_CITE:P999" in problems


def test_batch_passes_season_to_each_spec() -> None:  # G-B-9
    fp = hs.spec_fingerprint(_spec(), season_id="2026")
    gy = _Graveyard(fingerprints=frozenset({fp}))
    assert hs.batch_spec_problems([_spec()], PK, gy) == [[]]
    assert hs.batch_spec_problems([_spec()], PK, gy, season_id="2026") == [
        [f"GRAVEYARD_FINGERPRINT:{fp}"]
    ]


def test_hunt_today_is_the_kalshi_et_civil_day(monkeypatch: pytest.MonkeyPatch) -> None:  # G-V3-8
    class _Frozen(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:  # type: ignore[override]
            return datetime(2026, 10, 20, 2, 0, tzinfo=UTC)

    monkeypatch.setattr(hs, "datetime", _Frozen)
    # 02:00Z on 10-20 is still 10-19 in New York; a UTC basis would say 10-20.
    assert hs.hunt_today() == date(2026, 10, 19)


# ---- panel round 1 fold (A4, A8) -------------------------------------------------------
def test_r1_a8_an_exempt_key_outside_the_trade_fields_is_scanned() -> None:  # E8
    spec = _spec(tail_bound={"name": "the wrong-direction rate is 40 percent"})
    assert "UNCITED_NUMBER" in _codes(_problems(spec))


def test_r1_a8_a_number_in_a_structured_mapping_key_is_scanned() -> None:  # E8b
    spec = _spec(tail_bound={"wins 93 percent of days": True})
    assert "UNCITED_NUMBER:93" in _problems(spec)
    sig = {**_spec()["signal"], "fires on 73% of days": "x"}
    assert "UNCITED_NUMBER:73" in _problems(_spec(signal=sig))


def test_r1_a8_trade_field_exemptions_and_non_trade_dates_still_hold() -> None:
    # bar.name stays an identifier; provenance ids/dates and detectable_effect dates stay
    # exempt (they are not claims), so a valid spec is unchanged.
    assert (
        _problems(_spec(bar={"name": "venue-net-v2", "test": "bootstrap_t", "lb_gt_c": 0.0})) == []
    )
    prov = {"generator": "synthesis 2026-10-19", "parents": ["run of 2026-10-19"],
            "inspired_by_data_seen": [{"start": "2026-09-01", "end": "2026-09-30"}]}  # fmt: skip
    assert _problems(_spec(provenance=prov)) == []
    assert set(hs.NON_TRADE_EXEMPT_KEYS) == set(hs.STRUCTURED_FIELDS) - set(hs.TRADE_FIELDS)


def test_generator_prompt_forbids_counts_written_as_words() -> None:
    # cycle 1b attempt 1: both specs refused UNCITED_NUMBER:two for "either of two cases"
    text = " ".join(hs.load_prompt("generator").split(hs.ADDENDUM_MARKER, 1)[1].split())
    assert (
        'In prose fields, do not write counts as words ("two", "three", "either of two '
        'cases"); rephrase without the number, or cite it.'
    ) in text
    assert "SANDBOX SCHEMA block lists every column of each table" in text


# ── the generator prompt states what the validator and sandbox enforce (10-22 audit) ──


def _addendum_flat() -> str:
    return " ".join(hs.load_prompt("generator").split(hs.ADDENDUM_MARKER, 1)[1].split())


def test_generator_prompt_enums_and_caps_equal_the_code_constants() -> None:
    from sibyl.research import hunt_cycle as hc

    text = _addendum_flat()
    (domains,) = re.findall(r"`domain`: one of (.*?) - `venue_series`", text)
    assert set(re.findall(r'"([a-z]+)"', domains)) == set(hs.HUNT_DOMAINS)
    assert f"at most {hs.MAX_SPECS_PER_BATCH} specs" in text
    (inc,) = re.findall(r"any of the keys (.*?) is refused", text)
    assert set(re.findall(r'"(\w+)"', inc)) == set(hs.INCUMBENT_KEYS)
    assert f"longer than {hc.DEFAULT_SANDBOX_TIMEOUT_S:g} seconds" in text
    assert f"n_clusters >= {hs.CLUSTER_FLOOR_N} and n_for_target >= {hs.CLUSTER_FLOOR_N}" in text
    assert f"start on or after {hs.SEEN_EARLIEST.isoformat()}" in text


def test_generator_prompt_exempt_keys_equal_the_validator_sets() -> None:
    text = _addendum_flat()
    (trade,) = re.findall(r"`unit` and `bar`: (.*?); inside `detectable_effect`", text)
    assert {k.strip() for k in trade.split(",")} == set(hs.STRUCTURED_EXEMPT_KEYS)
    (de,) = re.findall(r"inside `detectable_effect`: (.*?); inside `provenance`", text)
    assert {k.strip() for k in de.split(",")} == set(hs.NON_TRADE_EXEMPT_KEYS["detectable_effect"])
    (pv,) = re.findall(r"inside `provenance`: (.*?); nothing inside", text)
    assert {k.strip() for k in pv.split(",")} == set(hs.NON_TRADE_EXEMPT_KEYS["provenance"])
    assert "nothing inside `calibration` or `tail_bound`" in text
    assert not hs.NON_TRADE_EXEMPT_KEYS["calibration"]
    assert not hs.NON_TRADE_EXEMPT_KEYS["tail_bound"]
    for field in ("population", "decision_time", "signal", "trade_rule", "unit", "bar"):
        assert field in hs.TRADE_FIELDS


def test_generator_prompt_forbidden_sql_words_are_exactly_the_refused_ones() -> None:
    text = _addendum_flat()
    (words,) = re.findall(r"the words (.*?) anywhere \(any case", text)
    listed = [w.strip() for w in re.split(r",| and ", words) if w.strip()]
    for w in listed:  # each listed word is refused, even inside a string literal
        sql = f"SELECT 0 AS killed FROM wx_train WHERE ticker = '{w.lower()}'"
        assert hs._FORBIDDEN_SQL_RE.search(sql), w
    alternation = hs._FORBIDDEN_SQL_RE.pattern.split(r")\b|")[0].split("(", 1)[1]
    assert set(alternation.split("|")) | {"REPLACE INTO"} == set(listed)


def test_generator_prompt_pins_the_audited_rules() -> None:
    text = _addendum_flat()
    for line in (
        "a `bar` holding any of the keys",
        "fee is kalshi_fee_cents(p_max, size)",
        "integer cents with 1 <= lo <= hi <= 99",
        '"alpha" (a number strictly between 0 and 1)',
        '"sd_c" (a number > 0)',
        'a cite before a ";" does not cover the clause after it',
        "A cite that does not exist in this domain's cards refuses the spec too",
        "and to every KEY of a structured object",
        "A JSON number value (not a string) inside a structured object is exempt",
        'a `trade_rule` "legs" text',
        "the character pairs `--` and `/*` anywhere, string literals included",
        "neither a sandbox table nor a CTE named in the query's LEADING `WITH`",
        "WITH RECURSIVE (the sandbox denies it)",
        "start <= end",
        "`inspired_by_data_seen` lives ONLY inside `provenance`",
    ):
        assert line in text, line


def test_generator_prompt_claims_hold_against_the_validator() -> None:
    # each claim the audit added, driven through spec_problems
    legs = _spec(trade_rule={"size": 1, "slippage_c": 1, "legs": ["buy YES 1 lot"]})
    assert "UNCITED_NUMBER:1" in _problems(legs)
    semi = _spec(mechanism="Quotes survive 40 seconds (P001); 30 of them are stale.")
    assert "UNCITED_NUMBER:30" in _problems(semi)
    key = _spec(tail_bound={"loses 7 cents": True})
    assert "UNCITED_NUMBER:7" in _problems(key)
    top = _spec(inspired_by_data_seen=[{"start": "2026-09-01", "end": "2026-09-30"}])
    assert "UNKNOWN_FIELD:inspired_by_data_seen" in _problems(top)
    rev = _spec(
        provenance={"inspired_by_data_seen": [{"start": "2026-09-30", "end": "2026-09-01"}]}
    )
    assert any(p.startswith("SEEN_NOT_A_RANGE") for p in _problems(rev))
    band = _spec(calibration={"price_band": [60, 40]})
    assert any(p.startswith("CALIBRATION") for p in _problems(band))
    for row_over in ({"sd_c": 0}, {"alpha": 1}, {"n_clusters": 60.0}):
        row = {**_spec()["detectable_effect"][0], **row_over}
        bad = _spec(detectable_effect=[row])
        assert any(p.startswith("DETECTABLE_EFFECT") for p in _problems(bad)), row_over
    inc = _spec(bar={"test": "bootstrap_t", "lb_gt_c": 0.0, "vs_model": "v7"})
    assert any(p.startswith("BAR_INCUMBENT") for p in _problems(inc))
    for sql in (
        "SELECT 0 AS killed FROM wx_train WHERE ticker = 'a--b'",
        "SELECT 0 AS killed FROM json_each('[1]')",
        "SELECT 0 AS killed FROM [wx_train]",
        "SELECT 0 AS killed FROM wx_train WHERE x IN (WITH c AS (SELECT 1) SELECT * FROM c)",
    ):
        assert any(p.startswith("KILL_QUERY") for p in _problems(_spec(kill_query=sql))), sql


def test_r1_a4_the_generator_prompt_bounds_seen_data_by_train_end_not_as_of() -> None:
    text = hs.load_prompt("generator")
    (line,) = [ln for ln in text.splitlines() if "end no later than" in ln]
    assert "train_end" in line and "as_of" not in line


# ── the prompt's V1 trap examples cannot drift from V1 (10-22 peer audit) ─────────────


def _trap_lists() -> tuple[list[str], list[str]]:
    text = _addendum_flat()
    (unsafe, safe) = re.findall(r"UNSAFE: (.*?) SAFE: (.*?) Dates belong", text)[0]
    return re.findall(r"`([^`]+)`", unsafe), re.findall(r"`([^`]+)`", safe)


def test_generator_prompt_lists_the_v1_traps() -> None:
    unsafe, safe = _trap_lists()
    assert len(unsafe) == 17 and len(safe) == 12
    # audit #6: a whole market ticker is an identifier, so it is a SAFE form
    assert "KXNFLRECYDS-26OCT19CHIWAS-CHICWILLIAMS18-1" in safe
    assert "3c vs. P001" in unsafe and "T-2h" in safe
    assert '"vs." and "p.m." end a sentence' in _addendum_flat()
    assert "A### anomaly id is not a cite" in _addendum_flat()


def test_every_unsafe_trap_is_refused_and_every_safe_form_passes() -> None:
    unsafe, safe = _trap_lists()
    for form in unsafe:
        problems = _problems(_spec(falsifier=f"Quotes near {form} stay stale."))
        assert any(p.startswith("UNCITED_NUMBER") for p in problems), form
    for form in safe:
        assert _problems(_spec(falsifier=f"Quotes near {form} stay stale.")) == [], form
    # an A### id is not a cite: the number beside it stays uncited
    assert "UNCITED_NUMBER:40" in _problems(_spec(falsifier="A001 shows 40 stale quotes."))
    # "p.m." splits the sentence like "vs." does
    assert "UNCITED_NUMBER:3" in _problems(_spec(falsifier="At 3 p.m. P001 shows it."))


def test_generator_prompt_states_the_freeze_rules_with_the_harness_values() -> None:
    from sibyl.research import hunt
    from sibyl.research import hunt_nfl_props as nfl

    text = _addendum_flat()
    a1, a2 = f"{hunt.alpha_i(1):.5f}", f"{hunt.alpha_i(2):.6f}"
    assert f"(α_1 ≈ {a1}, α_2 ≈ {a2})" in text and (a1, a2) == ("0.03040", "0.007599")
    assert "alpha_i = 0.05·6/(π²·i²)" in text
    assert "must be one of these slot levels (within 0.1% relative)" in text
    assert f"min({hunt.TARGET_CAP_C:g}, 0.5 × R_train)" in text
    # the fill model is per domain in prose (the exact decision_time / trade_rule shapes
    # are the DECISION TIME AND FILL block's, pinned by the v7harness tests): weather fills
    # at the triggering quote's ask, nfl at the next snapshot after kickoff -2h, both held
    # to settlement
    assert "weather: the decision is made on one quote and fills at THAT quote's ask" in text
    assert "displayed size is not verified for weather" in text
    assert nfl.ANCHOR_HOURS == 2.0
    assert "nfl: the decision is at kickoff −2h" in text
    assert "the ask of the next snapshot at or after it" in text
    assert "Both: positions are held to settlement" in text
    assert "next_book_snapshot_ask" not in text


# ── v7harness (PLAN §20 #8, #13): trade terms, slot alphas, the decision-time block ────


@pytest.mark.parametrize("make", [_spec, _nfl_spec])
@pytest.mark.parametrize(
    ("over", "code"),
    [
        ({"legs": [{"side": "YES", "price": "ask"}]}, "TRADE_LEGS"),
        ({"legs": [{"side": "rule", "price": "bid"}]}, "TRADE_LEGS"),
        ({"legs": [{"side": "rule", "price": "ask"}] * 2}, "TRADE_LEGS"),
        ({"legs": []}, "TRADE_LEGS"),
        ({"legs": {"side": "rule", "price": "ask"}}, "TRADE_LEGS"),
        ({"legs": None}, "TRADE_LEGS"),
        ({"exit": "expiry"}, "TRADE_EXIT"),
        ({"exit": "Settlement"}, "TRADE_EXIT"),
        ({"exit": None}, "TRADE_EXIT"),
        ({"fee": "kalshi_fee_cents(price,size)"}, "TRADE_FEE"),
        ({"fee": "0"}, "TRADE_FEE"),
        ({"fee": 0}, "TRADE_FEE"),
        ({"fee": "kalshi_fee_cents(ask,size)*2"}, "TRADE_FEE"),
        ({"min_net_margin_c": 2}, "TRADE_MIN_NET_MARGIN"),
        ({"min_net_margin_c": 0}, "TRADE_MIN_NET_MARGIN"),
    ],
)  # fmt: skip
def test_v7_trade_terms_other_than_the_harness_are_refused(
    make: Any, over: dict[str, Any], code: str
) -> None:
    base = make()
    packets = NFL_PK if base["domain"] == "nfl" else PK
    assert _problems(base, packets=packets) == []
    rule = {**base["trade_rule"], **over}
    rule = {k: v for k, v in rule.items() if v is not None}  # None: the key is absent
    problems = _problems(make(trade_rule=rule), packets=packets)
    assert _codes(problems) == {code}, problems


def test_v7_trade_terms_accept_exactly_the_harness_values() -> None:
    # fee: absent is the harness's own model; whitespace is the fingerprint's canonical form
    rule = {k: v for k, v in _spec()["trade_rule"].items() if k != "fee"}
    assert _problems(_spec(trade_rule=rule)) == []
    assert _problems(_spec(trade_rule={**rule, "fee": " kalshi_fee_cents( ask, size ) "})) == []
    assert hs.TRADE_FEE == "kalshi_fee_cents(ask,size)"
    assert hs.TRADE_LEGS == ({"side": "rule", "price": "ask"},) and hs.TRADE_EXIT == "settlement"
    # the fee model V7 names is the one the harness builds every Fill with
    assert hunt.kalshi_fee_cents is hs.kalshi_fee_cents
    # hunt exports no legs/exit/fee constant (else hunt_spec must import it, not declare it)
    assert not {"TRADE_LEGS", "TRADE_EXIT", "TRADE_FEE"} & set(vars(hunt))
    # and what hunt does export is imported, never re-declared
    for name in ("DECISION_TIME_KEYS", "DECISION_TIME_SHAPES", "TRIGGER_MAX_AGE_S",
                 "MAX_VALIDATES_PER_WINDOW", "MAX_FORWARD_PER_SEASON", "alpha_i",
                 "decision_time_problems"):  # fmt: skip
        assert getattr(hs, name) is getattr(hunt, name), name


def test_v7_absent_legs_or_exit_are_refused_both_domains() -> None:
    for make, packets in ((_spec, PK), (_nfl_spec, NFL_PK)):
        for key, code in (("legs", "TRADE_LEGS"), ("exit", "TRADE_EXIT")):
            rule = {k: v for k, v in make()["trade_rule"].items() if k != key}
            assert _codes(_problems(make(trade_rule=rule), packets=packets)) == {code}


def test_v6_slot_alphas_are_the_harness_schedule() -> None:
    top = max(hunt.MAX_VALIDATES_PER_WINDOW, hunt.MAX_FORWARD_PER_SEASON)
    assert hs.SLOT_ALPHAS == tuple(hunt.alpha_i(i) for i in range(1, top + 1))
    assert hs.ALPHA_REL_TOL == 1e-3


@pytest.mark.parametrize("i", [1, 2, 10])
@pytest.mark.parametrize(
    ("rel", "ok"),
    [(+0.0005, True), (-0.0005, True), (+0.002, False), (-0.002, False), (0.0, True)],
)
def test_v6_slot_alpha_tolerance_from_both_sides(i: int, rel: float, ok: bool) -> None:
    # 0.05% off a slot level is that level (tau: 0.0304 vs 0.0303963 is the "two" trap
    # class); 0.2% off is not. Each bound is pinned from above and below.
    alpha = hunt.alpha_i(i) * (1 + rel)
    problems = _problems(_spec(detectable_effect=[_row(alpha=alpha)]))
    if ok:
        assert problems == []
    else:
        assert problems == [f"SLOT_ALPHA:row 0 alpha={alpha!r} is not a slot level alpha_i"]


def test_v6_slot_alpha_rounded_alpha_1_passes_and_non_slots_refuse() -> None:
    assert _problems(_spec(detectable_effect=[_row(alpha=0.0304)])) == []  # alpha_1, rounded
    top = len(hs.SLOT_ALPHAS)
    assert _problems(_spec(detectable_effect=[_row(alpha=hunt.alpha_i(top))])) == []
    for bad in (hunt.alpha_i(top + 1), 0.05, 0.02):
        assert "SLOT_ALPHA" in _codes(_problems(_spec(detectable_effect=[_row(alpha=bad)])))
    # a non-decidable row's alpha is checked too
    rows = [_row(), _row(alpha=0.05, decidable=False)]
    assert _codes(_problems(_spec(detectable_effect=rows))) == {"SLOT_ALPHA"}


def _rendered_examples() -> dict[str, dict[str, Any]]:
    """The examples as the generator reads them: parsed back out of the rendered block."""
    out: dict[str, dict[str, Any]] = {}
    for line in hs.decision_time_block().splitlines():
        for domain in hunt.DECISION_TIME_SHAPES:
            prefix = hs.EXAMPLE_PREFIX.format(domain=domain)
            if line.startswith(prefix):
                out[domain] = json.loads(line[len(prefix) :])
    return out


def test_decision_time_block_examples_pass_the_harness_check() -> None:
    examples = _rendered_examples()
    assert sorted(examples) == sorted(hunt.DECISION_TIME_SHAPES) == ["crypto", "nfl", "weather"]
    for domain, ex in examples.items():
        assert hunt.decision_time_problems({"domain": domain, **ex}) == [], domain
        if domain == "crypto":
            continue  # no crypto packet / baseline spec yet (crypto plan steps 5-7)
        # and the whole validator, on the baseline spec of that domain
        make, packets = (_nfl_spec, NFL_PK) if domain == "nfl" else (_spec, PK)
        assert _problems(make(**ex), packets=packets) == [], domain
    # tau's canonical values (PLAN §20), literally, so a constant that drifts is seen
    assert examples["weather"] == {
        "decision_time": {"anchor": "quote_observed_at", "offset_s": 0, "quote_max_age_s": 120},
        "trade_rule": {"size": 1, "fill_mode": "size_unverified",
                       "legs": [{"side": "rule", "price": "ask"}], "exit": "settlement",
                       "fee": "kalshi_fee_cents(ask,size)"},
    }  # fmt: skip
    assert examples["nfl"]["decision_time"] == {
        "anchor": "kickoff", "offset_s": -7200, "quote_max_age_s": 120
    }  # fmt: skip
    assert "fill_mode" not in examples["nfl"]["trade_rule"]
    assert examples["crypto"] == {
        "decision_time": {"anchor": "quote_observed_at", "offset_s": 0, "quote_max_age_s": 120},
        "trade_rule": {"size": 1, "fill_mode": "size_unverified", "pick_one": "nearest_mid",
                       "legs": [{"side": "rule", "price": "ask"}], "exit": "settlement",
                       "fee": "kalshi_fee_cents(ask,size)"},
    }  # fmt: skip


@pytest.mark.parametrize(
    ("domain", "path", "value"),
    [
        ("nfl", ("decision_time", "offset_s"), -7199),
        ("nfl", ("decision_time", "fill_at"), "next_book_snapshot_ask"),
        ("nfl", ("decision_time", "offset"), "-2h"),
        ("nfl", ("trade_rule", "fill_mode"), "size_unverified"),
        ("weather", ("decision_time", "offset_s"), 1),
        ("weather", ("decision_time", "quote_max_age_s"), 121),
        ("weather", ("decision_time", "fill_at"), "trigger_quote_ask"),
        ("weather", ("trade_rule", "fill_mode"), None),
        ("weather", ("trade_rule", "pick_one"), "nearest_mid"),
        ("crypto", ("trade_rule", "pick_one"), None),
        ("crypto", ("trade_rule", "pick_one"), "every_rung"),
        ("crypto", ("trade_rule", "fill_mode"), None),
    ],
)  # fmt: skip
def test_a_mutated_example_is_refused_by_the_harness_check(
    domain: str, path: tuple[str, str], value: Any
) -> None:
    ex = copy.deepcopy(_rendered_examples()[domain])
    if value is None:
        del ex[path[0]][path[1]]
    else:
        ex[path[0]][path[1]] = value
    assert hunt.decision_time_problems({"domain": domain, **ex}) != []


def test_decision_time_block_states_the_override_and_the_harness_shapes() -> None:
    block = hs.decision_time_block()
    keys = ", ".join(sorted(hunt.DECISION_TIME_KEYS))
    override = hs.DECISION_TIME_OVERRIDE.format(keys=keys)
    assert override in block.splitlines()
    assert "REPLACE every other decision_time shape" in override
    assert "no other keys are allowed" in override and "fill_at" in override
    for domain, (anchor, offset_s, mode) in hunt.DECISION_TIME_SHAPES.items():
        assert f"- {domain}: anchor {anchor!r}, offset_s {offset_s} (exactly)," in block
    assert f"an int in 1..{hunt.TRIGGER_MAX_AGE_S}" in block
    assert 'trade_rule.legs is exactly [{"side": "rule", "price": "ask"}]' in block
    assert 'trade_rule.exit is exactly "settlement"' in block
    assert "no min_net_margin_c" in block


def test_generator_addendum_points_decision_time_at_the_block_and_overrides() -> None:
    addendum = hs.load_prompt("generator").split(hs.ADDENDUM_MARKER, 1)[1]
    flat = " ".join(addendum.split())
    (line,) = [ln for ln in addendum.split("\n- ") if ln.startswith("`decision_time`")]
    head = line.split("}", 1)[0]
    assert set(re.findall(r'"(\w+)"', head)) == set(hunt.DECISION_TIME_KEYS)
    assert "DECISION TIME AND FILL block" in flat
    assert "REPLACE every other decision_time shape" in flat
    assert "no other keys are allowed" in flat
    # the stale shape and the unapplied margin are gone as fields; the exempt-key list
    # names no decision_time key the harness refuses
    assert '"offset", "fill_at"' not in flat
    assert '"exit", "min_net_margin_c"}' not in flat
    assert 'there is no "min_net_margin_c"' in flat
    (exempt,) = re.findall(r"`unit` and `bar`: (.*?); inside `detectable_effect`", flat)
    assert not {"offset", "fill_at"} & {k.strip() for k in exempt.split(",")}
    assert '"legs": [{"side": "rule", "price": "ask"}]' in flat and '"settlement"' in flat


# ── step 1b (H): freeze's crypto exact-test refusal, mirrored before any freeze ──────────
_EXACT = {"name": "venue-net-v1", "test": hs.EXACT_TEST, "lb_gt_c": 0}
_BOOT = {"name": "venue-net-v1", "test": hs.BOOTSTRAP_TEST, "lb_gt_c": 0.0}


def test_a_crypto_exact_test_spec_is_refused_by_name() -> None:
    codes = _codes(_problems(_spec(domain="crypto", bar=dict(_EXACT))))
    assert "BAR_TEST_DOMAIN" in codes


def test_a_crypto_bootstrap_spec_is_not_refused_on_its_test() -> None:
    """Must-survive control: crypto with bootstrap_t passes this check."""
    assert "BAR_TEST_DOMAIN" not in _codes(_problems(_spec(domain="crypto", bar=dict(_BOOT))))
    assert hs._exact_test_domain_problems(_spec(domain="crypto", bar=dict(_BOOT))) == []


def test_a_weather_exact_test_spec_is_unchanged() -> None:
    """Must-survive control: weather + exact refuses exactly as before (nothing new)."""
    spec = _spec(bar=dict(_EXACT))
    assert hs._exact_test_domain_problems(spec) == []
    assert "BAR_TEST_DOMAIN" not in _codes(_problems(spec))


def test_the_mirror_is_freezes_own_domain_set() -> None:
    """The refusal reads hunt.KAPPA_DOMAINS, the set freeze_problems refuses exact in."""
    for domain in sorted(hunt.KAPPA_DOMAINS):
        assert hs._exact_test_domain_problems(_spec(domain=domain, bar=dict(_EXACT)))
    for domain in sorted(hs.HUNT_DOMAINS - hunt.KAPPA_DOMAINS):
        assert hs._exact_test_domain_problems(_spec(domain=domain, bar=dict(_EXACT))) == []


def test_the_generator_prompt_says_crypto_uses_bootstrap_t() -> None:
    text = (Path(hs.__file__).parent / "hunt_prompts" / "generator.md").read_text()
    flat = " ".join(text.split())
    assert 'A crypto spec\'s "test" is "bootstrap_t"' in flat
