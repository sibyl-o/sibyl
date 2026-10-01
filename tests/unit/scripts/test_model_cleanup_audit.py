"""Tests for scripts/model_cleanup_audit.py."""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

_SCRIPT_PATH = Path(__file__).resolve().parents[3] / "scripts" / "model_cleanup_audit.py"
_spec = importlib.util.spec_from_file_location("model_cleanup_audit", _SCRIPT_PATH)
assert _spec is not None and _spec.loader is not None
mca = sys.modules.setdefault("model_cleanup_audit", importlib.util.module_from_spec(_spec))
_spec.loader.exec_module(mca)


def _entry(
    *,
    status: str = "experimental",
    domain: str = "crypto",
    age_days: int = 0,
    archived: bool = False,
) -> dict:
    trained_at = (datetime.now(UTC) - timedelta(days=age_days)).isoformat()
    entry = {
        "status": status,
        "domain": domain,
        "trained_at": trained_at,
        "registered_at": trained_at,
    }
    if archived:
        entry["archived_at"] = trained_at
    return entry


class TestIsProtected:
    def test_production_protected(self):
        assert mca._is_protected("equities_v7", _entry(status="production"))

    def test_shadow_production_protected(self):
        assert mca._is_protected("equities_v8c", _entry(status="shadow_production"))

    def test_bayesian_forever_list_protected(self):
        assert mca._is_protected("nfl_bayesian_v1", _entry(status="deprecated"))
        assert mca._is_protected("mlb_bayesian_v1", _entry(status="deprecated"))

    def test_already_archived_protected(self):
        assert mca._is_protected("old_v1", _entry(status="deprecated", archived=True))

    def test_experimental_not_protected(self):
        assert not mca._is_protected("crypto_v15", _entry(status="experimental"))


class TestClassifyFailed:
    def test_recent_failed_skipped(self):
        now = datetime.now(UTC)
        assert mca._classify_failed("x", _entry(status="failed", age_days=5), now) is None

    def test_old_failed_marked_delete(self):
        now = datetime.now(UTC)
        action = mca._classify_failed("x", _entry(status="failed", age_days=60), now)
        assert action is not None
        assert action.op == "delete"
        assert action.rule == "failed"

    def test_non_failed_skipped(self):
        now = datetime.now(UTC)
        assert mca._classify_failed("x", _entry(status="experimental", age_days=99), now) is None


class TestClassifyDeprecated:
    def test_recent_deprecated_skipped(self):
        now = datetime.now(UTC)
        action = mca._classify_deprecated("x", _entry(status="deprecated", age_days=30), now)
        assert action is None

    def test_old_deprecated_marked_archive(self):
        now = datetime.now(UTC)
        action = mca._classify_deprecated("x", _entry(status="deprecated", age_days=120), now)
        assert action is not None
        assert action.op == "archive"
        assert action.rule == "deprecated"


class TestExperimentalOverflow:
    def test_keeps_top_5_per_domain(self):
        """7 experimental in crypto, 2 in equities. Crypto top-5 kept, 2 archived. equities all kept."""
        registry = {}
        # 7 crypto experimentals at increasing age
        for i in range(7):
            registry[f"crypto_{i}"] = _entry(domain="crypto", age_days=i)
        # 2 equities experimentals
        for i in range(2):
            registry[f"equities_{i}"] = _entry(domain="equities", age_days=i)

        actions = mca._classify_experimental_overflow(registry)
        # Only the 2 oldest crypto (ages 5, 6) should be archived
        archive_names = sorted(a.name for a in actions)
        assert archive_names == ["crypto_5", "crypto_6"]

    def test_protected_experimentals_excluded(self):
        registry = {
            "production_x": _entry(status="production", domain="crypto", age_days=999),
            **{f"crypto_{i}": _entry(domain="crypto", age_days=i) for i in range(7)},
        }
        actions = mca._classify_experimental_overflow(registry)
        # production_x not in actions even though it's old
        assert all(a.name != "production_x" for a in actions)


class TestCollectActions:
    def test_combines_rules(self):
        registry = {
            "old_failed": _entry(status="failed", age_days=60),
            "recent_failed": _entry(status="failed", age_days=10),
            "old_dep": _entry(status="deprecated", age_days=200),
            "recent_dep": _entry(status="deprecated", age_days=30),
            **{f"crypto_{i}": _entry(domain="crypto", age_days=i) for i in range(7)},
            "production": _entry(status="production", age_days=999),
        }
        actions = mca.collect_actions(registry)
        ops = sorted((a.rule, a.op, a.name) for a in actions)
        assert ("failed", "delete", "old_failed") in ops
        assert ("failed", "delete", "recent_failed") not in ops
        assert ("deprecated", "archive", "old_dep") in ops
        assert ("deprecated", "archive", "recent_dep") not in ops
        # 2 oldest crypto experimentals archived (crypto_5, crypto_6)
        assert ("experimental", "archive", "crypto_5") in ops
        assert ("experimental", "archive", "crypto_6") in ops
        # production_x not in actions
        assert all(a.name != "production" for a in actions)

    def test_rule_filter(self):
        registry = {
            "old_failed": _entry(status="failed", age_days=60),
            "old_dep": _entry(status="deprecated", age_days=200),
        }
        actions = mca.collect_actions(registry, rules=["failed"])
        assert len(actions) == 1
        assert actions[0].rule == "failed"


class TestRun:
    """Integration test against a tmp_path registry + models tree."""

    def _setup_repo(self, tmp_path: Path, entries: dict[str, dict]) -> Path:
        models = tmp_path / "models"
        models.mkdir()
        registry_path = models / "registry.json"
        registry_path.write_text(json.dumps(entries, indent=2))
        # Create on-disk dirs for entries with explicit path or matching name
        for name in entries:
            (models / name).mkdir(exist_ok=True)
            (models / name / "model.json").write_text("{}")
        return registry_path

    def test_dry_run_does_not_move(self, tmp_path):
        registry_path = self._setup_repo(
            tmp_path,
            {
                "old_dep": _entry(status="deprecated", age_days=200),
            },
        )
        summary = mca.run(registry_path=registry_path, execute=False)
        assert summary.n_entries == 1
        assert len(summary.actions) == 1
        assert summary.actions[0].applied is False
        # Source still there, no archive directory created
        assert (tmp_path / "models" / "old_dep").is_dir()
        assert not (tmp_path / "models" / "_archive").is_dir()

    def test_execute_archives_deprecated(self, tmp_path):
        registry_path = self._setup_repo(
            tmp_path,
            {"old_dep": _entry(status="deprecated", age_days=200)},
        )
        summary = mca.run(registry_path=registry_path, execute=True)
        assert summary.actions[0].applied is True
        assert not (tmp_path / "models" / "old_dep").is_dir()
        assert (tmp_path / "models" / "_archive" / "old_dep").is_dir()
        # Registry was updated with archived_at + archived_path
        updated = json.loads(registry_path.read_text())
        assert "archived_at" in updated["old_dep"]
        assert updated["old_dep"]["archived_path"] == "models/_archive/old_dep"

    def test_execute_deletes_failed(self, tmp_path):
        registry_path = self._setup_repo(
            tmp_path,
            {"old_fail": _entry(status="failed", age_days=60)},
        )
        summary = mca.run(registry_path=registry_path, execute=True)
        assert summary.actions[0].applied is True
        assert not (tmp_path / "models" / "old_fail").is_dir()
        # Registry entry still present (records the failure history)
        updated = json.loads(registry_path.read_text())
        assert "old_fail" in updated

    def test_idempotent_second_run(self, tmp_path):
        registry_path = self._setup_repo(
            tmp_path,
            {"old_dep": _entry(status="deprecated", age_days=200)},
        )
        # First execute archives it
        mca.run(registry_path=registry_path, execute=True)
        # Second execute should find 0 actions (archived_at is now set; protected)
        s2 = mca.run(registry_path=registry_path, execute=True)
        assert len(s2.actions) == 0

    def test_main_emits_json_summary(self, tmp_path, capsys, monkeypatch):
        registry_path = self._setup_repo(
            tmp_path, {"old_dep": _entry(status="deprecated", age_days=200)}
        )
        rc = mca.main(["--registry", str(registry_path)])
        assert rc == 0
        out_lines = capsys.readouterr().out.strip().splitlines()
        summary = json.loads(out_lines[-1])
        assert summary["n_entries"] == 1
        assert summary["n_applied"] == 0  # dry-run


class TestThePreRegisteredFamilyIsNeverTouched:
    """wxfreeze R2 (two agents converged): `_is_protected` ignored tags, so `--execute`
    trimmed, archived and rmtree'd weather_logit_blend_v1 θ. The same rule as
    cleanup_models: a family row is never touched, whatever its status."""

    FAMILY = ["weather_challenger", "weather_logit_blend_v1"]

    def _registry(self, tags):
        reg = {}
        for i in range(12):  # past the keep-5 trim
            reg[f"wx_theta_{i:02d}"] = {**_entry(domain="weather", age_days=10 + i), "tags": tags}
        reg["wx_retired"] = {
            **_entry(status="deprecated", domain="weather", age_days=120),
            "tags": tags,
        }
        reg["wx_failed"] = {**_entry(status="failed", domain="weather", age_days=45), "tags": tags}
        return reg

    def test_the_tag_is_cleanup_models_own(self):
        spec = importlib.util.spec_from_file_location(
            "cleanup_models_pin", _SCRIPT_PATH.parent / "cleanup_models.py"
        )
        assert spec is not None and spec.loader is not None
        cm = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cm)
        assert mca.PROTECTED_FAMILY_TAGS == cm.PROTECTED_FAMILY_TAGS
        assert "weather_logit_blend_v1" in mca.PROTECTED_FAMILY_TAGS

    def test_no_rule_acts_on_a_family_row(self):
        actions = mca.collect_actions(self._registry(self.FAMILY), now=datetime.now(UTC))
        assert actions == []

    def test_control_the_same_rows_untagged_are_trimmed_archived_and_deleted(self):
        actions = mca.collect_actions(self._registry(["weather_challenger"]), now=datetime.now(UTC))
        by_rule = {a.rule: {x.name for x in actions if x.rule == a.rule} for a in actions}
        assert by_rule["failed"] == {"wx_failed"}
        assert by_rule["deprecated"] == {"wx_retired"}
        assert len(by_rule["experimental"]) == 12 - mca.EXPERIMENTAL_KEEP_TOP_N
