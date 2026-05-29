"""Token-based APNs sender (JWT ES256 over HTTP/2).

Uses the already-present ``httpx[http2]`` + ``cryptography`` stack — no extra
dependency. Auth is a provider token (JWT) signed with the APNs ``.p8`` key,
per Apple's "Establishing a Token-Based Connection to APNs".

Config (env):
    SIBYL_APNS_KEY_PATH   path to AuthKey_XXXX.p8   (default /etc/sibyl/apns_key.p8)
    SIBYL_APNS_KEY_ID     10-char key id
    SIBYL_APNS_TEAM_ID    apple team id             (default 8X2282WFH8)
    SIBYL_APNS_BUNDLE_ID  apns-topic                (default io.oldham.sibyl)
    SIBYL_APNS_ENV        "production" | "sandbox"  (default production)

TestFlight / App Store builds get a *production* device token, so the default
gateway is ``api.push.apple.com``. Xcode-run dev builds use ``sandbox``.
"""

from __future__ import annotations

import base64
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path

import httpx
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.serialization import load_pem_private_key

_PROD_HOST = "https://api.push.apple.com"
_SANDBOX_HOST = "https://api.sandbox.push.apple.com"
_TOKEN_TTL_S = 3000  # APNs accepts a provider token for up to 60 min; refresh early.


def _b64(data: bytes) -> bytes:
    return base64.urlsafe_b64encode(data).rstrip(b"=")


class ApnsConfigError(RuntimeError):
    """Raised when APNs config (key/id/team) is missing or unreadable."""


@dataclass
class ApnsResult:
    token: str
    status: int
    reason: str = ""

    @property
    def ok(self) -> bool:
        return self.status == 200

    @property
    def unregistered(self) -> bool:
        # 410 Unregistered, or 400 BadDeviceToken → drop the token.
        return self.status == 410 or self.reason in {"BadDeviceToken", "Unregistered"}


class ApnsClient:
    """Sends alert pushes to one or many device tokens."""

    def __init__(
        self,
        *,
        key_path: str | None = None,
        key_id: str | None = None,
        team_id: str | None = None,
        bundle_id: str | None = None,
        env: str | None = None,
    ) -> None:
        self.key_path = key_path or os.environ.get("SIBYL_APNS_KEY_PATH", "/etc/sibyl/apns_key.p8")
        self.key_id = key_id or os.environ.get("SIBYL_APNS_KEY_ID", "")
        self.team_id = team_id or os.environ.get("SIBYL_APNS_TEAM_ID", "8X2282WFH8")
        self.bundle_id = bundle_id or os.environ.get("SIBYL_APNS_BUNDLE_ID", "io.oldham.sibyl")
        env = (env or os.environ.get("SIBYL_APNS_ENV", "production")).lower()
        self.host = _SANDBOX_HOST if env.startswith("sandbox") else _PROD_HOST
        self._jwt: str | None = None
        self._jwt_iat: float = 0.0
        self._signing_key: ec.EllipticCurvePrivateKey | None = None

    def _load_key(self) -> ec.EllipticCurvePrivateKey:
        if self._signing_key is not None:
            return self._signing_key
        if not self.key_id:
            raise ApnsConfigError("SIBYL_APNS_KEY_ID is not set")
        try:
            pem = Path(self.key_path).read_bytes()
        except OSError as exc:
            raise ApnsConfigError(f"cannot read APNs key at {self.key_path}: {exc}") from exc
        key = load_pem_private_key(pem, password=None)
        if not isinstance(key, ec.EllipticCurvePrivateKey):
            raise ApnsConfigError("APNs key is not an EC private key")
        self._signing_key = key
        return key

    def _provider_token(self) -> str:
        now = time.time()
        if self._jwt is not None and (now - self._jwt_iat) < _TOKEN_TTL_S:
            return self._jwt
        key = self._load_key()
        header = {"alg": "ES256", "kid": self.key_id}
        claims = {"iss": self.team_id, "iat": int(now)}
        signing_input = (
            _b64(json.dumps(header, separators=(",", ":")).encode())
            + b"."
            + _b64(json.dumps(claims, separators=(",", ":")).encode())
        )
        der = key.sign(signing_input, ec.ECDSA(hashes.SHA256()))
        r, s = decode_dss_signature(der)
        raw = r.to_bytes(32, "big") + s.to_bytes(32, "big")
        self._jwt = (signing_input + b"." + _b64(raw)).decode()
        self._jwt_iat = now
        return self._jwt

    def send(
        self,
        token: str,
        title: str,
        body: str,
        *,
        sound: str = "default",
        extra: dict | None = None,
        client: httpx.Client | None = None,
    ) -> ApnsResult:
        aps: dict = {"alert": {"title": title, "body": body}, "sound": sound}
        payload: dict = {"aps": aps}
        if extra:
            payload.update(extra)
        headers = {
            "authorization": f"bearer {self._provider_token()}",
            "apns-topic": self.bundle_id,
            "apns-push-type": "alert",
            "apns-priority": "10",
        }
        url = f"{self.host}/3/device/{token}"
        owns = client is None
        client = client or httpx.Client(http2=True, timeout=10.0)
        try:
            resp = client.post(url, content=json.dumps(payload).encode(), headers=headers)
            reason = ""
            if resp.status_code != 200:
                try:
                    reason = resp.json().get("reason", "")
                except Exception:  # noqa: BLE001
                    reason = resp.text[:120]
            return ApnsResult(token=token, status=resp.status_code, reason=reason)
        finally:
            if owns:
                client.close()

    def send_to_all(
        self, tokens: list[str], title: str, body: str, *, extra: dict | None = None
    ) -> list[ApnsResult]:
        """Send the same alert to every token over one shared HTTP/2 connection."""
        results: list[ApnsResult] = []
        with httpx.Client(http2=True, timeout=10.0) as client:
            for tok in tokens:
                results.append(self.send(tok, title, body, extra=extra, client=client))
        return results
