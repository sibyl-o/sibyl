"""Tests for sibyl.ipc.festina_artifacts — pure-function readers for the
OCaml-written Festina stress_headroom artifacts (FU2 PR-4 substrate)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from sibyl.ipc.festina_artifacts import (
    StressHeadroomEntry,
    StressSoakComparison,
    read_es_stress_headroom,
    read_stress_headroom,
    read_stress_soak_comparison,
)


def _write_artifact(
    base_dir: Path,
    filename: str,
    *,
    source: str,
    scores: dict[str, float],
    as_of: str = "2026-05-25T22:00:00Z",
) -> Path:
    """Write a stress_headroom artifact mirroring the OCaml emitter's shape.

    The OCaml side writes:
        {"as_of": ..., "source": ...,
         "scores": [["AAPL", {"tail_headroom": -0.12}], ...]}

    The JSON serializer turns the list-of-pairs into an object (it's an
    `Assoc` in OCaml's yojson). We mirror that here as a dict.
    """
    payload = {
        "as_of": as_of,
        "source": source,
        "scores": {k: {"tail_headroom": v} for k, v in scores.items()},
    }
    path = base_dir / filename
    path.write_text(json.dumps(payload))
    return path


# ── read_stress_headroom / read_es_stress_headroom: missing-file path ────


def test_read_stress_headroom_missing_returns_none(tmp_path: Path) -> None:
    assert read_stress_headroom(base_dir=tmp_path) is None


def test_read_es_stress_headroom_missing_returns_none(tmp_path: Path) -> None:
    assert read_es_stress_headroom(base_dir=tmp_path) is None


# ── happy path: well-formed JSON parses into StressHeadroomEntry ─────────


def test_read_stress_headroom_happy_path(tmp_path: Path) -> None:
    _write_artifact(
        tmp_path,
        "stress_headroom.json",
        source="stress_headroom",
        scores={"AAPL": -0.12, "MSFT": -0.08},
    )
    entry = read_stress_headroom(base_dir=tmp_path)
    assert entry is not None
    assert entry.source == "stress_headroom"
    assert entry.scores == {"AAPL": -0.12, "MSFT": -0.08}
    assert entry.file_mtime > 0


def test_read_es_stress_headroom_happy_path(tmp_path: Path) -> None:
    _write_artifact(
        tmp_path,
        "es_stress_headroom.json",
        source="es_stress_headroom",
        scores={"ES": -0.15},
    )
    entry = read_es_stress_headroom(base_dir=tmp_path)
    assert entry is not None
    assert entry.source == "es_stress_headroom"
    assert entry.scores == {"ES": -0.15}


# ── fail-soft: malformed JSON returns None, never raises ─────────────────


def test_read_returns_none_on_malformed_json(tmp_path: Path) -> None:
    # Dashboard would crash a load if the reader propagated; ensure soft.
    (tmp_path / "stress_headroom.json").write_text("{not valid json")
    assert read_stress_headroom(base_dir=tmp_path) is None


def test_read_returns_none_on_non_object_root(tmp_path: Path) -> None:
    (tmp_path / "stress_headroom.json").write_text('["not", "an", "object"]')
    assert read_stress_headroom(base_dir=tmp_path) is None


def test_read_drops_nan_and_non_numeric_scores(tmp_path: Path) -> None:
    payload = {
        "as_of": "2026-05-25T22:00:00Z",
        "source": "stress_headroom",
        "scores": {
            "GOOD": {"tail_headroom": -0.1},
            "MISSING_FIELD": {"other_field": 0.5},
            "BAD_TYPE": {"tail_headroom": "not a number"},
            "NULL_VAL": {"tail_headroom": None},
        },
    }
    (tmp_path / "stress_headroom.json").write_text(json.dumps(payload))
    entry = read_stress_headroom(base_dir=tmp_path)
    assert entry is not None
    assert entry.scores == {"GOOD": -0.1}


# ── flat-scalar fallback (defensive): scores can be plain numbers ─────────


def test_read_accepts_flat_scalar_scores(tmp_path: Path) -> None:
    """If a future writer flattens to scores = {"ES": -0.15} directly
    (instead of {"ES": {"tail_headroom": -0.15}}), the reader still works.
    Defensive against schema drift."""
    payload = {
        "as_of": "2026-05-25T22:00:00Z",
        "source": "stress_headroom",
        "scores": {"ES": -0.15, "ES2": 0.05},
    }
    (tmp_path / "stress_headroom.json").write_text(json.dumps(payload))
    entry = read_stress_headroom(base_dir=tmp_path)
    assert entry is not None
    assert entry.scores == {"ES": -0.15, "ES2": 0.05}


# ── env var support: IPC_BASE_DIR overrides default ───────────────────────


def test_env_var_override(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_artifact(
        tmp_path,
        "es_stress_headroom.json",
        source="es_stress_headroom",
        scores={"ES": -0.10},
    )
    monkeypatch.setenv("IPC_BASE_DIR", str(tmp_path))
    entry = read_es_stress_headroom()  # no explicit base_dir
    assert entry is not None
    assert entry.scores == {"ES": -0.10}


# ── StressSoakComparison: derived metrics for the dashboard panel ────────


def test_comparison_es_missing(tmp_path: Path) -> None:
    _write_artifact(
        tmp_path,
        "stress_headroom.json",
        source="stress_headroom",
        scores={"AAPL": -0.12},
    )
    comp = read_stress_soak_comparison(base_dir=tmp_path)
    assert comp.es_enabled is False
    assert comp.equity_mean == pytest.approx(-0.12)
    assert comp.es_mean is None
    assert comp.sign_agreement is None
    assert comp.magnitude_ratio is None


def test_comparison_both_present_sign_agreement(tmp_path: Path) -> None:
    _write_artifact(
        tmp_path,
        "stress_headroom.json",
        source="stress_headroom",
        scores={"AAPL": -0.10, "MSFT": -0.14},
    )
    _write_artifact(
        tmp_path,
        "es_stress_headroom.json",
        source="es_stress_headroom",
        scores={"ES": -0.18},
    )
    comp = read_stress_soak_comparison(base_dir=tmp_path)
    assert comp.es_enabled is True
    assert comp.equity_mean == pytest.approx(-0.12)
    assert comp.es_mean == pytest.approx(-0.18)
    assert comp.sign_agreement is True
    assert comp.magnitude_ratio == pytest.approx(1.5)


def test_comparison_sign_disagreement(tmp_path: Path) -> None:
    _write_artifact(
        tmp_path,
        "stress_headroom.json",
        source="stress_headroom",
        scores={"AAPL": -0.10},
    )
    _write_artifact(
        tmp_path,
        "es_stress_headroom.json",
        source="es_stress_headroom",
        scores={"ES": 0.05},
    )
    comp = read_stress_soak_comparison(base_dir=tmp_path)
    assert comp.sign_agreement is False


def test_comparison_handles_zero_equity_mean(tmp_path: Path) -> None:
    _write_artifact(
        tmp_path,
        "stress_headroom.json",
        source="stress_headroom",
        scores={"A": -0.10, "B": 0.10},  # mean=0
    )
    _write_artifact(
        tmp_path,
        "es_stress_headroom.json",
        source="es_stress_headroom",
        scores={"ES": 0.05},
    )
    comp = read_stress_soak_comparison(base_dir=tmp_path)
    assert comp.equity_mean == pytest.approx(0.0)
    # magnitude_ratio undefined when denominator is zero
    assert comp.magnitude_ratio is None
    # sign_agreement: equity=0, es != 0 → disagreement
    assert comp.sign_agreement is False


def test_entry_is_immutable() -> None:
    """Frozen dataclass — accidental mutation should raise."""
    entry = StressHeadroomEntry(
        as_of="2026-05-25T22:00:00Z",
        source="stress_headroom",
        scores={"AAPL": -0.1},
    )
    with pytest.raises(Exception):
        entry.source = "tampered"  # type: ignore[misc]


def test_comparison_is_immutable() -> None:
    comp = StressSoakComparison(equity=None, es=None)
    with pytest.raises(Exception):
        comp.equity = StressHeadroomEntry("", "", {})  # type: ignore[misc]
