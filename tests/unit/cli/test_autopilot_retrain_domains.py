"""`sibyl autopilot retrain --domain` is repeatable, and the weekly unit sweeps every domain
but equities, mlb and nhl (operator decision 2026-11-28: the blind generation stops there;
the judging half keeps running, and weather's freeze still records its decisions)."""

from __future__ import annotations

import shlex
from pathlib import Path

import pytest
from typer.testing import CliRunner

from sibyl.autopilot.retrain_loop import RetrainOutcome
from sibyl.cli.autopilot_cli import autopilot_app

REPO = Path(__file__).resolve().parents[3]


@pytest.fixture
def swept(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    seen: list[str] = []

    def fake_run_once(domain, cfg, registry, **_kw):  # noqa: ANN001, ARG001
        seen.append(domain)
        out = RetrainOutcome(
            domain=domain,
            candidate_model_id=None,
            production_model_id=None,
            timestamp="t",
            dry_run=True,
        )
        out.decision = "no_candidate"
        return out

    monkeypatch.setattr("sibyl.autopilot.retrain_loop.run_once", fake_run_once)
    monkeypatch.setattr("sibyl.models.registry.ModelRegistry", lambda *a, **k: object())
    return seen


@pytest.mark.parametrize(
    ("args", "want"),
    [
        (["--domain", "crypto", "--domain", "nfl"], ["crypto", "nfl"]),
        (["-d", "nfl", "-d", "crypto", "-d", "nfl"], ["nfl", "crypto"]),
        (["--domain", "weather"], ["weather"]),
    ],
)
def test_domain_repeats_in_order_once_each(swept: list[str], args: list[str], want) -> None:
    res = CliRunner().invoke(autopilot_app, ["retrain", *args, "--dry-run"])
    assert res.exit_code == 0, res.output
    assert swept == want


def test_an_unknown_domain_among_several_refuses_before_any_retrain(swept: list[str]) -> None:
    res = CliRunner().invoke(
        autopilot_app, ["retrain", "--domain", "crypto", "--domain", "nba", "--dry-run"]
    )
    assert res.exit_code == 1 and "Unknown domain 'nba'" in res.output
    assert swept == []


def test_no_domain_and_no_all_refuses(swept: list[str]) -> None:
    res = CliRunner().invoke(autopilot_app, ["retrain", "--dry-run"])
    assert res.exit_code == 1 and swept == []


def test_the_weekly_unit_sweeps_every_domain_but_equities_mlb_and_nhl() -> None:
    from sibyl.cli.autopilot_cli import _VALID_DOMAINS

    unit = (REPO / "deploy" / "systemd" / "sibyl-autopilot-retrain.service").read_text()
    (line,) = [ln for ln in unit.splitlines() if ln.startswith("ExecStart=")]
    argv = shlex.split(line.removeprefix("ExecStart="))
    assert "--all" not in argv
    domains = [argv[i + 1] for i, a in enumerate(argv) if a in ("--domain", "-d")]
    assert domains == ["crypto", "nfl", "economics", "weather"]
    assert set(_VALID_DOMAINS) - set(domains) == {"equities", "mlb", "nhl"}
