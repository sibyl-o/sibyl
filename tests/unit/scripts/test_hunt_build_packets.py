"""scripts/hunt/build_packets.py: drive main() with a fake gmk runner (no ssh, no DB).

The fake answers each committed query by its file name with canned psql ``-At``
output (one JSON value per line), the shape the real runner returns.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import random
import re
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from sibyl.research.hunt_packets import PacketIndex
from sibyl.research.hunt_sandbox import TrainSandbox

REPO = Path(__file__).resolve().parents[3]
_spec = importlib.util.spec_from_file_location(
    "hunt_build_packets", REPO / "scripts" / "hunt" / "build_packets.py"
)
assert _spec is not None and _spec.loader is not None
bp = importlib.util.module_from_spec(_spec)
sys.modules["hunt_build_packets"] = bp
_spec.loader.exec_module(bp)

TE = "2026-10-18"
AS_OF = "2026-10-19T17:00Z"


# ---- canned query results ------------------------------------------------------------
def _wx_fact(series: str, side: str, ttc: str, **over: Any) -> dict[str, Any]:
    row = {
        "series": series, "side": side, "band": "01-05", "ttc": ttc, "n_quotes": 40,
        "n_tickers": 20, "n_clusters": 12, "n_two_sided": 40, "sp_p10": 1, "sp_p50": 1,
        "sp_p90": 2, "age_p10": 5, "age_p50": 15, "age_p90": 30, "fee1_p50": 1,
        "fee10_pc_p50": 0.3, "n_settled_quotes": 40, "n_settled_tickers": 20,
        "side_win_rate_q": 0.025, "mean_px_settled": 2.93, "max_cluster_date": "2026-10-18",
    }  # fmt: skip
    row.update(over)
    return row


def _nfl_fact(series: str, side: str, ttc: str, **over: Any) -> dict[str, Any]:
    row = _wx_fact(series, side, ttc)
    for k in ("age_p10", "age_p50", "age_p90"):
        del row[k]
    row.update(sz_p10=1, sz_p50=10, sz_p90=200, lag_p50=700, lag_p99=2500)
    row.update(over)
    return row


def _slc(**over: Any) -> dict[str, Any]:
    row = {
        "series": "KXHIGHMIA", "side": "yes", "geom": "between", "n_tickets": 63,
        "n_contracts": 62, "n_weeks": 12, "first_day": "2026-07-19", "last_day": "2026-09-28",
        "loss_p50": 2550, "loss_sum": 314760, "pp_p50": 0.8018, "recurring": True,
        "max_target_date": "2026-09-28",
    }  # fmt: skip
    row.update(over)
    return row


def _adc() -> dict[str, Any]:
    return {
        "domain": "weather", "model": "weather_validator", "n_tickets": 11, "n_weeks": 4,
        "first_day": "2026-08-16", "last_day": "2026-09-19", "ic_delta_p50": -0.0795,
        "current_ic_p50": 0.1, "baseline_ic_p50": 0.18, "recurring": True,
        "max_day": "2026-09-19",
    }  # fmt: skip


def _canned(domain: str) -> dict[str, list[Any]]:
    data = _canned_base(domain)
    # The ledger's charge rows (audit gap 11): none charged by default.
    data["hunt_charges.sql"] = []
    if domain == "weather":
        # The weather-20 path (--wx-quotes-v4; tests/unit/scripts/test_hunt_wx20.py): the
        # research verdict table is absent by default, and the union export returns the same
        # rows as the legacy export.
        data["wx20_verdict_table.sql"] = [
            {"present": False, "train_end_bound": TE, "as_of_bound": AS_OF}
        ]
        data["wx20_export_verdicts.sql"] = [list(r) for r in data["wx_export_verdicts.sql"]]
    return data


def _canned_base(domain: str) -> dict[str, list[Any]]:
    if domain == "weather":
        return {
            "wx_facts.sql": [
                _wx_fact("*ALL", "YES", "*ALL"),
                _wx_fact("*ALL", "NO", "*ALL", n_clusters=5),
                _wx_fact("KXHIGHNY", "YES", "b:0-6h"),
            ],
            "wx_terms.sql": [
                {
                    "series": "KXHIGHNY",
                    "n": 40,
                    "td_first": "2026-08-15",
                    "td_last": "2026-10-18",
                    "ex_ticker": "KXHIGHNY-26AUG15-B70.5",
                    "geom": "between",
                    "src": "TWC",
                    "station_code": "CLINYC",
                    "template": "If the highest temperature at Central Park (CLINYC) is between #-#°",
                    "example_text": "If the highest temperature at Central Park (CLINYC) is between 70-71°",
                }  # fmt: skip
            ],
            "wx_coverage.sql": [
                {
                    "series": "*ALL",
                    "rows_train": 10,
                    "train_quarantined": 0,
                    "train_no_touch": 0,
                    "train_not_two_sided": 0,
                    "train_quote_n": 12,
                    "train_quote_late": 1,
                    "train_quote_stale": 3,
                    "train_tickers": 2,
                    "train_tickers_settled": 2,
                    "train_clusters": 2,
                    "train_clusters_settled": 2,
                    "td_min": "2026-09-07",
                    "max_cluster_date": "2026-10-18",
                }
            ],  # fmt: skip
            "wx_inputs.sql": [
                {
                    "wx_cohort_rows": 10,
                    "wx_cohort_md5": "ab",
                    "vd_weather_rows": 3,
                    "vd_weather_max_fetched_at": "2026-10-19T12:00:00.000000",
                    "max_cluster_date": "2026-10-18",
                }
            ],  # fmt: skip
            "anomalies_slc.sql": [_slc(), _slc(series="KXHIGHCHI", recurring=False)],
            "anomalies_adc.sql": [_adc()],
            "hunt_windows.sql": [],
            "wx_export_quotes.sql": [
                [
                    "p1",
                    "KXHIGHNY-26OCT18-B70.5",
                    "KXHIGHNY-26OCT18",
                    "KXHIGHNY",
                    "2026-10-18",
                    "2026-10-18T15:00:00.000000Z",
                    "2026-10-18T14:59:50.000000Z",
                    3,
                    4,
                    10,
                    9.0,
                ],
                [
                    "p2",
                    "KXHIGHNY-26OCT17-B70.5",
                    "KXHIGHNY-26OCT17",
                    "KXHIGHNY",
                    "2026-10-17",
                    "2026-10-17T15:00:00.000000Z",
                    "2026-10-17T14:59:40.000000Z",
                    95,
                    97,
                    20,
                    9,
                ],
            ],  # fmt: skip
            "wx_export_verdicts.sql": [
                [
                    "KXHIGHNY-26OCT18-B70.5",
                    "KXHIGHNY-26OCT18",
                    "KXHIGHNY",
                    "2026-10-18",
                    "no",
                    68,
                    None,
                    "between",
                    "If ... between 70-71°",
                ],
                [
                    "KXHIGHNY-26OCT17-B70.5",
                    "KXHIGHNY-26OCT17",
                    "KXHIGHNY",
                    "2026-10-17",
                    "yes",
                    70,
                    None,
                    "between",
                    "If ... between 70-71°",
                ],
            ],  # fmt: skip
        }
    return {
        "nfl_facts.sql": [_nfl_fact("*ALL", "YES", "*ALL"), _nfl_fact("KXNFLREC", "NO", "c:1-6h")],
        "nfl_coverage.sql": [
            {
                "series": "*ALL",
                "tickers_train": 5,
                "settled_yn": 4,
                "scalar": 1,
                "no_result_row": 0,
                "max_cluster_date": "2026-10-13",
            }
        ],  # fmt: skip
        "nfl_inputs.sql": [
            {"nfl_results_rows": 5, "nfl_results_md5": "cd", "max_cluster_date": "2026-10-12"}
        ],
        "nfl_terms.sql": [],  # no venue text read: the card stays UNVERIFIED
        "hunt_windows.sql": [],
        "anomalies_slc.sql": [],
        "anomalies_adc.sql": [],
        "nfl_export_games.sql": [
            [
                "2026-OCT12-BUFNE",
                "2026_06_BUF_NE",
                6,
                "BUF",
                "NE",
                "2026-10-12T17:00:00Z",
                "2026-10-12",
            ],
        ],  # fmt: skip
        "nfl_export_snapshots.sql": [
            [
                "KXNFLREC-26OCT12BUFNE-X-5",
                "KXNFLREC",
                "rec",
                "X",
                "2026-OCT12-BUFNE",
                4.5,
                "2026-10-12T16:00:05.000000Z",
                "2026-10-12T16:00:00Z",
                59,
                40,
                45,
                10,
                12,
                44,
                100,
                50,
            ],
            [
                "KXNFLREC-26OCT12BUFNE-X-6",
                "KXNFLREC",
                "rec",
                "X",
                "2026-OCT12-BUFNE",
                5,
                "2026-10-12T16:00:05.000000Z",
                "2026-10-12T16:00:00Z",
                59,
                30,
                35,
                10,
                12,
                33,
                100,
                50,
            ],
        ],  # fmt: skip
        "nfl_export_results.sql": [
            [
                "KXNFLREC-26OCT12BUFNE-X-5",
                "KXNFLREC-26OCT12BUFNE",
                "yes",
                None,
                "2026-10-13T03:00:00Z",
                "2026-10-12",
            ],
        ],  # fmt: skip
    }


class FakeRunner:
    """Answers each query from canned rows; records every call."""

    def __init__(self, data: dict[str, list[Any]], *, shuffle_seed: int | None = None) -> None:
        self.data = data
        self.calls: list[dict[str, Any]] = []
        self.rng = random.Random(shuffle_seed) if shuffle_seed is not None else None

    def __call__(self, *, name: str, sql: str, variables: Mapping[str, str], timeout_s: int) -> str:
        self.calls.append({"name": name, "sql": sql, "variables": dict(variables),
                           "timeout_s": timeout_s})  # fmt: skip
        rows = list(self.data[name])
        if self.rng is not None:
            self.rng.shuffle(rows)
        return "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)


def _argv(out: Path, domain: str = "weather", **over: str | None) -> list[str]:
    args: dict[str, str | None] = {
        "--domain": domain, "--week": "2026-W43", "--train-end": TE, "--as-of": AS_OF,
        "--out": str(out), "--ledger": "gmk",
    }  # fmt: skip
    if domain == "weather":
        args["--cluster-partition"] = "nws"
    args.update(over)
    argv: list[str] = []
    for k, v in args.items():
        if v is not None:
            argv += [k, v]
    return argv


# ---- happy path ----------------------------------------------------------------------
@pytest.mark.parametrize("domain", ["weather", "nfl"])
def test_build_writes_a_loadable_packet_and_sandbox(
    tmp_path: Path, domain: str, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = FakeRunner(_canned(domain))
    assert bp.main(_argv(tmp_path, domain), runner=fake) == 0
    summary = json.loads(capsys.readouterr().out)
    d = tmp_path / "2026-W43" / domain
    assert summary["dir"] == str(d)
    idx = PacketIndex.load(d)
    assert idx.domains == frozenset({domain})
    if domain == "weather":
        assert idx.has("P001") and idx.has("P003") and idx.has("T001") and not idx.has("P004")
        assert idx.terms_unverified == {"weather": False}
        assert idx.anomaly_ids == frozenset({"A001", "A002"})
        assert idx.sandbox_tables == frozenset({"wx_quotes", "wx_verdicts"})
        assert summary["sandbox_rows"] == {"wx_quotes": 2, "wx_verdicts": 2}
    else:
        assert idx.has("P002") and not idx.has("T001")
        assert idx.terms_unverified == {"nfl": True}
        assert idx.sandbox_tables == frozenset({"nfl_games", "nfl_snapshots", "nfl_results"})
    with TrainSandbox.open(idx.sandbox_paths[domain]) as sb:
        table = sorted(idx.sandbox_tables)[0]
        _, rows = sb.run(f"SELECT count(*) FROM {table}")
        assert rows[0][0] >= 1
    graveyard = json.loads((d / "graveyard.json").read_text(encoding="utf-8"))
    assert {r["outcome"] for r in graveyard["rows"]} == {"NON_PASS"}
    assert len(graveyard["rows"]) == 2  # two seed rows per domain


def test_every_query_is_bound_by_variables_and_wrapped_read_only(tmp_path: Path) -> None:
    fake = FakeRunner(_canned("nfl"))
    assert bp.main(_argv(tmp_path, "nfl"), runner=fake) == 0
    assert {c["name"] for c in fake.calls} == set(_canned("nfl"))
    for c in fake.calls:
        assert c["variables"] == {"train_end": TE, "as_of": "2026-10-19T17:00:00Z",
                                  "domain": "nfl", "window_h": "24", "rollup_h": "24",
                                  "max_quote_age_s": "120"}  # fmt: skip
        assert c["timeout_s"] == 300
        assert TE not in c["sql"] and "2026-10-19" not in c["sql"]
        script = bp.read_only_script(c["sql"], c["timeout_s"])
        assert script.startswith("BEGIN READ ONLY;\nSET LOCAL statement_timeout = '300s';\n")
        assert script.endswith(";\nROLLBACK;\n")


def test_weather_queries_get_the_120s_timeout(tmp_path: Path) -> None:
    fake = FakeRunner(_canned("weather"))
    assert bp.main(_argv(tmp_path), runner=fake) == 0
    assert {c["timeout_s"] for c in fake.calls} == {120}


def test_two_builds_from_shuffled_server_output_are_byte_identical(tmp_path: Path) -> None:
    for i, seed in enumerate((1, 2)):
        fake = FakeRunner(_canned("weather"), shuffle_seed=seed)
        assert bp.main(_argv(tmp_path / f"b{i}"), runner=fake) == 0
    a, b = (tmp_path / f"b{i}" / "2026-W43" / "weather" for i in (0, 1))
    for name in ("data_card.json", "terms_card.json", "anomalies.json", "graveyard.json",
                 "packet.json", "train.sqlite"):  # fmt: skip
        assert (a / name).read_bytes() == (b / name).read_bytes(), name
    assert (a / "build_meta.json").read_bytes() != b""


NFL_TERMS_FIXTURE = REPO / "tests" / "fixtures" / "nfl_terms" / "terms_20261021T231831Z.ndjson"


def test_nfl_packet_from_real_terms_rows_lifts_the_terms_gate(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The captured nfl_terms.sql rows (games 2026-10-22/25) under a window that puts them
    in TRAIN: the card quotes them and PacketIndex reports the domain verified."""
    data = _canned("nfl")
    data["nfl_terms.sql"] = [
        json.loads(ln) for ln in NFL_TERMS_FIXTURE.read_text(encoding="utf-8").splitlines() if ln
    ]
    argv = _argv(tmp_path, "nfl", **{"--train-end": "2026-10-25", "--as-of": "2026-10-26T00:00Z"})
    assert bp.main(argv, runner=FakeRunner(data)) == 0
    summary = json.loads(capsys.readouterr().out)
    idx = PacketIndex.load(tmp_path / "2026-W43" / "nfl")
    assert idx.terms_unverified == {"nfl": False}
    assert idx.has("T001", domain="nfl") and summary["terms"] > 0
    card = json.loads((tmp_path / "2026-W43" / "nfl" / "terms_card.json").read_text("utf-8"))
    assert card["status"] == "rules_primary"


def test_nfl_terms_after_train_end_refuse_the_packet(tmp_path: Path) -> None:
    data = _canned("nfl")
    data["nfl_terms.sql"] = [
        json.loads(ln) for ln in NFL_TERMS_FIXTURE.read_text(encoding="utf-8").splitlines() if ln
    ]
    # as_of after the capture (2026-10-21 23:07Z), so the rows are visible; train_end
    # 2026-10-18 is before their games (2026-10-22/25): the Python TRAIN backstop refuses.
    fake = FakeRunner(data)
    argv = _argv(tmp_path, "nfl", **{"--as-of": "2026-10-22T00:00Z"})
    assert bp.main(argv, runner=fake) == 2
    assert not (tmp_path / "2026-W43" / "nfl").exists()


# ---- refusals: nothing written ---------------------------------------------------------
@pytest.mark.parametrize(
    "over",
    [
        {"--train-end": None},
        {"--as-of": None},
        {"--as-of": "2026-10-18T23:00Z"},
        {"--train-end": "2026-10-32"},
        {"--week": "../escape"},
        {"--cluster-partition": None},
    ],
)
def test_refusals_exit_2_without_calling_gmk_or_writing(
    tmp_path: Path, over: dict[str, str | None]
) -> None:
    fake = FakeRunner(_canned("weather"))
    assert bp.main(_argv(tmp_path, **over), runner=fake) == 2
    assert fake.calls == []
    assert list(tmp_path.iterdir()) == []


def _refused_with(tmp_path: Path, domain: str, data: dict[str, list[Any]]) -> None:
    fake = FakeRunner(data)
    assert bp.main(_argv(tmp_path, domain), runner=fake) == 2
    assert not (tmp_path / "2026-W43" / domain).exists()
    leftovers = (
        [p for p in (tmp_path / "2026-W43").rglob("*")] if (tmp_path / "2026-W43").exists() else []
    )
    assert leftovers == []


def test_a_fact_row_after_train_end_refuses(tmp_path: Path) -> None:
    data = _canned("weather")
    data["wx_facts.sql"].append(_wx_fact("KXHIGHCHI", "YES", "*ALL", max_cluster_date="2026-10-19"))
    _refused_with(tmp_path, "weather", data)


def test_an_exported_quote_after_train_end_refuses(tmp_path: Path) -> None:
    data = _canned("weather")
    row = list(data["wx_export_quotes.sql"][0])
    row[4] = "2026-10-19"
    data["wx_export_quotes.sql"].append(row)
    _refused_with(tmp_path, "weather", data)


def test_an_exported_quote_observed_after_its_decision_refuses(tmp_path: Path) -> None:
    data = _canned("weather")
    row = list(data["wx_export_quotes.sql"][0])
    row[6] = "2026-10-18T15:00:01.000000Z"
    data["wx_export_quotes.sql"] = [row]
    _refused_with(tmp_path, "weather", data)


def test_a_verdict_after_train_end_refuses(tmp_path: Path) -> None:
    data = _canned("weather")
    row = list(data["wx_export_verdicts.sql"][0])
    row[3] = "2026-10-19"
    data["wx_export_verdicts.sql"].append(row)
    _refused_with(tmp_path, "weather", data)


def test_an_nfl_snapshot_at_or_after_kickoff_refuses(tmp_path: Path) -> None:
    data = _canned("nfl")
    row = list(data["nfl_export_snapshots.sql"][0])
    row[8] = -1
    data["nfl_export_snapshots.sql"].append(row)
    _refused_with(tmp_path, "nfl", data)


def test_an_nfl_snapshot_of_a_non_train_game_refuses(tmp_path: Path) -> None:
    data = _canned("nfl")
    row = list(data["nfl_export_snapshots.sql"][0])
    row[4] = "2026-OCT19-KCLV"
    data["nfl_export_snapshots.sql"].append(row)
    _refused_with(tmp_path, "nfl", data)


def test_an_nfl_game_or_result_after_train_end_refuses(tmp_path: Path) -> None:
    data = _canned("nfl")
    data["nfl_export_games.sql"].append(
        ["2026-OCT19-KCLV", "g2", 7, "KC", "LV", "2026-10-20T00:15:00Z", "2026-10-19"]
    )
    _refused_with(tmp_path, "nfl", data)
    data = _canned("nfl")
    data["nfl_export_results.sql"].append(
        ["t2", "e2", "no", None, "2026-10-20T03:00:00Z", "2026-10-19"]
    )
    _refused_with(tmp_path, "nfl", data)


def test_an_anomaly_or_coverage_row_after_train_end_refuses(tmp_path: Path) -> None:
    data = _canned("weather")
    data["anomalies_slc.sql"].append(_slc(series="KXHIGHLAX", max_target_date="2026-10-19"))
    _refused_with(tmp_path, "weather", data)
    data = _canned("weather")
    data["wx_coverage.sql"][0]["max_cluster_date"] = "2026-10-19"
    _refused_with(tmp_path, "weather", data)


def test_a_wrongly_typed_export_value_refuses(tmp_path: Path) -> None:
    data = _canned("weather")
    row = list(data["wx_export_quotes.sql"][0])
    row[7] = "3"
    data["wx_export_quotes.sql"] = [row]
    _refused_with(tmp_path, "weather", data)


#: KXHIGHLAX-26OCT22's real venue value (finalized 2026-10-27): a bracket label, not a number.
_LABEL = json.loads(
    (REPO / "tests/unit/research/weather_v4/fixtures/kxhighlax_26oct22_label.json").read_text(
        "utf-8"
    )
)["venue_determination_rows"][0]["venue_expiration_value"]
_VALUE_AT = [c for c, _ in bp.EXPORTS["weather"][1].columns].index("venue_expiration_value")


def test_the_real_label_reaches_the_sandbox_as_null_plus_the_label_never_70(
    tmp_path: Path,
) -> None:
    """The export emits a non-number as NULL + ``venue_value_label`` (the SQL's split runs on
    real Postgres: tests/integration/scripts/test_wx20_verdicts_pg.py); SQLite would read the
    label itself as 70, the floor, with no error."""
    assert _LABEL == "70° to 71°"
    data = _canned("weather")
    row = list(data["wx_export_verdicts.sql"][0])
    row[_VALUE_AT : _VALUE_AT + 2] = [None, _LABEL]
    data["wx_export_verdicts.sql"] = [row, *data["wx_export_verdicts.sql"][1:]]
    assert bp.main(_argv(tmp_path, "weather"), runner=FakeRunner(data)) == 0
    idx = PacketIndex.load(tmp_path / "2026-W43" / "weather")
    with TrainSandbox.open(idx.sandbox_paths["weather"]) as sb:
        _, rows = sb.run(
            "SELECT venue_expiration_value, venue_expiration_value + 0, "
            "CAST(venue_expiration_value AS REAL), venue_value_label FROM wx_verdicts "
            "ORDER BY ticker"
        )
        _, coerced = sb.run(f"SELECT '{_LABEL}' + 0")
    assert [tuple(r) for r in rows] == [(70.0, 70.0, 70.0, None), (None, None, None, _LABEL)]
    assert [tuple(r) for r in coerced] == [(70,)]  # what the old TEXT column let a reader do


@pytest.mark.parametrize("value", [_LABEL, "68"])
def test_a_text_value_in_the_numeric_column_refuses(tmp_path: Path, value: str) -> None:
    data = _canned("weather")
    row = list(data["wx_export_verdicts.sql"][0])
    row[_VALUE_AT] = value
    data["wx_export_verdicts.sql"] = [row]
    _refused_with(tmp_path, "weather", data)


def test_an_existing_packet_dir_refuses(tmp_path: Path) -> None:
    (tmp_path / "2026-W43" / "weather").mkdir(parents=True)
    fake = FakeRunner(_canned("weather"))
    assert bp.main(_argv(tmp_path), runner=fake) == 2
    assert fake.calls == []


def test_non_json_psql_output_is_an_error_and_writes_nothing(tmp_path: Path) -> None:
    class Bad(FakeRunner):
        def __call__(self, **kw: Any) -> str:  # type: ignore[override]
            return "BEGIN\n" if kw["name"] == "wx_terms.sql" else super().__call__(**kw)

    assert bp.main(_argv(tmp_path), runner=Bad(_canned("weather"))) == 1
    assert not (tmp_path / "2026-W43" / "weather").exists()


# ---- the transport -------------------------------------------------------------------
def test_ssh_runner_pipes_sql_on_stdin_with_bound_variables() -> None:
    seen: dict[str, Any] = {}

    def fake_run(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        seen["argv"], seen["kw"] = argv, kw
        return subprocess.CompletedProcess(argv, 0, stdout='{"a":1}\n', stderr="")

    run = bp.psql_runner(["ssh", "-o", "BatchMode=yes", "gmk"], run=fake_run)
    out = run(name="q", sql="SELECT 1", variables={"train_end": TE, "as_of": "2026-10-19T17:00:00Z"},
              timeout_s=120)  # fmt: skip
    assert out == '{"a":1}\n'
    argv = seen["argv"]
    assert argv[:4] == ["ssh", "-o", "BatchMode=yes", "gmk"] and len(argv) == 5
    remote = argv[4]
    assert remote.startswith("docker exec -i sibyl-db-1 psql -U sibyl -d sibyl -X -q -A -t")
    assert "-v ON_ERROR_STOP=1" in remote
    assert "-v as_of=2026-10-19T17:00:00Z -v train_end=2026-10-18" in remote
    assert "SELECT" not in remote
    assert seen["kw"]["input"] == bp.read_only_script("SELECT 1", 120)
    assert seen["kw"]["timeout"] == 120 + bp.TRANSPORT_SLACK_S


@pytest.mark.parametrize(
    "variables",
    [{"train_end": "2026-10-18; rm -rf /"}, {"train_end": "x'y"}, {"Bad-Name": "1"},
     {"as_of": "2026-10-19 17:00"}],
)  # fmt: skip
def test_runner_refuses_unsafe_variables(variables: dict[str, str]) -> None:
    def never(*a: Any, **k: Any) -> subprocess.CompletedProcess[str]:
        raise AssertionError("must not run")

    run = bp.psql_runner(["ssh", "gmk"], run=never)
    with pytest.raises(bp.hp.PacketRefused):
        run(name="q", sql="SELECT 1", variables=variables, timeout_s=1)


def test_runner_nonzero_exit_is_a_build_error() -> None:
    def failing(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 3, stdout="", stderr="ERROR: boom")

    run = bp.psql_runner([], run=failing)
    with pytest.raises(bp.BuildError, match="boom"):
        run(name="q", sql="SELECT 1", variables={}, timeout_s=1)


# ---- the committed SQL ------------------------------------------------------------------
SQL_FILES = sorted(p.name for p in (REPO / "scripts" / "hunt" / "sql").glob("*.sql"))


#: committed queries no packet runs: the look reader's (tests/unit/scripts/test_hunt_look_reader*)
LOOK_ONLY_SQL = {"crypto_export_verdicts.sql"}


def test_every_query_the_builder_runs_is_committed() -> None:
    used = set(_canned("weather")) | set(_canned("nfl"))
    assert used == set(SQL_FILES) - LOOK_ONLY_SQL
    assert LOOK_ONLY_SQL <= set(SQL_FILES) and not used & LOOK_ONLY_SQL


@pytest.mark.parametrize("name", SQL_FILES)
def test_committed_sql_is_one_select_bound_to_train_end_and_as_of(name: str) -> None:
    body = bp.load_sql(name)
    assert ":'train_end'" in body
    # the ledger reads are deliberately NOT pinned to as_of (a later record still binds)
    if name not in ("hunt_windows.sql", "hunt_charges.sql"):
        assert ":'as_of'" in body
    assert not re.search(r"\b(now|current_date|current_timestamp)\b", body, re.I)
    if "nfl_prop_market_results" in body:
        # The upsert rewrites fetched_at on every re-sweep: results filter on settled_at.
        assert "fetched_at" not in body and "settled_at < p.as_of" in body


def test_load_sql_refuses_a_second_statement_and_a_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bp, "SQL_DIR", tmp_path)
    (tmp_path / "a.sql").write_text("SELECT 1; DELETE FROM x", encoding="utf-8")
    (tmp_path / "b.sql").write_text("WITH x AS (SELECT 1) UPDATE y SET a=1", encoding="utf-8")
    (tmp_path / "c.sql").write_text("-- comment\nINSERT INTO x VALUES (1)", encoding="utf-8")
    (tmp_path / "d.sql").write_text("SELECT 1; SELECT 2", encoding="utf-8")
    (tmp_path / "e.sql").write_text("-- x\nSELECT 1;\n", encoding="utf-8")
    for n in ("a.sql", "b.sql", "c.sql", "d.sql"):
        with pytest.raises(bp.BuildError):
            bp.load_sql(n)
    assert bp.load_sql("e.sql") == "SELECT 1"


# ---- PR3 review fixes ------------------------------------------------------------------
# 1: HOLDOUT LEAK. nfl_inputs.sql / wx_inputs.sql read post-train_end rows (review
# mk_inputs_leak.py). Every query now emits its cluster date and the builder scans every
# emitted card row, data_card.inputs included.
@pytest.mark.parametrize("domain", ["weather", "nfl"])
def test_an_inputs_row_whose_cluster_date_is_after_train_end_refuses(
    tmp_path: Path, domain: str
) -> None:
    data = _canned(domain)
    name = "wx_inputs.sql" if domain == "weather" else "nfl_inputs.sql"
    data[name][0]["max_cluster_date"] = "2026-10-19"
    _refused_with(tmp_path, domain, data)


@pytest.mark.parametrize("domain", ["weather", "nfl"])
def test_an_inputs_row_without_a_cluster_date_refuses(tmp_path: Path, domain: str) -> None:
    data = _canned(domain)
    name = "wx_inputs.sql" if domain == "weather" else "nfl_inputs.sql"
    del data[name][0]["max_cluster_date"]
    _refused_with(tmp_path, domain, data)


def test_every_committed_query_declares_the_column_that_carries_its_cluster_date() -> None:
    assert set(bp.CLUSTER_DATE_COLUMN) == set(SQL_FILES)
    for name, col in bp.CLUSTER_DATE_COLUMN.items():
        body = bp.load_sql(name)
        if col is not None:
            assert re.search(rf"\bAS {col}\b", body), (name, col)


@pytest.mark.parametrize("name", ["nfl_inputs.sql", "wx_inputs.sql"])
def test_the_inputs_queries_restrict_to_train_clusters(name: str) -> None:
    body = bp.load_sql(name)
    assert "<= p.train_end" in body
    if name == "nfl_inputs.sql":
        # NFL cluster = game: results join the tickers of TRAIN games (ET kickoff date).
        assert "America/New_York" in body and "JOIN" in body
    else:
        # Both CTEs (ledger cohort and venue_determination) carry the target-date predicate.
        assert body.count("<= p.train_end") >= 2


# F1 (tau): max quote age 120 s for the weather data card and the sandbox export
def _quote(observed: str) -> list[Any]:
    return ["p9", "KXHIGHNY-26OCT16-B70.5", "KXHIGHNY-26OCT16", "KXHIGHNY", "2026-10-16",
            "2026-10-16T15:00:00.000000Z", observed, 3, 4, 0, 9.0]  # fmt: skip


@pytest.mark.parametrize(
    ("observed", "ok"),
    [
        ("2026-10-16T12:00:00.000000Z", False),  # 3 h old substitute
        ("2026-10-16T14:57:59.000000Z", False),  # 121 s
        ("2026-10-16T14:58:00.000000Z", True),  # 120 s
    ],
)
def test_an_exported_quote_older_than_120_s_refuses(
    tmp_path: Path, observed: str, ok: bool
) -> None:
    data = _canned("weather")
    data["wx_export_quotes.sql"].append(_quote(observed))
    if ok:
        assert bp.main(_argv(tmp_path), runner=FakeRunner(data)) == 0
    else:
        _refused_with(tmp_path, "weather", data)


def test_quote_age_is_bound_into_the_weather_sql_and_declared_on_the_card(tmp_path: Path) -> None:
    for name in ("wx_facts.sql", "wx_export_quotes.sql", "wx_coverage.sql"):
        assert ":'max_quote_age_s'" in bp.load_sql(name), name
    fake = FakeRunner(_canned("weather"))
    assert bp.main(_argv(tmp_path), runner=fake) == 0
    assert {c["variables"]["max_quote_age_s"] for c in fake.calls} == {"120"}
    card = json.loads(
        (tmp_path / "2026-W43" / "weather" / "data_card.json").read_text(encoding="utf-8")
    )
    assert card["max_quote_age_s"] == 120
    assert card["quote_exclusions"] == {"late": "1 of 12", "stale": "3 of 12"}


# 7a: train_end must be before every opened holdout window (ledger read, fail closed)
def _window(start: Any, end: Any = "2026-11-30") -> dict[str, Any]:
    return {"window_id": "wx-w1", "stage": "validate_charge", "start": start, "end": end}


@pytest.mark.parametrize("start", ["2026-10-18", "2026-10-01", None, "soon"])
def test_train_end_on_or_after_an_open_window_start_refuses(tmp_path: Path, start: Any) -> None:
    data = _canned("weather")
    data["hunt_windows.sql"] = [_window("2026-12-01"), _window(start)]
    fake = FakeRunner(data)
    assert bp.main(_argv(tmp_path), runner=fake) == 2
    assert [c["name"] for c in fake.calls] == ["hunt_windows.sql"]  # checked FIRST
    assert not (tmp_path / "2026-W43").exists()


def test_a_window_starting_after_train_end_builds(tmp_path: Path) -> None:
    data = _canned("nfl")
    data["hunt_windows.sql"] = [_window("2026-10-19")]
    assert bp.main(_argv(tmp_path, "nfl"), runner=FakeRunner(data)) == 0


def test_an_unreadable_window_ledger_writes_nothing(tmp_path: Path) -> None:
    class Down(FakeRunner):
        def __call__(self, **kw: Any) -> str:  # type: ignore[override]
            if kw["name"] == "hunt_windows.sql":
                raise bp.BuildError("hunt_windows.sql: psql exited 2: relation does not exist")
            return super().__call__(**kw)

    fake = Down(_canned("weather"))
    assert bp.main(_argv(tmp_path), runner=fake) == 1
    assert fake.calls == []
    assert not (tmp_path / "2026-W43").exists()


def test_the_window_query_reads_hunt_charge_rows_of_the_domain() -> None:
    from sibyl.research import hunt_spec as hs

    body = bp.load_sql("hunt_windows.sql")
    assert "FROM research_verdicts" in body and f"'{hs.HUNT_SUBJECT_KIND}'" in body
    assert "'validate_charge'" in body and ":'domain'" in body
    assert "bar" in body and "'window'" in body


def test_the_window_query_reads_opened_windows_not_only_charged_ones() -> None:
    """Audit #11: an operator-opened window (``hunt.open_window``) forbids TRAIN before any
    charge exists, so the ledger read takes the window_open record and its
    ``reason_detail.holdout`` range. The real SQL is driven on PG in
    tests/integration/research/test_hunt_windows_sql_pg.py."""
    from sibyl.research import hunt

    body = bp.load_sql("hunt_windows.sql")
    assert f"'{hunt.STAGE_WINDOW}'" in body and f"'{hunt.STAGE_CHARGE}'" in body
    assert "reason_detail->'holdout'->>'start'" in body
    assert "reason_detail->'holdout'->>'end'" in body
    assert "no window-open stage" not in (bp.SQL_DIR / "hunt_windows.sql").read_text()


def test_an_opened_uncharged_window_refuses_train_end(tmp_path: Path) -> None:
    data = _canned("weather")
    data["hunt_windows.sql"] = [
        {"window_id": "wx-w2", "stage": "window_open", "start": "2026-10-10", "end": "2026-10-30"}
    ]
    fake = FakeRunner(data)
    assert bp.main(_argv(tmp_path), runner=fake) == 2
    assert [c["name"] for c in fake.calls] == ["hunt_windows.sql"]
    assert not (tmp_path / "2026-W43").exists()


# 7c: the ledger's charges bury their generator fingerprints (audit gap 11). The full loop
# (the real _claim writer -> this read -> V2) is tests/unit/research/test_hunt_ledger_graveyard.py.
FP_A, FP_B = "a" * 64, "b" * 64


def _charge(vid: int, fp: Any, stage: str = "validate_charge") -> dict[str, Any]:
    return {"verdict_id": vid, "stage": stage, "generator_fingerprint": fp}


def test_the_charge_query_selects_exactly_the_two_charge_stages_of_the_hunt_kind() -> None:
    """The committed SQL's WHERE, clause by clause: the hunt subject kind (verdicts' one
    constant; .sql files are outside the one-literal tripwire, which scans .py only), the
    packet's domain, and exactly hunt.CHARGE_STAGES (never freeze, freeze_refused or
    forward_charge_refused: they spend no alpha)."""
    from sibyl.research import hunt
    from sibyl.research.verdicts import HUNT_SUBJECT_KIND

    code = re.sub(r"\s+", " ", bp.load_sql("hunt_charges.sql"))
    assert "FROM research_verdicts, p" in code
    (where,) = re.findall(r"WHERE (.*?) ORDER BY", code)
    clauses = sorted(c.strip() for c in re.split(r"\bAND\b", where))
    assert clauses == sorted(
        [
            f"subject_kind = '{HUNT_SUBJECT_KIND}'",
            "domain = p.dom",
            "stage IN ('forward_charge', 'validate_charge')",
        ]
    )
    assert {"forward_charge", "validate_charge"} == set(hunt.CHARGE_STAGES)
    key = f"reason_detail->>'{hunt.GENERATOR_FINGERPRINT}' AS generator_fingerprint"
    assert key in code
    assert ":'domain'" in code and ":'as_of'" not in code  # a charge after the cut binds


def test_charged_fingerprints_reach_the_graveyard_card_sorted_and_once(tmp_path: Path) -> None:
    data = _canned("weather")
    data["hunt_charges.sql"] = [
        _charge(9, FP_B), _charge(3, FP_A, "forward_charge"), _charge(4, FP_B)
    ]  # fmt: skip
    fake = FakeRunner(data)
    assert bp.main(_argv(tmp_path), runner=fake) == 0
    names = [c["name"] for c in fake.calls]
    assert names[:2] == ["hunt_windows.sql", "hunt_charges.sql"]  # before any data
    card = json.loads((tmp_path / "2026-W43" / "weather" / "graveyard.json").read_text())
    assert card["charged_fingerprints"] == [FP_A, FP_B]
    packet = json.loads((tmp_path / "2026-W43" / "weather" / "packet.json").read_text())
    assert packet["sql_sha256"]["hunt_charges.sql"] == bp.sql_sha256("hunt_charges.sql")


@pytest.mark.parametrize(
    "bad",
    [None, "", "A" * 64, "a" * 63, "a" * 65, "a" * 64 + "\n", "\n" + "a" * 64, 7],
    ids=["null", "empty", "upper", "short", "long", "trailing-newline", "leading-newline", "int"],
)
def test_a_charge_row_without_a_generator_fingerprint_refuses(
    tmp_path: Path, bad: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fail closed: a pre-PR charge row cannot say which idea it spent alpha on; the build
    refuses, naming every such row, and writes nothing. Never skipped."""
    data = _canned("weather")
    data["hunt_charges.sql"] = [_charge(5, FP_A), _charge(11, bad), _charge(12, bad)]
    capsys.readouterr()
    assert bp.main(_argv(tmp_path), runner=FakeRunner(data)) == 2
    err = capsys.readouterr().err
    assert "LEDGER_CHARGE_UNKEYED" in err and "[11, 12]" in err
    assert not (tmp_path / "2026-W43").exists()


def test_a_charge_row_of_another_stage_is_an_error(tmp_path: Path) -> None:
    data = _canned("weather")
    data["hunt_charges.sql"] = [_charge(5, FP_A, "freeze_refused")]
    assert bp.main(_argv(tmp_path), runner=FakeRunner(data)) == 1
    assert not (tmp_path / "2026-W43").exists()


def test_an_unreadable_charge_ledger_writes_nothing(tmp_path: Path) -> None:
    class Down(FakeRunner):
        def __call__(self, **kw: Any) -> str:  # type: ignore[override]
            if kw["name"] == "hunt_charges.sql":
                raise bp.BuildError("hunt_charges.sql: psql exited 2: connection refused")
            return super().__call__(**kw)

    assert bp.main(_argv(tmp_path), runner=Down(_canned("weather"))) == 1
    assert not (tmp_path / "2026-W43").exists()


# 7b: the NFL export window is a declared card field
@pytest.mark.parametrize("hours", [None, "48"])
def test_nfl_export_window_is_declared_on_the_data_card(tmp_path: Path, hours: str | None) -> None:
    argv = _argv(tmp_path, "nfl") + (["--nfl-window-hours", hours] if hours else [])
    assert bp.main(argv, runner=FakeRunner(_canned("nfl"))) == 0
    card = json.loads(
        (tmp_path / "2026-W43" / "nfl" / "data_card.json").read_text(encoding="utf-8")
    )
    assert card["export_window_h"] == int(hours or 24)


# audit #9: an NFL fact in a ttc bucket neither the sandbox export (the last
# export_window_h hours before kickoff) nor the harness (T-2h decision, filled before
# kickoff) can see is dropped from the data card, and each dropped bucket is counted.
_NFL_BUCKET_SIZES = {
    "a:<0h": 3, "b:0-1h": 1, "c:1-6h": 2, "d:6-24h": 1, "e:24-72h": 2, "f:>=72h": 4,
}  # fmt: skip


def _nfl_card_from_buckets(tmp_path: Path, *extra: str) -> tuple[dict[str, Any], int]:
    data = _canned("nfl")
    rows = [_nfl_fact("*ALL", "YES", "*ALL")]
    for ttc, k in _NFL_BUCKET_SIZES.items():
        rows += [_nfl_fact(f"KXNFLS{i}", "YES", ttc) for i in range(k)]
    data["nfl_facts.sql"] = rows
    assert bp.main(_argv(tmp_path, "nfl") + list(extra), runner=FakeRunner(data)) == 0
    path = tmp_path / "2026-W43" / "nfl" / "data_card.json"
    return json.loads(path.read_text(encoding="utf-8")), len(rows)


def test_nfl_facts_outside_the_covered_hours_are_dropped_and_counted(tmp_path: Path) -> None:
    card, n = _nfl_card_from_buckets(tmp_path)
    ttcs = [f["values"]["ttc"] for f in card["facts"]]
    assert not set(ttcs) & {"a:<0h", "e:24-72h", "f:>=72h"}
    assert card["fact_exclusions"] == {
        "a:<0h": f"3 of {n}", "e:24-72h": f"2 of {n}", "f:>=72h": f"4 of {n}",
    }  # fmt: skip
    assert any("fact_exclusions" in note for note in card["notes"])


def test_nfl_facts_inside_the_covered_hours_are_kept_and_numbered_densely(
    tmp_path: Path,
) -> None:
    card, _ = _nfl_card_from_buckets(tmp_path)
    ttcs = sorted(f["values"]["ttc"] for f in card["facts"])
    assert ttcs == ["*ALL", "b:0-1h", "c:1-6h", "c:1-6h", "d:6-24h"]
    assert [f["id"] for f in card["facts"]] == ["P001", "P002", "P003", "P004", "P005"]


# 12 h cuts d:6-24h; 5 h ends one hour short of c:1-6h's end (a bucket must fit WHOLLY)
@pytest.mark.parametrize(("hours", "bucket"), [("12", "d:6-24h"), ("5", "c:1-6h")])
def test_a_bucket_the_export_window_cuts_through_is_dropped(
    tmp_path: Path, hours: str, bucket: str
) -> None:
    card, n = _nfl_card_from_buckets(tmp_path, "--nfl-window-hours", hours)
    assert bucket not in {f["values"]["ttc"] for f in card["facts"]}
    assert card["fact_exclusions"][bucket] == f"{_NFL_BUCKET_SIZES[bucket]} of {n}"


# the roll-up stops where the kept buckets stop: nfl_facts.sql gets the hour bound bound
@pytest.mark.parametrize(("hours", "rollup"), [("12", "6"), ("5", "1"), ("48", "24")])
def test_nfl_rollup_hours_are_bound_from_the_export_window(
    tmp_path: Path, hours: str, rollup: str
) -> None:
    fake = FakeRunner(_canned("nfl"))
    assert bp.main(_argv(tmp_path, "nfl") + ["--nfl-window-hours", hours], runner=fake) == 0
    facts = [c for c in fake.calls if c["name"] == "nfl_facts.sql"]
    assert [c["variables"]["rollup_h"] for c in facts] == [rollup]


# 4: the manifest hashes a logical dump of the sandbox, not its file bytes
def test_packet_manifest_hashes_the_sandbox_dump_not_the_file(tmp_path: Path) -> None:
    assert bp.main(_argv(tmp_path), runner=FakeRunner(_canned("weather"))) == 0
    d = tmp_path / "2026-W43" / "weather"
    pk = json.loads((d / "packet.json").read_text(encoding="utf-8"))
    assert pk["sandbox"]["dump_sha256"] == TrainSandbox.dump_sha256(d / "train.sqlite")
    assert "file_sha256" not in pk["sandbox"]
    body = {k: v for k, v in pk.items() if k not in ("content_sha256", "sandbox_file_sha256")}
    assert pk["content_sha256"] == bp.hp.content_sha256(body)


# ---- fold 2 T1: the holdout guard, driven through to what the models are shown --------
def _what_the_models_see(out: Path, domain: str) -> list[str]:
    """Run a DRY cycle on every packet the build wrote and return the generator prompt.

    The red-team context embeds ``data_card`` and ``terms_card`` only, both of which are in
    the generator prompt (pinned by test_hunt_cycle's
    test_cycle_requests_carry_the_committed_prompts_and_packets_only), so the prompt is the
    superset of packet text that any model sees."""
    from sibyl.research import hunt_cycle as hc

    seen: list[str] = []
    for i, d in enumerate(sorted(out.glob(f"*/{domain}"))):
        llm = hc.FakeHuntLLM(generate="no specs this week", adjudicate=lambda r: "")
        hc.run_cycle(d, out / "runs" / f"c{i}", llm=llm, redteam=hc.FakeRedTeam({}),
                     generator_model="g", adjudicator_model="a")  # fmt: skip
        seen += [r.prompt for r in llm.calls]
    return seen


def _leaky(domain: str, cluster_date: str) -> dict[str, list[Any]]:
    data = _canned(domain)
    name = "wx_inputs.sql" if domain == "weather" else "nfl_inputs.sql"
    data[name][0]["max_cluster_date"] = cluster_date
    # the sentinel rides an allowlisted column (fold r1 A5 refuses an extra column)
    md5 = "wx_cohort_md5" if domain == "weather" else "nfl_results_md5"
    data[name][0][md5] = "HOLDOUT-ROW-7f3a"
    return data


@pytest.mark.parametrize("domain", ["weather", "nfl"])
def test_a_post_train_end_row_never_reaches_a_model(tmp_path: Path, domain: str) -> None:
    rc = bp.main(_argv(tmp_path, domain), runner=FakeRunner(_leaky(domain, "2026-10-19")))
    prompts = _what_the_models_see(tmp_path, domain)
    assert not [p for p in prompts if "HOLDOUT-ROW-7f3a" in p]
    assert rc == 2 and prompts == []


@pytest.mark.parametrize("domain", ["weather", "nfl"])
def test_a_train_end_day_row_reaches_the_generator(tmp_path: Path, domain: str) -> None:
    # the other side of the boundary: train_end itself is TRAIN
    assert bp.main(_argv(tmp_path, domain), runner=FakeRunner(_leaky(domain, TE))) == 0
    prompts = _what_the_models_see(tmp_path, domain)
    assert len(prompts) == 1 and "HOLDOUT-ROW-7f3a" in prompts[0]


@pytest.mark.parametrize("domain", ["weather", "nfl"])
def test_every_sandbox_column_reaches_the_generator_prompt(tmp_path: Path, domain: str) -> None:
    # cycle 1b attempt 2: every kill query named `v.result`; the column is venue_result.
    # The generator saw table names only; now every [name, type] pair of the packet's
    # sandbox.tables is rendered, in packet order, from the packet actually run.
    assert bp.main(_argv(tmp_path, domain), runner=FakeRunner(_canned(domain))) == 0
    (d,) = sorted(tmp_path.glob(f"*/{domain}"))
    tables = json.loads((d / "packet.json").read_text(encoding="utf-8"))["sandbox"]["tables"]
    (prompt,) = _what_the_models_see(tmp_path, domain)
    schema = prompt.split("SANDBOX SCHEMA", 1)[1].split("\n\n", 1)[0]
    expected = {
        "weather": {"wx_quotes", "wx_verdicts"},
        "nfl": {"nfl_games", "nfl_snapshots", "nfl_results"},
    }[domain]
    assert set(tables) == expected
    for table, meta in tables.items():
        missing = [n for n, _ in meta["columns"] if re.search(rf"\b{n}\b", schema) is None]
        assert missing == [], (table, missing)
        line = f"- {table}(" + ", ".join(f"{n} {t}" for n, t in meta["columns"]) + ")"
        assert line in schema.splitlines(), (table, schema)
    if domain == "weather":
        assert re.search(r"\bvenue_result TEXT\b", schema)


#: The nfl_snapshots columns a peer audit found missing from the prompts (10-22).
NFL_SNAPSHOT_COLUMNS = {
    "player_key", "game_key", "mins_to_kickoff", "yes_bid", "yes_ask", "yes_bid_size",
    "yes_ask_size", "last_price", "volume", "open_interest",
}  # fmt: skip


@pytest.mark.parametrize("domain", ["weather", "nfl"])
def test_every_sandbox_column_reaches_the_red_team_context(tmp_path: Path, domain: str) -> None:
    # redteam.md asks for a confirming SELECT over the sandbox: a guessed column is a
    # SQL_ERROR, no data row, and the ruling downgrades to INCONCLUSIVE.
    from sibyl.research import hunt_cycle as hc

    assert bp.main(_argv(tmp_path, domain), runner=FakeRunner(_canned(domain))) == 0
    (d,) = sorted(tmp_path.glob(f"*/{domain}"))
    cards = {
        n: (d / f"{n}.json").read_text(encoding="utf-8")
        for n in ("packet", "data_card", "terms_card")
    }
    tables = json.loads(cards["packet"])["sandbox"]["tables"]
    ctx = json.loads(hc._redteam_context([], cards))
    schema = ctx["sandbox_schema"]
    assert len(schema) == len(tables)
    for line, (table, meta) in zip(schema, tables.items(), strict=True):
        assert line.startswith(f"- {table}("), (line, table)
        got = [c.strip().split(" ") for c in line[len(table) + 3 : -1].split(",")]
        assert got == [list(c) for c in meta["columns"]], table
    if domain == "nfl":
        (snap,) = [ln for ln in schema if ln.startswith("- nfl_snapshots(")]
        missing = [c for c in NFL_SNAPSHOT_COLUMNS if re.search(rf"\b{c}\b", snap) is None]
        assert missing == []


# ---- panel round 1 fold (A2, A5, A11) -------------------------------------------------
@pytest.mark.parametrize("domain", ["weather", "nfl"])
@pytest.mark.parametrize("kind", ["inputs", "coverage"])
def test_r1_a5_an_extra_inputs_or_coverage_column_refuses(
    tmp_path: Path, domain: str, kind: str
) -> None:
    data = _canned(domain)
    prefix = "wx" if domain == "weather" else "nfl"
    data[f"{prefix}_{kind}.sql"][0]["holdout_win_rate"] = 0.93
    _refused_with(tmp_path, domain, data)


@pytest.mark.parametrize("domain", ["weather", "nfl"])
def test_r1_a5_the_allowlists_are_the_columns_the_committed_sql_emits(domain: str) -> None:
    from sibyl.research import hunt_packets as hp

    prefix = "wx" if domain == "weather" else "nfl"
    for kind, cols in (("inputs", hp.INPUTS_COLUMNS), ("coverage", hp.COVERAGE_COLUMNS)):
        name = f"{prefix}_{kind}.sql"
        assert set(_canned(domain)[name][0]) == set(cols[domain]), name
        body = bp.load_sql(name)
        for col in cols[domain]:
            assert re.search(rf"\bAS {col}\b", body), (name, col)


def _cte(body: str, name: str) -> str:
    m = re.search(rf"(?m)^{name} AS \((.*?)(?=^[a-z_]+ AS \(|^SELECT )", body, re.S)
    assert m, (name, body[:200])
    return m.group(1)


@pytest.mark.parametrize(
    ("file", "cte"),
    [("wx_facts.sql", "v"), ("wx_coverage.sql", "v"), ("anomalies_slc.sql", "v"),
     ("nfl_facts.sql", "r"), ("nfl_coverage.sql", "r")],
)  # fmt: skip
def test_r1_a5_every_venue_and_result_cte_carries_a_train_predicate(file: str, cte: str) -> None:
    body = _cte(bp.load_sql(file), cte)
    if cte == "v":
        assert "split_part(requested_ticker,'-',2)" in body and "<= p.train_end" in body
    else:  # a result counts only for a ticker of a TRAIN game (the nfl_inputs rule)
        assert re.search(r"ticker IN \(SELECT ticker FROM [a-z_]+\)", body), body


def test_r1_a11_load_sql_refuses_a_psql_meta_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bp, "SQL_DIR", tmp_path)
    (tmp_path / "m.sql").write_text("SELECT 1\n  \\! touch /tmp/x\n", encoding="utf-8")
    (tmp_path / "n.sql").write_text("\\set x 1\nSELECT 1\n", encoding="utf-8")
    for n in ("m.sql", "n.sql"):
        with pytest.raises(bp.BuildError, match="meta-command"):
            bp.load_sql(n)


def test_r1_a11_coverage_rows_reach_the_card_sorted_whatever_the_server_order(
    tmp_path: Path,
) -> None:
    data = _canned("weather")
    row = data["wx_coverage.sql"][0]
    data["wx_coverage.sql"] = [{**row, "series": "KXHIGHNY"}, row, {**row, "series": "KXHIGHCHI"}]
    assert bp.main(_argv(tmp_path), runner=FakeRunner(data)) == 0
    card = json.loads((tmp_path / "2026-W43" / "weather" / "data_card.json").read_text())
    assert [r["series"] for r in card["coverage"]] == ["*ALL", "KXHIGHCHI", "KXHIGHNY"]


def test_r1_a2_every_exported_table_fits_the_sandbox_column_cap() -> None:
    from sibyl.research.hunt_sandbox import MAX_RESULT_COLUMNS

    for specs in bp.EXPORTS.values():
        for spec in specs:
            assert len(spec.columns) <= MAX_RESULT_COLUMNS, spec.table


# ---- the cluster key (tau 2026-10-23: one stamp, three partitions) --------------------
def _cluster_rows(out: Path) -> list[tuple[str, str]]:
    idx = PacketIndex.load(out / "2026-W43" / "weather")
    with TrainSandbox.open(idx.sandbox_paths["weather"]) as sb:
        _, rows = sb.run("SELECT prediction_id, cluster_key FROM wx_quotes ORDER BY 1")
    return [tuple(r) for r in rows]


@pytest.mark.parametrize(
    ("partition", "keys"),
    [
        ("nws", [("p1", "2026-10-18|eastern"), ("p2", "2026-10-17|eastern")]),
        ("census", [("p1", "2026-10-18|middle_atlantic"), ("p2", "2026-10-17|middle_atlantic")]),
        ("event", [("p1", "KXHIGHNY-26OCT18"), ("p2", "KXHIGHNY-26OCT17")]),
    ],
)
def test_every_quote_carries_the_partition_cluster_key_and_the_card_names_the_map(
    tmp_path: Path, partition: str, keys: list[tuple[str, str]]
) -> None:
    argv = _argv(tmp_path, **{"--cluster-partition": partition})
    assert bp.main(argv, runner=FakeRunner(_canned("weather"))) == 0
    assert _cluster_rows(tmp_path) == keys
    d = tmp_path / "2026-W43" / "weather"
    card = json.loads((d / "data_card.json").read_text(encoding="utf-8"))["cluster_partition"]
    sources = json.loads((d / "packet.json").read_text(encoding="utf-8"))["sql_sha256"]
    maps = {k: v for k, v in sources.items() if k.startswith("cluster_map:")}
    assert card["name"] == partition and card["column"] == "cluster_key"
    if partition == "event":
        assert "sha256" not in card and maps == {}
    else:
        path = bp.hk.MAP_DIR / bp.hk.MAP_FILES[partition]
        sha = hashlib.sha256(path.read_bytes()).hexdigest()
        assert card["sha256"] == sha and maps == {f"cluster_map:{path.name}": sha}
        assert card["groups"]["KXHIGHNY"] == keys[0][1].split("|")[1]


def test_a_series_the_map_does_not_name_refuses_and_writes_nothing(tmp_path: Path) -> None:
    data = _canned("weather")
    data["wx_export_quotes.sql"][0][3] = "KXHIGHNOWHERE"
    assert bp.main(_argv(tmp_path), runner=FakeRunner(data)) == 2
    assert not (tmp_path / "2026-W43" / "weather").exists()
    # the same row under the event partition needs no map: it builds
    argv = _argv(tmp_path / "e", **{"--cluster-partition": "event"})
    assert bp.main(argv, runner=FakeRunner(data)) == 0


def test_the_partition_flag_is_weather_only(tmp_path: Path) -> None:
    fake = FakeRunner(_canned("nfl"))
    assert bp.main(_argv(tmp_path, "nfl", **{"--cluster-partition": "nws"}), runner=fake) == 2
    assert fake.calls == [] and list(tmp_path.iterdir()) == []


# ---- the cluster rate (tau 2026-10-23: the calendar budget, horizon-free) -------------
def _rate(out: Path) -> dict[str, Any]:
    d = out / "2026-W43" / "weather"
    card = json.loads((d / "data_card.json").read_text(encoding="utf-8"))
    assert "calendar_budget" not in card  # retired with the deadline
    return card["cluster_rate"]


@pytest.mark.parametrize("partition", ["nws", "census", "event"])
def test_the_cluster_rate_is_the_packets_own_clusters_per_day(
    tmp_path: Path, partition: str
) -> None:
    from datetime import datetime

    argv = _argv(tmp_path, **{"--cluster-partition": partition})
    assert bp.main(argv, runner=FakeRunner(_canned("weather"))) == 0
    got = _rate(tmp_path)
    idx = PacketIndex.load(tmp_path / "2026-W43" / "weather")
    with TrainSandbox.open(idx.sandbox_paths["weather"]) as sb:
        _, rows = sb.run("SELECT cluster_key, quote_observed_at FROM wx_quotes")
    clusters = len({r[0] for r in rows})
    span = bp.hc._span_days(datetime.fromisoformat(r[1].replace("Z", "+00:00")) for r in rows)
    assert span is not None and clusters == len({k for _, k in _cluster_rows(tmp_path)})
    assert {k: v for k, v in got.items() if k != "note"} == {
        "partition": partition, "clusters": clusters, "train_days": span,
        "clusters_per_day": round(clusters / span, 4),
    }  # fmt: skip
    assert "UPPER BOUND" in got["note"]


def test_the_cluster_rate_has_no_deadline_whatever_the_time_box(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import date

    assert bp.main(_argv(tmp_path / "a"), runner=FakeRunner(_canned("weather"))) == 0
    monkeypatch.setattr(bp.hc, "TIMEBOX_DECISION_DATE", date(2027, 2, 11))
    assert bp.main(_argv(tmp_path / "b"), runner=FakeRunner(_canned("weather"))) == 0
    assert _rate(tmp_path / "a") == _rate(tmp_path / "b")


def test_an_nfl_card_has_no_cluster_rate(tmp_path: Path) -> None:
    assert bp.main(_argv(tmp_path, "nfl"), runner=FakeRunner(_canned("nfl"))) == 0
    card = json.loads((tmp_path / "2026-W43" / "nfl" / "data_card.json").read_text())
    assert "cluster_rate" not in card and "calendar_budget" not in card


# ---- ledger / data routing (the dev ledger beside gmk's data) ---------------------------
# The ledger reads (hunt_windows, hunt_charges) go to the --ledger target; every other
# committed query is DATA and goes to --data-ssh-host when it is given. A dev charge then
# reaches charged_fingerprints while the facts and exports are gmk's, not a stale copy's.

LEDGER_FILES = ["hunt_windows.sql", "hunt_charges.sql"]
GMK = {"host": "gmk", "container": "sibyl-db-1", "database": "sibyl"}


def _targets(monkeypatch: pytest.MonkeyPatch, data: dict[str, list[Any]]) -> dict[Any, FakeRunner]:
    """A recording fake per target, keyed as the builder makes them: ``("psql", container,
    database)`` for a runner with no ssh (the Mac dev copy, or gmk itself) and ``("ssh",
    host)``. A target made twice fails; ``made`` is in the order the runners were made."""
    made: dict[Any, FakeRunner] = {}

    def psql(prefix: Any, **kw: Any) -> FakeRunner:
        assert list(prefix) == []
        key = ("psql", kw.get("container", "sibyl-db-1"), kw.get("database", "sibyl"))
        assert key not in made
        made[key] = FakeRunner(data)
        return made[key]

    def ssh(host: str) -> FakeRunner:
        assert ("ssh", host) not in made
        made[("ssh", host)] = FakeRunner(data)
        return made[("ssh", host)]

    monkeypatch.setattr(bp, "psql_runner", psql)
    monkeypatch.setattr(bp, "ssh_runner", ssh)
    return made


def _card(out: Path, domain: str = "weather") -> dict[str, Any]:
    return json.loads((out / "2026-W43" / domain / "data_card.json").read_text())


def _names(fake: FakeRunner) -> list[str]:
    return [c["name"] for c in fake.calls]


def test_the_ledger_and_data_lists_partition_every_query() -> None:
    assert bp.LEDGER_SQL_NAMES == frozenset({"hunt_windows.sql", "hunt_charges.sql", "look_ledger"})
    assert not bp.LEDGER_SQL_NAMES & bp.DATA_SQL_NAMES
    assert bp.LEDGER_SQL_NAMES | bp.DATA_SQL_NAMES == {*SQL_FILES, "look_ledger"}


@pytest.mark.parametrize("name", SQL_FILES)
def test_a_query_reads_the_hunt_ledger_exactly_when_it_is_on_the_ledger_list(name: str) -> None:
    # the tripwire for a new ledger read: committed without a ledger route, it would run on
    # the data host
    assert ("research_verdicts" in bp.load_sql(name)) == (name in bp.LEDGER_SQL_NAMES)


def test_the_router_refuses_a_name_on_neither_list() -> None:
    ledger, data = FakeRunner({"x.sql": []}), FakeRunner({"x.sql": []})
    with pytest.raises(bp.UnroutedQuery, match="x.sql"):
        bp.RoutedRunner(ledger, data)(name="x.sql", sql=bp.json_objects_sql("SELECT 1"),
                                      variables={}, timeout_s=1)  # fmt: skip
    assert ledger.calls == [] and data.calls == []


@pytest.mark.parametrize("name", ["look_ledger", "wx20_verdict_table.sql", "wx_export_quotes.sql"])
def test_the_router_refuses_a_bare_query_before_either_target(name: str) -> None:
    """psql -A -t prints a bare SELECT '|'-separated, which no reader parses: the dev
    canary's 10-25 dry run died on the wx20 table probe's ``t|2029-01-22|…``. The router
    sends only a query in a json projection, to either target."""
    ledger, data = FakeRunner({name: []}), FakeRunner({name: []})
    router = bp.RoutedRunner(ledger, data)
    for bare in (
        "SELECT 1",
        " SELECT row_to_json(z)::text FROM (\nSELECT 1\n) z",
        "WITH a AS (SELECT 1) SELECT * FROM a",
    ):
        with pytest.raises(bp.BareQuery, match=f"BARE_QUERY {name}"):
            router(name=name, sql=bare, variables={}, timeout_s=1)
    assert ledger.calls == [] and data.calls == []
    for wrapped in (
        bp.json_objects_sql("SELECT 1"),
        "SELECT json_build_array(z.a)::text FROM (\nSELECT 1 AS a\n) z",
    ):
        router(name=name, sql=wrapped, variables={}, timeout_s=1)
    assert len(ledger.calls) + len(data.calls) == 2


def test_check_query_is_the_routers_two_checks_without_a_send() -> None:
    wrapped = bp.json_objects_sql("SELECT 1")
    assert bp.check_query("look_ledger", wrapped) == "ledger"
    assert (
        bp.check_query(
            "wx_export_quotes.sql", "SELECT json_build_array(z.a)::text FROM (\nSELECT 1 AS a\n) z"
        )
        == "data"
    )
    with pytest.raises(bp.BareQuery, match="BARE_QUERY look_ledger"):
        bp.check_query("look_ledger", "SELECT 1")
    with pytest.raises(bp.UnroutedQuery, match="UNROUTED x.sql"):
        bp.check_query("x.sql", wrapped)
    with pytest.raises(bp.BareQuery):  # bare is checked first, whatever the name
        bp.check_query("x.sql", "SELECT 1")


def test_every_query_the_builder_sends_is_in_a_json_projection() -> None:
    sent: list[str] = []

    def runner(*, name: str, sql: str, variables: Any, timeout_s: int) -> str:
        sent.append(sql)
        return ""

    s = bp.Session(runner, {}, 1, {})
    s.objects("hunt_charges.sql")
    s.arrays("wx_export_quotes.sql", ["ticker"])
    assert len(sent) == 2 and all(q.startswith(bp.JSON_PROJECTIONS) for q in sent)


def test_the_ledger_is_named_never_defaulted(tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as exc:
        bp.main(_argv(tmp_path, **{"--ledger": None}), runner=FakeRunner(_canned("weather")))
    assert exc.value.code == 2
    assert not (tmp_path / "2026-W43").exists()


@pytest.mark.parametrize("domain", ["weather", "nfl"])
def test_a_dev_ledger_with_a_data_host_reads_the_ledger_from_the_copy_and_the_data_from_gmk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, domain: str
) -> None:
    whole = FakeRunner(_canned(domain))  # the same packet through one runner: the reference
    assert bp.main(_argv(tmp_path / "one", domain), runner=whole) == 0
    data = _canned(domain)
    data["hunt_charges.sql"] = [{"verdict_id": 9, "stage": "validate_charge",
                                 "generator_fingerprint": "e" * 64}]  # a DEV charge  # fmt: skip
    made = _targets(monkeypatch, data)
    argv = _argv(tmp_path / "two", domain, **{"--ledger": "dev", "--dev-database": "sibyl_gmk_test",
                                             "--data-ssh-host": "gmk-ts"})  # fmt: skip
    assert bp.main(argv) == 0
    assert list(made) == [("psql", "sibyl-mac-db-1", "sibyl_gmk_test"), ("ssh", "gmk-ts")]
    ledger, gmk = made.values()
    assert _names(ledger) == LEDGER_FILES
    assert _names(gmk) == [n for n in _names(whole) if n not in LEDGER_FILES]
    graveyard = json.loads((tmp_path / "two" / "2026-W43" / domain / "graveyard.json").read_text())
    assert graveyard["charged_fingerprints"] == ["e" * 64]  # the dev charge reached V2
    assert _card(tmp_path / "two", domain)["routing"] == {
        "ledger": {"host": "local", "container": "sibyl-mac-db-1", "database": "sibyl_gmk_test"},
        "data": {"host": "gmk-ts", "container": "sibyl-db-1", "database": "sibyl"},
    }  # fmt: skip


def test_a_dev_ledger_without_a_data_host_reads_everything_from_the_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Backward compatible: with no --data-ssh-host the dev copy serves the data too."""
    made = _targets(monkeypatch, _canned("weather"))
    assert bp.main(_argv(tmp_path, **{"--ledger": "dev"})) == 0
    assert list(made) == [("psql", "sibyl-mac-db-1", "sibyl_gmk")]  # one runner, made once
    dev = {"host": "local", "container": "sibyl-mac-db-1", "database": "sibyl_gmk"}
    assert _card(tmp_path)["routing"] == {"ledger": dev, "data": dev}


def test_a_gmk_ledger_with_a_data_host_splits_the_two(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = _targets(monkeypatch, _canned("weather"))
    assert bp.main(_argv(tmp_path, **{"--data-ssh-host": "gmk-ts"})) == 0
    assert list(made) == [("ssh", "gmk"), ("ssh", "gmk-ts")]
    assert _names(made[("ssh", "gmk")]) == LEDGER_FILES
    assert not set(_names(made[("ssh", "gmk-ts")])) & set(LEDGER_FILES)
    assert _card(tmp_path)["routing"] == {"ledger": GMK, "data": {**GMK, "host": "gmk-ts"}}


@pytest.mark.parametrize("domain", ["weather", "nfl"])
def test_a_gmk_ledger_without_a_data_host_is_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, domain: str
) -> None:
    """--ledger gmk with no --data-ssh-host: ONE ssh_runner(--ssh-host), made once, serves
    every query in the order and with the bytes it did before the routing existed; the
    cards differ only by the routing record."""
    made = _targets(monkeypatch, _canned(domain))
    assert bp.main(_argv(tmp_path / "a", domain, **{"--ssh-host": "gmk-ts"})) == 0
    assert list(made) == [("ssh", "gmk-ts")]
    (fake,) = made.values()
    want = {
        "weather": ["hunt_windows.sql", "hunt_charges.sql", "wx_facts.sql", "wx_terms.sql",
                    "wx_coverage.sql", "wx_inputs.sql", "anomalies_slc.sql", "anomalies_adc.sql",
                    "wx_export_quotes.sql", "wx_export_verdicts.sql"],
        "nfl": ["hunt_windows.sql", "hunt_charges.sql", "nfl_facts.sql", "nfl_terms.sql",
                "nfl_coverage.sql", "nfl_inputs.sql", "anomalies_slc.sql", "anomalies_adc.sql",
                "nfl_export_games.sql", "nfl_export_snapshots.sql", "nfl_export_results.sql"],
    }  # fmt: skip
    assert _names(fake) == want[domain]
    ref = FakeRunner(_canned(domain))  # the injected single runner (every older test's path)
    assert bp.main(_argv(tmp_path / "b", domain, **{"--ssh-host": "gmk-ts"}), runner=ref) == 0
    assert fake.calls == ref.calls  # same names, SQL, variables, timeouts
    card = _card(tmp_path / "a", domain)
    target = {**GMK, "host": "gmk-ts"}
    assert card.pop("routing") == {"ledger": target, "data": target}
    keys = {
        "weather": ["as_of", "cluster_partition", "cluster_rate", "coverage", "domain",
                    "export_window_h", "facts", "holdout_rule", "inputs", "max_quote_age_s",
                    "notes", "o_columns", "quote_exclusions", "schema", "suppression",
                    "train_end", "week"],
        "nfl": ["as_of", "coverage", "domain", "export_window_h", "fact_exclusions", "facts",
                "holdout_rule", "inputs", "notes", "o_columns", "schema", "suppression",
                "train_end", "week"],
    }  # fmt: skip
    assert sorted(card) == keys[domain]  # the pre-routing card, key for key
    other = _card(tmp_path / "b", domain)
    other.pop("routing")
    assert card == other


def test_a_query_on_neither_list_is_refused_not_guessed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fail closed: a query name the router has never heard of runs nowhere (exit 1, no
    packet), never on a default target."""
    import dataclasses

    q = bp.DOMAIN_QUERIES["weather"]
    monkeypatch.setitem(
        bp.DOMAIN_QUERIES, "weather", dataclasses.replace(q, facts="wx_mystery.sql")
    )
    real = bp.load_sql
    monkeypatch.setattr(bp, "load_sql", lambda n: "SELECT 1" if n == "wx_mystery.sql" else real(n))
    data = {**_canned("weather"), "wx_mystery.sql": []}
    made = _targets(monkeypatch, data)
    argv = _argv(tmp_path, **{"--ledger": "dev", "--data-ssh-host": "gmk-ts"})
    assert bp.main(argv) == 1
    assert "UNROUTED" in capsys.readouterr().err
    assert all("wx_mystery.sql" not in _names(f) for f in made.values())
    assert not (tmp_path / "2026-W43").exists()
