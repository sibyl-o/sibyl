"""Unit tests for the APNs push package (no network, no DB)."""

from __future__ import annotations

import base64
import json

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from sibyl.push.apns_client import ApnsClient, ApnsConfigError, ApnsResult
from sibyl.push.device_store import DeviceStore
from sibyl.push.pnl_digest import build_message


def _write_p8(tmp_path) -> str:
    key = ec.generate_private_key(ec.SECP256R1())
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    p = tmp_path / "AuthKey_TEST.p8"
    p.write_bytes(pem)
    return str(p)


def _b64url_json(seg: str) -> dict:
    pad = "=" * (-len(seg) % 4)
    return json.loads(base64.urlsafe_b64decode(seg + pad))


# ── JWT provider token ──────────────────────────────────────────────────────
def test_provider_token_structure(tmp_path):
    c = ApnsClient(key_path=_write_p8(tmp_path), key_id="ABC1234567", team_id="8X2282WFH8")
    tok = c._provider_token()
    header_seg, claims_seg, sig_seg = tok.split(".")
    header = _b64url_json(header_seg)
    claims = _b64url_json(claims_seg)
    assert header == {"alg": "ES256", "kid": "ABC1234567"}
    assert claims["iss"] == "8X2282WFH8"
    assert isinstance(claims["iat"], int)
    # ES256 raw signature is r||s = 64 bytes.
    pad = "=" * (-len(sig_seg) % 4)
    assert len(base64.urlsafe_b64decode(sig_seg + pad)) == 64


def test_provider_token_cached(tmp_path):
    c = ApnsClient(key_path=_write_p8(tmp_path), key_id="ABC1234567", team_id="T")
    assert c._provider_token() == c._provider_token()  # same JWT within TTL


def test_missing_key_id_raises(tmp_path):
    c = ApnsClient(key_path=_write_p8(tmp_path), key_id="", team_id="T")
    with pytest.raises(ApnsConfigError):
        c._provider_token()


def test_missing_key_file_raises(tmp_path):
    c = ApnsClient(key_path=str(tmp_path / "nope.p8"), key_id="K", team_id="T")
    with pytest.raises(ApnsConfigError):
        c._provider_token()


# ── result classification ────────────────────────────────────────────────────
def test_result_ok():
    assert ApnsResult("t", 200).ok
    assert not ApnsResult("t", 200).unregistered


@pytest.mark.parametrize(
    "status,reason",
    [(410, ""), (400, "BadDeviceToken"), (410, "Unregistered")],
)
def test_result_unregistered(status, reason):
    assert ApnsResult("t", status, reason).unregistered


def test_result_transient_not_unregistered():
    assert not ApnsResult("t", 503, "ServiceUnavailable").unregistered


# ── send() builds a correct request ──────────────────────────────────────────
class _FakeResp:
    def __init__(self, status):
        self.status_code = status
        self.text = ""

    def json(self):
        return {}


class _FakeClient:
    def __init__(self):
        self.calls = []

    def post(self, url, content=None, headers=None):
        self.calls.append((url, content, headers))
        return _FakeResp(200)


def test_send_request_shape(tmp_path):
    c = ApnsClient(
        key_path=_write_p8(tmp_path), key_id="K1", team_id="T1", bundle_id="io.oldham.sibyl"
    )
    fake = _FakeClient()
    res = c.send("abc123", "Title", "Body", extra={"kind": "test"}, client=fake)
    assert res.ok
    url, content, headers = fake.calls[0]
    assert url.endswith("/3/device/abc123")
    assert "api.push.apple.com" in url  # production by default
    assert headers["apns-topic"] == "io.oldham.sibyl"
    assert headers["apns-push-type"] == "alert"
    assert headers["authorization"].startswith("bearer ")
    body = json.loads(content)
    assert body["aps"]["alert"] == {"title": "Title", "body": "Body"}
    assert body["kind"] == "test"


def test_sandbox_host(tmp_path):
    c = ApnsClient(key_path=_write_p8(tmp_path), key_id="K", team_id="T", env="sandbox")
    assert "sandbox" in c.host


# ── P&L digest message ────────────────────────────────────────────────────────
def test_build_message_aggregates():
    states = [
        {"label": "crypto", "equity_cents": 990_000, "total_pnl_cents": -10_000},
        {"label": "futures", "equity_cents": 1_020_000, "total_pnl_cents": 20_000},
    ]
    title, body = build_message(states)
    assert "+$100.00" in title  # net +10000 cents
    assert "2 books" in body
    assert "crypto: -$100.00" in body
    assert "futures: +$200.00" in body
    # worst book first
    assert body.index("crypto") < body.index("futures")


def test_build_message_empty():
    assert build_message([]) is None
    assert build_message([{"label": "x"}]) is None  # no equity_cents


# ── device store SQL ──────────────────────────────────────────────────────────
class _FakeDB:
    def __init__(self, rows=None):
        self.executed = []
        self._rows = rows or []

    def execute(self, sql, params=None):
        self.executed.append((sql, params))

    def fetch_all(self, sql, params=None):
        self.executed.append((sql, params))
        return self._rows


def test_device_store_register():
    db = _FakeDB()
    DeviceStore(db).register("deadbeef", platform="ios", app="sibyl-ios")
    sql, params = db.executed[0]
    assert "INSERT INTO device_tokens" in sql
    assert "ON CONFLICT (token)" in sql
    assert params == ("deadbeef", "ios", "sibyl-ios")


def test_device_store_active_tokens():
    db = _FakeDB(rows=[("tok1",), ("tok2",)])
    assert DeviceStore(db).active_tokens() == ["tok1", "tok2"]


def test_device_store_deactivate():
    db = _FakeDB()
    DeviceStore(db).deactivate("tok1")
    sql, params = db.executed[0]
    assert "active = FALSE" in sql
    assert params == ("tok1",)


def test_device_store_default_uses_get_db(monkeypatch):
    """Default ctor must use the from_env-configured singleton, not bare
    SibylDatabase() (which defaults to localhost/no-password and won't connect)."""
    import sibyl.push.device_store as ds

    sentinel = object()
    monkeypatch.setattr(ds, "get_db", lambda: sentinel)
    assert DeviceStore()._db is sentinel
