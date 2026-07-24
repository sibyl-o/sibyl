#!/usr/bin/env python3
"""Fail the build if any live secret VALUE appears verbatim in the working tree.

This is the provider-agnostic belt-and-suspenders to gitleaks' pattern rules: it
catches an opaque credential (a bare CryptoCompare token, the #1435 leak class)
that has no branded prefix for a pattern to match, by grepping the checkout for
the *actual values* of the credentials currently in the environment.

TRUST BOUNDARY — run ONLY where the live values already exist and the code being
scanned is trusted: post-merge ``push`` builds and self-hosted runners that source
``/etc/sibyl/env``. NEVER wire this into a PR-authored job from an untrusted head;
injecting live secret values into such a job would itself be the exposure.

Pure logic lives in ``sibyl.security.secret_canary`` (unit-tested); this is glue.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from sibyl.security.secret_canary import DEFAULT_SKIP_DIRS, run

_REPO_ROOT = Path(__file__).resolve().parents[1]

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
    return run(root=_REPO_ROOT, environ=os.environ, skip_dirs=_SKIP_DIRS)


if __name__ == "__main__":
    sys.exit(main())
