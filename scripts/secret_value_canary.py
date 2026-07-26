#!/usr/bin/env python3
"""Fail the build if any live secret VALUE appears verbatim in the working tree.

The provider-agnostic belt-and-suspenders to gitleaks' pattern rules: it catches
an opaque credential (a bare CryptoCompare token, the #1435 leak class) that has
no branded prefix for a pattern to match, by grepping the checkout for the
*actual values* of the live credentials.

Credentials are read by PARSING ``/etc/sibyl/env`` in Python (never by sourcing it
into a shell) — so a malformed line can't abort the job under ``set -u`` or echo a
value fragment into the (unmasked) log, and live values touch only this process.

TRUST BOUNDARY — see ``.github/workflows/secret-canary.yml``: run ONLY against the
trusted default branch (post-merge / scheduled), never a pull-request head. This
is a post-merge DETECTION tripwire, not a pre-merge gate.

Env:
  SIBYL_CANARY_STRICT=1     fail (rc 2) if the env file is missing/empty or zero
                            credentials are collected — for CI, where they MUST
                            exist (a misconfigured runner must red, not pass).
  SIBYL_CANARY_ENV_FILE     override the default /etc/sibyl/env path.

Pure logic lives in ``sibyl.security.secret_canary`` (unit-tested); this is glue.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from sibyl.security.secret_canary import DEFAULT_SKIP_DIRS, load_env_file, run

_REPO_ROOT = Path(__file__).resolve().parents[1]
_ENV_FILE = Path(os.environ.get("SIBYL_CANARY_ENV_FILE", "/etc/sibyl/env"))
_STRICT = os.environ.get("SIBYL_CANARY_STRICT") == "1"

# Never scan build artifacts, caches, or the virtualenv — they hold no repo
# secrets and only add noise/time.
_SKIP_DIRS = DEFAULT_SKIP_DIRS | {
    ".venv",
    "node_modules",
    "__pycache__",
    ".mypy_cache",
    ".ruff_cache",
    ".pytest_cache",
    ".git",
    "dist",
    "build",
    "_opam",
    "_build",
}


def main() -> int:
    file_env = load_env_file(_ENV_FILE)
    if _STRICT and not file_env:
        print(
            f"secret-canary: FAIL — expected env file {_ENV_FILE} is missing, unreadable, or empty"
        )
        return 2
    # File values are the source of truth for live credentials; overlay os.environ.
    environ = {**os.environ, **file_env}
    return run(root=_REPO_ROOT, environ=environ, skip_dirs=_SKIP_DIRS, require_secrets=_STRICT)


if __name__ == "__main__":
    sys.exit(main())
