"""sibyl.research.hunt_weather: the weather sandbox as the harness's book (PLAN §20 #2)."""

from __future__ import annotations

import importlib.util
import sqlite3
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from sibyl.learning.alpha_event_ledger import kalshi_fee_cents
from sibyl.research import hunt, hunt_weather
from sibyl.research.hunt import SpecRefused

REPO = Path(__file__).resolve().parents[3]
P0 = datetime(2026, 9, 27, 12, 0, tzinfo=UTC)
EV = "KXHIGHCHI-26SEP27"
A, B = f"{EV}-B71.5", f"{EV}-B73.5"
DT = {"anchor": "quote_observed_at", "offset_s": 0, "quote_max_age_s": 120}


def _spec(**over: Any) -> dict[str, Any]:
    spec = {
        "domain": "weather",
        "decision_time": dict(DT),
        "trade_rule": {"size": 1, "fill_mode": "size_unverified"},
    }
    spec.update(over)
    return spec


def _iso(t: datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _q(ticker: str, hours: float, bid: int, ask: int, *, age_s: int = 10, ttc: float = 30.0,
       pid: str | None = None) -> dict[str, Any]:  # fmt: skip
    at = P0 + timedelta(hours=hours)
    return {
        "prediction_id": pid or f"{ticker}@{hours}", "ticker": ticker,
        "event_ticker": ticker.rsplit("-", 1)[0], "series": "KXHIGHCHI",
        "target_date": "2026-09-27", "predicted_at": _iso(at),
        "quote_observed_at": _iso(at - timedelta(seconds=age_s)), "yes_bid": bid,
        "yes_ask": ask, "quote_age_s": age_s, "ttc_h": ttc,
        "cluster_key": ticker.rsplit("-", 1)[0],
    }  # fmt: skip


QUOTES = [_q(A, 0, 40, 42, ttc=30.0), _q(B, 0, 20, 23, age_s=30, ttc=30.01),
          _q(A, 6, 50, 53, ttc=24.0), _q(B, 6, 10, 12, ttc=24.0)]  # fmt: skip
VERDICTS = [
    {"ticker": A, "event_ticker": EV, "series": "KXHIGHCHI", "target_date": "2026-09-27",
     "venue_result": "yes"},
    {"ticker": B, "event_ticker": EV, "series": "KXHIGHCHI", "target_date": "2026-09-27",
     "venue_result": "no"},
    {"ticker": f"{EV}-T80", "event_ticker": EV, "series": "KXHIGHCHI",
     "target_date": "2026-09-27", "venue_result": ""},
]  # fmt: skip


def _buy_yes(rows):
    return [(r.ticker, "YES", 1) for r in rows]


# ── the spec: weather's canonical shape only ────────────────────────────────────


@pytest.mark.parametrize(
    ("over", "needle"),
    [
        ({"decision_time": {"anchor": "quote_observed_at", "fill_at": "yes_ask at "
          "quote_observed_at", "offset": "0s", "quote_max_age_s": 120}}, "not implemented"),
        ({"decision_time": {**DT, "anchor": "predicted_at"}}, "anchor"),
        ({"decision_time": {**DT, "offset_s": 1}}, "offset_s"),
        ({"decision_time": {**DT, "quote_max_age_s": 121}}, "quote_max_age_s"),
        ({"trade_rule": {"size": 1}}, "fill_mode"),
        ({"domain": "nfl"}, "not weather"),
    ],
    ids=["attempt-2", "anchor", "offset", "age", "sized", "nfl"],
)  # fmt: skip
def test_any_other_spec_is_refused(over, needle) -> None:
    with pytest.raises(SpecRefused, match=needle):
        hunt_weather.build_view(_spec(**over), QUOTES, VERDICTS)


# ── the book ───────────────────────────────────────────────────────────────────


def test_one_decision_per_quote_at_its_observation_with_its_own_fields() -> None:
    v = hunt_weather.build_view(_spec(), QUOTES, VERDICTS)
    assert [(d.decision_ts, d.tickers) for d in v.book.decisions] == [
        (P0 - timedelta(seconds=30), (B,)), (P0 - timedelta(seconds=10), (A,)),
        (P0 + timedelta(hours=6, seconds=-10), (A,)), (P0 + timedelta(hours=6, seconds=-10), (B,)),
    ]  # fmt: skip
    d = next(d for d in v.book.decisions if d.tickers == (B,) and d.decision_ts < P0)
    assert d.cluster == EV and d.decision_ts == d.features_as_of == P0 - timedelta(seconds=30)
    assert d.features == {"ttc_h": {B: 30.01}, "series": "KXHIGHCHI", "target_date": "2026-09-27"}
    assert v.census == {"quote_rows": 4, "decisions": 4, "unsettled_verdicts": 1}


def test_snapshots_carry_no_displayed_size_and_outcomes_are_the_venue_verdict() -> None:
    v = hunt_weather.build_view(_spec(), QUOTES, VERDICTS)
    (s0, s1) = v.book.snapshots[A]
    assert (s0.yes_bid, s0.yes_ask, s0.yes_bid_size, s0.yes_ask_size) == (40, 42, 0, 0)
    assert s1.observed_at == P0 + timedelta(hours=6, seconds=-10)
    assert v.outcomes == {A: "YES", B: "NO"}
    assert hunt_weather.build_view(_spec(), QUOTES, None).outcomes == {}


def test_conflicting_records_refuse_and_a_repeated_quote_is_one_decision() -> None:
    clash = {**QUOTES[0], "yes_ask": 43, "prediction_id": "x"}
    with pytest.raises(SpecRefused, match="two different quotes"):
        hunt_weather.build_view(_spec(), [*QUOTES, clash], VERDICTS)
    dup = {**QUOTES[0], "prediction_id": "y"}
    v = hunt_weather.build_view(_spec(), [*QUOTES, dup], VERDICTS)
    assert v.census["duplicate_quote"] == 1 and len(v.book.decisions) == 4
    flip = {**VERDICTS[0], "venue_result": "no"}
    with pytest.raises(SpecRefused, match="two venue results"):
        hunt_weather.build_view(_spec(), QUOTES, [*VERDICTS, flip])
    moved = {**QUOTES[0], "event_ticker": "KXHIGHCHI-26SEP28"}
    with pytest.raises(SpecRefused, match="two events"):
        hunt_weather.build_view(_spec(), [*QUOTES, moved], VERDICTS)


def test_the_cluster_is_the_stamped_cluster_key_not_the_event() -> None:
    # two events in one region-day are ONE cluster: the view counts cluster_key, never
    # event_ticker, and every decision of a ticker carries that ticker's one key
    other = "KXHIGHTMIN-26SEP27-B70.5"
    region = [{**q, "cluster_key": "2026-09-27|central"} for q in QUOTES]
    region.append({**_q(other, 0, 30, 33), "cluster_key": "2026-09-27|central"})
    v = hunt_weather.build_view(_spec(), region, VERDICTS)
    assert {d.cluster for d in v.book.decisions} == {"2026-09-27|central"}
    assert {d.tickers[0] for d in v.book.decisions} == {A, B, other}
    per_event = hunt_weather.build_view(_spec(), [*QUOTES, _q(other, 0, 30, 33)], VERDICTS)
    assert {d.cluster for d in per_event.book.decisions} == {EV, "KXHIGHTMIN-26SEP27"}


@pytest.mark.parametrize("bad", [None, "", 7])
def test_a_quote_without_a_cluster_key_refuses(bad: Any) -> None:
    rows = [*QUOTES[1:], {**QUOTES[0], "cluster_key": bad}]
    with pytest.raises(SpecRefused, match="no cluster_key"):
        hunt_weather.build_view(_spec(), rows, VERDICTS)
    unkeyed = {k: v for k, v in QUOTES[0].items() if k != "cluster_key"}
    with pytest.raises(SpecRefused, match="no cluster_key"):
        hunt_weather.build_view(_spec(), [*QUOTES[1:], unkeyed], VERDICTS)


def test_a_ticker_in_two_clusters_refuses() -> None:
    moved = {**QUOTES[2], "cluster_key": "2026-09-27|central"}
    with pytest.raises(SpecRefused, match="two clusters"):
        hunt_weather.build_view(_spec(), [*QUOTES[:2], moved, QUOTES[3]], VERDICTS)


def test_the_view_does_not_depend_on_row_order() -> None:
    a = hunt_weather.build_view(_spec(), QUOTES, VERDICTS)
    b = hunt_weather.build_view(_spec(), list(reversed(QUOTES)), list(reversed(VERDICTS)))
    assert (a.book.decisions, a.book.snapshots, a.outcomes) == (
        b.book.decisions, b.book.snapshots, b.outcomes)  # fmt: skip


# ── the harness on the view: the trigger quote's ask ──────────────────────────


def _fills(spec: dict[str, Any], quotes=QUOTES):
    v = hunt_weather.build_view(spec, quotes, VERDICTS)
    census: dict[str, int] = {}
    fills = hunt.run_rule(_buy_yes, v.book, quote_max_age_s=hunt.quote_max_age(spec),
                          census=census, declared_size=1,
                          size_unverified=hunt.size_unverified(spec),
                          fill_at_trigger=hunt.fills_at_trigger(spec))  # fmt: skip
    return fills, census


def test_each_quote_fills_at_its_own_ask() -> None:
    fills, census = _fills(_spec())
    assert sorted((f.ticker, f.ask) for f in fills) == [(A, 42), (A, 53), (B, 12), (B, 23)]
    assert census == {"filled_size_unverified": 4}


def test_a_planted_later_quote_changes_no_earlier_decision_or_fill() -> None:
    """Look-ahead on the view: a later quote of A at another price, and B's later quote, add
    their own decisions and change none of the earlier ones."""
    base, _ = _fills(_spec())
    later = [_q(A, 0.001, 90, 97, age_s=0, pid="pa"), _q(B, 0.002, 70, 71, age_s=0, pid="pb")]
    planted, _ = _fills(_spec(), [*QUOTES, *later])
    keep = {(f.decision_id, f.ticker, f.ask) for f in base}
    assert keep <= {(f.decision_id, f.ticker, f.ask) for f in planted}
    assert len(planted) == len(base) + 2


def _sandbox(path: Path, quotes=QUOTES, verdicts=VERDICTS) -> Path:
    con = sqlite3.connect(path)
    con.execute(
        "CREATE TABLE wx_quotes (prediction_id TEXT, ticker TEXT, event_ticker TEXT, series TEXT,"
        " target_date TEXT, predicted_at TEXT, quote_observed_at TEXT, yes_bid INTEGER,"
        " yes_ask INTEGER, quote_age_s INTEGER, ttc_h REAL, cluster_key TEXT) STRICT"
    )
    con.execute(
        "CREATE TABLE wx_verdicts (ticker TEXT, event_ticker TEXT, series TEXT, target_date TEXT,"
        " venue_result TEXT, venue_expiration_value REAL, venue_value_label TEXT, geometry TEXT,"
        " rules_primary TEXT) STRICT"
    )
    cols = hunt_weather.QUOTE_COLUMNS
    con.executemany(f"INSERT INTO wx_quotes ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                    [tuple(q[c] for c in cols) for q in quotes])  # fmt: skip
    vc = hunt_weather.VERDICT_COLUMNS
    con.executemany(f"INSERT INTO wx_verdicts ({', '.join(vc)}) VALUES ({', '.join('?' * len(vc))})",
                    [tuple(v[c] for c in vc) for v in verdicts])  # fmt: skip
    con.commit()
    con.close()
    return path


def test_r_train_from_the_sandbox_is_the_harness_estimate(tmp_path) -> None:
    db = _sandbox(tmp_path / "train.sqlite")
    before = db.read_bytes()
    book, outcomes = hunt_weather.train_book(_spec(), db)
    assert outcomes == {A: "YES", B: "NO"} and len(book.decisions) == 4
    r = hunt_weather.r_train(_spec(), _buy_yes, db)
    # A settles YES (asks 42, 53), B settles NO (asks 23, 12); 1 contract each, fee, 1c buffer
    net = [100 - a - kalshi_fee_cents(a, 1) - 1 for a in (42, 53)] + [
        -a - kalshi_fee_cents(a, 1) - 1 for a in (23, 12)]  # fmt: skip
    assert r == sum(net) / 4 == hunt.train_estimate(_spec(), _buy_yes, book, outcomes)
    assert db.read_bytes() == before  # read-only


def test_the_sandbox_is_opened_read_only(tmp_path) -> None:
    missing = tmp_path / "nope.sqlite"
    with pytest.raises(sqlite3.OperationalError):
        hunt_weather.read_sandbox(missing)
    assert not missing.exists()  # mode=ro never creates a file
    db = _sandbox(tmp_path / "train.sqlite")
    quotes, verdicts = hunt_weather.read_sandbox(db)
    assert len(quotes) == 4 and len(verdicts) == 3


def _cli(name: str, rel: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, REPO / rel)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_the_written_view_is_what_run_spec_loads(tmp_path) -> None:
    v = hunt_weather.build_view(_spec(), QUOTES, VERDICTS)
    paths = hunt_weather.write_view(v, tmp_path / "out", with_outcomes=True)
    run_spec = _cli("hunt_run_spec_wx", "scripts/hunt/run_spec.py")
    book = run_spec.load_book(paths["decisions"], paths["snapshots"])
    assert book.decisions == v.book.decisions and book.snapshots == v.book.snapshots
    assert run_spec.load_outcomes(paths["outcomes"]) == v.outcomes
    blind = hunt_weather.write_view(v, tmp_path / "blind")
    assert "outcomes" not in blind and not (tmp_path / "blind" / "outcomes.jsonl").exists()


def test_the_builder_cli_writes_the_view(tmp_path, capsys) -> None:
    import json

    db = _sandbox(tmp_path / "train.sqlite")
    (tmp_path / "spec.json").write_text(json.dumps(_spec()))
    cli = _cli("hunt_build_weather_view", "scripts/hunt/build_weather_view.py")
    out = tmp_path / "view"
    rc = cli.main(["--spec", str(tmp_path / "spec.json"), "--sandbox", str(db),
                   "--out-dir", str(out), "--with-outcomes"])  # fmt: skip
    assert rc == 0 and (out / "outcomes.jsonl").exists()
    assert json.loads(capsys.readouterr().out)["census"]["decisions"] == 4
    (tmp_path / "bad.json").write_text(json.dumps(_spec(decision_time={"anchor": "x"})))
    rc = cli.main(["--spec", str(tmp_path / "bad.json"), "--sandbox", str(db),
                   "--out-dir", str(tmp_path / "v2")])  # fmt: skip
    assert rc == 2 and "anchor" in json.loads(capsys.readouterr().out)["refused"]
