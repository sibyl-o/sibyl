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
