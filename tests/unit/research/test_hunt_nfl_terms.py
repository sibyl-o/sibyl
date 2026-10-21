"""hunt_packets: the NFL props TERMS CARD, built from the venue's captured rules text.

The fixture ``tests/fixtures/nfl_terms/terms_20261021T231831Z.ndjson`` is REAL output of
``scripts/hunt/sql/nfl_terms.sql`` on gmk (one JSON object per line, the exact lines the
builder's ``Session.objects`` parses); see ``tests/fixtures/nfl_terms/PROVENANCE.md``. The
fixture rows carry ``floor_strike`` from the ticker's live ladder snapshots, so the threshold
check below reads the snapshot's floor, not one derived from the ticker suffix.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from pathlib import Path
from typing import Any

import pytest

from sibyl.research import hunt_packets as hp
from sibyl.research import hunt_spec as hs
from sibyl.research.hunt_packets import GraveyardIndex, PacketIndex, PacketRefused

REPO = Path(__file__).resolve().parents[3]
FIXTURE = REPO / "tests" / "fixtures" / "nfl_terms" / "terms_20261021T231831Z.ndjson"
FIXTURE_SHA256 = "4a783823965f1cd818926f0f2a267ad4abc20b67a8d5c15da081925fa0d408ed"
SQL = REPO / "scripts" / "hunt" / "sql" / "nfl_terms.sql"
# The fixture's games are 2026-10-22 and 2026-10-25 (ET); the window must put them in TRAIN.
TE = "2026-10-25"
AS_OF = "2026-10-26T00:00:00Z"
SERIES = ("KXNFLPASSTDS", "KXNFLPASSYDS", "KXNFLREC", "KXNFLRECYDS", "KXNFLRSHYDS", "KXNFLTD")


def _rows() -> list[dict[str, Any]]:
    return [json.loads(ln) for ln in FIXTURE.read_text(encoding="utf-8").splitlines() if ln]


def _by_ticker() -> dict[str, dict[str, Any]]:
    return {r["ticker"]: r for r in _rows()}


def _terms(rows: list[dict[str, Any]] | None = None, **kw: Any) -> list[hp.Fact]:
    kw.setdefault("train_end", TE)
    kw.setdefault("as_of", AS_OF)
    return hp.build_terms("nfl", "w", _rows() if rows is None else rows, **kw)


def _card(terms: list[hp.Fact]) -> dict[str, Any]:
    return hp.terms_card("nfl", "w", TE, AS_OF, terms)


def _clauses(terms: list[hp.Fact], series: str) -> list[str]:
    return [str(t.values["clause"]) for t in terms if t.values["series"] == series]


# ---- the fixture is the captured bytes ---------------------------------------------------
def test_the_fixture_is_the_captured_bytes() -> None:
    assert hashlib.sha256(FIXTURE.read_bytes()).hexdigest() == FIXTURE_SHA256
    rows = _rows()
    assert len(rows) == 78
    assert {r["series"] for r in rows} == set(SERIES)


# ---- the card quotes the venue text byte for byte ----------------------------------------
def test_every_quote_is_the_raw_venue_text_of_its_example_ticker() -> None:
    raw = _by_ticker()
    terms = _terms()
    quoted = [t for t in terms if t.values["clause"] != "settlement_source"]
    assert quoted
    for t in quoted:
        row = raw[str(t.values["ex_ticker"])]
        assert t.values["ex_observed_at"] == row["observed_at"]
        q = str(t.values["quote"])
        if t.values["clause"] == "threshold":
            assert q == row["rules_primary"]  # the whole primary, byte for byte
        else:
            assert q in row["rules_secondary"], t.id
        assert f'"{q}"' in t.text
        assert str(t.values["ex_ticker"]) in t.text and str(row["observed_at"]) in t.text
        # Never the grouping form.
        assert "<PLAYER>" not in q and "<TEAMS>" not in q and "#+" not in q


def test_the_pm_sample_ticker_text_is_what_the_card_would_quote() -> None:
    row = _by_ticker()["KXNFLPASSYDS-26OCT25MIANYJ-NYJGSMITH7-350"]
    assert row["rules_primary"] == (
        "If Geno Smith records 350+ passing yards in the Miami vs New York J Pro Football game "
        "originally scheduled for Oct 25, 2026, then the market resolves to Yes."
    )
    assert row["floor_strike"] == 349.5


def test_each_series_has_every_required_clause_and_the_secondary_is_fully_quoted() -> None:
    terms = _terms()
    raw = _by_ticker()
    for s in SERIES:
        got = _clauses(terms, s)
        for c in hp.NFL_REQUIRED_CLAUSES:
            assert c in got, (s, c)
        # Every character of the example secondary that is not whitespace is inside some
        # quote: nothing of the venue's text is dropped from the card.
        ex = {str(t.values["ex_ticker"]) for t in terms if t.values["series"] == s}
        assert len(ex) == 1
        sec = raw[ex.pop()]["rules_secondary"]
        covered = sec
        for t in terms:
            if t.values["series"] == s and t.values["clause"] not in ("threshold",
                                                                      "settlement_source"):  # fmt: skip
                covered = covered.replace(str(t.values["quote"]), "", 1)
        assert covered.strip() == "", repr(covered)


def test_the_touchdown_series_quotes_its_special_teams_clause() -> None:
    terms = _terms()
    other = [str(t.values["quote"]) for t in terms
             if t.values["series"] == "KXNFLTD" and t.values["clause"] == "other"]  # fmt: skip
    assert (
        "Touchdowns scored on fake punts or field goals by the offensive team do not count as a "
        "special teams touchdown." in other
    )


def test_the_example_is_the_first_ticker_of_its_template_in_c_order() -> None:
    terms = _terms()
    for s in SERIES:
        ex = {str(t.values["ex_ticker"]) for t in terms if t.values["series"] == s}
        first = min(r["ticker"] for r in _rows() if r["series"] == s)
        assert ex == {first}


def test_the_settlement_source_term_states_its_absence_and_the_card_lists_it() -> None:
    terms = _terms()
    src = [t for t in terms if t.values["clause"] == "settlement_source"]
    assert {t.values["series"] for t in src} == set(SERIES)
    for t in src:
        assert "[UNVERIFIED: the venue text names no settlement source" in t.text
        assert t.values["n_source_mentions"] == 0
    card = _card(terms)
    assert any("names no settlement source" in u for u in card["unverified_items"])


def test_ids_are_numbered_t001_up_and_the_text_starts_with_the_id() -> None:
    terms = _terms()
    assert [t.id for t in terms] == [f"T{i:03d}" for i in range(1, len(terms) + 1)]
    assert all(t.text.startswith(f"{t.id} ") and hp._CITE.match(t.id) for t in terms)
    assert all(t.query == "nfl_terms.sql" for t in terms)


def test_a_shuffled_input_builds_the_same_terms() -> None:
    rows = _rows()
    a = [t.to_json() for t in _terms(rows)]
    b = [t.to_json() for t in _terms(list(reversed(rows)))]
    assert a == b


# ---- the threshold rule against the rows -------------------------------------------------
def test_the_threshold_claim_holds_on_every_fixture_row() -> None:
    """The text's "N+" is the ticker suffix N, and the snapshot floor_strike is N - 0.5
    (the fixture carries floor_strike from nfl_prop_ladder_snapshots)."""
    for r in _rows():
        ns = re.findall(r"\b(\d+)\+", r["rules_primary"])
        assert len(ns) == 1, r["ticker"]
        n = int(ns[0])
        assert n == int(r["ticker"].rsplit("-", 1)[1])
        assert r["n_floor_strikes"] == 1 and r["floor_strike"] == n - 0.5
    terms = _terms()
    for t in terms:
        if t.values["clause"] == "threshold":
            n = t.values["n"]
            assert t.values["n_floor_ok"] == n and t.values["n_suffix_ok"] == n
            assert f"floor_strike = N - 0.5 on {n} of {n}" in t.text
    assert _card(terms)["status"] == "rules_primary"


def test_a_floor_that_is_not_n_minus_half_keeps_the_card_unverified() -> None:
    rows = _rows()
    rows[0]["floor_strike"] = rows[0]["floor_strike"] + 0.5  # strike convention broken
    card = _card(_terms(rows))
    assert card["status"] == hp.TERMS_UNVERIFIED
    assert any("floor_strike" in u for u in card["unverified_items"])


def test_a_text_n_that_is_not_the_ticker_suffix_keeps_the_card_unverified() -> None:
    rows = _rows()
    r = rows[0]
    n = r["ticker"].rsplit("-", 1)[1]
    r["rules_primary"] = r["rules_primary"].replace(f" {n}+ ", f" {int(n) + 1}+ ", 1)
    assert _card(_terms(rows))["status"] == hp.TERMS_UNVERIFIED


# ---- fail closed -------------------------------------------------------------------------
def test_zero_rows_is_unverified_and_the_spec_gate_refuses(tmp_path: Path) -> None:
    card = _card(_terms([]))
    assert card["status"] == hp.TERMS_UNVERIFIED and card["terms"] == []
    assert any("no venue terms text" in n.lower() for n in card["notes"])
    idx = PacketIndex.load(_write_nfl_packet(tmp_path, []))
    assert idx.terms_unverified == {"nfl": True}
    assert _terms_gate(idx)


def test_fixture_rows_lift_the_gate_through_the_packet_index(tmp_path: Path) -> None:
    terms = _terms()
    idx = PacketIndex.load(_write_nfl_packet(tmp_path, terms))
    assert idx.terms_unverified == {"nfl": False}
    assert idx.has("T001", domain="nfl")
    assert not _terms_gate(idx)


def test_a_series_missing_a_required_clause_keeps_the_card_unverified() -> None:
    rows = _rows()
    for r in rows:
        if r["series"] == "KXNFLREC":
            r["rules_secondary"] = r["rules_secondary"].replace(
                "the market settles to the fair market price before game start", "the market voids"
            )
    card = _card(_terms(rows))
    assert card["status"] == hp.TERMS_UNVERIFIED
    assert any("KXNFLREC" in u and "active_no_snap" in u for u in card["unverified_items"])


def test_a_text_naming_a_source_keeps_the_card_unverified() -> None:
    rows = _rows()
    for r in rows:
        r["rules_secondary"] += " Settlement uses the official league statistics."
    card = _card(_terms(rows))
    assert card["status"] == hp.TERMS_UNVERIFIED


def test_nfl_terms_need_as_of() -> None:
    with pytest.raises(PacketRefused):
        hp.build_terms("nfl", "w", _rows(), train_end=TE)


def test_a_row_after_train_end_is_refused() -> None:
    with pytest.raises(PacketRefused):
        _terms(train_end="2026-10-24", as_of=AS_OF)


# ---- look-ahead and the latest version ----------------------------------------------------
def _second_version(row: dict[str, Any], observed_at: str) -> dict[str, Any]:
    """A SYNTHETIC later text version of one real row (the fixture file is never edited)."""
    v2 = copy.deepcopy(row)
    v2["observed_at"] = observed_at
    v2["rules_secondary"] = row["rules_secondary"] + " [SYNTHETIC v2]"
    v2["rules_sha256"] = "f" * 64
    return v2


@pytest.mark.parametrize(
    "observed_at", ["2026-10-26T00:00:00.000000Z", "2026-10-27T09:00:00.000000Z"]
)
def test_a_version_observed_at_or_after_as_of_is_invisible(observed_at: str) -> None:
    rows = _rows()
    first = min(rows, key=lambda r: r["ticker"])
    terms = _terms([*rows, _second_version(first, observed_at)])
    assert all("[SYNTHETIC v2]" not in str(t.values.get("quote", "")) for t in terms)
    assert [t.to_json() for t in terms] == [t.to_json() for t in _terms(rows)]


def test_only_rows_observed_before_as_of_exist_and_none_is_unverified() -> None:
    rows = _rows()  # every fixture row was observed 2026-10-21T23:07Z
    assert _card(_terms(rows, as_of="2026-10-26T00:00:00Z"))["status"] == "rules_primary"
    early = _terms(rows, train_end="2026-10-25", as_of="2026-10-21T23:07:00Z")
    assert early == [] and _card(early)["status"] == hp.TERMS_UNVERIFIED


def test_the_latest_version_before_as_of_is_the_one_quoted() -> None:
    rows = _rows()
    first = min(rows, key=lambda r: r["ticker"])
    v2 = _second_version(first, "2026-10-25T12:00:00.000000Z")
    terms = _terms([v2, *rows])
    hit = [t for t in terms if "[SYNTHETIC v2]" in str(t.values.get("quote", ""))]
    assert len(hit) == 1 and hit[0].values["ex_ticker"] == first["ticker"]
    assert hit[0].values["ex_observed_at"] == v2["observed_at"]
    assert hit[0].values["n"] == 1  # the v1 text of that ticker is no longer read


# ---- the committed SQL -------------------------------------------------------------------
def test_the_sql_is_one_select_bounded_by_as_of_and_train_scoped() -> None:
    text = SQL.read_text(encoding="utf-8")
    code = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("--"))
    assert re.match(r"\s*WITH\b", code)
    assert ";" not in code
    assert not re.search(r"(?i)\b(insert|update|delete|create|drop|alter|copy|grant|truncate)\b",
                         code)  # fmt: skip
    assert "m.observed_at < p.as_of" in code
    assert "s.captured_at < p.as_of" in code
    assert "game_type='REG'" in code and "<= p.train_end" in code
    assert "nfl_prop_market_results" not in code and "result" not in code.lower().replace(
        "rules_", ""
    )


# ---- helpers -----------------------------------------------------------------------------
def _write_nfl_packet(root: Path, terms: list[hp.Fact]) -> Path:
    cards = {
        "data_card": hp.data_card(
            "nfl", "2026-W44", TE, AS_OF, [], coverage=[], inputs={"max_cluster_date": None},
            export_window_h=24,
        ),
        "terms_card": hp.terms_card("nfl", "2026-W44", TE, AS_OF, terms),
        "anomalies": hp.anomalies_card("nfl", "2026-W44", TE, AS_OF, []),
        "graveyard": hp.graveyard_digest(GraveyardIndex.load(hp.SEED_PATH), "nfl"),
    }  # fmt: skip
    hp.assert_cards_train_only(cards, TE)
    d = root / "2026-W44" / "nfl"
    hp.write_packet(
        d, domain="nfl", week="2026-W44", train_end=TE, as_of=AS_OF, cards=cards,
        sandbox={"nfl_games": {"columns": [["game_key", "TEXT"]], "rows": 1, "rows_sha256": "0"}},
        sql_sha256={"nfl_terms.sql": "f" * 64}, build_meta={"built_at_utc": "now"},
    )  # fmt: skip
    return d


def _terms_gate(idx: PacketIndex) -> list[str]:
    """hunt_spec's terms-card gate for an NFL spec that cites T001."""
    spec = {"spec_version": hs.SPEC_VERSION, "domain": "nfl", "signal": {},
            "venue_terms_checked": ["T001"]}  # fmt: skip
    return [p for p in hs._identity_problems(spec, "nfl", idx)
            if p.startswith("VENUE_TERMS_UNVERIFIED:the 'nfl' terms card")]  # fmt: skip
