"""Regression guard: every live secret env-var the code reads must be registered
in each of Sibyl's secret registries, so it is (a) documented for operators,
(b) scrubbed from hermetic unit tests, and (c) redacted from observability.

Motivated by the 2026-07-23 CryptoCompare leak (#1435): ``CRYPTOCOMPARE_API_KEY``
was read in ``domains/crypto/llm_signals/refresh.py`` but was absent from the
test-scrub list, ``.env.example`` and ``docs/SECRETS.md`` — so nothing in the
tooling knew it was a credential. This test fails if a listed key falls out of
any registry again.
"""

from __future__ import annotations

from pathlib import Path

import pytest

# Repo root: tests/unit/security/<this file> -> parents[3]
_REPO_ROOT = Path(__file__).resolve().parents[3]

# Keys the codebase reads as live credentials that MUST be registered everywhere.
# Extend this list when a new external-credential env var is introduced.
KEYS_REQUIRING_REGISTRATION = [
    "CRYPTOCOMPARE_API_KEY",
]


def _read(rel: str) -> str:
    return (_REPO_ROOT / rel).read_text(encoding="utf-8")


@pytest.mark.parametrize("env_var", KEYS_REQUIRING_REGISTRATION)
def test_secret_registered_in_env_example(env_var: str) -> None:
    assert env_var in _read(".env.example"), (
        f"{env_var} is read as a credential but missing from .env.example — "
        "operators won't know to set it and it isn't documented as a secret."
    )


@pytest.mark.parametrize("env_var", KEYS_REQUIRING_REGISTRATION)
def test_secret_registered_in_secrets_runbook(env_var: str) -> None:
    assert env_var in _read("docs/SECRETS.md"), (
        f"{env_var} is a live credential but missing from docs/SECRETS.md — "
        "it has no rotation-runbook entry."
    )


@pytest.mark.parametrize("env_var", KEYS_REQUIRING_REGISTRATION)
def test_secret_scrubbed_from_hermetic_unit_tests(env_var: str) -> None:
    # The autouse fixture in tests/conftest.py deletes _EXTERNAL_CREDENTIAL_ENV_VARS
    # before every non-integration test. A credential absent from that set can leak
    # a runner's real value into a unit test's network branch (#1435 class).
    conftest = _read("tests/conftest.py")
    assert env_var in conftest, (
        f"{env_var} is missing from tests/conftest.py _EXTERNAL_CREDENTIAL_ENV_VARS — "
        "unit tests are not hermetic w.r.t. it and could pick up a runner's real key."
    )
