"""
Tests für die Auth-Härtung: Token-Manipulation, abgelaufene Sessions und
Epoch-Bindung.

Aktueller Vertrag (Working Tree, nach Entfernung der Telegram-Web-Logins):
- Die Challenge-APIs (``verify_code``/``poll_challenge``) sind entfernt; übrig
  bleiben Session-Token mit gültigem persistentem Epoch.
- Sessions benötigen einen gültigen persistenten Epoch.
"""

try:  # Testumgebung (isolierte DB/Secrets) vor App-Imports setzen
    from . import _bootstrap  # noqa: F401
except ImportError:  # pragma: no cover
    import _bootstrap  # noqa: F401

import base64
import hashlib
import hmac
import json
import time
import unittest

from shared.auth_store import admin_auth_manager
from shared.config import config
from shared.session_revocation import get_session_epoch, get_user_session_epoch


def _sign(payload: dict) -> str:
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    b64 = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    sig = hmac.new(config.session_secret.encode("utf-8"), b64.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{b64}.{sig}"


def _valid_payload(**overrides) -> dict:
    payload = {
        "sub": "tester",
        "role": "admin",
        "is_allowed": True,
        "iat": int(time.time()),
        "exp": int(time.time()) + 300,
        "epoch": get_session_epoch(),
    }
    payload.update(overrides)
    return payload


def _decode(token: str) -> dict:
    body = token.rsplit(".", 1)[0]
    raw = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4))
    return json.loads(raw.decode("utf-8"))


class TestSessionTokens(unittest.TestCase):
    def test_valid_token_roundtrip(self):
        token = admin_auth_manager.create_session_token(admin_label="tester")
        payload = admin_auth_manager.verify_session_token(token)
        self.assertIsNotNone(payload)
        self.assertEqual(payload["sub"], "tester")
        self.assertEqual(payload["role"], "admin")

    def test_tampered_signature_is_rejected(self):
        token = admin_auth_manager.create_session_token()
        body, sig = token.rsplit(".", 1)
        flipped = ("1" if sig[0] == "0" else "0") + sig[1:]
        self.assertIsNone(admin_auth_manager.verify_session_token(f"{body}.{flipped}"))

    def test_modified_payload_is_rejected(self):
        token = admin_auth_manager.create_session_token(role="user")
        body, sig = token.rsplit(".", 1)
        raw = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4))
        payload = json.loads(raw)
        payload["role"] = "admin"
        forged_body = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
        self.assertIsNone(admin_auth_manager.verify_session_token(f"{forged_body}.{sig}"))

    def test_expired_token_is_rejected(self):
        expired = _sign(_valid_payload(exp=int(time.time()) - 10))
        self.assertIsNone(admin_auth_manager.verify_session_token(expired))

    def test_token_bound_to_session_secret(self):
        foreign = _sign(_valid_payload(sub="x"))
        self.assertIsNotNone(admin_auth_manager.verify_session_token(foreign))

        original = config.session_secret
        try:
            config.session_secret = "ein-anderes-secret-" + "x" * 32
            self.assertIsNone(admin_auth_manager.verify_session_token(foreign))
        finally:
            config.session_secret = original

    def test_token_without_epoch_is_rejected(self):
        # Alt-Token aus Zeiten vor der Epoch-Einführung muss ungültig sein.
        payload = _valid_payload()
        del payload["epoch"]
        self.assertIsNone(admin_auth_manager.verify_session_token(_sign(payload)))

    def test_token_with_stale_epoch_is_rejected(self):
        stale = _sign(_valid_payload(epoch=get_session_epoch() + 1))
        self.assertIsNone(admin_auth_manager.verify_session_token(stale))

    def test_telegram_token_uses_user_epoch(self):
        # Sessions mit telegram_id tragen einen pro-Nutzer user_epoch statt
        # des globalen Epoch.
        tg_id = 770001
        token = admin_auth_manager.create_session_token(admin_label="tg_user", telegram_id=tg_id)
        payload = admin_auth_manager.verify_session_token(token)
        self.assertIsNotNone(payload)
        self.assertEqual(payload["telegram_id"], tg_id)
        self.assertEqual(payload["user_epoch"], get_user_session_epoch(tg_id))
        self.assertNotIn("epoch", payload)

    def test_telegram_token_with_stale_user_epoch_is_rejected(self):
        tg_id = 770002
        payload = _valid_payload(telegram_id=tg_id, user_epoch=get_user_session_epoch(tg_id) + 1)
        del payload["epoch"]  # Telegram-Sessions tragen keinen globalen Epoch
        self.assertIsNone(admin_auth_manager.verify_session_token(_sign(payload)))

    def test_telegram_token_without_user_epoch_is_rejected(self):
        tg_id = 770003
        payload = _valid_payload(telegram_id=tg_id)
        del payload["epoch"]
        self.assertIsNone(admin_auth_manager.verify_session_token(_sign(payload)))

    def test_delegated_session_ttl_is_one_hour(self):
        # Delegierte Sessions (ENV-Fallback ohne telegram_id/web_user_id) laufen
        # nach DELEGATED_SESSION_TTL_SECONDS ab, nicht nach der Standard-Session-TTL.
        token = admin_auth_manager.create_session_token(admin_label="delegated")
        payload = _decode(token)
        self.assertNotIn("telegram_id", payload)
        self.assertEqual(
            payload["exp"] - payload["iat"],
            admin_auth_manager.DELEGATED_SESSION_TTL_SECONDS,
        )
        self.assertEqual(admin_auth_manager.DELEGATED_SESSION_TTL_SECONDS, 3600)

    def test_telegram_session_keeps_standard_ttl(self):
        tg_id = 770004
        token = admin_auth_manager.create_session_token(admin_label="tg", telegram_id=tg_id)
        payload = _decode(token)
        self.assertEqual(payload["telegram_id"], tg_id)
        self.assertEqual(
            payload["exp"] - payload["iat"],
            admin_auth_manager.session_ttl_seconds(),
        )


if __name__ == "__main__":
    unittest.main()
