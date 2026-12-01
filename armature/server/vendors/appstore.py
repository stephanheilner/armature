"""App Store Connect connections: an API key's ES256 token, and the reads crash-watch makes with it.

The token is signed on the server for each session and good for 15 minutes, so the private key never leaves it.
"""
from __future__ import annotations

import base64
import json
import re
from datetime import datetime
from typing import Any

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

from armature.server.vendors import VendorError, Verified, call, client, json_of

API = "https://api.appstoreconnect.apple.com"
AUDIENCE = "appstoreconnect-v1"
TIMEOUT = 30.0
LIFETIME = 15 * 60
JSON = "application/json"
# Diagnostic logs answer 406 to anything else, application/json included.
DIAGNOSTIC_LOGS = "application/vnd.apple.diagnostic-logs+json"
BODY_MAX = 4 * 1024 * 1024
KEY_ID = re.compile(r"^[A-Z0-9]{10}$")
ISSUER_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
APP_ID = re.compile(r"^[0-9]{1,20}$")


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _load(text: str) -> ec.EllipticCurvePrivateKey:
    try:
        key = serialization.load_pem_private_key(text.encode(), password=None)
    except (ValueError, TypeError) as exc:
        raise VendorError("private_key_p8 is not a readable .p8 key.") from exc
    if not isinstance(key, ec.EllipticCurvePrivateKey) or not isinstance(key.curve, ec.SECP256R1):
        raise VendorError("private_key_p8 is not a P-256 key.")
    return key


def private_key(text: str) -> str:
    """An App Store Connect .p8 key, checked to be a P-256 private key."""
    _load(text)
    return text.strip()


def es256(private_key_p8: str, key_id: str, claims: dict[str, Any]) -> str:
    header = _b64(json.dumps({"alg": "ES256", "kid": key_id, "typ": "JWT"}, separators=(",", ":")).encode())
    body = _b64(json.dumps(claims, separators=(",", ":")).encode())
    signing = f"{header}.{body}".encode()
    r, s = decode_dss_signature(_load(private_key_p8).sign(signing, ec.ECDSA(hashes.SHA256())))
    return f"{header}.{body}.{_b64(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))}"


def token(creds: dict[str, str], config: dict[str, Any], now: datetime) -> str:
    key = creds.get("private_key_p8")
    if not isinstance(key, str) or not key:
        raise VendorError("The App Store Connect key can't be read.")
    stamp = int(now.timestamp())
    return es256(key, config["key_id"], {"iss": config["issuer_id"], "aud": AUDIENCE, "iat": stamp,
                                         "exp": stamp + LIFETIME})


class Session:
    """GETs against the App Store Connect API with one token, on one pinned, no-redirect client."""

    def __init__(self, creds: dict[str, str], config: dict[str, Any], *, now: datetime,
                 transport: httpx.BaseTransport | None = None):
        self._bearer = token(creds, config, now)
        self._http = client(transport, TIMEOUT)

    def __enter__(self) -> Session:
        return self

    def __exit__(self, *exc: Any) -> None:
        self._http.close()

    def get(self, path: str, what: str, params: dict[str, Any] | None = None, accept: str = JSON) -> Any:
        return self._get(f"{API}{path}", what, params, accept)

    def follow(self, link: Any, what: str) -> Any:
        """A list's next page. Only a link back to the API's own /v1/ paths is followed, so the token stays there."""
        if not isinstance(link, str) or not link.startswith(f"{API}/v1/"):
            raise VendorError(f"App Store Connect GET {what} answered with a next link elsewhere.")
        return self._get(link, what, None, JSON)

    def _get(self, url: str, what: str, params: dict[str, Any] | None, accept: str) -> Any:
        response = call(self._http, "GET", url, f"App Store Connect GET {what}",
                        headers={"Authorization": f"Bearer {self._bearer}", "Accept": accept},
                        params=params, stream=True)
        return json_of(response, f"App Store Connect GET {what}", BODY_MAX)


def verify(creds: dict[str, str], config: dict[str, Any], *, now: datetime,
           transport: httpx.BaseTransport | None = None) -> Verified:
    with Session(creds, config, now=now, transport=transport) as asc:
        found = asc.get(f"/v1/apps/{config['app_id']}", "/v1/apps/{id}", {"fields[apps]": "name,bundleId"})
    attributes = ((found.get("data") or {}).get("attributes") or {}) if isinstance(found, dict) else {}
    return Verified(identity={"app": attributes.get("name"), "bundle_id": attributes.get("bundleId")})
