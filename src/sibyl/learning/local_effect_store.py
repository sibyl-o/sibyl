"""Transactional local tracker state and canonical applied-operation receipts.

Owner partitions are shared domain sets, not books. Imports classify exact legacy
operations; no timestamp, rowid or weak seen key authorizes unknown history.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import math
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from sibyl.learning.settlement_delivery_context import SettlementDeliveryContext


class BaselineRequired(RuntimeError):
    """No proved baseline/classification permits this owner or operation."""


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(value: Any) -> str:
    return hashlib.sha256(_json(value).encode()).hexdigest()


def _empty_state() -> dict[str, Any]:
    return {
        "domains": {},
        "seen": [],
        "prior_strength": 5.0,
        "accuracy_alert_threshold": 0.4,
        "min_predictions_for_alert": 20,
    }


@contextmanager
def ownership_lock(legacy_path: Path) -> Iterator[None]:
    """Serialize updated legacy writers against the durable ownership claim."""
    legacy_path.parent.mkdir(parents=True, exist_ok=True)
    with legacy_path.with_suffix(".ownership.lock").open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _state(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict) or not isinstance(value.get("domains"), dict):
        raise ValueError("invalid tracker state object")
    seen = value.get("seen", [])
    if not isinstance(seen, list) or any(not isinstance(key, str) for key in seen):
        raise ValueError("invalid tracker state seen keys")
    for key in ("prior_strength", "accuracy_alert_threshold", "min_predictions_for_alert"):
        number = value.get(key, 0)
        if (
            not isinstance(number, (int, float))
            or isinstance(number, bool)
            or not math.isfinite(number)
            or number < 0
        ):
            raise ValueError("invalid tracker state configuration")
    for domain, metrics in value["domains"].items():
        if not isinstance(domain, str) or not isinstance(metrics, dict):
            raise ValueError("invalid tracker state domain")
        if metrics.get("domain") != domain:
            raise ValueError("invalid tracker state domain identity")
        for key in ("n_predictions", "n_correct", "realized_pnl_cents"):
            if type(metrics.get(key)) is not int:
                raise ValueError("invalid tracker state integer metric")
        if not 0 <= metrics["n_correct"] <= metrics["n_predictions"]:
            raise ValueError("invalid tracker state counts")
        for key in ("brier_sum", "alpha", "beta"):
            number = metrics.get(key)
            if (
                not isinstance(number, (int, float))
                or isinstance(number, bool)
                or not math.isfinite(number)
                or number < 0
            ):
                raise ValueError("invalid tracker state numeric metric")
    return value


class LocalEffectStore:
    """Operation-scoped connections; SQLite serializes competing local books."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connection() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, 1):
                raise ValueError("unsupported local effect store schema")
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS owners (
                  owner TEXT PRIMARY KEY, legacy_path TEXT NOT NULL,
                  mode TEXT NOT NULL DEFAULT 'held', baseline_digest TEXT,
                  state TEXT, revision INTEGER NOT NULL DEFAULT 0);
                CREATE UNIQUE INDEX IF NOT EXISTS owner_legacy_path ON owners(legacy_path);
                CREATE TABLE IF NOT EXISTS operations (
                  owner TEXT NOT NULL, scope TEXT NOT NULL, event_key TEXT NOT NULL,
                  channel TEXT NOT NULL, target TEXT NOT NULL, digest TEXT NOT NULL,
                  classification TEXT NOT NULL, applied INTEGER NOT NULL DEFAULT 0,
                  PRIMARY KEY(owner, scope, event_key, channel, target));
                PRAGMA user_version=1;
            """)

    @contextmanager
    def _connection(self):
        conn = sqlite3.connect(self.path, timeout=1)
        try:
            conn.execute("PRAGMA synchronous=FULL")
            yield conn
        finally:
            conn.close()

    def register_owner(self, owner: str, legacy_path: Path) -> None:
        if not owner or any(c not in "abcdefghijklmnopqrstuvwxyz0123456789_" for c in owner):
            raise ValueError("owner must be an explicit sorted domain-set key")
        legacy_path = legacy_path.resolve()
        if self.path.resolve() != legacy_path.parent / "effects.sqlite":
            raise ValueError("managed store must be effects.sqlite beside legacy state")
        path = str(legacy_path)
        with ownership_lock(legacy_path), self._connection() as conn, conn:
            conn.execute(
                "INSERT OR IGNORE INTO owners(owner,legacy_path) VALUES (?,?)", (owner, path)
            )
            registered = conn.execute(
                "SELECT legacy_path FROM owners WHERE owner=?", (owner,)
            ).fetchone()
            if registered is None or registered[0] != path:
                raise ValueError("effect owner legacy path conflict")

    @staticmethod
    def inspect_owners(path: Path) -> dict[str, dict[str, Any]]:
        """Read-only discovery for factory and the actual snapshot reader."""
        if not path.exists():
            return {}
        conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            if conn.execute("PRAGMA user_version").fetchone()[0] != 1:
                raise ValueError("unsupported local effect store schema")
            owners = {}
            for row in conn.execute("SELECT owner,legacy_path,mode,state,revision FROM owners"):
                if row[2] not in ("held", "empty", "classified") or (
                    (row[2] == "held") != (row[3] is None)
                ):
                    raise ValueError("invalid managed owner state metadata")
                owners[row[0]] = {
                    "legacy_path": row[1],
                    "mode": row[2],
                    "state": _state(json.loads(row[3])) if row[3] is not None else None,
                    "revision": row[4],
                }
            return owners
        finally:
            conn.close()

    def status(self, owner: str) -> str:
        row = self.inspect_owners(self.path).get(owner)
        if row is None or row["mode"] == "held":
            return "held_baseline_required"
        return "managed_ready" if row["mode"] == "empty" else "managed_classified_only"

    def read_state(self, owner: str) -> dict[str, Any]:
        row = self.inspect_owners(self.path).get(owner)
        if row is None or row["state"] is None:
            raise BaselineRequired(f"tracker owner {owner}: baseline required")
        return _state(row["state"])

    @staticmethod
    def plan_baseline(owner: str, legacy_path: Path, journal_paths: list[Path]) -> dict[str, Any]:
        """Read-only inventory. Every historical operation starts UNKNOWN."""
        if not journal_paths:
            raise ValueError("explicit journal inventory is required")
        legacy_path = legacy_path.resolve()
        raw = legacy_path.read_bytes() if legacy_path.exists() else None
        state = json.loads(raw) if raw is not None else _empty_state()
        # Parse/validate using the actual tracker serialization without model loads.
        from sibyl.learning.model_tracker import PerModelTracker

        PerModelTracker.from_state(_state(state))
        operations: dict[tuple[str, str, str, str], dict[str, Any]] = {}
        journals = sorted({str(p.resolve()) for p in journal_paths})
        counts: dict[str, int] = {}
        for path in journals:
            counts[path] = 0
            if not Path(path).exists():
                continue
            conn = sqlite3.connect(Path(path).as_uri() + "?mode=ro", uri=True)
            try:
                scope = conn.execute("SELECT scope FROM metadata").fetchone()[0]
                counts[path] = conn.execute("SELECT count(*) FROM events").fetchone()[0]
                rows = conn.execute(
                    "SELECT d.event_key,d.channel,d.target,e.payload FROM deliveries d "
                    "JOIN events e USING(event_key) WHERE d.target='model-tracker/v1'"
                ).fetchall()
                for key, channel, target, payload in rows:
                    value = json.loads(payload)
                    op = {
                        "scope": scope,
                        "event_key": key,
                        "channel": channel,
                        "target_id": target,
                        "payload_digest": _digest(value),
                        "prediction_id": value.get("prediction_id"),
                        "classification": "unknown",
                    }
                    identity = (scope, key, channel, target)
                    if identity in operations and operations[identity] != op:
                        raise ValueError("journal operation payload conflict")
                    operations[identity] = op
            finally:
                conn.close()
        ordered = [operations[key] for key in sorted(operations)]
        return {
            "schema_version": 1,
            "owner": owner,
            "legacy_path": str(legacy_path),
            "source_digest": hashlib.sha256(raw).hexdigest() if raw is not None else None,
            "journal_paths": journals,
            "inventory_digest": _digest([ordered, counts]),
            "mode": "empty" if raw is None and not any(counts.values()) else "classified",
            "operations": ordered,
        }

    def import_baseline(self, manifest: dict[str, Any]) -> None:
        """Explicit offline import; never run by factory or a callback.

        All listed journals and the source are re-read to reject stale plans.
        Classified owners never accept an unlisted operation automatically.
        Re-import can classify unknown keys but cannot replace accumulated state.
        """
        if manifest.get("schema_version") != 1 or manifest.get("mode") not in (
            "empty",
            "classified",
        ):
            raise ValueError("invalid baseline manifest schema/mode")
        owner = manifest["owner"]
        source = Path(manifest["legacy_path"])
        current = self.plan_baseline(owner, source, [Path(p) for p in manifest["journal_paths"]])
        if current["source_digest"] != manifest["source_digest"]:
            raise ValueError("baseline source digest changed")
        if current["inventory_digest"] != manifest["inventory_digest"]:
            raise ValueError("baseline journal inventory changed")
        if manifest["mode"] == "empty" and current["mode"] != "empty":
            raise ValueError("empty baseline requires no legacy source or operations")
        proposed = manifest["operations"]
        actual = current["operations"]
        if len(proposed) != len(actual):
            raise ValueError("baseline operation inventory mismatch")
        for incoming, expected in zip(proposed, actual, strict=True):
            normalized = {**incoming, "classification": "unknown"}
            if normalized != expected or incoming["classification"] not in (
                "included",
                "excluded",
                "unknown",
            ):
                raise ValueError("invalid exact operation classification")
            if incoming["classification"] == "included" and current["source_digest"] is None:
                raise ValueError("included operation requires an existing baseline source")
        raw = source.read_bytes() if source.exists() else None
        if (hashlib.sha256(raw).hexdigest() if raw is not None else None) != manifest[
            "source_digest"
        ]:
            raise ValueError("baseline source digest changed during import")
        state = json.loads(raw) if raw is not None else _empty_state()
        # A source-less classified baseline and a source-less empty baseline differ.
        baseline_digest = _digest(
            [manifest["mode"], manifest["source_digest"], str(source.resolve())]
        )
        self.register_owner(owner, source)
        # Claim blocks updated legacy writers. Revalidate after that boundary.
        claimed_raw = source.read_bytes() if source.exists() else None
        if claimed_raw != raw:
            raise ValueError("baseline source changed before ownership claim")
        with self._connection() as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT mode,baseline_digest FROM owners WHERE owner=?", (owner,)
            ).fetchone()
            if existing[0] != "held" and (
                existing[0] != manifest["mode"] or existing[1] != baseline_digest
            ):
                raise ValueError("cannot replace managed baseline")
            if existing[0] == "held":
                conn.execute(
                    "UPDATE owners SET mode=?,baseline_digest=?,state=? WHERE owner=?",
                    (manifest["mode"], baseline_digest, _json(state), owner),
                )
            for op in proposed:
                identity = (owner, op["scope"], op["event_key"], op["channel"], op["target_id"])
                old = conn.execute(
                    "SELECT digest,classification,applied FROM operations "
                    "WHERE owner=? AND scope=? AND event_key=? AND channel=? AND target=?",
                    identity,
                ).fetchone()
                decision = op["classification"]
                if old is not None:
                    if old[0] != op["payload_digest"] or (
                        old[1] != "unknown" and decision not in (old[1], "unknown")
                    ):
                        raise ValueError("cannot change classified/applied operation")
                    if decision == "unknown":
                        continue
                conn.execute(
                    "INSERT INTO operations VALUES (?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(owner,scope,event_key,channel,target) DO UPDATE SET "
                    "classification=excluded.classification,"
                    "applied=MAX(operations.applied,excluded.applied)",
                    (*identity, op["payload_digest"], decision, int(decision == "included")),
                )

    def apply(
        self,
        owner: str,
        context: SettlementDeliveryContext,
        reducer: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> dict[str, Any]:
        if context.schema_version != 1 or context.recipient_generation is not None:
            raise ValueError("unsupported effect context/generation")
        identity = (owner, *context.operation_key)
        with self._connection() as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT mode,state FROM owners WHERE owner=?", (owner,)).fetchone()
            if row is None or row[0] == "held":
                raise BaselineRequired(f"tracker owner {owner}: baseline required")
            if row[0] not in ("empty", "classified"):
                raise ValueError("invalid managed owner baseline mode")
            prior = conn.execute(
                "SELECT digest,classification,applied FROM operations "
                "WHERE owner=? AND scope=? AND event_key=? AND channel=? AND target=?",
                identity,
            ).fetchone()
            if prior is not None and prior[0] != context.payload_digest:
                raise ValueError("canonical effect operation payload conflict")
            if prior is not None and prior[2]:
                return _state(json.loads(row[1]))
            if row[0] == "classified" and (prior is None or prior[1] != "excluded"):
                raise BaselineRequired(
                    f"tracker owner {owner}: exact operation remains unclassified"
                )
            state = _state(reducer(_state(json.loads(row[1]))))
            conn.execute(
                "UPDATE owners SET state=?,revision=revision+1 WHERE owner=?", (_json(state), owner)
            )
            conn.execute(
                "INSERT INTO operations VALUES (?,?,?,?,?,?,?,1) "
                "ON CONFLICT(owner,scope,event_key,channel,target) DO UPDATE SET applied=1",
                (*identity, context.payload_digest, "excluded"),
            )
            return state
