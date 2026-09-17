"""Runtime proof must cover declared books and the independently observed fleet."""

import json
import os
from datetime import UTC, datetime, timedelta

import pytest

from sibyl.supervisor import domain_control

NOW = datetime(2026, 9, 16, 12, tzinfo=UTC)


def process(proc, pid, start="100", args=None):
    (proc / "sys/kernel/random").mkdir(parents=True, exist_ok=True)
    (proc / "sys/kernel/random/boot_id").write_text("boot-a")
    (proc / "mounts").write_text("proc /proc proc rw 0 0\n")
    root = proc / str(pid)
    root.mkdir(exist_ok=True)
    # /proc/stat field 22 = process start ticks, after comm + fields 3..21.
    (root / "stat").write_text(f"{pid} (sibyl test) S " + "0 " * 18 + start + " 0")
    (root / "cmdline").write_bytes(
        b"\0".join(a.encode() for a in (args or ["/venv/bin/sibyl", "run", "--paper"]))
    )
    return root


def setup_book(tmp_path, name="nfl", *, pid=None, domains=None):
    from sibyl.supervisor.runtime_receipts import RuntimeReceipt

    pid = pid or os.getpid()
    proc = tmp_path / "proc"
    process(proc, pid)
    book = str(tmp_path / f"paper_{name}_state.json")
    cfg = str(tmp_path / f"{name}.toml")
    expected = {
        "book_id": book,
        "config_path": cfg,
        "config_sha256": "a" * 64,
        "domains": domains or ["nfl"],
        "mode": "paper",
    }
    directory = tmp_path / "controls"
    directory.mkdir(exist_ok=True)
    manifest = directory / "expected_books.json"
    entries = json.loads(manifest.read_text())["books"] if manifest.exists() else []
    manifest.write_text(json.dumps({"schema_version": 1, "books": [*entries, expected]}))
    receipt = RuntimeReceipt(directory=directory, **expected, proc_root=proc)
    receipt.publish(now=NOW)
    return receipt, proc


def inventory(tmp_path, proc, now=NOW):
    from sibyl.supervisor.runtime_receipts import runtime_status

    return runtime_status(directory=tmp_path / "controls", proc_root=proc, now=now)


def test_absent_expected_process_cannot_shrink_required_cohort(tmp_path):
    receipt, proc = setup_book(tmp_path)
    receipt.path.unlink()
    (proc / str(os.getpid()) / "cmdline").write_bytes(b"unrelated\0")
    result = inventory(tmp_path, proc)
    assert result["inventory_complete"] is False
    assert any("missing_expected_book" in s for s in result["problems"])


def test_legacy_cli_daemon_without_receipt_blocks_confirmation(tmp_path):
    _, proc = setup_book(tmp_path)
    process(proc, 80001)
    result = inventory(tmp_path, proc)
    assert result["inventory_complete"] is False
    assert any("unregistered_process:80001" in s for s in result["problems"])


@pytest.mark.parametrize(
    "mutation", ["pid_reuse", "boot", "stale", "future", "malformed", "stopped"]
)
def test_invalid_runtime_evidence_is_refused(tmp_path, mutation):
    receipt, proc = setup_book(tmp_path)
    now = NOW
    if mutation == "pid_reuse":
        process(proc, os.getpid(), start="200")
    elif mutation == "boot":
        (proc / "sys/kernel/random/boot_id").write_text("boot-b")
    elif mutation == "stale":
        now += timedelta(seconds=61)
    elif mutation == "future":
        now -= timedelta(seconds=1)
    elif mutation == "malformed":
        receipt.path.write_text('{"pid":true}')
    else:
        receipt.publish(state="stopped", now=NOW)
    assert inventory(tmp_path, proc, now)["inventory_complete"] is False


def test_every_book_and_current_revision_required_for_pause(tmp_path):
    first, proc = setup_book(tmp_path, "nfl_a")
    second, _ = setup_book(tmp_path, "nfl_b")
    request = domain_control.request_pause("nfl", True, reason="test", directory=first.directory)
    first.observe_control(request, cancelled=True, now=NOW)
    first.publish(now=NOW)
    result = inventory(tmp_path, proc)
    assert result["inventory_complete"] is True
    assert result["controls"]["nfl"]["confirmed"] is False
    second.observe_control(request, cancelled=False, now=NOW)
    second.publish(now=NOW)
    assert inventory(tmp_path, proc)["controls"]["nfl"]["confirmed"] is False
    second.observe_control(request, cancelled=True, now=NOW)
    second.publish(now=NOW)
    assert inventory(tmp_path, proc)["controls"]["nfl"]["confirmed"] is True
    domain_control.request_pause("nfl", True, reason="new revision", directory=first.directory)
    assert inventory(tmp_path, proc)["controls"]["nfl"]["confirmed"] is False


def test_heartbeat_does_not_refresh_old_cancellation_observation(tmp_path):
    receipt, proc = setup_book(tmp_path)
    request = domain_control.request_pause("nfl", True, reason="test", directory=receipt.directory)
    receipt.observe_control(request, cancelled=True, now=NOW)
    receipt.publish(now=NOW + timedelta(seconds=61))
    assert (
        inventory(tmp_path, proc, NOW + timedelta(seconds=61))["controls"]["nfl"]["confirmed"]
        is False
    )


def test_duplicate_book_owner_and_config_mismatch_fail_closed(tmp_path):
    receipt, proc = setup_book(tmp_path)
    data = json.loads(receipt.path.read_text())
    data["instance_id"] = "b" * 32
    (receipt.path.parent / ("b" * 32 + ".json")).write_text(json.dumps(data))
    assert inventory(tmp_path, proc)["inventory_complete"] is False
    (receipt.path.parent / ("b" * 32 + ".json")).unlink()
    data["config_sha256"] = "b" * 64
    receipt.path.write_text(json.dumps(data))
    assert inventory(tmp_path, proc)["inventory_complete"] is False


def test_receipts_alone_never_establish_authority(tmp_path):
    receipt, proc = setup_book(tmp_path)
    (receipt.directory / "expected_books.json").unlink()
    result = inventory(tmp_path, proc)
    assert result["inventory_complete"] is False
    assert result["scope"] == "local_host_sibyl_run"


def test_brain_and_watcher_surface_missing_runtime_evidence(tmp_path, monkeypatch):
    from sibyl.architect.state_collector import StateCollector
    from sibyl.models.registry import ModelRegistry
    from sibyl.supervisor.config import SupervisorConfig
    from sibyl.supervisor.watcher import SupervisorWatcher

    monkeypatch.setenv("SIBYL_SUPERVISOR_CONTROL_DIR", str(tmp_path / "controls"))
    monkeypatch.setattr(ModelRegistry, "list_all", lambda *a, **k: [])
    snapshot = StateCollector(tmp_path).collect()
    assert snapshot.runtime["inventory_complete"] is False
    config = SupervisorConfig(
        state_path=str(tmp_path / "state.json"), log_path=str(tmp_path / "log.jsonl"), dry_run=True
    )
    summary = SupervisorWatcher(config, data_dir=str(tmp_path)).run_cycle()
    assert summary["runtime"]["inventory_complete"] is False
    assert "expected_books_unavailable_or_invalid" in summary["runtime"]["problems"]


@pytest.mark.parametrize("mismatch", [None, "hash", "identity", "coverage", "expectation_missing"])
def test_serving_requires_declared_content_identity_and_complete_loaded_evidence(
    tmp_path, mismatch
):
    receipt, proc = setup_book(tmp_path)
    expected_model = {"model_id": "nfl_v7", "version": 7, "artifact_sha256": "c" * 64}
    manifest = receipt.directory / "expected_books.json"
    data = json.loads(manifest.read_text())
    if mismatch != "expectation_missing":
        data["books"][0]["models"] = {"nfl": expected_model}
    manifest.write_text(json.dumps(data))
    loaded = {
        "artifact_complete": mismatch != "coverage",
        "artifact_sha256": "d" * 64 if mismatch == "hash" else "c" * 64,
        "requested": {"model_id": "wrong" if mismatch == "identity" else "nfl_v7", "version": 7},
    }
    receipt.publish(models={"nfl": loaded}, now=NOW)
    result = inventory(tmp_path, proc)
    assert result["serving"]["nfl"]["artifact_confirmed"] is (mismatch is None)
    assert result["serving"]["nfl"]["confirmed"] is False
    assert result["serving"]["nfl"]["reason"] == "effective_configuration_unattested"


def test_malformed_model_expectation_refuses_without_crashing_reader(tmp_path):
    receipt, proc = setup_book(tmp_path)
    manifest = receipt.directory / "expected_books.json"
    data = json.loads(manifest.read_text())
    data["books"][0]["models"] = []
    manifest.write_text(json.dumps(data))
    assert inventory(tmp_path, proc)["inventory_complete"] is False


def test_unsupported_paper_unit_in_kernel_census_blocks_confirmation(tmp_path):
    _, proc = setup_book(tmp_path)
    runner = process(proc, 80002, args=["python", "some_new_paper_runner.py"])
    (runner / "cgroup").write_text("0::/user.slice/sibyl-paper-new.service")
    result = inventory(tmp_path, proc)
    assert result["inventory_complete"] is False
    assert "unsupported_paper_process:80002" in result["problems"]


def test_unidentified_book_cannot_leave_permanently_invalid_receipt(tmp_path):
    from sibyl.supervisor.runtime_receipts import RuntimeReceipt

    with pytest.raises(ValueError, match="book identity"):
        RuntimeReceipt(
            directory=tmp_path,
            book_id="",
            config_path="",
            config_sha256="a" * 64,
            domains=["nfl"],
            mode="paper",
        ).publish()
    assert not list(tmp_path.rglob("*.json"))


def test_hidden_process_namespace_cannot_certify_visible_subset(tmp_path):
    _, proc = setup_book(tmp_path)
    (proc / "mounts").write_text("proc /proc proc rw,hidepid=2 0 0\n")
    result = inventory(tmp_path, proc)
    assert result["inventory_complete"] is False
    assert "process_visibility_restricted" in result["problems"]


def test_real_factory_override_cannot_be_certified_by_declared_config_hash(tmp_path):
    from sibyl.cli.factory import create_strategy
    from sibyl.config.schema import SibylConfig
    from sibyl.monitoring.config_adjuster import ConfigAdjuster
    from sibyl.supervisor.runtime_receipts import config_digest

    config = SibylConfig()
    config.monitor.enabled = True
    config.monitor.overrides_path = str(tmp_path / "overrides.json")
    config.strategies.directional.min_edge_cents = 5
    declared_digest = config_digest(config)
    ConfigAdjuster(config.monitor.overrides_path).set("min_edge_cents", 19)
    strategy = create_strategy("directional", config)
    assert strategy._config.min_edge_cents == 19
    assert config.strategies.directional.min_edge_cents == 5
    assert config_digest(config) == declared_digest

    receipt, proc = setup_book(tmp_path)
    manifest = receipt.directory / "expected_books.json"
    data = json.loads(manifest.read_text())
    data["books"][0]["config_sha256"] = declared_digest
    data["books"][0]["models"] = {
        "nfl": {"model_id": "nfl_v7", "version": 7, "artifact_sha256": "c" * 64}
    }
    manifest.write_text(json.dumps(data))
    receipt.publish(
        config_sha256=declared_digest,
        models={
            "nfl": {
                "artifact_complete": True,
                "artifact_sha256": "c" * 64,
                "requested": {"model_id": "nfl_v7", "version": 7},
            }
        },
        now=NOW,
    )
    result = inventory(tmp_path, proc)
    assert result["inventory_complete"] is True
    assert result["serving"]["nfl"]["confirmed"] is False
    assert result["serving"]["nfl"]["artifact_confirmed"] is True
    assert result["books"][0]["config_identity_scope"] == "declared_input"
    assert result["serving"]["nfl"]["reason"] == "effective_configuration_unattested"
