from __future__ import annotations

import pytest

from sibyl.monitoring.incident_redact import redact


@pytest.mark.parametrize(
    "raw,dead",
    [
        ("token ghp_" + "A" * 36, "ghp_"),
        ("slack xoxb-EXAMPLE-EXAMPLE-EXAMPLE", "xoxb-EXAMPLE"),
        ("openai sk-" + "B" * 40, "sk-BBBB"),
        ("aws AKIA" + "C" * 16, "AKIA"),
        ("jwt eyJ" + "d" * 12 + ".eyJ" + "e" * 12 + ".sig", "eyJ"),
        ("api_key = topsecretvalue123", "topsecretvalue123"),
        ("user@example.com pinged", "@example.com"),
        ("path /home/sibyl/.config/token", "/home/sibyl"),
        ("path /Users/dro/.secret/k.pem", "/Users/dro"),
        ("openai sk-proj-" + "X" * 40, "sk-proj-"),
        ("openai sk-svcacct-" + "Y" * 40, "sk-svcacct-"),
    ],
)
def test_redact_kills_secrets(raw, dead):
    assert dead not in redact(raw)
    assert "[redacted]" in redact(raw)


@pytest.mark.parametrize(
    "benign",
    [
        "drawdown -12.3% on kraken",
        "price 42000 equity $92000",
        "ledger drift 3.50 at 13:01",
        "symbol ESZ5 filled 5 lots",
        "pnl=-420.50",
    ],
)
def test_redact_keeps_financial_context(benign):
    assert redact(benign) == benign  # over-redaction would break triage


def test_redact_empty():
    assert redact("") == ""


def test_redact_bearer_tokens_with_space():
    """Authorization-header form has a SPACE after 'Bearer', not [:=], so the
    keyword rule alone doesn't catch it — needs the dedicated bearer-space
    pattern."""
    # Obviously-fake low-entropy placeholders (no real token prefix / no
    # high-entropy run) so gitleaks doesn't flag the fixture; the bearer-space
    # rule still fires on any 8+ char token after "Bearer ".
    raw = "auth failed: Bearer FAKEheaderTOKEN00000 and Bearer PLACEHOLDERbearer0000"
    out = redact(raw)
    assert "FAKEheaderTOKEN00000" not in out
    assert "PLACEHOLDERbearer0000" not in out
    assert "[redacted]" in out


def test_redact_prefix_tolerant_keyword_catches_env_style_secret():
    """AWS_SECRET_ACCESS_KEY=... — the underscore before 'SECRET'/'ACCESS_KEY'
    blocks a plain \\b, so the keyword rule must be prefix-tolerant to catch
    SCREAMING_SNAKE env-var assignments."""
    # Low-entropy placeholder value (gitleaks-safe); the point is the
    # prefix-tolerant KEYWORD rule catching the SCREAMING_SNAKE assignment,
    # not the value's shape.
    raw = "AWS_SECRET_ACCESS_KEY=PLACEHOLDERvalue000000"
    out = redact(raw)
    assert "PLACEHOLDERvalue000000" not in out
    assert "[redacted]" in out


def test_redact_high_entropy_base64_blob_with_no_keyword_prefix():
    """A raw 40+ char alnum run (e.g. an AWS secret or bare token) with no
    recognizable keyword prefix is still caught by the high-entropy catch-all."""
    blob = "Ab3" * 14  # 42 chars, no keyword, no recognizable prefix
    raw = "blob " + blob
    out = redact(raw)
    assert blob not in out
    assert "[redacted]" in out


@pytest.mark.parametrize(
    "financial",
    [
        "BTC settled at 109750.5, P&L -$1,234.56 (down 8.3%)",
        "contract KXBTCD-25JUL2517-B109750 expired",
        "AAPL rose 2.1% to 234.56",
        "drawdown 12.4% vs HWM",
    ],
)
def test_redact_preserves_financials(financial):
    """Regression guard for the design invariant ('prices/%/tickers/P&L must
    survive') against the new broad bearer/high-entropy patterns: none of
    these have a 40-char contiguous alnum run or a keyword+[:=], so they must
    come back byte-for-byte unchanged."""
    assert redact(financial) == financial
