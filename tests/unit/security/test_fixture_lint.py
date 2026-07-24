"""Tests for the fixture fake-key lint (src/sibyl/security/fixture_lint.py).

Enforces the convention that test fixtures never hold a real credential: a
secret-named field (``api_key``, ``token``, ``password``, …) assigned a
credential-shaped value must use a recognizable placeholder (``TESTONLY_…``,
``your_…``, ``${VAR}``, …). Deliberately NARROW — it keys off *secret-named
assignment*, not raw entropy, so entropy-heavy fixtures (SEC XML, hashes) don't
false-positive (the self-DoS trap the #1435 review warned against).
"""

from __future__ import annotations

from sibyl.security.fixture_lint import scan_for_hardcoded_secrets


def test_flags_credential_shaped_value_on_secret_field():
    found = scan_for_hardcoded_secrets('API_KEY = "cc_live_9f3aQ7bZ2xR8nK4wL6pT0yV"\n')
    assert len(found) == 1
    assert found[0].line == 1


def test_reports_the_offending_field_name():
    found = scan_for_hardcoded_secrets('    "CRYPTOCOMPARE_API_KEY": "aB3xY7zQ9wE2rT5uI8oP1kL4"\n')
    assert "api_key" in found[0].field.lower()


def test_allows_testonly_placeholder():
    assert (
        scan_for_hardcoded_secrets('api_key = "TESTONLY_cryptocompare_placeholder_value"\n') == []
    )


def test_allows_common_placeholder_shapes():
    for value in (
        "your_api_key_here_xxxxxxxx",
        "changeme_placeholder_value",
        "${CRYPTOCOMPARE_API_KEY}",
        "REDACTED-TOKEN-00000000",
        "example-token-do-not-use",
        "test-token-for-smoke-tests-only",
    ):
        assert scan_for_hardcoded_secrets(f'token = "{value}"\n') == [], value


def test_ignores_non_secret_fields():
    # A long, credential-shaped value on a NON-secret field is not our concern.
    assert scan_for_hardcoded_secrets('database_host = "prod-db-server-eu-west-1a"\n') == []


def test_ignores_short_values():
    assert scan_for_hardcoded_secrets('api_key = "short"\n') == []


def test_ignores_empty_assignment():
    assert scan_for_hardcoded_secrets("CRYPTOCOMPARE_API_KEY=\n") == []


def test_flags_hex_key_that_merely_contains_placeholder_substring():
    # Real 64-hex keys that happen to contain "0000"/"abcdef" must be FLAGGED,
    # not waved through — substring markers are a hex-key bypass (panel H2).
    for value in (
        "a1b2c30000ddeeff112233445566778899aabbccddeeff00112233445566aabb",
        "abcdef1234567890abcdef1234567890abcdef1234567890abcdef1234567890",
    ):
        assert len(scan_for_hardcoded_secrets(f'api_key = "{value}"\n')) == 1, value


def test_placeholder_must_be_at_value_start():
    # A real-looking value that merely embeds "test" mid-string is not a placeholder.
    assert len(scan_for_hardcoded_secrets('token = "prodTokenAbc1234567890XY"\n')) == 1


def test_allows_all_filler_values():
    for value in ("xxxxxxxxxxxxxxxx", "0000000000000000", "<your-token-here>"):
        assert scan_for_hardcoded_secrets(f'api_key = "{value}"\n') == [], value
