"""
Tests für die Auth-Härtung: Challenge-Sperre nach Fehlversuchen, Client-Token-Bindung,
Token-Manipulation und abgelaufene Sessions.

Aktueller Vertrag (Working Tree):
- ``verify_code`` und ``poll_challenge`` benötigen challenge_id UND client_token.
- Falsche/fehlende Tokens dürfen eine Challenge niemals mutieren (keine Attempts,
  kein Statuswechsel, kein Consume).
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


def _new_challenge():
    challenge = admin_auth_manager.create_challenge(client_info="unittest")
    return challenge["challenge_id"], challenge["client_token"], challenge


class TestChallengeLocking(unittest.TestCase):
    def test_wrong_code_locks_challenge(self):
        cid, token, _ch = _new_challenge()

        for _ in range(admin_auth_manager.MAX_CODE_ATTEMPTS):
            self.assertIsNone(
                admin_auth_manager.verify_code("000000", challenge_id=cid, client_token=token)
            )

        self.assertEqual(admin_auth_manager.poll_challenge(cid, token)["status"], "locked")

    def test_locked_challenge_rejects_correct_code(self):
        cid, token, ch = _new_challenge()
        for _ in range(admin_auth_manager.MAX_CODE_ATTEMPTS):
            admin_auth_manager.verify_code("000000", challenge_id=cid, client_token=token)

        self.assertIsNone(
            admin_auth_manager.verify_code(ch["code"], challenge_id=cid, client_token=token)
        )
        self.assertEqual(admin_auth_manager.poll_challenge(cid, token)["status"], "locked")

    def test_correct_code_consumes_challenge(self):
        cid, token, ch = _new_challenge()
        label = admin_auth_manager.verify_code(ch["code"], challenge_id=cid, client_token=token)
        self.assertIsNotNone(label)
        self.assertEqual(admin_auth_manager.poll_challenge(cid, token)["status"], "consumed")

    def test_attempts_are_counted(self):
        cid, token, _ch = _new_challenge()
        admin_auth_manager.verify_code("000000", challenge_id=cid, client_token=token)
        admin_auth_manager.verify_code("000000", challenge_id=cid, client_token=token)
        self.assertEqual(admin_auth_manager.poll_challenge(cid, token)["attempts"], 2)


class TestClientTokenBinding(unittest.TestCase):
    """Falsche oder fehlende Tokens duerfen eine Challenge niemals mutieren."""

    def test_verify_without_credentials_returns_none(self):
        cid, token, ch = _new_challenge()
        # Weder challenge_id noch client_token
        self.assertIsNone(admin_auth_manager.verify_code(ch["code"]))
        # Nur challenge_id
        self.assertIsNone(admin_auth_manager.verify_code(ch["code"], challenge_id=cid))
        # Nur client_token
        self.assertIsNone(admin_auth_manager.verify_code(ch["code"], client_token=token))

        # Die Challenge muss unveraendert sein: kein Attempt, kein Statuswechsel.
        poll = admin_auth_manager.poll_challenge(cid, token)
        self.assertEqual(poll["status"], "pending")
        self.assertEqual(poll["attempts"], 0)

    def test_wrong_client_token_does_not_count_attempts(self):
        cid, token, _ch = _new_challenge()
        wrong_token = "angreifer-token-" + "x" * 24
        for _ in range(admin_auth_manager.MAX_CODE_ATTEMPTS + 2):
            self.assertIsNone(
                admin_auth_manager.verify_code("000000", challenge_id=cid, client_token=wrong_token)
            )

        # Trotz ueber MAX_CODE_ATTEMPTS falscher Tokens: keine Sperre, keine Attempts.
        poll = admin_auth_manager.poll_challenge(cid, token)
        self.assertEqual(poll["status"], "pending")
        self.assertEqual(poll["attempts"], 0)

    def test_wrong_client_token_cannot_consume_approved_challenge(self):
        cid, token, _ch = _new_challenge()
        admin_auth_manager.approve_challenge(cid, admin_label="admin_test_bot")
        wrong_token = "angreifer-token-" + "y" * 24

        self.assertEqual(
            admin_auth_manager.poll_challenge(cid, wrong_token)["status"], "unauthorized"
        )
        # Die Freigabe muss weiterhin abrufbar sein (nicht konsumiert).
        self.assertEqual(admin_auth_manager.poll_challenge(cid, token)["status"], "approved")
        self.assertEqual(admin_auth_manager.poll_challenge(cid, token)["status"], "consumed")

    def test_poll_without_client_token_is_unauthorized(self):
        cid, token, _ch = _new_challenge()
        self.assertEqual(admin_auth_manager.poll_challenge(cid)["status"], "unauthorized")
        self.assertEqual(admin_auth_manager.poll_challenge(cid, "")["status"], "unauthorized")
        # Challenge unveraendert:
        self.assertEqual(admin_auth_manager.poll_challenge(cid, token)["status"], "pending")

    def test_token_of_other_challenge_is_rejected(self):
        cid_a, token_a, _ch_a = _new_challenge()
        cid_b, _token_b, _ch_b = _new_challenge()
        # Token von Challenge B darf Challenge A weder pollen noch verifizieren.
        self.assertEqual(admin_auth_manager.poll_challenge(cid_a, _token_b)["status"], "unauthorized")
        self.assertIsNone(
            admin_auth_manager.verify_code("000000", challenge_id=cid_a, client_token=_token_b)
        )
        poll = admin_auth_manager.poll_challenge(cid_a, token_a)
        self.assertEqual(poll["status"], "pending")
        self.assertEqual(poll["attempts"], 0)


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
        # Sessions ohne telegram_id (OTP/Poll/Passwort-delegiert) laufen nach
        # DELEGATED_SESSION_TTL_SECONDS ab, nicht nach der Standard-Session-TTL.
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
