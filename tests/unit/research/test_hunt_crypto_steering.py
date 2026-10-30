"""The crypto holdout STEERING BAN (ADR-032 Amendment 2026-10-29 (c)).

No generator-facing text of the crypto domain may name a holdout-dated KXBTC/KXETH ticker or
event token, or a calendar date or date range inside the holdout (2026-06-22..2026-10-19, read
from the byte-frozen split). Each refused form is pinned on BOTH sides of BOTH window edges
(06-21 passes / 06-22 refuses, 10-19 refuses / 10-20 passes); a non-crypto domain is never
read. The wiring tests pin the chokepoints: the generator request in ``hunt_cycle`` and
``hunt_packets.write_packet``, and a static scan pins that they are the only ones.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any

import pytest

from sibyl.research import hunt
from sibyl.research import hunt_crypto_steering as st
from sibyl.research import hunt_cycle as hc
from sibyl.research import hunt_packets as hp
from sibyl.research import hunt_spec as hs
from sibyl.research.hunt_crypto_split import load_crypto_split
from unit.research import test_hunt_crypto_holdout_firewall as _fw
from unit.research.test_hunt import _spec as _hunt_spec

REPO = Path(__file__).resolve().parents[3]

# One (form, before-window, first-day, last-day, after-window) row per refused form.
EDGES = [
    ("iso", "2026-06-21", "2026-06-22", "2026-10-19", "2026-10-20"),
    ("iso_slash", "2026/06/21", "2026/06/22", "2026/10/19", "2026/10/20"),
    ("compact", "20260621", "20260622", "20261019", "20261020"),
    ("us", "06/21/2026", "06/22/2026", "10/19/2026", "10/20/2026"),
    ("us_short", "6/21/2026", "6/22/2026", "10/19/2026", "10/20/2026"),
    ("us_dash", "06-21-2026", "06-22-2026", "10-19-2026", "10-20-2026"),
    ("us_yy", "06/21/26", "06/22/26", "10/19/26", "10/20/26"),
    ("dm", "21/06/2026", "22/06/2026", "19/10/2026", "20/10/2026"),
    ("mon_d_y", "Jun 21 2026", "Jun 22 2026", "Oct 19 2026", "Oct 20 2026"),
    ("month_d_y", "June 21, 2026", "June 22, 2026", "October 19, 2026", "October 20, 2026"),
    ("ordinal", "June 21st, 2026", "June 22nd, 2026", "Oct. 19th 2026", "Oct. 20th 2026"),
    ("d_month_y", "21 June 2026", "22 June 2026", "19 October 2026", "20 October 2026"),
    ("token", "26JUN21", "26JUN22", "26OCT19", "26OCT20"),
    ("token_hour", "26JUN2117", "26JUN2200", "26OCT1923", "26OCT2009"),
    ("event", "KXBTC-26JUN2117", "KXBTC-26JUN2210", "KXETH-26OCT1923", "KXETH-26OCT2010"),
    ("market", "KXBTC-26JUN2117-B64875", "KXETH-26JUN2210-T3000", "KXBTC-26OCT1923-B1",
     "KXBTC-26OCT2010-B1"),
    ("file_name", "kxbtc_26jun2117.json", "kxbtc_26jun2210.json", "kxeth_26oct1923.json",
     "kxeth_26oct2010.json"),
    ("epoch_s", "1782100799", "1782100800", "1792468799", "1792468800"),
]  # fmt: skip


def _refused(text: str, domain: str = "crypto") -> bool:
    try:
        st.check_generator_text(text, domain=domain, where="test")
    except st.CryptoHoldoutSteering as exc:
        assert exc.code == st.CRYPTO_HOLDOUT_STEERING == "CRYPTO_HOLDOUT_STEERING"
        return True
    return False


@pytest.mark.parametrize(("form", "before", "first", "last", "after"), EDGES)
def test_each_form_is_refused_inside_and_passes_outside_at_both_edges(
    form: str, before: str, first: str, last: str, after: str
) -> None:
    for text in (before, after):
        assert not _refused(f"the facts end {text} here"), (form, text)
    for text in (first, last):
        assert _refused(f"the facts end {text} here"), (form, text)


def test_the_window_comes_from_the_frozen_split() -> None:
    split = load_crypto_split()
    assert (st.holdout_window(split)) == (split.holdout_start, split.holdout_end)
    assert str(split.holdout_start) == "2026-06-22" and str(split.holdout_end) == "2026-10-19"


def test_the_excluded_day_is_still_refused() -> None:
    """2026-07-15 is excluded from the holdout's STORE, not from the holdout: it is refused."""
    assert _refused("KXBTC-26JUL1517") and _refused("2026-07-15")


def test_the_task_forms_verbatim_are_refused() -> None:
    for text in ("2026-07-04", "07/04/2026", "Jul 4 2026", "July 4, 2026", "26JUL04"):
        assert _refused(text), text


def test_timestamps_in_the_window_are_refused_and_outside_pass() -> None:
    assert _refused("as_of 2026-07-04T12:00:00+00:00")
    assert not _refused("as_of 2026-10-29T12:00:00+00:00")
    assert not _refused("td_last 2026-06-21T23:59:59-04:00")


@pytest.mark.parametrize(
    ("text", "refused"),
    [
        ("2026-06-01..2026-11-01", True),  # straddles the whole window
        ("2025-05-09 to 2026-10-20", True),  # ends after it, starts before it
        ("2026-06-01 through 2026-06-22", True),  # its end is the first holdout day
        ("2024-10-25..2026-06-21", False),  # TRAIN, edge to edge
        ("2026-10-20..2026-12-31", False),  # forward
        ("2026-06-21 – 2026-10-20", True),  # brackets the window exactly
        ("2025-06-22..2025-10-19", False),  # the same days a year earlier: TRAIN
    ],
)
def test_a_date_range_overlapping_the_window_is_refused(text: str, refused: bool) -> None:
    assert _refused(text) is refused


@pytest.mark.parametrize(
    ("text", "refused"),
    [
        ("July 2026", True),
        ("Aug 2026", True),
        ("September, 2026", True),
        ("2026-08", True),
        # Fold 2 (tau m3): a month that OVERLAPS the window names holdout days and refuses
        # (June 2026 holds 06-22..06-30, October 2026 holds 10-01..10-19).
        ("June 2026", True),
        ("October 2026", True),
        ("2026-06", True),
        ("2026-10", True),
        ("May 2026", False),  # wholly TRAIN
        ("November 2026", False),  # wholly forward
        ("2026-05", False),
        ("2026-11", False),
        ("July 2025", False),
    ],
)
def test_a_month_overlapping_the_window_is_refused(text: str, refused: bool) -> None:
    assert _refused(text) is refused


@pytest.mark.parametrize(
    "text",
    [
        "July 4",  # no year: TRAIN also has a July 4 (2025-07-04)
        "KXHIGHNY-25JUL04-B80",  # TRAIN-dated token
        "sha256 a20260704b0f1c2d3",  # digits inside a hex run
        "price 107000.26 at 0.0704",
        "n 20260622123",  # 11 digits: not a compact date, not an epoch second
        "version 1.26.4",  # a dotted version (2026.07.04 is a date: refused, fold 2 F2)
        "release 2.7.4",
        "KXBTC-25JUL0417-B64875",
        "week 2026-W30",
    ],
)
def test_no_false_positive(text: str) -> None:
    assert not _refused(text), text


def test_a_non_crypto_domain_is_never_read() -> None:
    """Rule: the ban applies to the crypto domain only. A weather packet legitimately names
    weather days inside 06-22..10-19 (weather's own split is another one), and a non-crypto
    generator proposes no crypto spec, so its text never reaches a crypto holdout read."""
    text = "KXBTC-26JUL0417-B64875 2026-07-04 July 4, 2026 26JUL04"
    assert _refused(text, "crypto")
    for domain in ("weather", "nfl", "economics"):
        assert not _refused(text, domain)


def test_findings_name_form_and_offset_and_the_refusal_names_where() -> None:
    text = "TRAIN 2026-06-21; then 2026-07-04 and KXETH-26AUG0117-B3000"
    found = st.steering_findings(text, *st.holdout_window())
    forms = {f.form for f in found}
    assert {"iso", "ticker"} <= forms
    assert all(text[f.start : f.start + len(f.text)] == f.text for f in found)
    with pytest.raises(st.CryptoHoldoutSteering) as exc:
        st.check_generator_text(text, domain="crypto", where="packets/data_card.json")
    assert "packets/data_card.json" in str(exc.value)
    assert "2026-06-21" not in {f.text for f in found}


# ── the committed generator-facing templates ────────────────────────────────────────────


def test_the_committed_generator_prompt_passes_the_checker() -> None:
    """The committed generator prompt carries no crypto holdout date or ticker (tau ruling
    2026-10-29: its worked format example's ``inspired_by_data_seen`` moved from
    2026-09-07..2026-10-11, inside the holdout; fold 2: to 2026-05-11..2026-06-14, before
    the holdout AND before the example's own train_end 2026-10-11, since 2026-10-20..10-26
    postdated it and the spec validator refused the example SEEN_NOT_A_RANGE,
    ``test_hunt_prompt_class.py``)."""
    text = hs.load_prompt("generator")
    assert st.steering_findings(text, *st.holdout_window()) == []
    st.check_generator_text(text, domain="crypto", where="hunt_prompts/generator.md")
    assert '"inspired_by_data_seen": [{"start": "2026-05-11", "end": "2026-06-14"' in text


def test_a_crypto_cycle_with_the_committed_prompt_is_not_refused() -> None:
    hc.generator_request("crypto", "m", _cards(), "{}")


def test_the_other_committed_generator_templates_pass_the_checker() -> None:
    """Every other committed piece of the generator's text: the decision-time block and the
    rule catalog the cycle appends, and the graveyard seed's fields that reach a digest
    (``hunt_packets.graveyard_digest``: id, fingerprint, mechanism, key, stage, reason code;
    the seed's own build stamps and evidence never reach the generator)."""
    seed = json.loads(hp.SEED_PATH.read_text(encoding="utf-8"))
    digest_fields = ("id", "fingerprint", "mechanism", "program_key", "stage", "stage_killed",
                     "reason_code", "graveyard_no")  # fmt: skip
    seen = [{k: r.get(k) for k in digest_fields} for r in seed["rows"]]
    pieces = {
        "decision_time_block": hs.decision_time_block(),
        "rule_catalog": hc._rule_catalog(),
        "graveyard seed (digest fields)": json.dumps(seen),
    }
    for where, text in pieces.items():
        st.check_generator_text(text, domain="crypto", where=where)


# ── the chokepoints ─────────────────────────────────────────────────────────────────────


CLEAN = "You are the generator. TRAIN ends 2026-06-21; forward from 2026-10-20."


def _cards(data_card_text: str = "TRAIN ends 2026-06-21") -> dict[str, str]:
    packet = {"sandbox": {"tables": {"t": {"columns": [["a", "TEXT"]]}}}}
    return {
        "packet": json.dumps(packet),
        "data_card": json.dumps({"facts": [], "notes": [data_card_text]}),
        "terms_card": json.dumps({"terms": []}),
        "anomalies": json.dumps({"anomalies": []}),
        "graveyard": json.dumps({"rows": []}),
    }


def test_the_generator_request_refuses_a_crypto_holdout_date() -> None:
    ok = hc.generator_request("crypto", "m", _cards(), "{}", system=CLEAN)
    assert ok.role == "generator" and ok.system == CLEAN
    with pytest.raises(hc.CycleError) as exc:
        hc.generator_request("crypto", "m", _cards("BTC fell on July 4, 2026"), "{}", system=CLEAN)
    assert exc.value.code == st.CRYPTO_HOLDOUT_STEERING
    with pytest.raises(hc.CycleError):
        hc.generator_request("crypto", "m", _cards(), '{"rows":["KXBTC-26AUG0117"]}', system=CLEAN)
    with pytest.raises(hc.CycleError):
        hc.generator_request("crypto", "m", _cards(), "{}", system=CLEAN + " 26SEP0117")


def test_a_packet_card_the_prompt_does_not_render_is_checked_too() -> None:
    cards = _cards()
    cards["packet"] = json.dumps({**json.loads(cards["packet"]), "as_of": "2026-07-04T00:00Z"})
    hc.generator_request("crypto", "m", _cards(), "{}", system=CLEAN)
    with pytest.raises(hc.CycleError):
        hc.generator_request("crypto", "m", cards, "{}", system=CLEAN)


def test_the_generator_request_is_unchanged_for_weather() -> None:
    cards = _cards("weather day 2026-07-04")
    req = hc.generator_request("weather", "m", cards, "{}")
    assert req == hc.LlmRequest(
        role="generator",
        model="m",
        system=hs.load_prompt("generator"),
        prompt=hc._generator_prompt(cards, "{}"),
    )


def test_write_packet_refuses_a_crypto_holdout_date(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """crypto is not yet a PACKET_DOMAINS member (step 5 adds it); the ban is wired now."""
    monkeypatch.setattr(hp, "PACKET_DOMAINS", (*hp.PACKET_DOMAINS, "crypto"))
    cards = {name: {"schema": name, "notes": []} for name in hp.CARD_FILES}
    kw = dict(domain="crypto", week="2026-W44", train_end="2026-06-21",
              as_of="2026-10-29T12:00:00+00:00", sandbox={}, sql_sha256={}, build_meta={})  # fmt: skip
    hp.write_packet(tmp_path / "ok", cards=cards, **kw)
    bad = {**cards, "anomalies": {"schema": "a", "notes": ["see 26SEP03"]}}
    with pytest.raises(hp.PacketRefused) as exc:
        hp.write_packet(tmp_path / "bad", cards=bad, **kw)
    assert exc.value.code == st.CRYPTO_HOLDOUT_STEERING
    assert not (tmp_path / "bad").exists()
    with pytest.raises(hp.PacketRefused):
        hp.write_packet(tmp_path / "bad2", cards=cards, **{**kw, "as_of": "2026-08-01T00:00Z"})
    assert not (tmp_path / "bad2").exists()


def _calls(tree: ast.AST, name: str) -> list[ast.Call]:
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            f = node.func
            if (isinstance(f, ast.Name) and f.id == name) or (
                isinstance(f, ast.Attribute) and f.attr == name
            ):
                out.append(node)
    return out


def test_the_chokepoint_set_is_pinned() -> None:
    """The generator's text is emitted at exactly two places: the ONE ``LlmRequest`` built
    with ``role="generator"`` (``hunt_cycle.generator_request``) and ``write_packet``. Every
    other generator request or packet writer must be added here AND call the checker."""
    gen_sites, writers = [], []
    for path in sorted([*(REPO / "src").rglob("*.py"), *(REPO / "scripts").rglob("*.py")]):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for fn in ast.walk(tree):
            if not isinstance(fn, ast.FunctionDef):
                continue
            for call in _calls(fn, "LlmRequest"):
                role = next((k.value for k in call.keywords if k.arg == "role"), None)
                if isinstance(role, ast.Constant) and role.value == "generator":
                    gen_sites.append((path.relative_to(REPO).as_posix(), fn.name))
            if fn.name == "write_packet":
                writers.append((path.relative_to(REPO).as_posix(), fn))
    assert sorted(set(gen_sites)) == [("src/sibyl/research/hunt_cycle.py", "generator_request")]
    assert [w[0] for w in writers] == ["src/sibyl/research/hunt_packets.py"]
    cycle = ast.parse((REPO / "src/sibyl/research/hunt_cycle.py").read_text(encoding="utf-8"))
    fns = {n.name: n for n in ast.walk(cycle) if isinstance(n, ast.FunctionDef)}
    assert _calls(fns["generator_request"], "check_generator_text")
    assert _calls(writers[0][1], "check_generator_text")
    # the cycle builds its generator request only through the chokepoint
    assert _calls(fns["_run_cycle_locked"], "generator_request")
    # and checks the red team's state brief before the run dir (fold 2, tau m1)
    assert _calls(fns["run_cycle"], "check_generator_text")


@pytest.mark.parametrize(
    ("text", "is_range"),
    [
        ("2026-06-01 through 2026-06-22", True),  # ends ON the first holdout day
        ("2026-06-01 through 2026-06-21", False),  # ends the day before
        ("2026-10-19..2026-12-31", True),  # starts ON the last holdout day
        ("2026-10-20..2026-12-31", False),  # starts the day after
    ],
)
def test_the_range_form_itself_is_pinned_at_the_edges(text: str, is_range: bool) -> None:
    """The range finding at each edge, on both sides (an endpoint inside is ALSO an ``iso``
    finding, so the refusal alone cannot pin the range comparator)."""
    forms = {f.form for f in st.steering_findings(text, *st.holdout_window())}
    assert ("range" in forms) is is_range


# ── fold 2: more spellings (e2 F1/F2, tau m3) ────────────────────────────────────────────


@pytest.mark.parametrize(
    ("text", "refused"),
    [
        # F1: an ISO timestamp WITH a time and an offset / Z is read on its ET day (EDT, -4h)
        ("2026-06-22T03:59:59Z", False),  # = 2026-06-21 23:59:59 ET: TRAIN
        ("2026-06-22T04:00:00Z", True),  # = 2026-06-22 00:00:00 ET: the first holdout day
        ("2026-10-20T03:59:59Z", True),  # = 2026-10-19 23:59:59 ET: the last holdout day
        ("2026-10-20T04:00:00Z", False),  # = 2026-10-20 00:00:00 ET: forward
        ("2026-06-22T03:59:59+00:00", False),
        ("2026-10-20T03:59:59+00:00", True),
        ("2026-10-20 03:59:59 UTC", True),
        ("2026-10-19T23:59:59-04:00", True),
        ("2026-10-20T00:00:00-04:00", False),
        # a bare date (and a timestamp with no offset) stays as printed
        ("2026-06-22", True),
        ("2026-10-20", False),
        ("2026-10-20T03:59:59", False),
        ("2026-06-22T03:59:59", True),
        # F2: the compact timestamp, on its ET day too
        ("20260704T120000Z", True),
        ("20260622T035959Z", False),
        ("20260622T040000Z", True),
        ("20261020T035959Z", True),
        ("20261020T040000Z", False),
    ],
)
def test_a_timestamp_with_an_offset_is_read_on_its_et_day(text: str, refused: bool) -> None:
    assert _refused(f"as_of {text} here") is refused, text


FOLD2_EDGES = [
    ("month_name_comma", "Jun 21,2026", "Jun 22,2026", "Oct 19,2026", "Oct 20,2026"),
    ("dmy_compact", "21JUN2026", "22JUN2026", "19OCT2026", "20OCT2026"),
    ("dmy_compact_lower", "21jun2026", "22jun2026", "19oct2026", "20oct2026"),
    ("iso_underscore", "2026_06_21", "2026_06_22", "2026_10_19", "2026_10_20"),
    ("iso_dot", "2026.06.21", "2026.06.22", "2026.10.19", "2026.10.20"),
    ("token_t_hour", "26JUN21T17", "26JUN22T00", "26OCT19T23", "26OCT20T09"),
    ("dmy_yy", "21 Jun 26", "22 Jun 26", "19 Oct 26", "20 Oct 26"),
    ("dmy_yy_dash", "21-Jun-26", "22-Jun-26", "19-Oct-26", "20-Oct-26"),
    ("mdy_apostrophe", "Jun 21 '26", "Jun 22 '26", "Oct 19 '26", "Oct 20 '26"),
    ("us_yy_dash", "06-21-26", "06-22-26", "10-19-26", "10-20-26"),
    ("epoch_ms", "1782100799000", "1782100800000", "1792468799999", "1792468800000"),
    ("epoch_float", "1782100799.5", "1782100800.5", "1792468799.5", "1792468800.5"),
    ("epoch_ms_float", "1782100799999.5", "1782100800000.5", "1792468799999.5",
     "1792468800000.5"),
]  # fmt: skip


@pytest.mark.parametrize(("form", "before", "first", "last", "after"), FOLD2_EDGES)
def test_each_fold2_form_is_refused_inside_and_passes_outside_at_both_edges(
    form: str, before: str, first: str, last: str, after: str
) -> None:
    for text in (before, after):
        assert not _refused(f"the facts end {text} here"), (form, text)
    for text in (first, last):
        assert _refused(f"the facts end {text} here"), (form, text)


def test_the_e2_spellings_verbatim_are_refused() -> None:
    """e2's list, with one substitution: its epoch-ms example ``1782000000000`` is
    2026-06-20 20:00 ET (TRAIN), so it passes by the rule; ``1783137600000`` (2026-07-04
    00:00 ET) stands in for it, and the ms form is pinned at both edges above."""
    assert not _refused("1782000000000")
    for text in ("20260704T120000Z", "Jul 4,2026", "04JUL2026", "Aug-2026", "2026_07_04",
                 "2026.07.04", "26JUL04T17", "1783137600000", "1783137600.5", "07/04/26",
                 "4 Jul 26", "Jul '26"):  # fmt: skip
        assert _refused(text), text


@pytest.mark.parametrize(
    ("text", "refused"),
    [
        ("Aug-2026", True),
        ("Jul '26", True),
        ("Jun '26", True),  # overlaps
        ("May '26", False),
        ("Nov-2026", False),
        ("May-2026", False),
        ("Jul 26", False),  # no year: July 26th (TRAIN has 2025-07-26)
    ],
)
def test_month_year_spellings(text: str, refused: bool) -> None:
    assert _refused(text) is refused, text


@pytest.mark.parametrize(
    ("text", "refused"),
    [
        ("Q3 2026", True),
        ("2026Q3", True),
        ("2026-Q3", True),
        ("Q3'26", True),
        ("Q2 2026", True),  # Apr-Jun: holds 06-22..06-30
        ("Q4 2026", True),  # Oct-Dec: holds 10-01..10-19
        ("Q1 2026", False),
        ("Q1 2027", False),
        ("Q3 2025", False),
        ("H2 2026", True),
        ("H1 2026", True),  # Jan-Jun: holds 06-22..06-30
        ("H1 2027", False),
        ("H2 2025", False),
        ("third quarter of 2026", True),
        ("the second half of 2026", True),
        ("first quarter 2026", False),
        ("summer 2026", True),
        ("Summer of 2026", True),
        ("fall 2026", True),
        ("autumn 2026", True),
        ("2026 autumn", True),
        ("spring 2026", False),  # Mar 1..Jun 21 at its widest: TRAIN
        ("winter 2026", False),  # Dec 2025..Mar 2026 or Dec 2026..Mar 2027: neither overlaps
        ("summer 2025", False),
    ],
)
def test_quarters_halves_and_seasons_that_overlap_are_refused(text: str, refused: bool) -> None:
    assert _refused(f"the {text} rows") is refused, text


@pytest.mark.parametrize(
    ("text", "refused"),
    [
        # straddling ranges: both endpoints outside, the span covers the window (tau m3)
        ("2026-06-01..2026-11-01", True),
        ("2026-06-01 -- 2026-11-01", True),
        ("2026-06-01 - 2026-11-01", True),
        ("2026-06-01 until 2026-11-01", True),
        ("2026-06-01 to 2026-11-01", True),
        ("from 2026-06-01 till 2026-11-01", True),
        ("between 2026-06-01 and 2026-11-01", True),
        ("2026-06-01 → 2026-11-01", True),
        ("June 2026 through October 2026", True),
        ("May 2026 through November 2026", True),
        ("2026-05..2026-11", True),
        ("20260601..20261101", True),
        ("06/01/2026 - 11/01/2026", True),
        ("Q2 2026 to Q4 2026", True),
        ("1780000000..1795000000", True),
        # must pass: TRAIN edge to edge, forward, and two dates that are not a range
        ("2024-10-25..2026-06-21", False),
        ("2026-10-20..2026-10-26", False),
        ("20241025..20260621", False),
        ("2026-10-20 until 2026-12-31", False),
        ("May 2025 through May 2026", False),
        ("2026-06-01 and 2026-11-01", False),  # no "between": two dates, not a range
        ("TRAIN ends 2026-06-21; forward from 2026-10-20", False),
    ],
)
def test_a_range_spanning_the_window_is_refused(text: str, refused: bool) -> None:
    assert _refused(text) is refused, text


@pytest.mark.parametrize(
    ("text", "refused"),
    [
        ('{"start": "2026-06-01", "end": "2026-11-01"}', True),
        ('{"end":"2026-11-01","start":"2026-06-01"}', True),  # canonical (sorted) key order
        ('{"start": "2026-06-01", "what": "x", "end": "2026-11-01"}', True),
        ('{"from": "2026-06-01", "to": "2026-11-01"}', True),
        ('{\\"start\\": \\"2026-06-01\\", \\"end\\": \\"2026-11-01\\"}', True),
        ('{"start": "2024-10-25", "end": "2026-06-21"}', False),
        ('{"start": "2026-10-20", "end": "2026-10-26", "what": "P001"}', False),
        ('{"start": "2026-06-01"} {"end": "2026-11-01"}', False),  # two objects
    ],
)
def test_a_json_range_spanning_the_window_is_refused(text: str, refused: bool) -> None:
    """The repo's own ``inspired_by_data_seen`` shape, in either key order (the receipt's
    canonical JSON sorts ``end`` before ``start``) and escaped inside a JSON string."""
    assert _refused(text) is refused, text


@pytest.mark.parametrize(
    "text",
    [
        "2026-06-21",
        "2026-10-20",
        "2024-10-25..2026-06-21",
        "2026-10-20..2026-10-26",
        "Q1 2026",
        "May 2026",
        "1.26.4",
        "n=1782100800123456",  # 16 digits: no epoch form
        "Jul 26",
        "26 rows",
        "ratio 0.26 at 7/4",
        "sha 1782100800abc",
        "ratio 0.1782100800",  # a decimal's fraction digits, not an epoch second
        "ratio 0.1783137600000",
    ],
)
def test_no_fold2_false_positive(text: str) -> None:
    assert not _refused(text), text


# ── fold 2: the rendered prompt's own parts (e2 F3) and the state brief (tau m1) ─────────


def test_a_holdout_date_only_in_the_rendered_prompt_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The date appears ONLY in a part of the rendered prompt that is neither the system
    prompt, a card nor the digest (the rule catalog, then the decision-time block): only
    the check of ``req.prompt`` can refuse it (e2 F3: deleting that check survived)."""
    hc.generator_request("crypto", "m", _cards(), "{}", system=CLEAN)  # clean baseline
    real_catalog = hc._rule_catalog
    monkeypatch.setattr(hc, "_rule_catalog", lambda: real_catalog() + "\n  (seen 2026-07-04)")
    with pytest.raises(hc.CycleError) as exc:
        hc.generator_request("crypto", "m", _cards(), "{}", system=CLEAN)
    assert exc.value.code == st.CRYPTO_HOLDOUT_STEERING
    assert "prompt" in str(exc.value)
    monkeypatch.setattr(hc, "_rule_catalog", real_catalog)
    real_block = hs.decision_time_block
    monkeypatch.setattr(hs, "decision_time_block", lambda: real_block() + " KXETH-26AUG0117")
    with pytest.raises(hc.CycleError):
        hc.generator_request("crypto", "m", _cards(), "{}", system=CLEAN)


def test_a_rendered_prompt_date_outside_the_window_is_not_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Must-survive control: the same injection with a forward date passes."""
    real_catalog = hc._rule_catalog
    monkeypatch.setattr(hc, "_rule_catalog", lambda: real_catalog() + "\n  (seen 2026-10-20)")
    hc.generator_request("crypto", "m", _cards(), "{}", system=CLEAN)


class _Reached(Exception):
    pass


def _cycle_until_the_run_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, domain: str, brief: str
) -> Path:
    """Drive ``run_cycle`` with a stub packet of ``domain`` up to the run-dir lock (the
    first write), which raises :class:`_Reached`."""
    monkeypatch.setattr(hc, "_open_packet", lambda p: (None, domain, tmp_path / "train.sqlite"))

    def lock(_root: Path) -> Any:
        raise _Reached

    monkeypatch.setattr(hc, "run_dir_lock", lock)
    run_dir = tmp_path / "run"
    hc.run_cycle(tmp_path, run_dir, llm=None, redteam=None, generator_model="m",  # type: ignore[arg-type]
                 adjudicator_model="a", state_brief=brief)  # fmt: skip
    return run_dir


def test_a_crypto_state_brief_naming_the_holdout_is_refused_before_the_run_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """tau m1: the state brief reaches the red team (and from its objections the
    graveyard): for crypto it passes the ban before the run dir exists."""
    with pytest.raises(hc.CycleError) as exc:
        _cycle_until_the_run_dir(monkeypatch, tmp_path, "crypto", "BTC ran on 2026-08-03")
    assert exc.value.code == st.CRYPTO_HOLDOUT_STEERING
    assert "state_brief" in str(exc.value)
    assert not (tmp_path / "run").exists()


@pytest.mark.parametrize(("domain", "brief"), [
    ("crypto", "TRAIN ends 2026-06-21; forward from 2026-10-20"),
    ("weather", "weather day 2026-08-03"),
])  # fmt: skip
def test_a_clean_crypto_brief_and_any_weather_brief_reach_the_run_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, domain: str, brief: str
) -> None:
    """Must-survive controls: a clean crypto brief and a weather brief are not refused."""
    with pytest.raises(_Reached):
        _cycle_until_the_run_dir(monkeypatch, tmp_path, domain, brief)


# ── fold 2 M1: the ban at FREEZE, over the spec and card the receipt serializes ─────────

BANNED_AT_FREEZE = [
    "2026-07-04", "July 4, 2026", "26JUL04", "KXBTC-26AUG0117-B80350", "1783137600",
    "Q3 2026", "summer 2026", "2026-06-01..2026-11-01", "20260704T120000Z",
]  # fmt: skip


def _freeze_steering(spec: dict[str, Any], card: dict[str, Any]) -> list[str]:
    return [p for p in hunt.freeze_problems(spec, card, _fw.buy_every_rung, None)
            if p.startswith(st.CRYPTO_HOLDOUT_STEERING)]  # fmt: skip


@pytest.mark.parametrize("text", BANNED_AT_FREEZE)
def test_a_crypto_spec_naming_the_holdout_is_refused_at_freeze(text: str) -> None:
    spec = {**_fw._crypto_spec(), "mechanism": f"BTC drifted after {text}"}
    problems = hunt.freeze_problems(spec, _fw.CARD, _fw.buy_every_rung, None)
    assert len(problems) == 1 and problems[0].startswith(st.CRYPTO_HOLDOUT_STEERING), problems
    assert "spec" in problems[0]


@pytest.mark.parametrize("text", BANNED_AT_FREEZE)
def test_a_crypto_card_naming_the_holdout_is_refused_at_freeze(text: str) -> None:
    card = {**_fw.CARD, "numbers": [{"value": 1, "cite": f"P001 ({text})"}]}
    problems = _freeze_steering(_fw._crypto_spec(), card)
    assert len(problems) == 1 and "card" in problems[0]


def test_a_straddling_seen_range_is_refused_in_its_canonical_key_order() -> None:
    """``inspired_by_data_seen`` 2026-06-01..2026-11-01 (both ends outside, the span covers
    the holdout), as the receipt's canonical JSON serializes it ("end" before "start")."""
    spec = _fw._crypto_spec()
    spec["provenance"] = {**spec.get("provenance", {}), "inspired_by_data_seen": [
        {"start": "2026-06-01", "end": "2026-11-01", "what": "x"}]}  # fmt: skip
    assert '"end":"2026-11-01"' in hunt._canonical(spec)
    assert _freeze_steering(spec, _fw.CARD)


def test_a_clean_crypto_spec_and_the_operator_holdout_record_pass_the_freeze_ban() -> None:
    """Must-survive control: the card's operator fields (window_id, holdout, season_id) ARE
    the holdout by construction (checked against the operator's record), and are not read;
    a clean spec with a TRAIN seen-range passes."""
    spec = _fw._crypto_spec()
    spec["provenance"] = {**spec.get("provenance", {}), "inspired_by_data_seen": [
        {"start": "2025-05-09", "end": "2026-06-21", "what": "x"}]}  # fmt: skip
    assert _fw.CARD["holdout"] == {"start": "2026-06-22", "end": "2026-10-19"}
    assert _freeze_steering(spec, _fw.CARD) == []
    assert st.FREEZE_OPERATOR_FIELDS == hc.FREEZE_OPERATOR_FIELDS


def test_the_freeze_ban_reads_crypto_only() -> None:
    """Must-survive control: a weather spec and card carrying every banned form are not
    refused by it (the weather freeze is unchanged)."""
    text = " ".join(BANNED_AT_FREEZE)
    spec = {**_hunt_spec(domain="weather"), "mechanism": text}
    card = {**_fw.CARD, "numbers": [{"value": 1, "cite": f"P001 {text}"}]}
    assert _freeze_steering(spec, card) == []


def test_freeze_refuses_before_any_ledger_read_or_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The refusal is the first freeze_problems check: no ledger transaction, no row (no
    charge, no graveyard row), whatever the spec's other problems. Since fold 5 the
    provenance check runs before it (a hand-written spec refuses CRYPTO_SPEC_NOT_FROM_CYCLE
    first, test_hunt_crypto_provenance); here the spec is taken as past it."""
    db = _fw._Db()
    before = list(db.rows)
    opened: list[int] = []
    monkeypatch.setattr(db, "transaction", lambda: opened.append(1))
    monkeypatch.setattr(hunt, "_provenance_detail", lambda *_a: {})
    spec = {**_fw._crypto_spec(), "mechanism": "after 2026-07-04", "detectable_effect": []}
    with pytest.raises(hunt.SpecRefused) as exc:
        hunt.freeze(spec, _fw.CARD, _fw.buy_every_rung, train=hunt.Book([], {}),
                    train_outcomes={}, db=db, cache=None)  # fmt: skip
    assert exc.value.reason.startswith(st.CRYPTO_HOLDOUT_STEERING)
    assert opened == [] and db.rows == before


@pytest.mark.parametrize(
    ("text", "refused"),
    [
        ("06/10/2026", True),  # M/D Jun 10 (TRAIN), D/M 6 Oct (holdout): either reading
        ("10/06/2026", True),  # M/D Oct 6 (holdout)
        ("05/06/2026", False),  # May 6 or 5 Jun: both TRAIN
        ("11/12/2026", False),  # Nov 12 or 11 Dec: both forward
    ],
)
def test_an_ambiguous_us_date_refuses_on_either_reading(text: str, refused: bool) -> None:
    assert _refused(text) is refused, text


# ── fold 3 (tau 2026-10-29): the refusal is ACTIONABLE ──────────────────────────────────

#: One representative per form family (the form the finding names, and the text).
FAMILY_REPS = [
    ("ticker", "KXBTC-26JUL0417-B64875"),
    ("token", "26JUL04"),
    ("iso", "2026-07-04"),
    ("compact", "20260704"),
    ("us", "07/04/2026"),
    ("dotted", "04.07.2026"),
    ("month_name", "July 4, 2026"),
    ("epoch_s", "1783137600"),
    ("epoch_ms", "1783137600000"),
    ("month", "July 2026"),
    ("quarter", "Q3 2026"),
    ("season", "summer 2026"),
    ("month_range", "June–November 2026"),
    ("range", "2026-06-01..2026-11-01"),
    ("json_range", '{"start": "2026-06-01", "end": "2026-11-01"}'),
]


def _message(text: str, split: Any = None, where: str = "packets/data_card.json") -> str:
    with pytest.raises(st.CryptoHoldoutSteering) as exc:
        st.check_generator_text(text, domain="crypto", where=where, split=split)
    return str(exc.value)


@pytest.mark.parametrize(("form", "text"), FAMILY_REPS)
def test_the_refusal_names_form_text_location_and_the_allowed_dates(form: str, text: str) -> None:
    split = load_crypto_split()
    prefix = "the facts: "
    msg = _message(prefix + text)
    found = st.steering_findings(prefix + text, *st.holdout_window(split))
    assert form in {f.form for f in found}, found
    hit = next(f for f in found if f.form == form)
    assert f"{form} {hit.text[: st.MESSAGE_TEXT_MAX]!r}" in msg, msg
    assert f" at offset {hit.start}" in msg, msg
    assert "packets/data_card.json" in msg
    assert f"forms matched: {', '.join(sorted({f.form for f in found}))}" in msg, msg
    assert (
        "use explicit ISO dates/ranges within TRAIN (<= 2026-06-21) or forward (>= 2026-10-20)"
        in msg
    ), msg


def test_the_allowed_dates_in_the_refusal_come_from_the_split() -> None:
    """The TRAIN end and forward start are read from the split passed (not literals)."""
    import dataclasses
    from datetime import date

    split = dataclasses.replace(
        load_crypto_split(), train_end=date(2026, 6, 20), forward_start=date(2026, 10, 21)
    )
    msg = _message("2026-07-04", split=split)
    assert "within TRAIN (<= 2026-06-20) or forward (>= 2026-10-21)" in msg, msg
    assert "2026-06-21" not in msg and "2026-10-20" not in msg


def test_a_long_matched_text_is_truncated_in_the_refusal() -> None:
    blob = '{"start": "2026-06-01", "what": "' + "x" * 300 + '", "end": "2026-11-01"}'
    msg = _message(blob)
    assert f"json_range {blob[: st.MESSAGE_TEXT_MAX]!r}… at offset 0" in msg, msg
    assert blob[: st.MESSAGE_TEXT_MAX + 1] not in msg
    short = _message("2026-07-04")
    assert "iso '2026-07-04' at offset 0" in short and "…" not in short, short


# ── fold 3 (e2 reviewer at 78f8d78c5): more spellings ───────────────────────────────────

FOLD3_EDGES = [
    ("ymd_name", "2026-Jun-21", "2026-Jun-22", "2026-Oct-19", "2026-Oct-20"),
    ("ymd_name_space", "2026 June 21", "2026 June 22", "2026 October 19", "2026 October 20"),
    ("ymd_name_slash", "2026/Jun/21", "2026/Jun/22", "2026/Oct/19", "2026/Oct/20"),
    ("dotted_dmy", "21.06.2026", "22.06.2026", "19.10.2026", "20.10.2026"),
    ("dotted_mdy", "6.21.2026", "6.22.2026", "10.19.2026", "10.20.2026"),
    ("month_range_days", "Jun 1–21, 2026", "Jun 1–22, 2026", "Oct 19–26, 2026",
     "Oct 20–26, 2026"),
    ("month_range_names_days", "Jan 1 – Jun 21 2026", "Jan 1 – Jun 22 2026",
     "Oct 19 to Nov 30 2026", "Oct 20 to Nov 30 2026"),
    ("month_range_months", "Jan–May 2026", "Jan-Jun 2026", "Oct–Dec 2026", "Nov–Dec 2026"),
    ("month_range_dmy", "1–21 June 2026", "1–22 June 2026", "19–31 October 2026",
     "20–31 October 2026"),
    ("month_range_dmy_names", "1 Jan – 21 June 2026", "1 Jan – 22 June 2026",
     "19 Oct to 30 Nov 2026", "20 Oct to 30 Nov 2026"),
]  # fmt: skip


@pytest.mark.parametrize(("form", "before", "first", "last", "after"), FOLD3_EDGES)
def test_each_fold3_form_is_refused_inside_and_passes_outside_at_both_edges(
    form: str, before: str, first: str, last: str, after: str
) -> None:
    for text in (before, after):
        assert not _refused(f"the facts end {text} here"), (form, text)
    for text in (first, last):
        assert _refused(f"the facts end {text} here"), (form, text)


def test_the_e2_fold3_spellings_verbatim_are_refused() -> None:
    for text in ("2026-Jul-04", "2026 July 4", "04.07.2026", "7.4.2026", "June–November 2026",
                 "Jun-Nov 2026", "June to November 2026", "2026-06-01…2026-11-01",
                 "2026-06-01 ~ 2026-11-01", "2026-06-01, 2026-11-01",
                 '{"start": "2026-06-01", "meta": {"x": 1}, "end": "2026-11-01"}'):  # fmt: skip
        assert _refused(text), text


@pytest.mark.parametrize(
    ("text", "refused"),
    [
        # THE DOTTED RULE: D.M.YYYY or M.D.YYYY (1-2 digit fields, a 4-digit 20YY year, not
        # inside a longer dotted run), read both ways like ``us``; anything else is a version
        ("04.07.2026", True),  # 4 July (D/M)
        ("7.4.2026", True),  # July 4 (M/D)
        ("4.7.2026", True),  # either way: 4 July
        ("05.06.2026", False),  # 5 June or May 6: both TRAIN
        ("11.12.2026", False),  # both forward
        ("1.26.4", False),  # a version
        ("2026.1", False),  # a version (calendar-versioned)
        ("7.4.26", False),  # a two-digit year: a version
        ("1.7.4.2026", False),  # a four-part dotted run: a version
        ("7.4.2026.1", False),  # likewise
        ("numpy 1.26.4 and python 3.13.1", False),
    ],
)
def test_the_dotted_date_rule(text: str, refused: bool) -> None:
    assert _refused(f"pinned {text} here") is refused, text


@pytest.mark.parametrize(
    ("text", "refused"),
    [
        ("June–November 2026", True),
        ("Jun-Nov 2026", True),
        ("June to November 2026", True),
        ("June through Oct. 2026", True),
        ("between June and November 2026", True),
        ("May to June 2026", True),  # June holds 06-22..06-30
        ("Oct 1-19, 2026", True),
        ("Jun 1 - Nov 1 2026", True),
        ("June 1 to November 1, 2026", True),
        ("Jan–May 2026", False),
        ("Nov–Dec 2026", False),
        ("Nov–Feb 2026", False),  # Nov 2025..Feb 2026 or Nov 2026..Feb 2027: neither overlaps
        ("June and November 2026", False),  # no "between": a month and a month-year
        ("Jun-Nov 2025", False),
    ],
)
def test_a_month_name_range_sharing_one_year(text: str, refused: bool) -> None:
    assert _refused(f"the {text} rows") is refused, text


@pytest.mark.parametrize(
    ("text", "is_range"),
    [
        ("2026-06-01…2026-11-01", True),
        ("2026-06-01 … 2026-11-01", True),
        ("2026-06-01 ~ 2026-11-01", True),
        ("2026-06-01~2026-11-01", True),
        ("2026-06-01…2026-06-21", False),  # ends the day before
        ("2026-10-20 ~ 2026-12-31", False),  # starts the day after
        # THE COMMA RULE: "X, Y" (optionally quoted, as a JSON array) is a range when it is a
        # TWO-item list: no date expression comma-joined directly before X or after Y
        ("2026-06-01, 2026-11-01", True),
        ("2026-06-01,2026-11-01", True),
        ('["2026-06-01", "2026-11-01"]', True),
        ("May 2026, November 2026", True),
        ("2026-06-21, 2026-10-20", True),  # brackets the window, as "06-21 – 10-20" does
        ("2026-05-01, 2026-06-01, 2026-11-01", False),  # a three-item list: each day alone
        ('["2026-05-01", "2026-06-01", "2026-11-01"]', False),
        ("2026-06-01; 2026-11-01", False),  # a semicolon joins nothing
        ("2026-06-01, then 2026-11-01", False),  # words between: two dates
        ("2024-10-25, 2026-06-21", False),
        ("2026-10-20, 2026-10-26", False),
    ],
)
def test_the_ellipsis_tilde_and_comma_joiners(text: str, is_range: bool) -> None:
    forms = {f.form for f in st.steering_findings(text, *st.holdout_window())}
    assert ("range" in forms) is is_range, (text, forms)
    assert _refused(text) is is_range, text


@pytest.mark.parametrize(
    ("text", "refused"),
    [
        ('{"start": "2026-06-01", "meta": {"x": 1}, "end": "2026-11-01"}', True),
        ('{"meta": {"start": "2026-06-01", "end": "2026-11-01"}}', True),
        ('{"a": [{"b": {"end": "2026-11-01", "c": {}, "start": "2026-06-01"}}], "z": {}}', True),
        ('{"start": "2026-06-01", "x": {"start": "2026-10-20"}, "end": "2026-11-01"}', True),
        ('{\\"start\\": \\"2026-06-01\\", \\"m\\": {\\"x\\": 1}, \\"end\\": \\"2026-11-01\\"}',
         True),
        (json.dumps({"note": json.dumps({"start": "2026-06-01", "m": {"x": 1},
                                         "end": "2026-11-01"})}), True),
        ('{"start": 1780000000, "m": {}, "end": 1795000000}', True),  # epoch values
        # pass: TRAIN / forward spans, and a start and an end in DIFFERENT objects
        ('{"start": "2024-10-25", "meta": {"x": 1}, "end": "2026-06-21"}', False),
        ('{"start": "2026-10-20", "meta": {"x": [1, {}]}, "end": "2026-10-26"}', False),
        ('{"start": "2026-06-01", "x": {"end": "2026-11-01"}}', False),
        ('{"a": {"start": "2026-06-01"}, "b": {"end": "2026-11-01"}}', False),
        ('{"start": "2026-06-01", broken', False),
    ],
)  # fmt: skip
def test_a_json_range_is_paired_at_any_depth(text: str, refused: bool) -> None:
    assert _refused(text) is refused, text


@pytest.mark.parametrize(
    "text",
    [
        # 2026-06-21, 2026-10-20, 2024-10-25..2026-06-21, 2026-10-20..2026-10-26 in each
        # fold-3 spelling
        "2026-Jun-21", "2026 June 21", "2026-Oct-20", "2026 October 20",
        "2024-Oct-25..2026-Jun-21", "2026-Oct-20..2026-Oct-26", "2024 Oct 25 to 2026 Jun 21",
        "21.06.2026", "6.21.2026", "20.10.2026", "10.20.2026",
        "25.10.2024..21.06.2026", "20.10.2026–26.10.2026", "10.25.2024 to 6.21.2026",
        "Jun 1–21, 2026", "Oct 20–26, 2026", "Jan 1–Jun 21, 2026", "Oct 20 to Oct 26 2026",
        "Oct 25 2024 – Jun 21 2026",
        "2024-10-25…2026-06-21", "2026-10-20…2026-10-26", "2024-10-25 ~ 2026-06-21",
        "2026-10-20 ~ 2026-10-26", "2024-10-25, 2026-06-21", "2026-10-20, 2026-10-26",
        '["2024-10-25", "2026-06-21"]', '["2026-10-20", "2026-10-26"]',
        '{"start": "2024-10-25", "m": {"x": 1}, "end": "2026-06-21"}',
        '{"start": "2026-10-20", "m": {"x": 1}, "end": "2026-10-26"}',
        "TRAIN ends 2026-06-21, forward from 2026-10-20",
    ],
)  # fmt: skip
def test_no_fold3_false_positive(text: str) -> None:
    assert not _refused(text), text


@pytest.mark.parametrize(
    ("text", "starts"),
    [
        # a decoded object is ONE finding at its start, its nested objects not again
        ('{"m": {"start": "2026-06-01", "end": "2026-11-01"}}', [0]),
        (json.dumps({"note": json.dumps({"start": "2026-06-01", "end": "2026-11-01"})}), [0]),
        # an object that does not decode (a trailing comma) is still read by its pairs
        ('x {"start": "2026-06-01", "end": "2026-11-01",}', [2]),
    ],
)
def test_a_json_range_is_reported_once_per_object(text: str, starts: list[int]) -> None:
    found = st.steering_findings(text, *st.holdout_window())
    assert [f.start for f in found if f.form == "json_range"] == starts, found


@pytest.mark.parametrize(
    ("text", "refused"),
    [
        # a month-day date written with a dash is a DAY, never the range "Oct 1 - 20"
        ("Oct-20, 2026", False),
        ("Jun-21, 2026", False),
        ("Oct-19, 2026", True),
        # a one-day range, and a wrap whose PREVIOUS-year reading overlaps
        ("Oct 19–19, 2026", True),
        ("Oct 20–20, 2026", False),
        ("Jul–Feb 2027", True),  # Jul 2026..Feb 2027 overlaps (Jul 2027..Feb 2028 does not)
        ("Nov–Feb 2027", False),
        # the comma rule at a three-item list whose FIRST pair would overlap
        ("2026-06-01, 2026-11-01, 2026-12-01", False),
    ],
)
def test_fold3_rule_edges(text: str, refused: bool) -> None:
    assert _refused(f"the {text} rows") is refused, text


def test_a_day_first_range_never_takes_its_first_day_from_an_iso_date() -> None:
    """``2026-06-25 - 30 June 2026``: the ``25`` ends an ISO date, so it is not a day-first
    month range ``25 - 30 June 2026`` (the ISO date, the day and their range are read)."""
    text = "2026-06-25 - 30 June 2026"
    forms = sorted(f.form for f in st.steering_findings(text, *st.holdout_window()))
    assert forms == ["iso", "month_name", "range"], forms


# ── fold 4: the JSON scan is linear ─────────────────────────────────────────────────────


def test_the_json_scan_is_linear_on_unclosed_braces() -> None:
    """Fold 3's fallback rescanned to the end of the text for every ``{`` that did not
    decode (32,000 chars of ``{ a `` took 6.65 s). One forward scan now pairs every brace
    (:func:`_brace_matches`), so the same text is well under half a second."""
    import time

    text = "{ a " * 8000
    t0 = time.perf_counter()
    assert st.steering_findings(text, *st.holdout_window()) == []
    assert time.perf_counter() - t0 < 0.5


@pytest.mark.parametrize("text", [
    "", "{", "}", "{}", "{{}", "{}}", "a{b{c}d}e{", '{"a": "}"}', "}{}{", "{{{}}}{}",
])  # fmt: skip
def test_brace_matches_equals_the_naive_count(text: str) -> None:
    """The one-scan pairing equals fold 3's per-brace depth count, for every ``{``."""
    naive: dict[int, int] = {}
    for p, ch in enumerate(text):
        if ch != "{":
            continue
        depth = 0
        for j in range(p, len(text)):
            depth += {"{": 1, "}": -1}.get(text[j], 0)
            if depth == 0:
                naive[p] = j
                break
    assert st._brace_matches(text) == naive


# ── fold 5 (2): the scan is BOUNDED (tau 2026-10-29: 512 KB of "{ a " took 15.9 s) ──────

CAP = 256 * 1024


def _fill(unit: str, size: int = CAP) -> str:
    """``unit`` repeated to exactly ``size`` UTF-8 bytes (``unit`` is ASCII)."""
    return (unit * (size // len(unit) + 1))[:size]


def test_the_cap_is_256_kib_of_utf8() -> None:
    assert st.STEERING_TEXT_MAX_BYTES == CAP == 262_144
    assert st.CRYPTO_STEERING_TEXT_TOO_LARGE == "CRYPTO_STEERING_TEXT_TOO_LARGE"
    assert issubclass(st.CryptoSteeringTextTooLarge, st.CryptoHoldoutSteering)


def test_a_text_one_byte_over_the_cap_refuses_too_large_before_any_scan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scanned: list[int] = []
    real = st.steering_findings

    real_norm = st.normalise

    def counted(*a: Any) -> list[st.Finding]:
        scanned.append(1)
        return real(*a)

    def norm(text: str) -> str:
        scanned.append(1)
        return real_norm(text)

    monkeypatch.setattr(st, "steering_findings", counted)
    monkeypatch.setattr(st, "normalise", norm)
    text = "x" * (CAP + 1)
    with pytest.raises(st.CryptoSteeringTextTooLarge) as exc:
        st.check_generator_text(text, domain="crypto", where="packets/data_card.json")
    assert exc.value.code == st.CRYPTO_STEERING_TEXT_TOO_LARGE
    msg = str(exc.value)
    assert msg.startswith(st.CRYPTO_STEERING_TEXT_TOO_LARGE), msg
    assert "packets/data_card.json" in msg and f"{CAP + 1} bytes" in msg and str(CAP) in msg
    assert scanned == []


def test_a_text_at_the_cap_is_scanned() -> None:
    """Must-survive control: exactly the cap is read (a clean one passes, a holdout date at
    its very end refuses as the ban)."""
    st.check_generator_text("x" * CAP, domain="crypto", where="t")
    text = "x" * (CAP - 11) + " 2026-07-04"
    assert len(text.encode()) == CAP
    with pytest.raises(st.CryptoHoldoutSteering) as exc:
        st.check_generator_text(text, domain="crypto", where="t")
    assert exc.value.code == st.CRYPTO_HOLDOUT_STEERING


def test_the_cap_counts_utf8_bytes_not_characters() -> None:
    text = "é" * (CAP // 2 + 1)  # under the cap in characters, over it in UTF-8 bytes
    assert len(text) < CAP < len(text.encode())
    with pytest.raises(st.CryptoSteeringTextTooLarge):
        st.check_generator_text(text, domain="crypto", where="t")
    st.check_generator_text("é" * (CAP // 2), domain="crypto", where="t")  # exactly the cap


def test_a_text_that_normalises_past_the_cap_refuses_too_large() -> None:
    """NFKC can expand (U+FDFA is 18 characters): the normalised text is capped too."""
    text = "ﷺ" * (CAP // 3)  # 3 bytes each: under the cap raw
    assert len(text.encode()) <= CAP
    with pytest.raises(st.CryptoSteeringTextTooLarge) as exc:
        st.check_generator_text(text, domain="crypto", where="t")
    assert "normalised" in str(exc.value)


def test_a_non_crypto_text_over_the_cap_is_not_read() -> None:
    st.check_generator_text("x" * (CAP + 1), domain="weather", where="t")


@pytest.mark.parametrize("text", [
    '{"a":' * 40_000,
    '{"a":[' * 40_000,
    '[{"a":' * 40_000,
    "{\\\"a\\\":" * 30_000 + "}" * 30_000,
])  # fmt: skip
def test_a_recursion_error_in_the_scan_refuses_never_crashes(text: str) -> None:
    with pytest.raises(st.CryptoHoldoutSteering) as exc:
        st.check_generator_text(text, domain="crypto", where="t")
    assert exc.value.code == st.CRYPTO_STEERING_TEXT_TOO_DEEP
    assert "t" in str(exc.value) and "nest" in str(exc.value)


def test_a_recursion_error_anywhere_in_the_scan_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    def deep(_text: str) -> list[Any]:
        raise RecursionError("maximum recursion depth exceeded")

    monkeypatch.setattr(st, "_expressions", deep)
    with pytest.raises(st.CryptoHoldoutSteering) as exc:
        st.check_generator_text("x", domain="crypto", where="t")
    assert exc.value.code == st.CRYPTO_STEERING_TEXT_TOO_DEEP


def test_deep_brackets_with_no_object_pass() -> None:
    """Must-survive control: ``[`` * 100000 is no JSON object and names no day."""
    st.check_generator_text("[" * 100_000, domain="crypto", where="t")


#: tau's measured shapes, AT the cap (fold 5 budget: each < 2 s on the Mac at -n 2), and
#: the other worst shapes found while measuring (one object per 9 bytes; escaped quotes;
#: dates and "and"-joins every 15 bytes; a whitespace run after a month name).
TIMED_SHAPES = {
    "{ a": _fill("{ a "),
    "nested": "{" * (CAP // 2) + "}" * (CAP // 2),
    '{"a": ': _fill('{"a": '),
    "flat objects": _fill('{"x": 1} '),
    "escaped": _fill('{\\"a\\": '),
    "escaped nested": '{\\"' * (CAP // 6) + "}" * (CAP // 2),
    "and dates": _fill("2026-05-01 and "),
    "holdout dates": _fill("2026-07-04 "),
    "month space": "June" + " " * (CAP - 9) + " 2026",
    "unclosed strings": _fill('{"'),
    "unclosed array chain": _fill('{"a":[' + "0," * 47),
    "unclosed array chain, wide": _fill('{"a":[' + "0," * 497),
    "one real object": json.dumps(
        {
            "rows": [
                {"id": f"P{i:05d}", "start": "2026-05-01", "end": "2026-06-21", "v": [i, i / 3]}
                for i in range(2600)
            ]
        }
    )[:CAP],
}


#: Each timed shape's verdict (None: read and passed), pinned so a fast refusal cannot
#: stand in for a read.
TIMED_VERDICTS = {
    "{ a": None, "nested": None, '{"a": ': st.CRYPTO_STEERING_TEXT_TOO_DEEP,
    "flat objects": None, "escaped": None, "escaped nested": None, "and dates": None,
    "holdout dates": st.CRYPTO_HOLDOUT_STEERING, "month space": st.CRYPTO_HOLDOUT_STEERING,
    "unclosed strings": None, "unclosed array chain": st.CRYPTO_STEERING_TEXT_TOO_DEEP,
    "unclosed array chain, wide": st.CRYPTO_STEERING_TEXT_TOO_DEEP, "one real object": None,
}  # fmt: skip


@pytest.mark.parametrize("name", sorted(TIMED_SHAPES))
def test_the_scan_at_the_cap_is_fast(name: str) -> None:
    import time

    text = TIMED_SHAPES[name]
    assert len(text.encode()) <= CAP
    verdict: str | None = None
    t0 = time.perf_counter()
    try:
        st.check_generator_text(text, domain="crypto", where="t")
    except st.CryptoHoldoutSteering as exc:
        verdict = exc.code
    elapsed = time.perf_counter() - t0
    print(f"TIMING {name!r}: {elapsed:.3f}s")
    assert elapsed < 2.0, (name, elapsed)
    assert verdict == TIMED_VERDICTS[name], (name, verdict)


# ── fold 5 (2c): the bounded JSON scan decodes exactly what fold 4's did ────────────────


def _reference_json_objects(text: str) -> list[tuple[int, int, Any]]:
    """Fold 4's ``_json_objects``, verbatim in behaviour: raw_decode at each ``{``, else the
    balanced span with its escaped quotes unescaped, through ``json.loads``."""
    import re

    out: list[tuple[int, int, Any]] = []
    close = st._brace_matches(text)
    i = 0
    while (p := text.find("{", i)) != -1:
        try:
            obj, end = json.JSONDecoder().raw_decode(text, p)
        except ValueError:
            obj, end = None, p
            j = close.get(p)
            if j is not None:
                try:
                    obj = json.loads(re.sub(r'\\+"', '"', text[p : j + 1]))
                    end = j + 1
                except ValueError:
                    obj = None
        if not isinstance(obj, dict):
            i = p + 1
            continue
        out.append((p, end, obj))
        i = end
    return out


JSON_SAMPLES = [
    '{"start": "2026-06-01", "end": "2026-11-01"}',
    'pre {"a": {"b": [1, 2, {"c": "}"}]}, "d": null} post {"e": 1}',
    json.dumps({"x": json.dumps({"start": "2026-06-01", "end": "2026-11-01"})}),
    json.dumps(json.dumps({"k": {"start": "a", "end": "b"}, "l": [1, 2.5, -3e4]})),
    '{"start": "2026-06-01", "end": "2026-11-01", "m": {"a": 1},}',
    '{ "a" : 1 }{"b":2} {\n"c"\t: [true, false, null]}',
    '{\\"start\\": \\"2026-06-01\\", \\"end\\": \\"2026-11-01\\"}',
    '{"a": "\\u2013 \\ud83d\\ude00", "b": "x\\"y"}',
    '{"a": 1, "b": NaN, "c": -Infinity, "d": Infinity}',
    '{} {}{ } {{}} {{"a":1}} {"a":{}}',
    '{"a": 123456789012345678901234567890, "b": 1.5e-300}',
    hc._canon({"cards": [{"numbers": [{"value": 1, "cite": "P001"}]}], "s": "{x}"}),
    # the unescaped object closes BEFORE the span's brace-counted "}" (a "{" in a string)
    '{\\"a\\":\\"{\\"}x}',
]


@pytest.mark.parametrize("window", [None, 1, 2, 7])
@pytest.mark.parametrize("text", JSON_SAMPLES)
def test_the_json_scan_equals_fold_4s_on_real_json(
    monkeypatch: pytest.MonkeyPatch, text: str, window: int | None
) -> None:
    """Representative real JSON (canonical, escaped, nested, a JSON string of JSON, a
    trailing comma), at the committed decode window and at tiny ones that force every
    escalation path."""
    if window is not None:
        monkeypatch.setattr(st, "_DECODE_WINDOW", window)
    assert st._json_objects(text) == _reference_json_objects(text)


def test_the_json_scan_equals_fold_4s_on_random_text(monkeypatch: pytest.MonkeyPatch) -> None:
    """A seeded fuzz over JSON's own alphabet (every decode, failure and truncation path)."""
    import random

    rng = random.Random(20261029)
    alphabet = ['{', '}', '"', '\\', ':', ',', 'a', '1', ' ', '[', ']', '\\"', '"a":', 'tru',
                'null', '-', '.', 'e', '\n', 'u', '\\u00', '{"a":1}', '{\\"a\\":1}']  # fmt: skip
    for window in (1, 3, 16, 1024):
        monkeypatch.setattr(st, "_DECODE_WINDOW", window)
        for _ in range(1500):
            text = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 40)))
            assert st._json_objects(text) == _reference_json_objects(text), (window, text)


def _big_card(n: int) -> str:
    return hc._canon(
        {
            "cards": [
                {
                    "id": f"P{i:05d}",
                    "start": "2026-05-01",
                    "end": "2026-06-21",
                    "nested": {"a": [i, {"b": str(i)}]},
                }
                for i in range(n)
            ]
        }
    )


def test_a_cap_sized_real_document_decodes_as_fold_4s_and_passes() -> None:
    text = _big_card(1800)
    assert CAP // 2 < len(text.encode()) <= CAP
    assert st._json_objects(text) == _reference_json_objects(text)
    st.check_generator_text(text, domain="crypto", where="t")


def test_a_truncated_real_document_is_read_not_refused_as_too_deep() -> None:
    """Must-survive control on the decode budget: a real document cut short (its outer
    objects never close, each re-read from its own ``{``) decodes as fold 4's did."""
    text = _big_card(1800)[: CAP - 1000]
    assert st._json_objects(text) == _reference_json_objects(text)
    st.check_generator_text(text, domain="crypto", where="t")


def test_unclosed_nesting_past_the_decode_budget_refuses_too_deep() -> None:
    text = _fill('{"a":[' + "0," * 47)
    with pytest.raises(st.CryptoHoldoutSteering) as exc:
        st.check_generator_text(text, domain="crypto", where="t")
    assert exc.value.code == st.CRYPTO_STEERING_TEXT_TOO_DEEP
    assert st._DECODE_BUDGET_FACTOR == 16 and st._DECODE_SLACK == 64 * 1024


def test_decode_at_equals_raw_decode() -> None:
    """The windowed decoder's verdict is raw_decode's at every ``{`` of the samples."""
    for text in JSON_SAMPLES:
        for p, ch in enumerate(text):
            if ch != "{":
                continue
            try:
                want: Any = json.JSONDecoder().raw_decode(text, p)
            except json.JSONDecodeError:
                want = None
            assert st._decode_at(text, p) == want, (text, p)


def test_the_containment_sweep_equals_the_pairwise_check() -> None:
    """An expression lying inside a LONGER one is read as part of it: the one-pass sweep
    equals fold 4's pairwise check on random spans (ties and identical spans included)."""
    import random

    rng = random.Random(5)
    for _ in range(400):
        exprs = []
        for _ in range(rng.randint(0, 12)):
            a = rng.randint(0, 20)
            exprs.append(st._Expr("f", a, a + rng.randint(1, 6), "t", ()))
        exprs.sort(key=lambda e: (e.start, -(e.end - e.start)))
        want = [
            any(o is not e and o.start <= e.start and e.end <= o.end
                and (o.end - o.start) > (e.end - e.start) for o in exprs)
            for e in exprs
        ]  # fmt: skip
        assert st._inside_longer(exprs) == want, exprs


def test_after_between_equals_the_prefix_regex() -> None:
    import random
    import re

    rx = re.compile(r"(?i)\bbetween\s*$")
    rng = random.Random(9)
    parts = ["between", "Between", "BETWEEN", " ", "\t", "\n", " ", "a", "_", "x between",
             "1", "-", "é", "betwee", "n"]  # fmt: skip
    for _ in range(3000):
        text = "".join(rng.choice(parts) for _ in range(rng.randint(0, 6)))
        for k in range(len(text) + 1):
            assert st._after_between(text, k) == bool(rx.search(text[:k])), (text, k)


# ── fold 5 (3): Unicode dashes and compatibility digits are normalised first ────────────


@pytest.mark.parametrize("text", [
    "2026‐08‐03",  # U+2010 hyphen
    "2026‑08‑03",  # U+2011 non-breaking hyphen
    "2026‒08‒03",  # U+2012 figure dash
    "2026–08–03",  # U+2013 en dash
    "2026—08—03",  # U+2014 em dash
    "2026―08―03",  # U+2015 horizontal bar
    "2026−08−03",  # U+2212 minus sign
    "２０２６-０８-０３",  # fullwidth digits
    "２０２６－０８－０３",  # and fullwidth hyphen
    "KXBTC-２６AUG０３１７",  # a fullwidth-digit ticker
])  # fmt: skip
def test_a_unicode_dash_or_fullwidth_holdout_date_refuses(text: str) -> None:
    assert _refused(text), text


@pytest.mark.parametrize("text", [
    "2026‐06‐21", "2026−10−20", "2026–06–21",
    "２０２６-０６-２１",
    "２０２６-１０-２０",
])  # fmt: skip
def test_their_train_and_forward_counterparts_pass(text: str) -> None:
    """Must-survive controls: the same spellings of 06-21 and 10-20 pass."""
    assert not _refused(text), text


def test_offsets_are_in_the_normalised_text() -> None:
    text = "２０２６-０８-０３ and ﷺ 2026–07–04"
    norm = st.normalise(text)
    found = st.steering_findings(text, *st.holdout_window())
    assert found and all(norm[f.start : f.start + len(f.text)] == f.text for f in found)
    with pytest.raises(st.CryptoHoldoutSteering) as exc:
        st.check_generator_text(text, domain="crypto", where="t")
    assert "normalised" in str(exc.value)


def test_the_space_separated_known_limit_is_documented_and_not_refused() -> None:
    doc = st.__doc__ or ""
    limits = doc[doc.index("KNOWN LIMITS") : doc.index("PRECISION")]
    assert "``2026 08 03``" in limits
    assert not _refused("2026 08 03")


# ── fold 5: each chokepoint carries the variant's own code ───────────────────────────────


def test_the_chokepoints_carry_the_too_large_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    big = "x" * (CAP + 1)
    with pytest.raises(hc.CycleError) as cyc:
        hc.generator_request("crypto", "m", _cards(big), "{}", system=CLEAN)
    assert cyc.value.code == st.CRYPTO_STEERING_TEXT_TOO_LARGE
    monkeypatch.setattr(hp, "PACKET_DOMAINS", (*hp.PACKET_DOMAINS, "crypto"))
    cards = {name: {"schema": name, "notes": []} for name in hp.CARD_FILES}
    cards["anomalies"] = {"schema": "a", "notes": [big]}
    kw: dict[str, Any] = dict(domain="crypto", week="2026-W44", train_end="2026-06-21",
                              as_of="2026-10-29T12:00:00+00:00", sandbox={}, sql_sha256={},
                              build_meta={})  # fmt: skip
    with pytest.raises(hp.PacketRefused) as pkt:
        hp.write_packet(tmp_path / "bad", cards=cards, **kw)
    assert pkt.value.code == st.CRYPTO_STEERING_TEXT_TOO_LARGE
    assert not (tmp_path / "bad").exists()
    spec = {**_fw._crypto_spec(), "mechanism": big}
    (problem,) = hunt.freeze_problems(spec, _fw.CARD, _fw.buy_every_rung, None)
    assert problem.startswith(st.CRYPTO_STEERING_TEXT_TOO_LARGE), problem[:80]
    deep = {**_fw._crypto_spec(), "mechanism": '{"a":' * 30_000}  # escaped: under the cap
    (problem,) = hunt.freeze_problems(deep, _fw.CARD, _fw.buy_every_rung, None)
    assert problem.startswith(st.CRYPTO_STEERING_TEXT_TOO_DEEP), problem[:80]


def test_a_decoded_value_with_an_escaped_unicode_dash_is_normalised() -> None:
    """An ASCII-escaped JSON range (``\\u2010``, as canonical JSON writes a non-ASCII dash)
    decodes to U+2010 dates: the decoded values are normalised too, so it refuses; its
    TRAIN counterpart passes."""
    text = '{"start": "2026\\u201006\\u201001", "end": "2026\\u201011\\u201001"}'
    assert "\u2010" not in text  # the escape is in the text, not the character
    assert [f.form for f in st.steering_findings(text, *st.holdout_window())] == ["json_range"]
    train = '{"start": "2026\\u201005\\u201001", "end": "2026\\u201006\\u201021"}'
    assert st.steering_findings(train, *st.holdout_window()) == []


def test_an_undecodable_object_right_after_a_decoded_one_is_read() -> None:
    """The innermost-object pass skips only objects INSIDE a decoded one: a trailing-comma
    range starting at a decoded object's end is still read."""
    text = '{"a":1}{"start": "2026-06-01", "end": "2026-11-01",}'
    found = st.steering_findings(text, *st.holdout_window())
    assert [(f.form, f.start) for f in found] == [("json_range", 7)]


# ── fold 6: no regex backtracks over a long run ─────────────────────────────────────────

#: A long run of each character class between two TRAIN dates, at the cap. Fold 5's
#: reviewer found whitespace (the comma join) and backslash (the escaped-quote and JSON-pair
#: patterns) runs quadratic: 42-44 s at the cap.
_RUNS = [" ", "\t", "\n", "\\", '"', "'", ",", "-", ".", "0", "a", "{", "}", "[", ":", "/",
         "~", "…", '\\"', ", ", "- ", "{ ", '{"', '"a":', "Jun "]  # fmt: skip


@pytest.mark.parametrize("run", _RUNS)
def test_a_long_run_at_the_cap_is_scanned_fast(run: str) -> None:
    import time

    reps = (st.STEERING_TEXT_MAX_BYTES - 40) // len(run.encode("utf-8"))
    text = "2026-05-01" + run * reps + "2026-05-02"
    assert len(text.encode("utf-8")) <= st.STEERING_TEXT_MAX_BYTES
    t0 = time.perf_counter()
    try:
        st.steering_findings(text, *st.holdout_window())
    except st.CryptoHoldoutSteering:
        pass  # a refusal is a verdict; only the time is pinned here
    assert time.perf_counter() - t0 < 2.0


def test_the_run_safe_patterns_match_what_fold_5s_matched() -> None:
    """Fold 6 rewrote three patterns so none starts inside a run; on random texts over
    their alphabet they match exactly what fold 5's did (fullmatch for the comma join,
    every span and group for the other two)."""
    import random
    import re

    old = {"comma": re.compile(r"\s*(?:\\*[\"'])?\s*,\s*(?:\\*[\"'])?\s*"),
           "pair": re.compile(r'\\*"([A-Za-z_]+)\\*"\s*:\s*\\*"([^"\\]*)\\*"'),
           "esc": re.compile(r'\\+"')}  # fmt: skip
    new = {"comma": st._COMMA_JOIN_RE, "pair": st._JSON_PAIR_RE, "esc": st._ESCAPED_QUOTE_RE}
    rng = random.Random(7)
    for _ in range(20000):
        t = "".join(rng.choice(" \t\n\\\"',:ab_s{}") for _ in range(rng.randint(0, 14)))
        assert (old["comma"].fullmatch(t) is None) == (new["comma"].fullmatch(t) is None), t
        for k in ("pair", "esc"):
            got = [(m.span(), m.groups()) for m in new[k].finditer(t)]
            assert got == [(m.span(), m.groups()) for m in old[k].finditer(t)], (k, t)


def test_a_long_backslash_run_inside_braces_is_scanned_fast() -> None:
    """The innermost-object pass runs the JSON-pair pattern over ``{...}``: a backslash run
    inside braces took 42 s at fold 5."""
    import time

    text = "{" + "\\" * (st.STEERING_TEXT_MAX_BYTES - 2) + "}"
    t0 = time.perf_counter()
    try:
        st.steering_findings(text, *st.holdout_window())
    except st.CryptoHoldoutSteering:
        pass
    assert time.perf_counter() - t0 < 2.0
