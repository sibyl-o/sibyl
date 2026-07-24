"""Provider-agnostic secret-value canary.

Greps a working tree for the *actual live values* of known credentials and
reports any match as a :class:`Leak` that carries only the offending env-var
name + file + line — **never the value itself**. This is the belt-and-suspenders
to gitleaks' pattern rules: it catches an opaque key (e.g. a bare CryptoCompare
token, the #1435 leak class) that has no branded prefix for a pattern to match.

It needs the live secret values, so it must run ONLY in a trusted context
(post-merge / self-hosted, where ``/etc/sibyl/env`` already exists) — never in a
PR-authored job, where injecting the values would itself be the exposure.

Pure planner (this module) + impure CLI wrapper (``scripts/secret_value_canary.py``).
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path

# Values shorter than this are treated as non-secret config (ports, booleans,
# usernames like "sibyl", "5433", "true") and skipped to avoid false positives.
DEFAULT_MIN_LEN = 12

# Directory names never scanned — git internals legitimately hold historical
# values, and scanning them would report the very thing we already rotated.
DEFAULT_SKIP_DIRS: frozenset[str] = frozenset({".git"})

# Substrings that mark an env-var NAME as a credential (case-insensitive). Mirrors
# the intent of sibyl.observability._SECRET_SUBSTRINGS.
_SECRET_NAME_SUBSTRINGS: tuple[str, ...] = (
    "secret",
    "token",
    "password",
    "passwd",
    "passphrase",
    "api_key",
    "apikey",
    "private_key",
    "access_key",
    "credential",
    "webhook_url",
    "dsn",
)

# Credential env vars whose NAME the substring heuristic misses (account/key IDs,
# wallet addresses, connection strings). Keep in sync with docs/SECRETS.md.
_KNOWN_SECRET_ENV_VARS: frozenset[str] = frozenset(
    {
        "KALSHI_KEY_ID",
        "PUBLIC_ACCOUNT_ID",
        "POLYMARKET_ADDRESS",
        "DATABASE_URL",
        "DATABASE_URI",
    }
)


def is_secret_name(name: str) -> bool:
    """Whether an env-var name denotes a credential (heuristic ∪ known set)."""
    if name in _KNOWN_SECRET_ENV_VARS:
        return True
    lowered = name.lower()
    return any(sub in lowered for sub in _SECRET_NAME_SUBSTRINGS)


def collect_secret_env(
    environ: Mapping[str, str], *, min_len: int = DEFAULT_MIN_LEN
) -> dict[str, str]:
    """Select the credential env vars worth scanning for from ``environ``.

    Keeps only names that look like credentials (:func:`is_secret_name`) whose
    value is long enough to be a real secret — filtering out ports, booleans,
    hostnames, and unset placeholders that would otherwise false-positive.
    """
    return {
        name: value
        for name, value in environ.items()
        if is_secret_name(name) and len(value.strip()) >= min_len
    }


@dataclass(frozen=True)
class Leak:
    """A live secret value found in the working tree.

    Deliberately carries NO value field: the whole point is to report a leak
    without re-exposing the secret in logs, CI output, or an exception trace.
    """

    env_var: str
    path: str
    line: int


def find_leaked_secrets(
    secrets: Mapping[str, str],
    root: Path | str,
    *,
    min_len: int = DEFAULT_MIN_LEN,
    skip_dirs: Iterable[str] = DEFAULT_SKIP_DIRS,
) -> list[Leak]:
    """Return every occurrence of a live secret *value* under ``root``.

    ``secrets`` maps env-var name -> live value. Empty or short values are
    ignored (see :data:`DEFAULT_MIN_LEN`). The returned :class:`Leak` objects
    never contain the value.
    """
    root = Path(root)
    skip = set(skip_dirs)
    targets = {name: val for name, val in secrets.items() if len(val.strip()) >= min_len}
    if not targets:
        return []

    leaks: list[Leak] = []
    for file in _iter_text_files(root, skip):
        try:
            text = file.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        rel = file.relative_to(root).as_posix()
        for lineno, line in enumerate(text.splitlines(), start=1):
            for name, val in targets.items():
                if val in line:
                    leaks.append(Leak(env_var=name, path=rel, line=lineno))
    return leaks


def run(
    *,
    root: Path | str,
    environ: Mapping[str, str],
    min_len: int = DEFAULT_MIN_LEN,
    skip_dirs: Iterable[str] = DEFAULT_SKIP_DIRS,
) -> int:
    """CLI core: scan ``root`` for live secret values from ``environ``.

    Prints a redacted report and returns a POSIX exit code (0 = clean,
    1 = at least one live secret value found). Never prints a secret value.
    """
    secrets = collect_secret_env(environ, min_len=min_len)
    leaks = find_leaked_secrets(secrets, root, min_len=min_len, skip_dirs=skip_dirs)
    if not leaks:
        print(f"secret-canary: OK ({len(secrets)} credential(s) checked, no leaks)")
        return 0
    print(f"secret-canary: FAIL — {len(leaks)} live secret value(s) in the tree:")
    for leak in sorted(leaks, key=lambda lk: (lk.path, lk.line, lk.env_var)):
        print(f"  {leak.path}:{leak.line}: value of ${leak.env_var} appears verbatim")
    print("Remove it, ROTATE the key, and use a 'TESTONLY_' placeholder in fixtures.")
    return 1


def _iter_text_files(root: Path, skip_dirs: set[str]) -> Iterator[Path]:
    for path in root.rglob("*"):
        if not path.is_file() or path.is_symlink():
            continue
        if any(part in skip_dirs for part in path.relative_to(root).parts):
            continue
        yield path
