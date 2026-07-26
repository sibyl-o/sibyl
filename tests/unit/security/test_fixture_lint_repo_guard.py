"""Repo guard: no real credential is hardcoded in a DATA fixture.

Applies the fixture fake-key lint to data fixtures (`.json/.toml/.yaml/.env`,
configs) — the #1435 leak shape. Deliberately NOT applied to `.py` test files:
Python test code legitimately holds token-shaped literals as inputs, and those
are covered by gitleaks + the secret-value canary instead.
"""

from __future__ import annotations

from pathlib import Path

from sibyl.security.fixture_lint import scan_for_hardcoded_secrets

_REPO_ROOT = Path(__file__).resolve().parents[3]
_ROOTS = ("tests", "configs", "docker", ".env.example")
_DATA_EXTS = {".json", ".toml", ".yaml", ".yml", ".cfg", ".ini"}
_SKIP_PARTS = {".git", ".venv", "__pycache__", "node_modules", "sec"}


def _data_fixture_files() -> list[Path]:
    files: list[Path] = []
    for root in _ROOTS:
        base = _REPO_ROOT / root
        if not base.exists():
            continue
        candidates = [base] if base.is_file() else [f for f in base.rglob("*") if f.is_file()]
        for f in candidates:
            if any(part in _SKIP_PARTS for part in f.relative_to(_REPO_ROOT).parts):
                continue
            if f.suffix in _DATA_EXTS or ".env" in f.name:
                files.append(f)
    return files


def test_scan_actually_covers_fixtures() -> None:
    # Guard against a vacuous green if the globs ever stop matching.
    assert len(_data_fixture_files()) > 20


def test_no_hardcoded_secrets_in_data_fixtures() -> None:
    offenders: list[str] = []
    for f in _data_fixture_files():
        try:
            findings = scan_for_hardcoded_secrets(f.read_text(encoding="utf-8", errors="ignore"))
        except OSError:
            continue
        offenders += [
            f"{f.relative_to(_REPO_ROOT)}:{fd.line} (field {fd.field})" for fd in findings
        ]
    assert not offenders, (
        "Real credential(s) hardcoded on a secret-named field in a data fixture. "
        "Replace with a TESTONLY_/placeholder value:\n  " + "\n  ".join(offenders)
    )
