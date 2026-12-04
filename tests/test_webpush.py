"""webpush.py: the RFC 8291 example byte for byte, what a browser decrypts, the VAPID token, and
which push services the hub will send to. Skipped without the cryptography package."""
import base64
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "hiroba" / "server"))
import webpush as w  # noqa: E402

needs_crypto = unittest.skipUnless(w.available(), "web push needs the cryptography package")

UA_PUBLIC = "BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4"
UA_PRIVATE = "q1dXpw3UpT5VOmu_cf_v6ih07Aems3njxI-JWgLcM94"
AUTH = "BTBZMqHH6r4Tts7J_aSIgg"


def browser_decrypt(body: bytes, ua_private: str, ua_public: str, auth: str) -> bytes:
    """What the receiving browser does (RFC 8291 section 3), written from the user agent's side."""
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    salt, idlen = body[:16], body[20]
    as_public, ct = body[21:21 + idlen], body[21 + idlen:]
    key = ec.derive_private_key(int.from_bytes(w.unb64u(ua_private), "big"), ec.SECP256R1())
    shared = key.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), as_public))
    ikm = w._hkdf(w.unb64u(auth), shared, b"WebPush: info\x00" + w.unb64u(ua_public) + as_public, 32)
    cek = w._hkdf(salt, ikm, b"Content-Encoding: aes128gcm\x00", 16)
    nonce = w._hkdf(salt, ikm, b"Content-Encoding: nonce\x00", 12)
    plain = AESGCM(cek).decrypt(nonce, ct, None)
    assert plain.endswith(b"\x02")
    return plain[:-1]


@needs_crypto
class WebPushTest(unittest.TestCase):
    def test_the_rfc_8291_example_byte_for_byte(self):
        from cryptography.hazmat.primitives.asymmetric import ec
        as_key = ec.derive_private_key(int.from_bytes(w.unb64u("yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw"), "big"), ec.SECP256R1())
        out = w.encrypt(b"When I grow up, I want to be a watermelon", UA_PUBLIC, AUTH, _as_key=as_key,
                        _salt=w.unb64u("DGv6ra1nlYgDCS1FRnbzlw"))
        self.assertEqual(w.b64u(out), "DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27mlmlMoZIIgDll6e3vCYLocInmYWAmS6TlzA"
                                      "C8wEqKK6PBru3jl7A_yl95bQpu6cVPTpK4Mqgkf1CXztLVBSt2Ks3oZwbuwXPXLWyouBWLVWGNWQexSgSxsj_Qulcy4a-fN")
        # The hub itself sends with a fresh key and salt each time, which no fixed vector can pin: a browser must
        # still read what it sends.
        msg = json.dumps({"title": "Hiroba · Slack", "body": "reply to Ana"}).encode()
        self.assertEqual(browser_decrypt(w.encrypt(msg, UA_PUBLIC, AUTH), UA_PRIVATE, UA_PUBLIC, AUTH), msg)

    def test_the_vapid_token_is_signed_for_the_push_service_origin(self):
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
        keys = w.new_keys()
        hdr = w.vapid_auth("https://web.push.apple.com/QGuQyavXutnMH", keys, "https://example.org", now=1000)
        t = hdr.split("t=", 1)[1].split(",", 1)[0]
        self.assertTrue(hdr.endswith("k=" + keys["public"]))
        head, body, sig = t.split(".")
        claims = json.loads(base64.urlsafe_b64decode(body + "=="))
        self.assertEqual(claims, {"aud": "https://web.push.apple.com", "exp": 1000 + 12 * 3600, "sub": "https://example.org"})
        raw = w.unb64u(sig)
        pub = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), w.unb64u(keys["public"]))
        pub.verify(encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big")),
                   f"{head}.{body}".encode(), ec.ECDSA(hashes.SHA256()))

    def test_only_known_push_services_over_https(self):
        ok = w.endpoint_ok
        self.assertTrue(ok("https://fcm.googleapis.com/fcm/send/abc"))
        self.assertTrue(ok("https://web.push.apple.com/abc"))
        self.assertTrue(ok("https://updates.push.services.mozilla.com/wpush/v2/abc"))
        self.assertTrue(ok("https://wns2-par02p.notify.windows.com/w/?token=x"))
        self.assertFalse(ok("http://fcm.googleapis.com/fcm/send/abc"))
        self.assertFalse(ok("https://fcm.googleapis.com.evil.example/x"))
        self.assertFalse(ok("https://evilpush.apple.com.example/x"))
        self.assertFalse(ok("https://192.168.11.33:8790/api/draft"))
        self.assertFalse(ok("https://user:pw@fcm.googleapis.com/x"))
        self.assertFalse(ok("https://fcm.googleapis.com:8443/x"))
        self.assertTrue(ok("https://push.example.net/x", ("push.example.net",)))

    def test_a_subscription_with_bad_keys_is_refused(self):
        good = {"endpoint": "https://fcm.googleapis.com/fcm/send/abc", "keys": {"p256dh": UA_PUBLIC, "auth": AUTH}}
        self.assertEqual(w.check_subscription(good)["p256dh"], UA_PUBLIC)
        for bad in ({}, {"endpoint": good["endpoint"]}, {**good, "keys": {"p256dh": UA_PUBLIC, "auth": "AAAA"}},
                    {**good, "keys": {"p256dh": w.b64u(b"\x04" + b"\x01" * 64), "auth": AUTH}},  # not on the curve
                    {**good, "endpoint": "https://example.org/x"}):
            with self.assertRaises(w.PushError):
                w.check_subscription(bad)


if __name__ == "__main__":
    unittest.main()
