"""hunt_packets: pure packet builders, the packet index and the graveyard index (PR3).

Hand-built rows stand in for the psql output (the builder's I/O half is driven in
``tests/unit/scripts/test_hunt_build_packets.py``).
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

import pytest

from sibyl.research import hunt_packets as hp
from sibyl.research.hunt_packets import (
    SEED_PATH,
    Fact,
    GraveyardIndex,
    PacketIndex,
    PacketIntegrityError,
    PacketRefused,
    mechanism_key,
)

_SQL_DIR = Path(__file__).resolve().parents[3] / "scripts" / "hunt" / "sql"
TE = "2026-10-18"
AS_OF = "2026-10-19T17:00:00Z"


# ---- window refusals ---------------------------------------------------------------
@pytest.mark.parametrize(
    ("train_end", "as_of", "code"),
    [
        (None, AS_OF, "MISSING_TRAIN_END"),
        ("", AS_OF, "MISSING_TRAIN_END"),
        (TE, None, "MISSING_AS_OF"),
        (TE, "", "MISSING_AS_OF"),
        ("2026/10/18", AS_OF, "BAD_TRAIN_END"),
        ("2026-02-30", AS_OF, "BAD_TRAIN_END"),
        (TE, "2026-10-19 17:00", "BAD_AS_OF"),
        (TE, "2026-10-19T17:00:00+02:00", "BAD_AS_OF"),
        (TE, "2026-10-18T23:59:59Z", "AS_OF_TOO_EARLY"),
        (TE, "2026-10-18T12:00Z", "AS_OF_TOO_EARLY"),
    ],
)
def test_window_refusals(train_end: str | None, as_of: str | None, code: str) -> None:
    with pytest.raises(PacketRefused) as e:
        hp.check_window(train_end, as_of)
    assert e.value.code == code


def test_as_of_exactly_one_day_after_train_end_is_the_earliest_allowed() -> None:
    assert hp.check_window(TE, "2026-10-19T00:00Z") == (TE, "2026-10-19T00:00:00Z")
    assert hp.check_window(TE, "2026-10-19T17:00Z") == (TE, AS_OF)


def test_assert_train_only_refuses_one_row_after_train_end() -> None:
    rows = [{"d": "2026-10-17"}, {"d": "2026-10-18"}]
    hp.assert_train_only(rows, "d", TE, what="x")
    with pytest.raises(PacketRefused) as e:
        hp.assert_train_only([*rows, {"d": "2026-10-19"}], "d", TE, what="x")
    assert e.value.code == "ROW_AFTER_TRAIN_END"


def test_assert_train_only_refuses_a_row_without_its_date() -> None:
    with pytest.raises(PacketRefused) as e:
        hp.assert_train_only([{"d": None}], "d", TE, what="x")
    assert e.value.code == "ROW_UNDATED"


# ---- facts -------------------------------------------------------------------------
def _fact_row(**over: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "series": "*ALL",
        "side": "YES",
        "band": "01-05",
        "ttc": "*ALL",
        "n_quotes": 2313,
        "n_tickers": 655,
        "n_clusters": 207,
        "n_two_sided": 2300,
        "sp_p10": 1,
        "sp_p50": 1,
        "sp_p90": 3,
        "age_p10": 5,
        "age_p50": 15,
        "age_p90": 40,
        "fee1_p50": 1,
        "fee10_pc_p50": 0.3,
        "n_settled_quotes": 2313,
        "n_settled_tickers": 655,
        "side_win_rate_q": 0.0121,
        "mean_px_settled": 2.93,
        "max_cluster_date": "2026-10-18",
    }
    row.update(over)
    return row


def test_facts_are_numbered_on_an_explicit_key_not_input_order() -> None:
    rows = [
        _fact_row(series="KXHIGHNY", ttc="b:0-6h"),
        _fact_row(series="*ALL", side="NO"),
        _fact_row(series="KXHIGHCHI"),
        _fact_row(series="*ALL", ttc="a:<0h"),
        _fact_row(),
    ]
    a = hp.build_facts("weather", "2026-W43", rows)
    b = hp.build_facts("weather", "2026-W43", list(reversed(rows)))
    assert a == b
    order = [(f.values["series"], f.values["side"], f.values["ttc"]) for f in a]
    assert order == [
        ("*ALL", "NO", "*ALL"),
        ("*ALL", "YES", "*ALL"),
        ("*ALL", "YES", "a:<0h"),
        ("KXHIGHCHI", "YES", "*ALL"),
        ("KXHIGHNY", "YES", "b:0-6h"),
    ]
    assert [f.id for f in a] == ["P001", "P002", "P003", "P004", "P005"]
    assert all(isinstance(f, Fact) and f.domain == "weather" and f.week == "2026-W43" for f in a)
    assert a[0].query == "wx_facts.sql"


def test_fact_text_carries_every_value_it_cites() -> None:
    (f,) = hp.build_facts("weather", "w", [_fact_row()])
    assert f.text.startswith("P001 weather series=*ALL side=YES band=01-05 ttc=*ALL:")
    for token in ("n_quotes=2313", "side_win_rate_q[O]=0.0121", "mean_px_settled[O]=2.93"):
        assert token in f.text


def test_outcome_columns_are_suppressed_below_ten_clusters() -> None:
    (small,) = hp.build_facts("weather", "w", [_fact_row(n_clusters=9)])
    (big,) = hp.build_facts("weather", "w", [_fact_row(n_clusters=10)])
    for col in hp.O_COLUMNS:
        assert small.values[col] == hp.SUPPRESSED
        assert big.values[col] != hp.SUPPRESSED
    assert small.values["n_quotes"] == 2313


def test_null_values_render_as_na() -> None:
    (f,) = hp.build_facts("weather", "w", [_fact_row(sp_p10=None)])
    assert f.values["sp_p10"] == "NA"


def test_facts_refuse_a_row_after_train_end_and_an_unexpected_column() -> None:
    with pytest.raises(PacketRefused) as e:
        hp.build_facts("weather", "w", [_fact_row(max_cluster_date="2026-10-19")], train_end=TE)
    assert e.value.code == "ROW_AFTER_TRAIN_END"
    with pytest.raises(PacketRefused) as e:
        hp.build_facts("weather", "w", [_fact_row(surprise=1)])
    assert e.value.code == "SCHEMA"


def test_pid_is_stable_across_builds_and_differs_per_cell() -> None:
    (a,) = hp.build_facts("weather", "w1", [_fact_row()])
    (b,) = hp.build_facts("weather", "w2", [_fact_row(n_quotes=1)])
    (c,) = hp.build_facts("weather", "w1", [_fact_row(side="NO")])
    assert a.pid == b.pid != c.pid


# ---- terms -------------------------------------------------------------------------
def _term_row(**over: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "series": "KXHIGHCHI",
        "n": 28,
        "td_first": "2026-08-14",
        "td_last": "2026-10-18",
        "ex_ticker": "KXHIGHCHI-26AUG14-B70.5",
        "geom": "between",
        "src": "TWC",
        "station_code": "CLIMDW",
        "template": "If the highest temperature recorded at Chicago (CLIMDW) ... between #-#°",
        "example_text": "If the highest temperature ... between 70-71° ...",
    }
    row.update(over)
    return row


def test_terms_are_numbered_by_series_first_date_then_template_hash() -> None:
    rows = [
        _term_row(series="KXHIGHNY", template="z"),
        _term_row(template="b", td_first="2026-07-01"),
        _term_row(template="a"),
    ]
    t = hp.build_terms("weather", "w", rows, train_end=TE)
    assert [x.id for x in t] == ["T001", "T002", "T003"]
    assert [x.values["template"] for x in t] == ["b", "a", "z"]
    assert t[0].query == "wx_terms.sql"
    assert "geom=between" in t[0].text and "station=CLIMDW" in t[0].text


def test_terms_refuse_a_template_last_seen_after_train_end() -> None:
    with pytest.raises(PacketRefused):
        hp.build_terms("weather", "w", [_term_row(td_last="2026-10-19")], train_end=TE)


def test_nfl_terms_card_is_unverified_and_empty() -> None:
    card = hp.terms_card("nfl", "w", TE, AS_OF, [])
    assert card["status"] == hp.TERMS_UNVERIFIED
    assert card["terms"] == []


def test_weather_terms_card_lists_its_unverified_items_but_is_not_unverified() -> None:
    terms = hp.build_terms("weather", "w", [_term_row()], train_end=TE)
    card = hp.terms_card("weather", "w", TE, AS_OF, terms)
    assert card["status"] == "rules_primary"
    assert any("climate-day" in u for u in card["unverified_items"])


def test_weather_terms_card_with_no_rows_is_unverified() -> None:
    card = hp.terms_card("weather", "w", TE, AS_OF, [])
    assert card["status"] == hp.TERMS_UNVERIFIED


# ---- anomalies ---------------------------------------------------------------------
def _slc(**over: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "series": "KXHIGHMIA",
        "side": "yes",
        "geom": "between",
        "n_tickets": 63,
        "n_contracts": 62,
        "n_weeks": 12,
        "first_day": "2026-07-19",
        "last_day": "2026-09-28",
        "loss_p50": 2550,
        "loss_sum": 314760,
        "pp_p50": 0.8018,
        "recurring": True,
        "max_target_date": "2026-09-28",
    }
    row.update(over)
    return row


def _adc(**over: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "domain": "weather",
        "model": "weather_validator",
        "n_tickets": 11,
        "n_weeks": 4,
        "first_day": "2026-08-16",
        "last_day": "2026-09-19",
        "ic_delta_p50": -0.0795,
        "current_ic_p50": 0.1,
        "baseline_ic_p50": 0.18,
        "recurring": True,
        "max_day": "2026-09-19",
    }
    row.update(over)
    return row


def test_anomalies_keep_recurring_clusters_only_in_a_fixed_order() -> None:
    rows = [
        _slc(series="KXHIGHCHI", n_tickets=60),
        _slc(series="KXHIGHLAX", n_tickets=2, recurring=False),
        _slc(),
    ]
    a = hp.build_anomalies("weather", "w", rows, [_adc()], train_end=TE)
    assert [x.id for x in a] == ["A001", "A002", "A003"]
    assert a[0].values["series"] == "KXHIGHMIA" and a[1].values["series"] == "KXHIGHCHI"
    assert a[2].values["model"] == "weather_validator"
    assert "Do not write a spec from this line alone" in a[0].text
    assert "63" in a[0].text and "0.80" in a[0].text


def test_anomalies_refuse_a_contract_after_train_end() -> None:
    with pytest.raises(PacketRefused):
        hp.build_anomalies("weather", "w", [_slc(max_target_date="2026-10-19")], [], train_end=TE)
    with pytest.raises(PacketRefused):
        hp.build_anomalies("weather", "w", [], [_adc(max_day="2026-10-19")], train_end=TE)


# ---- canonical JSON / mechanism key ------------------------------------------------
def test_canonical_json_is_sorted_compact_and_unicode() -> None:
    assert hp.canonical_json({"b": 1, "a": "°"}) == '{"a":"°","b":1}\n'


def test_mechanism_key_normalises_case_space_and_punctuation() -> None:
    a = mechanism_key("Adjacent  rungs CROSS; buy YES@k + NO@k+1.")
    b = mechanism_key("adjacent rungs cross buy yes k no k 1")
    assert a == b
    assert len(a) == 64
    assert a != mechanism_key("adjacent rungs cross buy yes k no k 2")


# ---- graveyard -----------------------------------------------------------------------
def test_seed_has_rows_1_to_4_keyed_by_program_key_not_fingerprint() -> None:
    g = GraveyardIndex.load(SEED_PATH)
    assert [r["graveyard_no"] for r in g.rows] == [1, 2, 3, 4]
    assert g.fingerprints == frozenset()
    assert len(g.mechanism_keys) == 4
    assert set(g.mechanism_keys.values()) == {
        "nfl-crossed-rungs",
        "hunt-h1-survival-v2",
        "hunt-h3-supply-v1",
        "h5-weather-partition-coherence",
    }


def test_seed_program_keys_recompute_from_their_digests() -> None:
    seed = json.loads(SEED_PATH.read_text(encoding="utf-8"))
    for row in seed["rows"]:
        lines = sorted(f"{d}  {Path(k).name}" for k, d in row["program_digests"].items())
        assert hashlib.sha256("\n".join(lines).encode()).hexdigest() == row["program_key"]
        assert "not a spec fingerprint" in row["program_key_label"]


def test_seed_carries_no_absolute_home_paths() -> None:
    text = SEED_PATH.read_text(encoding="utf-8")
    assert "/Users/" not in text and "/home/" not in text and "/private/" not in text


def test_graveyard_extra_jsonl_adds_fingerprints_and_mechanisms(tmp_path: Path) -> None:
    extra = tmp_path / "graveyard.jsonl"
    extra.write_text(
        json.dumps(
            {
                "id": "run1-s2",
                "domain": "weather",
                "fingerprint": "ab" * 32,
                "mechanism": "Quotes go stale",
                "stage": "kill_query",
                "outcome": "FAIL",
                "reason_code": "NO_NET_EDGE_AFTER_FEES",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    g = GraveyardIndex.load(SEED_PATH, [extra])
    assert g.fingerprints == frozenset({"ab" * 32})
    assert g.mechanism_keys[mechanism_key("quotes go STALE")] == "run1-s2"


def test_graveyard_refuses_an_extra_row_without_id_or_mechanism(tmp_path: Path) -> None:
    extra = tmp_path / "g.jsonl"
    extra.write_text('{"domain": "weather"}\n', encoding="utf-8")
    with pytest.raises(ValueError):
        GraveyardIndex.load(SEED_PATH, [extra])


def test_graveyard_digest_shows_only_the_pass_bit_and_hides_post_freeze_reasons(
    tmp_path: Path,
) -> None:
    extra = tmp_path / "g.jsonl"
    rows = [
        {
            "id": "x1",
            "domain": "weather",
            "mechanism": "m1",
            "stage": "validate",
            "outcome": "FAIL",
            "reason_code": "SECRET",
        },
        {
            "id": "x2",
            "domain": "weather",
            "mechanism": "m2",
            "stage": "PASS-ish",
            "outcome": "PASS",
        },
    ]
    extra.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    d = hp.graveyard_digest(GraveyardIndex.load(SEED_PATH, [extra]), "weather")
    by_id = {r["id"]: r for r in d["rows"]}
    assert set(by_id) == {"hunt-h1-survival-v2", "h5-weather-partition-coherence", "x1", "x2"}
    assert {r["outcome"] for r in d["rows"]} <= {"PASS", "NON_PASS"}
    assert by_id["x1"]["outcome"] == "NON_PASS" and "reason_code" not in by_id["x1"]
    assert by_id["x2"]["outcome"] == "PASS"
    assert by_id["hunt-h1-survival-v2"]["reason_code"] == "NO_SUPPLY_AT_LATENCY"
    allowed = {
        "id",
        "graveyard_no",
        "fingerprint",
        "mechanism",
        "mechanism_key",
        "stage",
        "outcome",
        "reason_code",
        "key",
    }
    for r in d["rows"]:
        assert set(r) <= allowed
        assert "kill_evidence" not in r and "program_digests" not in r


# ---- packet write + index ------------------------------------------------------------
def _nfl_row(**over: Any) -> dict[str, Any]:
    row = _fact_row(**over)
    for k in ("age_p10", "age_p50", "age_p90"):
        del row[k]
    row.update(sz_p10=1, sz_p50=10, sz_p90=250, lag_p50=600, lag_p99=2400)
    return row


def test_nfl_facts_take_size_and_lag_columns() -> None:
    (f,) = hp.build_facts("nfl", "w", [_nfl_row()])
    assert f.query == "nfl_facts.sql" and "sz_p50=10" in f.text and "lag_p99=2400" in f.text
    with pytest.raises(PacketRefused):
        hp.build_facts("nfl", "w", [_fact_row()])


def _write_packet(root: Path, domain: str = "weather") -> Path:
    mk = _fact_row if domain == "weather" else _nfl_row
    facts = hp.build_facts(domain, "2026-W43", [mk(), mk(side="NO")])
    terms = (
        hp.build_terms(domain, "2026-W43", [_term_row()], train_end=TE)
        if domain == "weather"
        else []
    )
    anoms = hp.build_anomalies(domain, "2026-W43", [_slc()], [], train_end=TE)
    cards = {
        "data_card": hp.data_card(
            domain,
            "2026-W43",
            TE,
            AS_OF,
            facts,
            coverage=[],
            inputs={},
            export_window_h=24 if domain == "nfl" else None,
        ),
        "terms_card": hp.terms_card(domain, "2026-W43", TE, AS_OF, terms),
        "anomalies": hp.anomalies_card(domain, "2026-W43", TE, AS_OF, anoms),
        "graveyard": hp.graveyard_digest(GraveyardIndex.load(SEED_PATH), domain),
    }
    d = root / "2026-W43" / domain
    hp.write_packet(
        d,
        domain=domain,
        week="2026-W43",
        train_end=TE,
        as_of=AS_OF,
        cards=cards,
        sandbox={"wx_quotes": {"columns": [["ticker", "TEXT"]], "rows": 1, "rows_sha256": "0"}},
        sql_sha256={"wx_facts.sql": "f" * 64},
        build_meta={"built_at_utc": "now"},
    )
    return d


def test_write_packet_is_deterministic_and_meta_is_not_hashed(tmp_path: Path) -> None:
    a = _write_packet(tmp_path / "a")
    b = _write_packet(tmp_path / "b")
    for name in (
        "data_card.json",
        "terms_card.json",
        "anomalies.json",
        "graveyard.json",
        "packet.json",
    ):
        assert (a / name).read_bytes() == (b / name).read_bytes()
    pk = json.loads((a / "packet.json").read_text(encoding="utf-8"))
    assert "build_meta" not in pk
    assert json.loads((a / "build_meta.json").read_text(encoding="utf-8")) == {
        "built_at_utc": "now"
    }
    # sandbox_file_sha256 is integrity metadata outside the content digest (review fix 4).
    body = {k: v for k, v in pk.items() if k not in ("content_sha256", "sandbox_file_sha256")}
    assert pk["content_sha256"] == hashlib.sha256(hp.canonical_json(body).encode()).hexdigest()


def test_write_packet_refuses_an_existing_directory(tmp_path: Path) -> None:
    _write_packet(tmp_path)
    with pytest.raises(FileExistsError):
        _write_packet(tmp_path)


def test_packet_index_loads_cites_and_sandbox_tables(tmp_path: Path) -> None:
    d = _write_packet(tmp_path)
    idx = PacketIndex.load(d)
    assert idx.has("P001") and idx.has("P002") and idx.has("T001")
    assert not idx.has("P003") and not idx.has("A001") and not idx.has("p001")
    assert idx.domain_of("P001") == "weather"
    assert idx.domain_of("P999") is None
    assert idx.terms_unverified == {"weather": False}
    assert idx.sandbox_tables == frozenset({"wx_quotes"})
    assert idx.anomaly_ids == frozenset({"A001"})
    f = idx.fact("P001")
    assert f is not None and f.week == "2026-W43" and f.query == "wx_facts.sql"


def test_packet_index_over_a_week_dir_keeps_domains_apart(tmp_path: Path) -> None:
    _write_packet(tmp_path, "weather")
    _write_packet(tmp_path, "nfl")
    idx = PacketIndex.load(tmp_path / "2026-W43")
    assert idx.terms_unverified == {"weather": False, "nfl": True}
    assert idx.has("P001", domain="nfl") and idx.has("T001", domain="weather")
    assert not idx.has("T001", domain="nfl")
    # An id present in two domains has no single domain.
    assert idx.domain_of("P001") is None
    assert idx.domain_of("T001") == "weather"


def test_packet_index_refuses_a_tampered_card(tmp_path: Path) -> None:
    d = _write_packet(tmp_path)
    p = d / "data_card.json"
    p.chmod(0o644)
    p.write_text(p.read_text(encoding="utf-8").replace("2313", "2314"), encoding="utf-8")
    with pytest.raises(PacketIntegrityError):
        PacketIndex.load(d)


def test_packet_index_refuses_a_tampered_manifest(tmp_path: Path) -> None:
    # Widening the sandbox table list in packet.json (with the card digests intact) would
    # let a kill query name a table that was never exported: content_sha256 catches it.
    d = _write_packet(tmp_path)
    p = d / "packet.json"
    pk = json.loads(p.read_text(encoding="utf-8"))
    pk["sandbox"]["tables"]["alpha_event_ledger"] = {"columns": [], "rows": 0, "rows_sha256": ""}
    p.chmod(0o644)
    p.write_text(hp.canonical_json(pk), encoding="utf-8")
    with pytest.raises(PacketIntegrityError):
        PacketIndex.load(d)


def test_packet_index_refuses_a_dir_with_no_packet(tmp_path: Path) -> None:
    with pytest.raises(PacketIntegrityError):
        PacketIndex.load(tmp_path)


# ---- PR3 review fixes ----------------------------------------------------------------
@pytest.mark.parametrize("n", [4.0, 10.0, None, True, "12", 9])
def test_outcome_columns_are_suppressed_unless_n_clusters_is_an_int_of_at_least_ten(
    n: Any,
) -> None:
    # A float, a NULL, a bool or a string n_clusters cannot prove >= 10 clusters: suppress.
    (f,) = hp.build_facts("weather", "w", [_fact_row(n_clusters=n)])
    for col in hp.O_COLUMNS:
        assert f.values[col] == hp.SUPPRESSED, (n, col)


@pytest.mark.parametrize("n", [10, 207])
def test_outcome_columns_are_shown_from_ten_int_clusters(n: int) -> None:
    (f,) = hp.build_facts("weather", "w", [_fact_row(n_clusters=n)])
    assert f.values["side_win_rate_q"] == 0.0121


def test_data_card_header_states_the_differencing_caveat() -> None:
    card = hp.data_card("weather", "w", TE, AS_OF, [], coverage=[], inputs={})
    assert "differencing" in card["suppression"]


# F1 (tau): the weather quote-age rule
def test_max_quote_age_is_the_harness_default_of_120_s() -> None:
    from sibyl.research import hunt_spec as hs

    assert hp.MAX_QUOTE_AGE_S == hs.QUOTE_MAX_AGE_S_DEFAULT == 120


@pytest.mark.parametrize(
    ("observed", "want"),
    [
        ("2026-10-18T12:00:00.000000Z", "stale"),  # a 3 h old substitute quote
        ("2026-10-18T14:58:00.000000Z", "ok"),  # exactly 120 s
        ("2026-10-18T14:57:59.000000Z", "stale"),  # 121 s
        ("2026-10-18T14:57:59.999999Z", "stale"),  # 120.000001 s
        ("2026-10-18T15:00:00.000000Z", "ok"),  # observed at the decision
        ("2026-10-18T15:00:00.000001Z", "late"),  # observed after the decision
        (None, "late"),
    ],
)
def test_quote_age_class(observed: str | None, want: str) -> None:
    assert hp.quote_age_class("2026-10-18T15:00:00.000000Z", observed) == want


def test_weather_data_card_declares_the_quote_age_and_its_exclusions() -> None:
    cov = [
        {"series": "*ALL", "train_quote_n": 12, "train_quote_late": 1, "train_quote_stale": 3},
        {"series": "KXHIGHNY", "train_quote_n": 5, "train_quote_late": 0, "train_quote_stale": 1},
    ]
    card = hp.data_card("weather", "w", TE, AS_OF, [], coverage=cov, inputs={})
    assert card["max_quote_age_s"] == 120
    assert card["quote_exclusions"] == {"late": "1 of 12", "stale": "3 of 12"}
    nfl = hp.data_card("nfl", "w", TE, AS_OF, [], coverage=[], inputs={}, export_window_h=24)
    assert "max_quote_age_s" not in nfl and "quote_exclusions" not in nfl


def test_weather_data_card_without_an_all_coverage_row_reports_na_not_zero() -> None:
    card = hp.data_card("weather", "w", TE, AS_OF, [], coverage=[], inputs={})
    assert card["quote_exclusions"] == {"late": "NA", "stale": "NA"}


# 7b: the NFL export window is a declared, hashed card field
def test_nfl_data_card_declares_its_export_window() -> None:
    nfl = hp.data_card("nfl", "w", TE, AS_OF, [], coverage=[], inputs={}, export_window_h=24)
    assert nfl["export_window_h"] == 24
    wx = hp.data_card("weather", "w", TE, AS_OF, [], coverage=[], inputs={})
    assert wx["export_window_h"] is None
    with pytest.raises(PacketRefused):
        hp.data_card("nfl", "w", TE, AS_OF, [], coverage=[], inputs={})


# 1: holdout leak — a scan of every emitted card row's cluster date
# audit #9: the NFL card carries only facts the sandbox or the harness can see
def _nfl_facts_sql() -> str:
    return (_SQL_DIR / "nfl_facts.sql").read_text(encoding="utf-8")


def _nfl_ttc_case() -> tuple[str, list[tuple[float, str]], str]:
    """nfl_facts.sql's ttc CASE as (comparator, [(bound, label)], else_label)."""
    case = re.search(r"CASE WHEN ttc_h <=? 0 THEN.*?END ttc", _nfl_facts_sql(), re.S)
    assert case is not None
    arms = re.findall(r"WHEN ttc_h (<=?) (\d+) THEN '([^']+)'", case.group(0))
    (ops,) = {op for op, _, _ in arms}  # one comparator for every arm
    (last,) = re.findall(r"ELSE '([^']+)'", case.group(0))
    return ops, [(float(h), lab) for _, h, lab in arms], last


def _sql_ttc_bucket(ttc_h: float) -> str:
    """Evaluate nfl_facts.sql's ttc CASE (parsed from the committed SQL) at one ttc_h."""
    op, arms, last = _nfl_ttc_case()
    for bound, lab in arms:
        if (ttc_h <= bound) if op == "<=" else (ttc_h < bound):
            return lab
    return last


def test_nfl_ttc_buckets_are_the_fact_querys_case() -> None:
    op, arms, last = _nfl_ttc_case()
    assert op == "<="  # (lo, hi]: the sandbox's observed_at < kickoff, >= kickoff - window
    bounds = [float("-inf"), *(b for b, _ in arms), float("inf")]
    labels = [*(lab for _, lab in arms), last]
    want = {lab: (bounds[i], bounds[i + 1]) for i, lab in enumerate(labels)}
    assert want == hp.NFL_TTC_BUCKETS_H


# ruling (b): the buckets are the sandbox's half-open (0, window] in ttc hours
def test_nfl_quote_exactly_at_kickoff_is_dropped() -> None:
    bucket = _sql_ttc_bucket(0.0)  # observed_at == kickoff: outside observed_at < kickoff
    kept, excl = hp.nfl_split_facts([_nfl_row(ttc=bucket)], export_window_h=24)
    assert (bucket, kept) == ("a:<0h", [])
    assert excl["a:<0h"] == "1 of 1"


def test_nfl_quote_exactly_at_the_window_start_is_kept() -> None:
    bucket = _sql_ttc_bucket(24.0)  # observed_at == kickoff - 24h: inside >= kickoff - 24h
    kept, _ = hp.nfl_split_facts([_nfl_row(ttc=bucket)], export_window_h=24)
    assert bucket == "d:6-24h" and [r["ttc"] for r in kept] == ["d:6-24h"]


# ruling (a): a ttc=*ALL roll-up aggregates only the quotes the sandbox exports
def test_nfl_rolled_up_facts_aggregate_only_the_exported_window() -> None:
    export = (_SQL_DIR / "nfl_export_snapshots.sql").read_text(encoding="utf-8")
    pred = "s.observed_at < g.kickoff AND s.observed_at >= g.kickoff - make_interval(hours => p.wh)"
    assert pred in export  # the sandbox's own predicate, verbatim
    body = _nfl_facts_sql()
    assert pred in body and "(:'window_h')::int AS wh" in body
    assert f"({pred}) AS in_window" in body
    assert "SELECT b.*, '*ALL' AS ttc_k FROM b, p WHERE in_window AND ttc_h <= p.rh)" in body
    assert "GROUPING SETS ((series, side, band, ttc_k), (side, band, ttc_k))" in body


def _sql_rolls_up(ttc_h: float, window_h: int) -> bool:
    """Evaluate nfl_facts.sql's ``'*ALL'`` arm (parsed from the committed SQL) at one ttc_h,
    with the builder's own variables bound: in_window is the sandbox's (0, window_h]."""
    body = _nfl_facts_sql()
    where = re.search(r"SELECT b\.\*, '\*ALL' AS ttc_k FROM b(?:, p)? WHERE (.+?)\)", body)
    assert where is not None
    terms = where.group(1).split(" AND ")
    assert terms[0] == "in_window" and set(terms[1:]) <= {"ttc_h <= p.rh"}
    ok = 0 < ttc_h <= window_h
    if "ttc_h <= p.rh" in terms:
        assert "(:'rollup_h')::int AS rh" in body
        ok = ok and ttc_h <= hp.nfl_rollup_hours(window_h)
    return ok


# the roll-up is exactly the kept buckets: at 12 h d:6-24h is dropped, so a quote 8 h out
# is in no kept bucket and must not reach ttc=*ALL either
@pytest.mark.parametrize("window_h", [1, 2, 3, 5, 6, 12, 23, 24, 25, 48, 72, 100, 24 * 14])
def test_nfl_rollup_aggregates_exactly_the_kept_buckets(window_h: int) -> None:
    kept = set(hp.NFL_TTC_BUCKETS_H) - set(hp._nfl_dropped_buckets(window_h))
    grid = sorted({x / 4 for x in range(-8, 4 * 24 * 15)})
    wrong = [t for t in grid if _sql_rolls_up(t, window_h) != (_sql_ttc_bucket(t) in kept)]
    assert wrong == []


def test_nfl_rollup_at_12h_stops_where_the_kept_buckets_stop() -> None:
    assert hp.nfl_rollup_hours(12) == 6  # b + c; the 12 h window cuts through d:6-24h
    assert _sql_rolls_up(6.0, 12)
    assert not _sql_rolls_up(6.25, 12) and not _sql_rolls_up(12.0, 12)


def test_nfl_rollup_hours_never_exceed_the_export_window() -> None:
    lo, hi = hp.EXPORT_WINDOW_H_RANGE
    assert all(hp.nfl_rollup_hours(w) <= w for w in range(lo, hi + 1))


def test_nfl_split_keeps_covered_and_rolled_up_rows_and_counts_the_rest() -> None:
    rows = [_nfl_row(ttc=t) for t in ("*ALL", "a:<0h", "a:<0h", "b:0-1h", "d:6-24h", "f:>=72h")]
    kept, excl = hp.nfl_split_facts(rows, export_window_h=24)
    assert [r["ttc"] for r in kept] == ["*ALL", "b:0-1h", "d:6-24h"]
    assert excl == {"a:<0h": "2 of 6", "e:24-72h": "0 of 6", "f:>=72h": "1 of 6"}


def test_nfl_split_refuses_an_unknown_ttc_bucket() -> None:
    with pytest.raises(PacketRefused, match="SCHEMA"):
        hp.nfl_split_facts([_nfl_row(ttc="g:new")], export_window_h=24)


def test_nfl_split_refuses_a_dropped_row_dated_after_train_end() -> None:
    row = _nfl_row(ttc="a:<0h", max_cluster_date="2026-10-19")
    with pytest.raises(PacketRefused):
        hp.nfl_split_facts([row], export_window_h=24, train_end=TE)


def test_nfl_data_card_refuses_a_fact_outside_the_covered_hours() -> None:
    facts = hp.build_facts("nfl", "w", [_nfl_row(ttc="a:<0h")])
    with pytest.raises(PacketRefused, match="UNCOVERED_FACT"):
        hp.data_card("nfl", "w", TE, AS_OF, facts, coverage=[], inputs={}, export_window_h=24)


def test_nfl_data_card_without_exclusion_counts_reports_na_not_zero() -> None:
    nfl = hp.data_card("nfl", "w", TE, AS_OF, [], coverage=[], inputs={}, export_window_h=24)
    assert nfl["fact_exclusions"] == {"a:<0h": "NA", "e:24-72h": "NA", "f:>=72h": "NA"}
    wx = hp.data_card("weather", "w", TE, AS_OF, [], coverage=[], inputs={})
    assert "fact_exclusions" not in wx


def _cards_for_scan() -> dict[str, dict[str, Any]]:
    facts = hp.build_facts("weather", "w", [_fact_row()])
    terms = hp.build_terms("weather", "w", [_term_row()], train_end=TE)
    anoms = hp.build_anomalies("weather", "w", [_slc()], [_adc()], train_end=TE)
    cov = [{"series": "*ALL", "max_cluster_date": "2026-10-18"}]
    inputs = {"wx_cohort_rows": 1, "max_cluster_date": "2026-10-18"}
    return {
        "data_card": hp.data_card("weather", "w", TE, AS_OF, facts, coverage=cov, inputs=inputs),
        "terms_card": hp.terms_card("weather", "w", TE, AS_OF, terms),
        "anomalies": hp.anomalies_card("weather", "w", TE, AS_OF, anoms),
        "graveyard": hp.graveyard_digest(GraveyardIndex.load(SEED_PATH), "weather"),
    }


def test_card_scan_accepts_a_train_only_packet() -> None:
    hp.assert_cards_train_only(_cards_for_scan(), TE)


@pytest.mark.parametrize(
    ("where", "code"),
    [
        ("inputs", "ROW_AFTER_TRAIN_END"),
        ("inputs_missing", "ROW_UNDATED"),
        ("fact", "ROW_AFTER_TRAIN_END"),
        ("coverage", "ROW_AFTER_TRAIN_END"),
        ("term", "ROW_AFTER_TRAIN_END"),
        ("anomaly_slc", "ROW_AFTER_TRAIN_END"),
        ("anomaly_adc", "ROW_AFTER_TRAIN_END"),
    ],
)
def test_card_scan_refuses_any_cluster_date_after_train_end(where: str, code: str) -> None:
    cards = _cards_for_scan()
    late = "2026-10-19"
    dc, tc, an = cards["data_card"], cards["terms_card"], cards["anomalies"]
    if where == "inputs":
        dc["inputs"]["max_cluster_date"] = late
    elif where == "inputs_missing":
        del dc["inputs"]["max_cluster_date"]
    elif where == "fact":
        dc["facts"][0]["values"]["max_cluster_date"] = late
    elif where == "coverage":
        dc["coverage"][0]["max_cluster_date"] = late
    elif where == "term":
        tc["terms"][0]["values"]["td_last"] = late
    elif where == "anomaly_slc":
        an["anomalies"][0]["values"]["max_target_date"] = late
    else:
        an["anomalies"][1]["values"]["max_day"] = late
    with pytest.raises(PacketRefused) as e:
        hp.assert_cards_train_only(cards, TE)
    assert e.value.code == code


# 4: content_sha256 must not depend on the SQLite library that wrote the sandbox file
def test_content_sha256_does_not_depend_on_the_sandbox_file_bytes(tmp_path: Path) -> None:
    from sibyl.research.hunt_sandbox import SandboxTable, TrainSandbox

    digests = []
    for i, version in enumerate((3050004, 3045001)):
        f = tmp_path / f"s{i}.sqlite"
        manifest = TrainSandbox.build(
            f, [SandboxTable("wx_quotes", (("ticker", "TEXT"),), [("a",)])]
        )
        f.chmod(0o644)
        raw = bytearray(f.read_bytes())
        raw[96:100] = version.to_bytes(4, "big")
        f.write_bytes(bytes(raw))
        d = tmp_path / f"p{i}" / "2026-W43" / "weather"
        digests.append(
            hp.write_packet(
                d,
                domain="weather",
                week="2026-W43",
                train_end=TE,
                as_of=AS_OF,
                cards=_cards_for_scan(),
                sandbox=manifest,
                sql_sha256={},
                build_meta={},
                sandbox_file=f,
            )
        )
        PacketIndex.load(d)  # the file's own sha is still verified on load
    assert digests[0] == digests[1]


def test_packet_index_still_refuses_a_tampered_sandbox_file(tmp_path: Path) -> None:
    from sibyl.research.hunt_sandbox import SandboxTable, TrainSandbox

    f = tmp_path / "s.sqlite"
    manifest = TrainSandbox.build(f, [SandboxTable("wx_quotes", (("ticker", "TEXT"),), [("a",)])])
    d = tmp_path / "p" / "2026-W43" / "weather"
    hp.write_packet(
        d,
        domain="weather",
        week="2026-W43",
        train_end=TE,
        as_of=AS_OF,
        cards=_cards_for_scan(),
        sandbox=manifest,
        sql_sha256={},
        build_meta={},
        sandbox_file=f,
    )
    sb = d / hp.SANDBOX_FILE
    sb.chmod(0o644)
    raw = bytearray(sb.read_bytes())
    raw[96:100] = (1).to_bytes(4, "big")
    sb.write_bytes(bytes(raw))
    with pytest.raises(PacketIntegrityError):
        PacketIndex.load(d)


# 5: ids are per-domain; a week dir with weather and nfl both holding P001 resolves per domain
def test_packet_index_resolves_cites_within_a_domain(tmp_path: Path) -> None:
    from sibyl.research import hunt_spec as hs

    _write_packet(tmp_path, "weather")
    _write_packet(tmp_path, "nfl")
    idx = PacketIndex.load(tmp_path / "2026-W43")
    assert idx.has_in("P001", "nfl") and idx.has_in("P001", "weather")
    assert idx.has_in("T001", "weather") and not idx.has_in("T001", "nfl")
    assert not idx.has_in("A001", "weather")
    for dom in ("weather", "nfl"):
        view = idx.scoped(dom)
        assert isinstance(view, hs.PacketIndexLike)
        assert view.has("P001") and view.domain_of("P001") == dom
        assert view.terms_unverified == {dom: dom == "nfl"}
        # Owner A's validator, unchanged, resolves the cite through the scoped view.
        assert hs._resolves("P001", dom, view)
    assert not hs._resolves("T001", "nfl", idx.scoped("nfl"))
    with pytest.raises(KeyError):
        idx.scoped("crypto")


# ---- panel round 1 fold (A3, A6, A11 coverage order) -----------------------------------
def _sandboxed_packet(tmp_path: Path) -> Path:
    from sibyl.research.hunt_sandbox import SandboxTable, TrainSandbox

    f = tmp_path / "s.sqlite"
    table = SandboxTable("wx_quotes", (("ticker", "TEXT"), ("px", "INTEGER")), [("a", 1)])
    manifest = TrainSandbox.build(f, [table])
    d = tmp_path / "p" / "2026-W43" / "weather"
    hp.write_packet(
        d, domain="weather", week="2026-W43", train_end=TE, as_of=AS_OF,
        cards=_cards_for_scan(), sandbox=manifest, sql_sha256={}, build_meta={},
        sandbox_file=f,
    )  # fmt: skip
    return d


def test_r1_a3_a_swapped_sandbox_with_a_rewritten_file_sha_is_refused(tmp_path: Path) -> None:
    import sqlite3

    d = _sandboxed_packet(tmp_path)
    PacketIndex.load(d)  # intact: accepted
    sb, pk_path = d / hp.SANDBOX_FILE, d / "packet.json"
    sb.chmod(0o644)
    con = sqlite3.connect(sb)
    con.execute("UPDATE wx_quotes SET px = 99")
    con.commit()
    con.close()
    pk = json.loads(pk_path.read_text(encoding="utf-8"))
    pk["sandbox_file_sha256"] = hp._sha_file(sb)  # only the unhashed file sha is rewritten
    pk_path.chmod(0o644)
    pk_path.write_text(hp.canonical_json(pk), encoding="utf-8")
    with pytest.raises(PacketIntegrityError, match="dump"):
        PacketIndex.load(d)


def test_r1_a6_scoped_keeps_train_ends(tmp_path: Path) -> None:
    _write_packet(tmp_path, "weather")
    _write_packet(tmp_path, "nfl")
    idx = PacketIndex.load(tmp_path / "2026-W43")
    assert idx.scoped("weather").train_ends == {"weather": TE}
    assert idx.scoped("nfl").train_ends == {"nfl": TE}


def test_r1_a11_coverage_rows_are_sorted_in_python() -> None:
    rows = [{"series": "KXHIGHNY", "n": 1}, {"series": "*ALL", "n": 3},
            {"series": "KXHIGHCHI", "n": 2}]  # fmt: skip
    card = hp.data_card("weather", "w", TE, AS_OF, [], coverage=rows, inputs={})
    again = hp.data_card("weather", "w", TE, AS_OF, [], coverage=rows[::-1], inputs={})
    assert [r["series"] for r in card["coverage"]] == ["*ALL", "KXHIGHCHI", "KXHIGHNY"]
    assert card == again


@pytest.mark.parametrize("domain", ["weather", "nfl"])
def test_r1_a5_coverage_and_inputs_columns_are_allowlisted(domain: str) -> None:
    cov = {c: 0 for c in hp.COVERAGE_COLUMNS[domain]}
    inp = {c: 0 for c in hp.INPUTS_COLUMNS[domain]}
    hp.check_coverage_inputs(domain, [cov], inp)  # the declared columns pass
    with pytest.raises(PacketRefused, match="holdout_win_rate"):
        hp.check_coverage_inputs(domain, [cov], {**inp, "holdout_win_rate": 0.93})
    with pytest.raises(PacketRefused, match="holdout_win_rate"):
        hp.check_coverage_inputs(domain, [{**cov, "holdout_win_rate": 0.93}], inp)
    missing = dict(inp)
    missing.pop("max_cluster_date")
    with pytest.raises(PacketRefused):
        hp.check_coverage_inputs(domain, [cov], missing)
