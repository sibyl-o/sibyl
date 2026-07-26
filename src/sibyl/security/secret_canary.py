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

import re
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path

# Strips a leading ``export`` (with any following whitespace: space or tab) from
# an env-file line, without mangling a var literally named ``exports``.
_EXPORT_RE = re.compile(r"^export\s+")

# Values shorter than this are treated as non-secret config (ports, booleans,
# usernames like "sibyl", "5433", "true") and skipped to avoid false positives.
DEFAULT_MIN_LEN = 12

# Known credentials (see _KNOWN_SECRET_ENV_VARS) may legitimately be short IDs
# (e.g. KALSHI_KEY_ID), so they get a lower floor than the heuristic names — a
# short *known* secret must never be silently dropped.
KNOWN_SECRET_MIN_LEN = 6

# Files larger than this are skipped: a pasted key lives in source/config, not a
# multi-MB data blob, and reading such files whole risks OOM / a slow-job red.
MAX_FILE_BYTES = 5_000_000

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
    hostnames, and unset placeholders that would otherwise false-positive. Known
    credentials use a lower floor (:data:`KNOWN_SECRET_MIN_LEN`) so a short ID
    is not dropped.
    """
    out: dict[str, str] = {}
    for name, value in environ.items():
        if not is_secret_name(name):
            continue
        floor = KNOWN_SECRET_MIN_LEN if name in _KNOWN_SECRET_ENV_VARS else min_len
        if len(value.strip()) >= floor:
            out[name] = value
    return out


def load_env_file(path: Path | str) -> dict[str, str]:
    """Parse a ``KEY=VALUE`` env file in Python — no shell execution.

    Reads ``/etc/sibyl/env``-style files directly, so the canary never sources an
    untrusted file into a shell: this avoids ``set -u`` aborts on self-referencing
    vars and the log-echo leak of a malformed line (values that aren't GitHub
    secrets are not masked in logs). Skips comment/blank lines, honours an
    optional ``export`` prefix, strips one layer of surrounding quotes. A missing
    file returns ``{}`` (the caller decides whether that is fatal).
    """
    path = Path(path)
    if not path.is_file():
        return {}
    out: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        line = _EXPORT_RE.sub("", line, count=1)
        name, _, value = line.partition("=")
        name = name.strip()
        if not name:
            continue
        value = value.strip()
        if value[:1] in ("'", '"'):
            # Quoted: take the content up to the closing quote; ignore any trailing
            # inline comment. A '#' *inside* the quotes stays part of the value.
            quote = value[0]
            end = value.find(quote, 1)
            value = value[1:end] if end != -1 else value[1:]
        else:
            # Unquoted: a whitespace-preceded '#' begins a comment (shell semantics);
            # a '#' with no leading space (e.g. ``a#b``) is a literal part of the value.
            comment = value.find(" #")
            if comment != -1:
                value = value[:comment].rstrip()
        if not value:
            # Skip empty values so an unset line can't shadow a real value on merge.
            continue
        out[name] = value
    return out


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
    require_secrets: bool = False,
) -> int:
    """CLI core: scan ``root`` for live secret values from ``environ``.

    Prints a redacted report and returns a POSIX exit code: 0 = clean,
    1 = a live secret value was found, 2 = ``require_secrets`` and none were
    collected (fail-closed: a misconfigured runner must red, not report OK on
    zero coverage). Never prints a secret value.
    """
    secrets = collect_secret_env(environ, min_len=min_len)
    if require_secrets and not secrets:
        print(
            "secret-canary: FAIL — no credentials found in the environment "
            "(runner misconfigured, or /etc/sibyl/env missing/unreadable?)"
        )
        return 2
    # collect_secret_env already applied the per-name floors; scan for whatever it
    # kept (min_len=1) so a short KNOWN credential is not re-dropped here.
    leaks = find_leaked_secrets(secrets, root, min_len=1, skip_dirs=skip_dirs)
    if not leaks:
        names = ", ".join(sorted(secrets)) or "none"
        print(f"secret-canary: OK — {len(secrets)} credential(s) checked ({names}), no leaks")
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
        try:
            if path.stat().st_size > MAX_FILE_BYTES:
                continue
        except OSError:
            continue
        yield path
