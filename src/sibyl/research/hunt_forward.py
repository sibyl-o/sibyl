"""Forward registration bundles and the daily forward look's ready condition (tau
2026-10-23; audit gap 10).

A forward charge row carries the spec's fingerprint, not the spec, card and rule its one
look needs (``hunt.receipt_for`` recomputes the fingerprint from them). So
``run_spec.py --forward-register`` also writes a REGISTRATION BUNDLE,
``data/hunt/forward/<fingerprint>.json``: the spec, the card and the rule reference as
registered, as canonical JSON (:func:`bundle_bytes`), and records its sha256 on the charge
(``reason_detail.registration_bundle_sha256``). The operator commits the bundle through a
normal PR (the review gate); gmk has it by ``git pull``. The daily look
(``scripts/hunt/forward_look_daily.py``) runs a charge only from the bundle whose bytes
hash to the charged sha256 and whose spec, card and rule recompute the charged fingerprint.

The rule must be reproducible on gmk from the repository: a catalog rule
(``sibyl.research.hunt_rules:<name>``), or a ``<file.py>:<function>`` whose path is
RELATIVE (the spec's ``signal.rule_ref`` is part of the fingerprint, so an absolute Mac path
could never match on gmk) and tracked by git (:func:`rule_ref_problem`).

:func:`ready_to_look` is the timer's one gate: the real look runs only after an
outcome-blind dry run (``--forward-look --dry-run``) exited 0 and reported at least the
charged n settled clusters. Anything else (a refusal, an unreadable census, a nonzero exit)
is no look.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from sibyl.research import hunt_rules

BUNDLE_VERSION = "hunt-forward-bundle-1"
REPO = Path(__file__).resolve().parents[3]
BUNDLE_DIR = REPO / "data" / "hunt" / "forward"
_FP = re.compile(r"^[0-9a-f]{64}$")
_KEYS = ("bundle_version", "fingerprint", "spec", "card", "rule_ref")


class BundleError(ValueError):
    """A bundle that cannot be written or run: the reason is the message."""


def bundle_bytes(
    *, fingerprint: str, spec: Mapping[str, Any], card: Mapping[str, Any], rule_ref: str
) -> bytes:
    """The bundle's canonical bytes: sorted keys, no whitespace, UTF-8, a final newline. The
    same inputs give the same bytes, so the same sha256."""
    if not _FP.match(str(fingerprint)):
        raise BundleError(f"fingerprint {fingerprint!r} is not a sha256")
    body = {"bundle_version": BUNDLE_VERSION, "fingerprint": fingerprint, "spec": dict(spec),
            "card": dict(card), "rule_ref": rule_ref}  # fmt: skip
    text = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      allow_nan=False)  # fmt: skip
    return (text + "\n").encode("utf-8")


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def bundle_path(fingerprint: str, root: Path = BUNDLE_DIR) -> Path:
    if not _FP.match(str(fingerprint)):
        raise BundleError(f"fingerprint {fingerprint!r} is not a sha256")
    return Path(root) / f"{fingerprint}.json"


def tracked(path: Path, repo: Path = REPO) -> bool:
    """``path`` (relative to ``repo``) is in git's index."""
    proc = subprocess.run(
        ["git", "-C", str(repo), "ls-files", "--error-unmatch", "--", str(path)],
        capture_output=True, text=True, check=False,
    )  # fmt: skip
    return proc.returncode == 0


def rule_ref_problem(
    rule_ref: str, *, repo: Path = REPO, is_tracked: Callable[[Path], bool] | None = None
) -> str | None:
    """Why ``rule_ref`` cannot be run by the daily look on gmk (None: it can)."""
    target, _, name = str(rule_ref).rpartition(":")
    if not target or not name:
        return f"rule_ref {rule_ref!r} is not <module|file.py>:<function>"
    if target == hunt_rules.MODULE:
        return None
    if not target.endswith(".py"):
        return f"rule_ref {rule_ref!r}: only the catalog ({hunt_rules.MODULE}) or a tracked file"
    path = Path(target)
    if path.is_absolute() or ".." in path.parts:
        return (f"rule_ref {rule_ref!r}: a file rule's path must be relative to the repository"
                " (the fingerprint includes it, and gmk's checkout is elsewhere)")  # fmt: skip
    if not (is_tracked or (lambda p: tracked(p, repo)))(path):
        return f"rule_ref {rule_ref!r}: {target} is not tracked by git (commit it first)"
    return None


def load_bundle(path: Path) -> tuple[dict[str, Any], str]:
    """``(bundle, sha256 of its bytes)``; BundleError when it is not a bundle."""
    try:
        raw = Path(path).read_bytes()
        body = json.loads(raw)
    except (OSError, ValueError) as exc:
        raise BundleError(f"{path}: {exc}") from None
    if not isinstance(body, dict) or sorted(body) != sorted(_KEYS):
        shape = sorted(body) if isinstance(body, dict) else type(body).__name__
        raise BundleError(f"{path}: not a bundle ({shape})")
    if body["bundle_version"] != BUNDLE_VERSION:
        raise BundleError(f"{path}: bundle_version {body['bundle_version']!r}")
    shapes_ok = isinstance(body["spec"], dict) and isinstance(body["card"], dict)
    if not (
        shapes_ok and isinstance(body["rule_ref"], str) and _FP.match(str(body["fingerprint"]))
    ):
        raise BundleError(f"{path}: malformed fields")
    return body, sha256(raw)


def ready_to_look(rc: int, out: Any, n_charged: int) -> bool:
    """The daily look's ONE gate: the dry run exited 0, printed an outcome-blind readiness
    census for this charge, and at least ``n_charged`` clusters have a settled fill (and
    the census itself says ready, and agrees on n). Anything else is no look."""
    if rc != 0 or not isinstance(out, Mapping) or out.get("mode") != "forward_look_dry_run":
        return False
    r = out.get("readiness")
    if not isinstance(r, Mapping):
        return False
    n, settled = r.get("n"), r.get("clusters_settled")
    if type(n) is not int or type(settled) is not int or type(n_charged) is not int:
        return False
    return n == n_charged and n >= 1 and settled >= n and r.get("ready") is True
