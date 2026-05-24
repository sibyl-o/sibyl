"""Tests for the three 2026-05-23 flywheel checks (publisher / bridge / canary)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from sibyl.auditing.checks.flywheel import (
    check_autopilot_canary_lookup_resolves,
    check_binary_tournament_outcomes_freshness,
    check_rec_queue_per_variant_freshness,
)

# ---------------------------------------------------------------------------
# rec_queue_per_variant_freshness
# ---------------------------------------------------------------------------


def _write_tournament_toml(path: Path, variants: dict[str, list[dict]]) -> None:
    """Write a minimal configs/tournament.toml under ``path``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    for domain, rows in variants.items():
        for row in rows:
            lines.append(f"[[variants.{domain}]]")
            for k, v in row.items():
                if isinstance(v, str):
                    lines.append(f'{k} = "{v}"')
                else:
                    lines.append(f"{k} = {v}")
            lines.append("")
    path.write_text("\n".join(lines))


def _redirect_default_queue(monkeypatch: pytest.MonkeyPatch, queue_dir: Path) -> None:
    """Repoint ``recommendations.DEFAULT_QUEUE_DIR`` at a tmp path.

    ``RecommendationQueue()`` resolves its default queue dir at function
    definition time, so just setting SIBYL_DATA_DIR via monkeypatch isn't
    enough — we have to overwrite the module-level constant + each consumer
    that captured it. This helper is the supported way to isolate the
    queue across tests.
    """
    from sibyl.monitoring import recommendations as rec_mod

    queue_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(rec_mod, "DEFAULT_QUEUE_DIR", queue_dir)

    original = rec_mod.RecommendationQueue.__init__

    def _init(self, queue_dir_arg=queue_dir):  # noqa: ANN001
        original(self, queue_dir_arg)

    monkeypatch.setattr(rec_mod.RecommendationQueue, "__init__", _init)


def _write_rec(queue_dir: Path, *, strategy: str, updated_at: str) -> None:
    queue_dir.mkdir(parents=True, exist_ok=True)
    line = json.dumps(
        {
            "request_id": f"rec-{strategy}-{updated_at[-12:]}",
            "strategy": strategy,
            "ticker": "TEST",
            "side": "BUY",
            "qty": 1.0,
            "est_price": 1.0,
            "est_notional_usd": 1.0,
            "reason": "test",
            "confidence": 0.5,
            "risk_cents": 0,
            "kill_switches": [],
            "status": "pending",
            "created_at": updated_at,
            "updated_at": updated_at,
            "expires_at": "",
            "notes": "",
            "broker_order_id": "",
            "fill_price": 0.0,
            "fill_qty": 0.0,
            "realized_pnl_cents": 0,
        }
    )
    with (queue_dir / "recommendations.jsonl").open("a") as fh:
        fh.write(line + "\n")


class TestRecQueueFreshnessCheck:
    def test_warns_when_no_recs_for_variant(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        _redirect_default_queue(monkeypatch, tmp_path / "recs")
        _write_tournament_toml(
            tmp_path / "configs" / "tournament.toml",
            {
                "equities": [
                    {
                        "name": "equities_baseline",
                        "model_id": "equities_v7",
                        "kelly_cap": 0.1,
                    }
                ]
            },
        )
        findings = check_rec_queue_per_variant_freshness()
        # Exactly one variant declared → exactly one per-variant finding.
        per_variant = [f for f in findings if "rec_queue:" in f.check_id]
        assert len(per_variant) == 1
        f = per_variant[0]
        assert f.severity == "warn"
        assert f.ok is False
        assert "equities_baseline" in f.summary

    def test_info_when_rec_is_fresh(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        queue_dir = tmp_path / "recs"
        _redirect_default_queue(monkeypatch, queue_dir)
        _write_tournament_toml(
            tmp_path / "configs" / "tournament.toml",
            {
                "equities": [
                    {
                        "name": "equities_baseline",
                        "model_id": "equities_v7",
                        "kelly_cap": 0.1,
                    }
                ]
            },
        )
        now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        _write_rec(queue_dir, strategy="equities_baseline", updated_at=now)

        findings = check_rec_queue_per_variant_freshness()
        per_variant = [f for f in findings if "rec_queue:" in f.check_id]
        assert len(per_variant) == 1
        assert per_variant[0].severity == "info"
        assert per_variant[0].ok is True

    def test_warns_when_rec_is_stale(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        queue_dir = tmp_path / "recs"
        _redirect_default_queue(monkeypatch, queue_dir)
        _write_tournament_toml(
            tmp_path / "configs" / "tournament.toml",
            {
                "equities": [
                    {
                        "name": "equities_baseline",
                        "model_id": "equities_v7",
                        "kelly_cap": 0.1,
                    }
                ]
            },
        )
        old = (datetime.now(UTC) - timedelta(days=3)).strftime(
            "%Y-%m-%dT%H:%M:%S.%fZ"
        )
        _write_rec(queue_dir, strategy="equities_baseline", updated_at=old)

        findings = check_rec_queue_per_variant_freshness()
        per_variant = [f for f in findings if "rec_queue:" in f.check_id]
        assert len(per_variant) == 1
        assert per_variant[0].severity == "warn"
        assert per_variant[0].ok is False


# ---------------------------------------------------------------------------
# binary_tournament_outcomes_freshness
# ---------------------------------------------------------------------------


def _write_outcome(path: Path, *, domain: str, settled_at: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    row = {
        "decided_at": settled_at,
        "settled_at": settled_at,
        "contract_id": f"KX{domain.upper()}-TEST",
        "domain": domain,
        "model_id": "test_model",
        "decision": "approve",
        "decision_confidence": 0.5,
        "decision_reasoning": "test",
        "suggested_quantity": 1,
        "signal_quantity": 1,
        "signal_predicted_prob": 0.5,
        "actual_outcome_yes": True,
        "outcome_correct": True,
        "realized_pnl_cents": 1,
        "from_cache": False,
    }
    with path.open("a") as fh:
        fh.write(json.dumps(row) + "\n")


class TestBinaryTournamentOutcomesCheck:
    def test_warns_when_no_outcomes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        findings = check_binary_tournament_outcomes_freshness()
        warns = [f for f in findings if f.severity == "warn"]
        assert warns, "all binary domains should WARN when file missing"
        # Every binary domain present.
        for d in {"nfl", "mlb", "nhl", "weather", "economics", "crypto"}:
            assert any(d in f.check_id for f in warns), f"missing WARN for {d}"

    def test_info_when_recent_outcome_present(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        now = datetime.now(UTC).isoformat()
        _write_outcome(
            tmp_path / "data" / "validator_outcomes.jsonl",
            domain="crypto",
            settled_at=now,
        )
        findings = check_binary_tournament_outcomes_freshness()
        crypto_f = next(f for f in findings if "crypto" in f.check_id)
        assert crypto_f.severity == "info"
        assert crypto_f.ok is True

    def test_old_rows_dont_count(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Rows older than 30 days are ignored."""
        monkeypatch.chdir(tmp_path)
        old = (datetime.now(UTC) - timedelta(days=60)).isoformat()
        _write_outcome(
            tmp_path / "data" / "validator_outcomes.jsonl",
            domain="crypto",
            settled_at=old,
        )
        findings = check_binary_tournament_outcomes_freshness()
        crypto_f = next(f for f in findings if "crypto" in f.check_id)
        assert crypto_f.severity == "warn"


# ---------------------------------------------------------------------------
# autopilot_canary_lookup_resolves
# ---------------------------------------------------------------------------


class TestCanaryLookupCheck:
    def test_info_when_no_shadow_models(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No shadow models registered → single info finding."""
        from sibyl.models.registry import ModelRegistry

        # tmp_path retained as the implicit pytest fixture scope; we don't
        # consult the path because the EmptyReg sentinel bypasses I/O.
        _ = tmp_path
        monkeypatch.setattr(
            ModelRegistry,
            "__init__",
            lambda self, **kw: ModelRegistry.__bases__[0].__init__(self),
        )
        # Easier: patch the constructor used inside the check to return a
        # known-empty registry. Use a sentinel via monkeypatch on the
        # checks module's import path.

        class _EmptyReg:
            def list_all(self):
                return []

        monkeypatch.setattr(
            "sibyl.models.registry.ModelRegistry",
            lambda *a, **kw: _EmptyReg(),
        )

        findings = check_autopilot_canary_lookup_resolves()
        assert len(findings) == 1
        assert findings[0].severity == "info"
        assert findings[0].ok is True

    def test_warns_when_lookup_returns_none(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from sibyl.models.registry import ModelEntry

        class _Reg:
            def list_all(self):
                return [
                    ModelEntry(
                        model_id="equities_v8c",
                        domain="equities",
                        version=1,
                        path=str(tmp_path / "m"),
                        status="shadow_production",
                        trained_at="2026-01-01T00:00:00",
                        registered_at="2026-01-01T00:00:00",
                        n_features=10,
                        metrics={},
                    )
                ]

        monkeypatch.setattr(
            "sibyl.models.registry.ModelRegistry",
            lambda *a, **kw: _Reg(),
        )
        monkeypatch.setattr(
            "sibyl.autopilot.retrain_loop._attribution_proxy_metric",
            lambda d, m, k: None,
        )
        findings = check_autopilot_canary_lookup_resolves()
        per_model = [f for f in findings if "canary_lookup:" in f.check_id]
        assert len(per_model) == 1
        assert per_model[0].severity == "warn"
        assert per_model[0].ok is False

    def test_info_when_lookup_returns_value(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from sibyl.models.registry import ModelEntry

        class _Reg:
            def list_all(self):
                return [
                    ModelEntry(
                        model_id="equities_v8c",
                        domain="equities",
                        version=1,
                        path=str(tmp_path / "m"),
                        status="shadow_production",
                        trained_at="2026-01-01T00:00:00",
                        registered_at="2026-01-01T00:00:00",
                        n_features=10,
                        metrics={},
                    )
                ]

        monkeypatch.setattr(
            "sibyl.models.registry.ModelRegistry",
            lambda *a, **kw: _Reg(),
        )
        monkeypatch.setattr(
            "sibyl.autopilot.retrain_loop._attribution_proxy_metric",
            lambda d, m, k: 1.23,
        )
        findings = check_autopilot_canary_lookup_resolves()
        per_model = [f for f in findings if "canary_lookup:" in f.check_id]
        assert len(per_model) == 1
        assert per_model[0].severity == "info"
        assert per_model[0].ok is True
        assert "1.2300" in per_model[0].summary
