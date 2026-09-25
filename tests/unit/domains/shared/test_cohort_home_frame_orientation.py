"""The sports cohorts record P(YES of THIS contract), not the game model's P(home) (#2338).

A binary game lists TWO contracts, one per team. The cohort predictors load the domain's
``win_prob_model.json``, which outputs P(home wins) for the GAME, and the daemons used to
record that same number on BOTH contracts. The away team's contract settles YES with the
complement, so its rows were the #2315 wrong-event shape: turning the cohort on would have
fed them to the paired live gate. NFL and NHL now flip as their live models do. MLB
deliberately does NOT, because MLBModel itself does not (#2315, open), and flipping only the
challenger would compare a correct forecast with a wrong-event incumbent.

The daemons are driven for real, through the REAL domain runner (whose ``record_contract``
override must forward ``orient``), into the real decisions JSONL and the ledger mirror; only
the predictor, the feature extractor and the ledger are fakes.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

P_HOME = 0.7


class _Predictor:
    model_id = "itest_orient"
    architecture = "xgboost"

    def predict(self, features: dict[str, float]) -> Any:
        return type("_P", (), {"probability": P_HOME, "metadata": {"model_id": self.model_id}})()


class _Ledger:
    def __init__(self) -> None:
        self.mirrored: dict[str, float] = {}

    def record_prediction(self, signal: Any, *, record_only: bool) -> None:
        assert record_only
        self.mirrored[signal.contract_id] = signal.model_prob


GAMES = {
    "nfl": ("KXNFLGAME-26SEP27LARSEA", "SEA", "LAR"),
    "nhl": ("KXNHLGAME-26OCT07BOSTOR", "TOR", "BOS"),
    "mlb": ("KXMLBGAME-26SEP271410LAAMIN", "MIN", "LAA"),
}


def _rows(domain: str) -> list[dict[str, Any]]:
    event, home, away = GAMES[domain]
    rows = []
    for team, is_home in ((home, True), (away, False)):
        row: dict[str, Any] = {
            "contract_id": f"{event}-{team}", "is_home": is_home, "price_cents": 41,
            "side": "yes", "edge_cents": 0,
        }  # fmt: skip
        if domain == "nfl":
            row.update(home_team=home, away_team=away, season=2026, week=3)
        else:
            row["game"] = {"home_team": home, "away_team": away, "game_date": "2026-10-07",
                           "season": 2026}  # fmt: skip
        rows.append(row)
    return rows


def _runner(domain: str, tmp_path, monkeypatch) -> tuple[Any, _Ledger]:
    """The REAL domain runner with the fake predictor, writing to ``tmp_path``."""
    import importlib

    monkeypatch.setenv("SIBYL_REGISTRY_BACKEND", "json")
    runner_cls = getattr(importlib.import_module(f"sibyl.domains.{domain}.cohort_shadow"),
                         f"{domain.upper()}CohortShadowRunner")  # fmt: skip
    runner = runner_cls(predictors=[_Predictor()], decisions_path=tmp_path / "decisions.jsonl")
    ledger = _Ledger()
    runner._alpha_ledger = ledger  # the mirror's sink, and the identity it stamps
    runner._model_versions[_Predictor.model_id] = 1
    return runner, ledger


def _run_one_cycle(
    domain: str, tmp_path, monkeypatch
) -> tuple[dict[str, float], dict[str, float], dict[str, float]]:
    """One real daemon cycle over both contracts of one game → (decision probs, mirrored,
    decision confidences)."""
    import importlib

    daemon_cls = getattr(importlib.import_module(f"sibyl.domains.{domain}.cohort_shadow_daemon"),
                         f"{domain.upper()}CohortShadowDaemon")  # fmt: skip
    runner, ledger = _runner(domain, tmp_path, monkeypatch)
    rows = _rows(domain)
    extract = (lambda h, a, s, w: {"f": 1.0}) if domain == "nfl" else (lambda game: {"f": 1.0})
    daemon = daemon_cls(runner=runner, scan_contracts=lambda: rows, extract_features=extract,
                        base_signal={}, cycle_seconds=60)  # fmt: skip
    assert daemon.cycle() == 2
    decided, confidence = {}, {}
    for line in (tmp_path / "decisions.jsonl").read_text().splitlines():
        rec = json.loads(line)  # contract_id is top-level; the signal snapshot is nested
        decided[rec["contract_id"]] = rec["signal"]["model_prob"]
        confidence[rec["contract_id"]] = rec["signal"]["confidence"]
    return decided, ledger.mirrored, confidence


@pytest.mark.parametrize("domain", ["nfl", "nhl"])
def test_both_contracts_of_a_game_record_a_complementary_pair(domain, tmp_path, monkeypatch):
    """RED on main: both contracts recorded P(home) = 0.7. Now the home contract records
    0.7, the away contract 0.3, and the pair sums to 1, in the decisions ledger AND in the
    alpha-ledger mirror that feeds the paired live gate."""
    event, home, away = GAMES[domain]
    decided, mirrored, confidence = _run_one_cycle(domain, tmp_path, monkeypatch)
    for recorded in (decided, mirrored):
        assert recorded[f"{event}-{home}"] == pytest.approx(P_HOME)
        assert recorded[f"{event}-{away}"] == pytest.approx(1.0 - P_HOME)
        assert sum(recorded.values()) == pytest.approx(1.0)
    # base_signal={} carries no confidence, so it falls back to the RECORDED probability:
    # the oriented one, never the raw P(home).
    assert confidence == {f"{event}-{home}": pytest.approx(P_HOME),
                          f"{event}-{away}": pytest.approx(1.0 - P_HOME)}  # fmt: skip


@pytest.mark.parametrize("domain", ["nfl", "nhl"])
def test_the_runner_reports_the_probability_it_recorded(domain, tmp_path, monkeypatch):
    """``CohortRecordResult.probability`` is what a caller counts and logs. It must be the
    RECORDED P(YES of this contract): 0.3 on the away contract, never the raw 0.7."""
    from sibyl.domains.shared.cohort_runner import home_frame_orient

    runner, _ = _runner(domain, tmp_path, monkeypatch)
    event, home, away = GAMES[domain]
    for team, is_home, expected in ((home, True, P_HOME), (away, False, 1.0 - P_HOME)):
        [result] = runner.record_contract(
            contract_id=f"{event}-{team}",
            features={_Predictor.model_id: {"f": 1.0}},
            base_signal={},
            orient=home_frame_orient(is_home),
        )
        assert result.recorded
        assert result.probability == pytest.approx(expected)


def test_the_mlb_cohort_deliberately_follows_mlbmodel_until_2315(tmp_path, monkeypatch):
    """PIN (passes before and after this PR): MLBModel prices both contracts with P(home)
    (#2315, open), and the MLB cohort must match it until #2315 flips BOTH together. The
    paired gate keeps min(contract_id) per event, often the AWAY ticker, so flipping only
    the challenger would score a spurious win."""
    event, home, away = GAMES["mlb"]
    decided, mirrored, confidence = _run_one_cycle("mlb", tmp_path, monkeypatch)
    for recorded in (decided, mirrored, confidence):
        assert recorded == {f"{event}-{home}": pytest.approx(P_HOME),
                            f"{event}-{away}": pytest.approx(P_HOME)}  # fmt: skip


def test_home_frame_orient():
    from sibyl.domains.shared.cohort_runner import home_frame_orient

    assert home_frame_orient(True)(0.7) == 0.7
    assert home_frame_orient(False)(0.7) == pytest.approx(0.3)
    for bad in (None, 1, "home"):
        with pytest.raises(TypeError):
            home_frame_orient(bad)  # type: ignore[arg-type]
