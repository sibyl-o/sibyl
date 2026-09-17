"""Managed counting is one state+receipt transaction, across real processes."""

import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from sibyl.learning.durable_settlement import DurableSettlementBus
from sibyl.learning.model_tracker import PerModelTracker
from sibyl.learning.settlement_bus import SettlementEvent


def event(name="prediction-1", side_known=True):
    return SettlementEvent(
        "KXTEST",
        0.6,
        True,
        40,
        "yes",
        "weather",
        datetime(2026, 9, 17, tzinfo=UTC),
        prediction_id=name,
        side_known=side_known,
    )


def store_at(tmp_path):
    from sibyl.learning.local_effect_store import LocalEffectStore

    return LocalEffectStore(tmp_path / "effects.sqlite")


def fresh(tmp_path):
    store = store_at(tmp_path)
    legacy = tmp_path / "weather.json"
    journal = tmp_path / "initial.sqlite"
    manifest = store.plan_baseline("weather", legacy, [journal])
    assert manifest["mode"] == "empty"
    store.import_baseline(manifest)
    return store


def tracker(store, tmp_path):
    return PerModelTracker(
        persist_path=tmp_path / "weather.json", effect_store=store, effect_owner="weather"
    )


def bus_at(tmp_path, sub, name="a", scope=None):
    bus = DurableSettlementBus(
        tmp_path / f"{name}.sqlite", scope=scope or f"book/{name}", domains=["weather"]
    )
    bus.subscribe(sub, subscriber_id="model-tracker/v1")
    return bus


def test_managed_tracker_queries_latest_shared_state_and_counts_scopes_separately(tmp_path):
    store = fresh(tmp_path)
    reader, first, second = [tracker(store, tmp_path) for _ in range(3)]
    assert reader.get_metrics("weather") is None
    for name, sub in (("a", first), ("b", second)):
        bus = bus_at(tmp_path, sub, name)
        try:
            bus.publish(event())
            bus.replay_pending()
            assert bus.stats()["durable_pending"] == 0
        finally:
            bus.stop()
    # Same legacy contract/time and prediction, two book contributions.
    assert reader.get_metrics("weather").n_predictions == 2
    assert reader.all_metrics()["weather"].realized_pnl_cents == 80
    assert reader.brier_score("weather") == pytest.approx(0.16)
    assert reader.accuracy("weather") == 1
    assert reader.delivery_status == "managed_ready"
    with pytest.raises(RuntimeError, match="context"):
        reader.on_settlement(event())
    with pytest.raises(RuntimeError, match="context"):
        reader.on_settlement_durable(event())


CHILD = r"""
import os,sys,time
from pathlib import Path
from datetime import datetime,UTC
from sibyl.learning.local_effect_store import LocalEffectStore
from sibyl.learning.model_tracker import PerModelTracker
from sibyl.learning.durable_settlement import DurableSettlementBus
from sibyl.learning.settlement_bus import SettlementEvent
root=Path(sys.argv[1]);name=sys.argv[2];scope=sys.argv[3];crash=sys.argv[4]=='crash'
class Tracker(PerModelTracker):
 def on_settlement_delivery(self,event,context):
  result=super().on_settlement_delivery(event,context)
  if crash and result is True: os._exit(71)
  return result
sub=Tracker(persist_path=root/'weather.json',effect_store=LocalEffectStore(root/'effects.sqlite'),effect_owner='weather')
bus=DurableSettlementBus(root/(name+'.sqlite'),scope=scope,domains=['weather'])
bus.subscribe(sub,subscriber_id='model-tracker/v1')
event=SettlementEvent('KXTEST',.6,True,40,'yes','weather',datetime(2026,9,17,tzinfo=UTC),prediction_id='prediction-1')
bus.publish(event)
(root/(name+'.ready')).touch()
while not (root/'go').exists(): time.sleep(.01)
bus.replay_pending()
assert bus.stats()['durable_pending']==0
bus.stop()
"""


def spawn(tmp_path, name, scope, crash=False):
    return subprocess.Popen(
        [sys.executable, "-c", CHILD, str(tmp_path), name, scope, "crash" if crash else "normal"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=os.environ.copy(),
    )


def release(tmp_path, processes):
    import time

    deadline = time.monotonic() + 15
    while not all((tmp_path / f"{name}.ready").exists() for name in processes):
        if time.monotonic() > deadline or any(p.poll() is not None for p in processes.values()):
            for p in processes.values():
                p.kill()
            pytest.fail(str({name: p.communicate() for name, p in processes.items()}))
        time.sleep(0.01)
    (tmp_path / "go").touch()


@pytest.mark.parametrize("same_scope", [False, True])
def test_two_process_books_serialize_state_and_canonical_receipt(tmp_path, same_scope):
    store = fresh(tmp_path)
    reader = tracker(store, tmp_path)
    processes = {
        name: spawn(tmp_path, name, "book/a" if same_scope else f"book/{name}")
        for name in ("a", "b")
    }
    release(tmp_path, processes)
    for p in processes.values():
        out, err = p.communicate(timeout=20)
        assert p.returncode == 0, (out, err)
    assert reader.get_metrics("weather").n_predictions == (1 if same_scope else 2)
    assert reader.get_metrics("weather").realized_pnl_cents == (40 if same_scope else 80)


def test_process_crash_after_effect_commit_before_bus_receipt_replays_once(tmp_path):
    store = fresh(tmp_path)
    child = spawn(tmp_path, "a", "book/a", True)
    release(tmp_path, {"a": child})
    out, err = child.communicate(timeout=20)
    assert child.returncode == 71, (out, err)
    with sqlite3.connect(tmp_path / "a.sqlite") as conn:
        assert conn.execute("SELECT done FROM deliveries").fetchone()[0] == 0
    restored = tracker(store, tmp_path)
    assert restored.get_metrics("weather").n_predictions == 1
    bus = bus_at(tmp_path, restored)
    try:
        bus.replay_pending()
        assert bus.stats()["durable_pending"] == 0
        assert restored.get_metrics("weather").n_predictions == 1
    finally:
        bus.stop()


def test_managed_unknown_side_persists_money_without_probability_stats(tmp_path):
    store = fresh(tmp_path)
    sub = tracker(store, tmp_path)
    bus = bus_at(tmp_path, sub)
    try:
        bus.publish(event(side_known=False))
        bus.replay_pending()
        assert sub.get_metrics("weather").realized_pnl_cents == 40
        assert sub.get_metrics("weather").n_predictions == 0
    finally:
        bus.stop()


def test_legacy_baseline_exact_classification_holds_unknown_history(tmp_path):
    store = store_at(tmp_path)
    legacy = tmp_path / "weather.json"
    old = PerModelTracker(persist_path=legacy)
    old.on_settlement(event("included"))
    original = legacy.read_bytes()
    bus = bus_at(tmp_path, object())
    for name in ("included", "excluded", "unknown"):
        bus.publish(event(name))
    bus.stop()
    plan = store.plan_baseline("weather", legacy, [tmp_path / "a.sqlite"])
    assert legacy.read_bytes() == original
    assert plan["mode"] == "classified"
    assert len(plan["operations"]) == 3
    for op in plan["operations"]:
        op["classification"] = {"included": "included", "excluded": "excluded"}.get(
            op["prediction_id"], "unknown"
        )
    store.import_baseline(plan)
    sub = tracker(store, tmp_path)
    bus = bus_at(tmp_path, sub)
    try:
        bus.replay_pending()
        assert bus.stats()["durable_pending"] == 1
        assert sub.get_metrics("weather").n_predictions == 2
        assert sub.get_metrics("weather").realized_pnl_cents == 80
        bus.publish(event("unseen-historical-pg"))
        bus.replay_pending()
        assert bus.stats()["durable_pending"] == 2
        assert sub.get_metrics("weather").n_predictions == 2
        assert legacy.read_bytes() == original
    finally:
        bus.stop()


def test_empty_baseline_refuses_pending_legacy_proof_and_changed_source(tmp_path):
    store = store_at(tmp_path)
    bus = bus_at(tmp_path, object())
    bus.publish(event())
    bus.stop()
    legacy = tmp_path / "weather.json"
    plan = store.plan_baseline("weather", legacy, [tmp_path / "a.sqlite"])
    assert plan["mode"] == "classified"
    forged = {**plan, "mode": "empty"}
    with pytest.raises(ValueError):
        store.import_baseline(forged)
    old = PerModelTracker(persist_path=legacy)
    old.on_settlement(event())
    plan = store.plan_baseline("weather", legacy, [tmp_path / "a.sqlite"])
    old.on_settlement(replace(event(), contract_id="another"))
    with pytest.raises(ValueError, match="source|digest"):
        store.import_baseline(plan)


def test_uninitialized_managed_owner_holds_and_legacy_status_is_truthful(tmp_path):
    store = store_at(tmp_path)
    sub = tracker(store, tmp_path)
    assert sub.delivery_status == "held_baseline_required"
    bus = bus_at(tmp_path, sub)
    try:
        bus.publish(event())
        bus.replay_pending()
        assert bus.stats()["durable_pending"] == 1
        assert not (tmp_path / "weather.json").exists()
    finally:
        bus.stop()
    assert PerModelTracker().delivery_status == "legacy_at_least_once"


def test_actual_snapshot_reader_uses_shared_store_not_stale_json(tmp_path):
    store = fresh(tmp_path)
    sub = tracker(store, tmp_path)
    bus = bus_at(tmp_path, sub)
    try:
        bus.publish(event())
        bus.replay_pending()
    finally:
        bus.stop()
    # A stale legacy mirror must not replace the authoritative managed owner.
    (tmp_path / "weather.json").write_text(json.dumps(PerModelTracker().to_state()))
    script = Path(__file__).resolve().parents[3] / "scripts/walkforward_snapshot.py"
    spec = importlib.util.spec_from_file_location("managed_snapshot", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    output = tmp_path / "snapshots"
    assert (
        module.main(
            ["--tracker-dir", str(tmp_path), "--output-dir", str(output), "--week", "2026-W38"]
        )
        == 0
    )
    rows = json.loads((output / "weather.json").read_text())
    assert rows[0]["n_predictions"] == 1
    assert rows[0]["realized_pnl_cents"] == 40


def test_factory_explicit_claim_and_default_join_hold_visibly(
    tmp_path, monkeypatch, close_factory_scoreboard_workers
):
    import sibyl.db
    from sibyl.cli.factory import create_settlement_subscribers

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        sibyl.db, "get_db", lambda: (_ for _ in ()).throw(RuntimeError("no DB in fixture"))
    )
    monkeypatch.delenv("SIBYL_MODEL_TRACKER_MODE", raising=False)
    first, subs = create_settlement_subscribers(
        ["weather"], enable_pg_bus=False, book_scope="legacy"
    )
    try:
        assert (
            next(s for s in subs if isinstance(s, PerModelTracker)).delivery_status
            == "legacy_at_least_once"
        )
    finally:
        first.stop()
    monkeypatch.setenv("SIBYL_MODEL_TRACKER_MODE", "managed")
    second, subs = create_settlement_subscribers(
        ["weather"], enable_pg_bus=False, book_scope="managed"
    )
    try:
        assert (
            next(s for s in subs if isinstance(s, PerModelTracker)).delivery_status
            == "held_baseline_required"
        )
    finally:
        second.stop()
    monkeypatch.delenv("SIBYL_MODEL_TRACKER_MODE")
    third, subs = create_settlement_subscribers(["weather"], enable_pg_bus=False, book_scope="join")
    try:
        tracker = next(s for s in subs if isinstance(s, PerModelTracker))
        assert tracker.delivery_status == "held_baseline_required"
        third.publish(event())
        third.replay_pending()
        assert third._local_bus.stats()["durable_pending"] > 0
        assert not (tmp_path / "data/per_model_tracker/weather.json").exists()
    finally:
        third.stop()


def test_empty_plan_requires_whole_provided_journal_to_be_empty(tmp_path):
    store = store_at(tmp_path)
    bus = DurableSettlementBus(tmp_path / "old.sqlite", scope="book/a", domains=["weather"])
    bus.subscribe(object(), subscriber_id="some-old-role")
    bus.publish(event())
    bus.stop()
    manifest = store.plan_baseline("weather", tmp_path / "weather.json", [tmp_path / "old.sqlite"])
    assert manifest["mode"] == "classified"


@pytest.mark.parametrize("corrupt", [False, True])
def test_snapshot_refuses_stale_legacy_fallback_when_claim_held_or_unreadable(tmp_path, corrupt):
    store = store_at(tmp_path)
    legacy = PerModelTracker(persist_path=tmp_path / "weather.json")
    legacy.on_settlement(event())
    tracker(store, tmp_path)
    if corrupt:
        (tmp_path / "effects.sqlite").write_bytes(b"not a database")
    script = Path(__file__).resolve().parents[3] / "scripts/walkforward_snapshot.py"
    spec = importlib.util.spec_from_file_location("held_snapshot", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    output = tmp_path / "snapshots"
    assert (
        module.main(
            ["--tracker-dir", str(tmp_path), "--output-dir", str(output), "--week", "2026-W38"]
        )
        == 1
    )
    assert not output.exists()


def test_baseline_cli_plan_is_read_only_then_explicit_import(tmp_path):
    script = Path(__file__).resolve().parents[3] / "scripts/tracker_effect_baseline.py"
    manifest = tmp_path / "plan.json"
    planned = subprocess.run(
        [
            sys.executable,
            str(script),
            "plan",
            "--owner",
            "weather",
            "--legacy",
            str(tmp_path / "weather.json"),
            "--journal",
            str(tmp_path / "empty.sqlite"),
            "--output",
            str(manifest),
        ],
        capture_output=True,
        timeout=15,
    )
    assert planned.returncode == 0, planned.stderr
    assert sorted(p.name for p in tmp_path.iterdir()) == ["plan.json"]
    imported = subprocess.run(
        [
            sys.executable,
            str(script),
            "import",
            "--store",
            str(tmp_path / "effects.sqlite"),
            "--manifest",
            str(manifest),
        ],
        capture_output=True,
        timeout=15,
    )
    assert imported.returncode == 0, imported.stderr
    assert store_at(tmp_path).status("weather") == "managed_ready"


def test_existing_legacy_instance_cannot_write_after_managed_claim(tmp_path):
    legacy = tmp_path / "weather.json"
    old = PerModelTracker(persist_path=legacy)
    old.on_settlement(event())
    before = legacy.read_bytes()
    store = store_at(tmp_path)
    tracker(store, tmp_path)  # claim held, no automatic history import
    with pytest.raises(RuntimeError, match="context|managed"):
        old.on_settlement(event("later"))
    with pytest.raises(RuntimeError, match="context|managed"):
        PerModelTracker().save(legacy)
    assert legacy.read_bytes() == before
    bus = bus_at(tmp_path, old)
    try:
        bus.publish(event("later"))
        bus.replay_pending()
        assert old.delivery_status == "held_baseline_required"
        assert bus.stats()["durable_pending"] == 1
        assert legacy.read_bytes() == before
    finally:
        bus.stop()


def test_payload_conflict_stays_pending_without_changing_shared_state(tmp_path):
    store = fresh(tmp_path)
    sub = tracker(store, tmp_path)
    for name, value in (("first", 40), ("conflict", 900)):
        bus = bus_at(tmp_path, sub, name, scope="same-book")
        try:
            bus.publish(replace(event(), realized_pnl_cents=value))
            bus.replay_pending()
            assert bus.stats()["durable_pending"] == int(name == "conflict")
        finally:
            bus.stop()
    assert sub.get_metrics("weather").realized_pnl_cents == 40
    assert sub.get_metrics("weather").n_predictions == 1


def test_busy_store_holds_then_retry_completes_without_poisoning_candidate(tmp_path):
    store = fresh(tmp_path)
    sub = tracker(store, tmp_path)
    bus = bus_at(tmp_path, sub)
    try:
        bus.publish(event())
        with sqlite3.connect(store.path) as lock:
            lock.execute("BEGIN IMMEDIATE")
            bus.replay_pending()
            assert bus.stats()["durable_pending"] == 1
            assert sub.delivery_status == "managed_ready"
            assert sub.get_metrics("weather") is None
        bus.replay_pending()
        assert bus.stats()["durable_pending"] == 0
        assert sub.get_metrics("weather").n_predictions == 1
    finally:
        bus.stop()


def test_reimport_baseline_preserves_accumulated_state_and_known_decisions(tmp_path):
    store = store_at(tmp_path)
    legacy = tmp_path / "weather.json"
    old = PerModelTracker(persist_path=legacy)
    old.on_settlement(event("included"))
    bus = bus_at(tmp_path, object())
    bus.publish(event("excluded"))
    bus.stop()
    plan = store.plan_baseline("weather", legacy, [tmp_path / "a.sqlite"])
    plan["operations"][0]["classification"] = "excluded"
    store.import_baseline(plan)
    sub = tracker(store, tmp_path)
    bus = bus_at(tmp_path, sub)
    try:
        bus.replay_pending()
        assert sub.get_metrics("weather").n_predictions == 2
        store.import_baseline(plan)
        assert sub.get_metrics("weather").n_predictions == 2
        plan["operations"][0]["classification"] = "included"
        with pytest.raises(ValueError, match="change classified"):
            store.import_baseline(plan)
        assert sub.get_metrics("weather").n_predictions == 2
    finally:
        bus.stop()


@pytest.mark.parametrize("bad", [{}, {"domains": {"weather": {"n_predictions": "bad"}}}])
def test_baseline_planner_refuses_malformed_legacy_state(tmp_path, bad):
    from sibyl.learning.local_effect_store import LocalEffectStore

    legacy = tmp_path / "weather.json"
    legacy.write_text(json.dumps(bad))
    with pytest.raises((ValueError, KeyError)):
        LocalEffectStore.plan_baseline("weather", legacy, [tmp_path / "empty.sqlite"])
    assert not (tmp_path / "effects.sqlite").exists()


def test_baseline_refuses_nonnumeric_metrics_before_claiming_owner(tmp_path):
    from sibyl.learning.local_effect_store import LocalEffectStore

    old = PerModelTracker()
    old.on_settlement(event())
    state = old.to_state()
    state["domains"]["weather"]["brier_sum"] = "corrupt"
    legacy = tmp_path / "weather.json"
    legacy.write_text(json.dumps(state))
    with pytest.raises(ValueError, match="state|metric"):
        LocalEffectStore.plan_baseline("weather", legacy, [tmp_path / "empty.sqlite"])


def test_load_reader_joins_managed_claim_and_refuses_held_stale_json(tmp_path):
    from sibyl.learning.local_effect_store import BaselineRequired

    legacy = tmp_path / "weather.json"
    old = PerModelTracker(persist_path=legacy)
    old.on_settlement(event())
    store = store_at(tmp_path)
    manifest = store.plan_baseline("weather", legacy, [tmp_path / "empty.sqlite"])
    tracker(store, tmp_path)
    with pytest.raises(BaselineRequired):
        PerModelTracker.load(legacy)
    store.import_baseline(manifest)
    loaded = PerModelTracker.load(legacy)
    assert loaded.delivery_status == "managed_classified_only"
    assert loaded.get_metrics("weather").n_predictions == 1
    legacy.write_text(json.dumps(PerModelTracker().to_state()))
    assert loaded.get_metrics("weather").n_predictions == 1
    assert PerModelTracker.load(legacy).get_metrics("weather").n_predictions == 1


def test_owner_claim_waits_for_legacy_writer_lock_across_processes(tmp_path):
    import time

    from sibyl.learning.local_effect_store import LocalEffectStore, ownership_lock

    legacy = tmp_path / "weather.json"
    code = """
import sys
from pathlib import Path
from sibyl.learning.local_effect_store import LocalEffectStore
root=Path(sys.argv[1])
store=LocalEffectStore(root/'effects.sqlite')
(root/'claim-ready').touch()
store.register_owner('weather',root/'weather.json')
"""
    with ownership_lock(legacy):
        child = subprocess.Popen(
            [sys.executable, "-c", code, str(tmp_path)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            deadline = time.monotonic() + 10
            while not (tmp_path / "claim-ready").exists():
                assert time.monotonic() < deadline
                assert child.poll() is None
                time.sleep(0.01)
            with pytest.raises(subprocess.TimeoutExpired):
                child.wait(timeout=0.1)
            # Simulate completion of the legacy atomic replace while owning lock.
            legacy.write_text(json.dumps(PerModelTracker().to_state()))
        except BaseException:
            child.kill()
            child.communicate()
            raise
    out, err = child.communicate(timeout=10)
    assert child.returncode == 0, (out, err)
    assert LocalEffectStore.inspect_owners(tmp_path / "effects.sqlite")["weather"]["mode"] == "held"
    with pytest.raises(RuntimeError, match="managed"):
        PerModelTracker().save(legacy)


def test_corrupt_ready_metadata_is_not_reported_as_baseline_hold(tmp_path):
    store = fresh(tmp_path)
    with sqlite3.connect(store.path) as conn:
        conn.execute("UPDATE owners SET state=NULL WHERE owner='weather'")
    with pytest.raises(ValueError, match="state|metadata"):
        store.status("weather")
    with pytest.raises(ValueError, match="state|metadata"):
        store.read_state("weather")
