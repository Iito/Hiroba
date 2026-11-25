"""Passkey (WebAuthn) checks for the reviewer sign-in: just enough to register a passkey and verify a
sign-in, with no attestation (the hub doesn't care which authenticator made the key).

Signature checks need the `cryptography` package (the container installs it). Without it,
available() is False and the hub keeps to the passcode.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json

try:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
except ImportError:  # pragma: no cover - depends on the install
    ec = None

ES256, RS256 = -7, -257
FLAG_UP, FLAG_UV, FLAG_AT = 0x01, 0x04, 0x40


class PasskeyError(ValueError):
    pass


def available() -> bool:
    return ec is not None


def b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def unb64u(s: str) -> bytes:
    try:
        return base64.urlsafe_b64decode(str(s) + "=" * (-len(str(s)) % 4))
    except (ValueError, TypeError) as e:
        raise PasskeyError("bad base64") from e


def cbor(data: bytes, i: int = 0):
    """Decode one CBOR item at i: (value, next index). Only what WebAuthn uses; no indefinite lengths."""
    if i >= len(data):
        raise PasskeyError("truncated CBOR")
    major, info = data[i] >> 5, data[i] & 31
    i += 1
    if info < 24:
        n = info
    elif info in (24, 25, 26, 27):
        size = 1 << (info - 24)
        if i + size > len(data):
            raise PasskeyError("truncated CBOR")
        n, i = int.from_bytes(data[i:i + size], "big"), i + size
    else:
        raise PasskeyError("unsupported CBOR")
    if major == 0:
        return n, i
    if major == 1:
        return -1 - n, i
    if major in (2, 3):
        if i + n > len(data):
            raise PasskeyError("truncated CBOR")
        raw = data[i:i + n]
        return (raw if major == 2 else raw.decode()), i + n
    if major == 4:
        out = []
        for _ in range(n):
            v, i = cbor(data, i)
            out.append(v)
        return out, i
    if major == 5:
        out = {}
        for _ in range(n):
            k, i = cbor(data, i)
            v, i = cbor(data, i)
            out[k] = v
        return out, i
    if major == 7 and info in (20, 21, 22):
        return {20: False, 21: True, 22: None}[info], i
    raise PasskeyError("unsupported CBOR")


def _client_data(raw: bytes, kind: str, challenge: str, origin: str) -> None:
    try:
        cd = json.loads(raw)
    except ValueError as e:
        raise PasskeyError("bad client data") from e
    if not isinstance(cd, dict) or cd.get("type") != kind:
        raise PasskeyError("wrong ceremony")
    if not hmac.compare_digest(str(cd.get("challenge", "")), challenge):
        raise PasskeyError("wrong or expired challenge")
    if cd.get("origin") != origin:
        raise PasskeyError("wrong origin")
    if cd.get("crossOrigin"):
        raise PasskeyError("cross-origin request")


def _auth_data(ad: bytes, rp_id: str) -> tuple:
    """(flags, sign count, rest) after checking the RP hash and that the user was present and verified."""
    if len(ad) < 37:
        raise PasskeyError("short authenticator data")
    if not hmac.compare_digest(ad[:32], hashlib.sha256(rp_id.encode()).digest()):
        raise PasskeyError("passkey is for another site")
    flags = ad[32]
    if not flags & FLAG_UP or not flags & FLAG_UV:
        raise PasskeyError("the device didn't verify you (Face ID, fingerprint or PIN)")
    return flags, int.from_bytes(ad[33:37], "big"), ad[37:]


def _public_key(cose: dict):
    alg = cose.get(3)
    if alg == ES256 and cose.get(1) == 2 and cose.get(-1) == 1:
        x, y = cose.get(-2), cose.get(-3)
        if not (isinstance(x, bytes) and isinstance(y, bytes) and len(x) == len(y) == 32):
            raise PasskeyError("bad EC key")
        return alg, ec.EllipticCurvePublicNumbers(int.from_bytes(x, "big"), int.from_bytes(y, "big"), ec.SECP256R1()).public_key()
    if alg == RS256 and cose.get(1) == 3:
        n, e = cose.get(-1), cose.get(-2)
        if not (isinstance(n, bytes) and isinstance(e, bytes)) or len(n) < 256:
            raise PasskeyError("bad RSA key")
        return alg, rsa.RSAPublicNumbers(int.from_bytes(e, "big"), int.from_bytes(n, "big")).public_key()
    raise PasskeyError("unsupported key type (ES256 or RS256 only)")


def register(client_data: bytes, attestation: bytes, challenge: str, origin: str, rp_id: str) -> dict:
    """Check a new passkey; returns {"id", "alg", "pub" (PEM), "count"} to store."""
    if not available():
        raise PasskeyError("passkeys need the cryptography package on the server")
    _client_data(client_data, "webauthn.create", challenge, origin)
    att, _ = cbor(attestation)
    if not isinstance(att, dict) or not isinstance(att.get("authData"), bytes):
        raise PasskeyError("bad attestation")
    flags, count, rest = _auth_data(att["authData"], rp_id)
    if not flags & FLAG_AT or len(rest) < 18:
        raise PasskeyError("no credential in the response")
    n = int.from_bytes(rest[16:18], "big")
    cred_id, key_bytes = rest[18:18 + n], rest[18 + n:]
    if len(cred_id) != n or not 16 <= n <= 1023:
        raise PasskeyError("bad credential id")
    cose, _ = cbor(key_bytes)
    if not isinstance(cose, dict):
        raise PasskeyError("bad public key")
    alg, key = _public_key(cose)
    pem = key.public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
    return {"id": b64u(cred_id), "alg": alg, "pub": pem, "count": count}


def verify(stored: dict, client_data: bytes, auth_data: bytes, signature: bytes, challenge: str, origin: str, rp_id: str) -> int:
    """Check a sign-in against a stored passkey; returns the new sign count."""
    if not available():
        raise PasskeyError("passkeys need the cryptography package on the server")
    _client_data(client_data, "webauthn.get", challenge, origin)
    _, count, _ = _auth_data(auth_data, rp_id)
    key = serialization.load_pem_public_key(stored["pub"].encode())
    signed = auth_data + hashlib.sha256(client_data).digest()
    try:
        if stored["alg"] == ES256:
            key.verify(signature, signed, ec.ECDSA(hashes.SHA256()))
        else:
            key.verify(signature, signed, padding.PKCS1v15(), hashes.SHA256())
    except (InvalidSignature, ValueError) as e:
        raise PasskeyError("signature doesn't match") from e
    # Synced passkeys (iCloud, Google) always report 0. A device key that goes backwards was copied.
    if count and stored.get("count") and count <= stored["count"]:
        raise PasskeyError("sign count went backwards: this passkey may have been copied")
    return count
