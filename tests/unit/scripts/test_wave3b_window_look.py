"""Smoke tests for the Wave-3b window-paired look script."""

from __future__ import annotations

import json
import sys
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))

from wave3b_window_look import main  # noqa: E402


def _bdays(start: date, n: int) -> list[date]:
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def _write_series(path: Path, rows: list[dict]) -> None:
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")


def _series(tmp_path: Path, n_edges: int) -> tuple[Path, Path]:
    days = _bdays(date(2026, 3, 2), 10 + 5 * n_edges)
    member = tmp_path / "member.jsonl"
    bench = tmp_path / "bench.jsonl"
    _write_series(member, [{"date": d.isoformat(), "return": 0.001} for d in days])
    edge_idx = {5 + 5 * i for i in range(n_edges)}
    _write_series(
        bench,
        [
            {"date": d.isoformat(), "return": 0.0005 if i in edge_idx else 0.0}
            | ({"realization": True} if i in edge_idx else {})
            for i, d in enumerate(days)
        ],
    )
    return member, bench


def test_look_produces_the_artifact(tmp_path: Path) -> None:
    member, bench = _series(tmp_path, n_edges=8)  # 7 complete windows
    out = tmp_path / "look.json"
    rc = main(
        ["--member", str(member), "--benchmark", str(bench), "--k-floor", "6", "--out", str(out)]
    )
    assert rc == 0
    artifact = json.loads(out.read_text())
    assert artifact["verdict"]["evaluable"] is True
    assert artifact["verdict"]["n_windows"] == 7
    assert 0.0 < artifact["verdict"]["p_value"] <= 1.0
    assert "descriptive only" in artifact["daily_pairs_status"]
    assert "window" in artifact["unit"]


def test_below_the_floor_writes_a_NON_EVALUABLE_artifact_not_a_p_value(tmp_path: Path) -> None:
    member, bench = _series(tmp_path, n_edges=3)  # 2 complete windows
    out = tmp_path / "look.json"
    rc = main(
        ["--member", str(member), "--benchmark", str(bench), "--k-floor", "6", "--out", str(out)]
    )
    assert rc == 0  # a look was produced; it says NON-EVALUABLE
    artifact = json.loads(out.read_text())
    assert artifact["verdict"]["evaluable"] is False
    assert artifact["verdict"]["p_value"] is None


def test_missing_series_is_a_REFUSAL_exit_2_no_artifact(tmp_path: Path) -> None:
    member, _ = _series(tmp_path, n_edges=3)
    out = tmp_path / "look.json"
    rc = main(
        [
            "--member",
            str(member),
            "--benchmark",
            str(tmp_path / "absent.jsonl"),
            "--k-floor",
            "6",
            "--out",
            str(out),
        ]
    )
    assert rc == 2
    assert not out.exists(), "a refusal must not leave a look-shaped artifact behind"


def test_a_benchmark_with_fewer_than_two_edges_is_a_REFUSAL(tmp_path: Path) -> None:
    """A flagless benchmark is producer breakage, not a young campaign: a clean
    "0 windows < floor" artifact would record breakage as an empty sample."""
    member, bench = _series(tmp_path, n_edges=1)
    out = tmp_path / "look.json"
    rc = main(
        ["--member", str(member), "--benchmark", str(bench), "--k-floor", "6", "--out", str(out)]
    )
    assert rc == 2
    assert not out.exists()


def test_below_floor_windows_are_tagged_do_not_quote(tmp_path: Path) -> None:
    member, bench = _series(tmp_path, n_edges=3)
    out = tmp_path / "look.json"
    assert (
        main(
            [
                "--member",
                str(member),
                "--benchmark",
                str(bench),
                "--k-floor",
                "6",
                "--out",
                str(out),
            ]
        )
        == 0
    )
    artifact = json.loads(out.read_text())
    assert "NON-BINDING" in artifact["windows_status"]


def test_k_floor_is_required() -> None:
    import pytest

    with pytest.raises(SystemExit) as exc:
        main(["--member", "x", "--benchmark", "y", "--out", "z"])
    assert exc.value.code == 2  # argparse usage error, not a verdict
