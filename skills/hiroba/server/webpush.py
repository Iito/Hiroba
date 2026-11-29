"""Web Push to the reviewer's devices: VAPID (RFC 8292) and aes128gcm payload encryption (RFC 8291),
sent as RFC 8030 push messages. Just enough to tell a phone "a new card is waiting".

The payload is encrypted for the browser that subscribed, so the push service (Apple, Google,
Mozilla) carries only ciphertext. Needs the `cryptography` package, as passkeys do (the container
has it); without it, available() is False and the hub offers no notifications.
"""
from __future__ import annotations

import base64
import json
import os
import struct
import time
import urllib.error
import urllib.parse
import urllib.request

try:
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
except ImportError:  # pragma: no cover - depends on the install
    ec = None

# The push services browsers use. A subscription's endpoint comes from a signed-in reviewer's
# browser, but the hub only ever POSTs to these (plus any the config adds), never to an arbitrary URL.
PUSH_HOSTS = ("fcm.googleapis.com", "updates.push.services.mozilla.com", ".push.apple.com", ".notify.windows.com")


class PushError(ValueError):
    pass


def available() -> bool:
    return ec is not None


def b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def unb64u(s: str) -> bytes:
    try:
        return base64.urlsafe_b64decode(str(s) + "=" * (-len(str(s)) % 4))
    except (ValueError, TypeError) as e:
        raise PushError(f"not base64url: {e}") from None


def _point(key) -> bytes:
    return key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)


def new_keys() -> dict:
    """A VAPID key pair: the private key as PEM, the public one as the browser's applicationServerKey."""
    k = ec.generate_private_key(ec.SECP256R1())
    pem = k.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    return {"private": pem.decode(), "public": b64u(_point(k.public_key()))}


def endpoint_ok(endpoint: str, extra_hosts=()) -> bool:
    try:
        u = urllib.parse.urlsplit(endpoint)
    except ValueError:
        return False
    host = (u.hostname or "").lower()
    if u.scheme != "https" or not host or u.username or u.password or u.port not in (None, 443):
        return False
    return any(host == h.lstrip(".") or (h.startswith(".") and host.endswith(h)) for h in (*PUSH_HOSTS, *extra_hosts))


def check_subscription(sub, extra_hosts=()) -> dict:
    """The parts of a browser PushSubscription the hub keeps, or PushError."""
    if not isinstance(sub, dict) or not isinstance(sub.get("keys"), dict):
        raise PushError("expected a PushSubscription: {endpoint, keys: {p256dh, auth}}")
    endpoint, keys = sub.get("endpoint"), sub["keys"]
    if not isinstance(endpoint, str) or len(endpoint) > 2048 or not endpoint_ok(endpoint, extra_hosts):
        raise PushError("that push service isn't one this hub sends to")
    p256dh, auth = unb64u(keys.get("p256dh", "")), unb64u(keys.get("auth", ""))
    if len(p256dh) != 65 or p256dh[0] != 4 or len(auth) != 16:
        raise PushError("the subscription's keys aren't a P-256 point and a 16-byte secret")
    try:
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), p256dh)
    except ValueError:
        raise PushError("the subscription's p256dh isn't on the curve") from None
    return {"endpoint": endpoint, "p256dh": b64u(p256dh), "auth": b64u(auth)}


def _hkdf(salt: bytes, ikm: bytes, info: bytes, n: int) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=n, salt=salt, info=info).derive(ikm)


def encrypt(payload: bytes, p256dh: str, auth: str, _as_key=None, _salt: bytes | None = None) -> bytes:
    """RFC 8291 aes128gcm: one record, the sender's public key in the header. _as_key and _salt
    exist only so a test can replay the RFC's example."""
    ua_public = unb64u(p256dh)
    secret = unb64u(auth)
    as_key = _as_key or ec.generate_private_key(ec.SECP256R1())
    as_public = _point(as_key.public_key())
    shared = as_key.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_public))
    ikm = _hkdf(secret, shared, b"WebPush: info\x00" + ua_public + as_public, 32)
    salt = _salt or os.urandom(16)
    cek = _hkdf(salt, ikm, b"Content-Encoding: aes128gcm\x00", 16)
    nonce = _hkdf(salt, ikm, b"Content-Encoding: nonce\x00", 12)
    rs = 4096
    if len(payload) + 1 + 16 > rs:
        raise PushError("payload too large for one record")
    body = AESGCM(cek).encrypt(nonce, payload + b"\x02", None)  # \x02: the last record, no padding
    return salt + struct.pack("!IB", rs, len(as_public)) + as_public + body


def vapid_auth(endpoint: str, keys: dict, subject: str, now: float | None = None) -> str:
    """The Authorization header: an ES256 JWT for the push service's origin, plus our public key."""
    u = urllib.parse.urlsplit(endpoint)
    claims = {"aud": f"{u.scheme}://{u.netloc}", "exp": int((now or time.time()) + 12 * 3600), "sub": subject}
    head = b64u(json.dumps({"typ": "JWT", "alg": "ES256"}, separators=(",", ":")).encode())
    body = b64u(json.dumps(claims, separators=(",", ":")).encode())
    key = serialization.load_pem_private_key(keys["private"].encode(), password=None)
    r, s = decode_dss_signature(key.sign(f"{head}.{body}".encode(), ec.ECDSA(hashes.SHA256())))
    sig = b64u(r.to_bytes(32, "big") + s.to_bytes(32, "big"))
    return f"vapid t={head}.{body}.{sig}, k={keys['public']}"


def send(sub: dict, message: dict, keys: dict, subject: str, ttl: int = 86400, timeout: float = 10,
         extra_hosts=()) -> int:
    """POST one encrypted message; the push service's status code (201 sent, 404/410 gone for good),
    or 0 when it can't be reached."""
    if not endpoint_ok(sub["endpoint"], extra_hosts):
        raise PushError("that push service isn't one this hub sends to")
    data = encrypt(json.dumps(message, ensure_ascii=False).encode(), sub["p256dh"], sub["auth"])
    req = urllib.request.Request(sub["endpoint"], data=data, method="POST", headers={
        "TTL": str(ttl), "Urgency": "normal", "Content-Encoding": "aes128gcm",
        "Content-Type": "application/octet-stream", "Authorization": vapid_auth(sub["endpoint"], keys, subject)})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except (urllib.error.URLError, OSError):
        return 0
