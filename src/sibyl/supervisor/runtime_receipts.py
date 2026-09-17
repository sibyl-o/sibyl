"""Local LiveTrader receipts checked against declared books and Linux processes.

This is point-in-time evidence, not a distributed lease or a venue-order audit.
An unreadable census or an absent expected-books declaration is unknown evidence.
"""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sibyl.supervisor.domain_control import (
    CONTROL_DOMAINS,
    _atomic_write,
    control_directory,
    read_request,
)

MAX_AGE_SECONDS = 60
_BOOK_FIELDS = ("book_id", "config_path", "config_sha256", "domains", "mode")


def config_digest(config: Any) -> str:
    """Hash declared input config, excluding later strategy/risk overrides."""
    from dataclasses import asdict

    declared = {key: value for key, value in asdict(config).items() if not key.startswith("_")}
    payload = json.dumps(declared, sort_keys=True, allow_nan=False, default=str)
    return hashlib.sha256(payload.encode()).hexdigest()


def process_identity(pid: int, *, proc_root: Path = Path("/proc")) -> dict[str, Any]:
    """Read kernel start ticks (not PID alone), rejecting exited/zombie processes."""
    boot = (proc_root / "sys/kernel/random/boot_id").read_text().strip()
    stat = (proc_root / str(pid) / "stat").read_text().rsplit(")", 1)[1].split()
    if not boot or len(stat) < 20 or stat[0] in {"Z", "X"}:
        raise ValueError("Process identity unavailable")
    return {"pid": pid, "boot_id": boot, "start_ticks": str(int(stat[19]))}


def _census(proc_root: Path) -> tuple[dict[int, dict[str, Any]], list[str]]:
    """Discover CLI traders independently of receipts; never print command lines."""
    found: dict[int, dict[str, Any]] = {}
    problems: list[str] = []
    try:
        entries = list(proc_root.iterdir())
        if not (proc_root / "sys/kernel/random/boot_id").is_file():
            raise OSError("No boot identity")
        mounts = [line.split() for line in (proc_root / "mounts").read_text().splitlines()]
        proc_mounts = [row for row in mounts if len(row) >= 4 and row[2] == "proc"]
        if not proc_mounts:
            raise OSError("No process visibility evidence")
        if any(
            option.startswith("hidepid=") and option != "hidepid=0"
            for row in proc_mounts
            for option in row[3].split(",")
        ):
            problems.append("process_visibility_restricted")
    except OSError:
        return {}, ["process_census_unavailable"]
    for path in entries:
        if not path.name.isdecimal():
            continue
        pid = int(path.name)
        try:
            args = path.joinpath("cmdline").read_bytes().decode().split("\0")
            # Entry-point binary, Python console script, or python -m sibyl.
            cli = any(
                Path(arg).name == "sibyl" and args[i + 1 : i + 2] == ["run"]
                for i, arg in enumerate(args[:3])
            )
            cgroup = path / "cgroup"
            groups = cgroup.read_text() if cgroup.exists() else ""
            paper_unit = any(
                marker in groups
                for marker in (
                    "/sibyl-paper-",
                    "/sibyl-tournament@",
                    "/sibyl-trader",
                    "-paper.service",
                )
            )
            if cli:
                found[pid] = process_identity(pid, proc_root=proc_root)
            elif paper_unit or any(
                Path(arg).name.startswith(
                    (
                        "run_nfl_cohort",
                        "run_nhl_cohort",
                        "run_mlb_cohort",
                        "run_crypto_v17_cohort",
                        "paper_mm_",
                        "paper_weather_",
                        "paper_equities",
                    )
                )
                for arg in args[:3]
            ):
                problems.append(f"unsupported_paper_process:{pid}")
        except FileNotFoundError:
            # Process exited while enumerating. A second census checks churn.
            continue
        except (OSError, ValueError, IndexError, UnicodeError):
            problems.append(f"unreadable_process:{pid}")
    return found, problems


class RuntimeReceipt:
    """A single running book's observations, owned by its LiveTrader lifecycle."""

    def __init__(
        self,
        *,
        directory: Path,
        book_id: str,
        config_path: str,
        config_sha256: str,
        domains: list[str],
        mode: str,
        proc_root: Path = Path("/proc"),
    ) -> None:
        self.directory = directory
        instance_id = uuid.uuid4().hex
        self.path = directory / "runtime" / f"{instance_id}.json"
        try:
            identity = process_identity(os.getpid(), proc_root=proc_root)
        except (OSError, ValueError, IndexError):
            identity = {"pid": os.getpid(), "boot_id": None, "start_ticks": None}
        self._payload: dict[str, Any] = {
            "schema_version": 1,
            "instance_id": instance_id,
            "process": identity,
            "book_id": book_id,
            "config_path": config_path,
            "config_sha256": config_sha256,
            "config_identity_scope": "declared_input",
            "domains": sorted(set(domains)),
            "mode": mode,
            "controls": {},
            "models": {},
        }
        if not _valid_book(self._payload):
            raise ValueError("Runtime book identity requires absolute checkpoint/config paths")

    def observe_control(
        self, request: dict[str, Any], *, cancelled: bool, now: datetime | None = None
    ) -> None:
        """Only the cancellation path may refresh this observation's timestamp."""
        self._payload["controls"][request["domain"]] = {
            "revision": request["revision"],
            "paused": request["paused"],
            "status": "applied" if cancelled else "cancellation_pending",
            "observed_at": (now or datetime.now(UTC)).isoformat(),
        }

    def publish(
        self,
        *,
        state: str = "running",
        models: dict[str, Any] | None = None,
        config_sha256: str | None = None,
        reloads: dict[str, Any] | None = None,
        now: datetime | None = None,
    ) -> None:
        """Atomic heartbeat; failed writes cannot freshen an existing receipt."""
        timestamp = (now or datetime.now(UTC)).isoformat()
        self._payload.setdefault("started_at", timestamp)
        self._payload.update(state=state, observed_at=timestamp)
        if models is not None:
            self._payload["models"] = models
        if config_sha256 is not None:
            self._payload["config_sha256"] = config_sha256
        if reloads is not None:
            self._payload["reloads"] = reloads
        _atomic_write(self.path, self._payload)


def _fresh(timestamp: Any, now: datetime) -> bool:
    if not isinstance(timestamp, str):
        return False
    try:
        stamp = datetime.fromisoformat(timestamp)
        return stamp.tzinfo is not None and 0 <= (now - stamp).total_seconds() <= MAX_AGE_SECONDS
    except (ValueError, TypeError):
        return False


def _valid_book(book: Any) -> bool:
    return (
        isinstance(book, dict)
        and all(isinstance(book.get(key), str) for key in _BOOK_FIELDS if key != "domains")
        and Path(book["book_id"]).is_absolute()
        and Path(book["config_path"]).is_absolute()
        and len(book["config_sha256"]) == 64
        and all(c in "0123456789abcdef" for c in book["config_sha256"])
        and book["mode"] in {"paper", "live"}
        and isinstance(book.get("domains"), list)
        and bool(book["domains"])
        and all(isinstance(d, str) and d in CONTROL_DOMAINS for d in book["domains"])
        and book["domains"] == sorted(set(book["domains"]))
        and isinstance(book.get("models", {}), dict)
    )


def _serving_matches(expected: Any, observed: Any) -> bool:
    """A requested label alone cannot match a loaded artifact expectation."""
    if not isinstance(expected, dict) or not isinstance(observed, dict):
        return False
    requested = observed.get("requested")
    digest = expected.get("artifact_sha256")
    return (
        isinstance(requested, dict)
        and isinstance(expected.get("model_id"), str)
        and bool(expected["model_id"])
        and type(expected.get("version")) is int
        and type(requested.get("version")) is int
        and isinstance(digest, str)
        and len(digest) == 64
        and all(c in "0123456789abcdef" for c in digest)
        and observed.get("artifact_complete") is True
        and observed.get("artifact_sha256") == digest
        and requested.get("model_id") == expected["model_id"]
        and requested.get("version") == expected["version"]
    )


def runtime_status(
    *,
    directory: str | Path | None = None,
    proc_root: Path = Path("/proc"),
    now: datetime | None = None,
) -> dict[str, Any]:
    """Read declared cohort + process census + receipts; all uncertainty refuses."""
    root = Path(directory) if directory is not None else control_directory()
    now = now or datetime.now(UTC)
    processes, problems = _census(proc_root)
    expected: dict[str, dict[str, Any]] = {}
    manifest_sha256: str | None = None
    try:
        manifest_bytes = (root / "expected_books.json").read_bytes()
        declaration = json.loads(manifest_bytes)
        books = declaration["books"]
        if type(declaration["schema_version"]) is not int or declaration["schema_version"] != 1:
            raise ValueError("Invalid declaration schema")
        if not isinstance(books, list) or not books:
            raise ValueError("Empty declaration")
        for book in books:
            if not _valid_book(book) or book["book_id"] in expected:
                raise ValueError("Invalid or duplicate book")
            expected[book["book_id"]] = book
        manifest_sha256 = hashlib.sha256(manifest_bytes).hexdigest()
    except (OSError, ValueError, KeyError, TypeError):
        problems.append("expected_books_unavailable_or_invalid")

    active: list[dict[str, Any]] = []
    try:
        paths = list((root / "runtime").glob("*.json"))
        for path in paths:
            try:
                receipt = json.loads(path.read_text())
                if (
                    not _valid_book(receipt)
                    or type(receipt.get("schema_version")) is not int
                    or receipt["schema_version"] != 1
                    or receipt.get("instance_id") != path.stem
                    or not isinstance(receipt.get("controls"), dict)
                    or not isinstance(receipt.get("models"), dict)
                ):
                    raise ValueError("Invalid receipt")
                identity = receipt["process"]
                if not isinstance(identity, dict) or type(identity.get("pid")) is not int:
                    raise ValueError("Invalid process")
                try:
                    current = process_identity(identity["pid"], proc_root=proc_root)
                except FileNotFoundError:
                    continue
                if current != identity or receipt.get("state") != "running":
                    continue  # dead/retired evidence never stands in for a new process
                if not _fresh(receipt.get("observed_at"), now):
                    problems.append(f"stale_receipt:{path.stem}")
                    continue
                active.append(receipt)
            except (OSError, ValueError, KeyError, TypeError, IndexError):
                problems.append(f"invalid_receipt:{path.name}")
    except OSError:
        problems.append("runtime_directory_unreadable")

    for pid in processes:
        if not any(r["process"]["pid"] == pid for r in active):
            problems.append(f"unregistered_process:{pid}")
    for book_id, book in expected.items():
        owners = [r for r in active if r["book_id"] == book_id]
        if not owners:
            problems.append(f"missing_expected_book:{book_id}")
        elif len(owners) != 1:
            problems.append(f"duplicate_book_owner:{book_id}")
        elif any(owners[0][key] != book[key] for key in _BOOK_FIELDS):
            problems.append(f"book_config_mismatch:{book_id}")
    for receipt in active:
        if receipt["book_id"] not in expected:
            problems.append(f"undeclared_book:{receipt['book_id']}")
    after, after_problems = _census(proc_root)
    problems.extend(after_problems)
    if after != processes:
        problems.append("process_cohort_changed_during_read")
    complete = bool(expected) and not problems
    controls: dict[str, Any] = {}
    serving: dict[str, Any] = {}
    for domain in sorted(CONTROL_DOMAINS):
        members = [r for r in active if domain in r["domains"]]
        if members or any(domain in b["domains"] for b in expected.values()):
            # Input-config equality does not attest applied sidecars, hot reloads,
            # or mutable strategy/risk settings. Keep the stronger claim closed
            # until finite effective-configuration adapters cover those inputs.
            serving[domain] = {
                "confirmed": False,
                "reason": "effective_configuration_unattested",
                "configuration_confirmed": False,
                "artifact_confirmed": complete
                and bool(members)
                and all(
                    _serving_matches(
                        expected.get(member["book_id"], {}).get("models", {}).get(domain),
                        member["models"].get(domain),
                    )
                    for member in members
                ),
                "book_count": len(members),
                "artifact_requires": "complete_inventory_and_declared_artifact_identity",
                "requires": "artifact_identity_and_effective_configuration",
            }
        try:
            request = read_request(domain, directory=root)
            if request is None:
                continue
            members = [r for r in active if domain in r["domains"]]
            confirmed = complete and bool(members)
            for member in members:
                ack = member["controls"].get(domain)
                confirmed = confirmed and (
                    isinstance(ack, dict)
                    and ack.get("revision") == request["revision"]
                    and ack.get("paused") is request["paused"]
                    and ack.get("status") == "applied"
                    and _fresh(ack.get("observed_at"), now)
                )
            controls[domain] = {
                "revision": request["revision"],
                "paused": request["paused"],
                "confirmed": bool(confirmed),
                "book_count": len(members),
            }
        except (OSError, ValueError):
            controls[domain] = {"confirmed": False, "reason": "invalid_request"}
    return {
        "scope": "local_host_sibyl_run",
        "observed_at": now.isoformat(),
        "expected_manifest_sha256": manifest_sha256,
        "inventory_complete": complete,
        "problems": sorted(set(problems)),
        "books": active,
        "controls": controls,
        "serving": serving,
    }
