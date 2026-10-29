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

import pytest

from sibyl.research import hunt_crypto_steering as st
from sibyl.research import hunt_cycle as hc
from sibyl.research import hunt_packets as hp
from sibyl.research import hunt_spec as hs
from sibyl.research.hunt_crypto_split import load_crypto_split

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
        ("June 2026", False),  # partly TRAIN: not a holdout month
        ("October 2026", False),  # partly forward
        ("2026-06", False),
        ("2026-10", False),
        ("July 2025", False),
    ],
)
def test_a_month_wholly_inside_the_window_is_refused(text: str, refused: bool) -> None:
    assert _refused(text) is refused


@pytest.mark.parametrize(
    "text",
    [
        "July 4",  # no year: TRAIN also has a July 4 (2025-07-04)
        "KXHIGHNY-25JUL04-B80",  # TRAIN-dated token
        "sha256 a20260704b0f1c2d3",  # digits inside a hex run
        "price 107000.26 at 0.0704",
        "n 20260622123",  # 11 digits: not a compact date, not an epoch second
        "version 2026.07.04",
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


#: The ONE known finding in the committed generator prompt: its worked FORMAT example (a
#: weather spec) declares ``inspired_by_data_seen`` 2026-09-07..2026-10-11, inside the crypto
#: holdout. The prompt is shared by every domain and is not edited here (the weather path
#: does not move), so a crypto cycle FAILS CLOSED at the chokepoint until crypto's packet
#: step (step 5) moves those dates or gives crypto its own example. Pinned exactly: a new
#: finding, or this one gone, turns this test red.
KNOWN_PROMPT_FINDINGS = [("iso", "2026-09-07"), ("iso", "2026-10-11")]


def test_the_committed_generator_prompt_has_exactly_the_known_finding() -> None:
    text = hs.load_prompt("generator")
    found = st.steering_findings(text, *st.holdout_window())
    assert [(f.form, f.text) for f in found] == KNOWN_PROMPT_FINDINGS
    (line,) = {text.count("\n", 0, f.start) for f in found}
    assert (
        '"inspired_by_data_seen": [{"start": "2026-09-07", "end": "2026-10-11"'
        in (text.splitlines()[line])
    )


def test_a_crypto_cycle_is_refused_while_the_prompt_carries_the_finding() -> None:
    with pytest.raises(hc.CycleError) as exc:
        hc.generator_request("crypto", "m", _cards(), "{}")
    assert exc.value.code == st.CRYPTO_HOLDOUT_STEERING
    assert "hunt_prompts/generator.md" in str(exc.value)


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
        "generator.md without its format example": hs.load_prompt("generator").replace(
            '"start": "2026-09-07", "end": "2026-10-11"', ""
        ),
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
