"""
Regressionstest für Session-Revocation: Rollen-Änderung und Sperrung müssen
ohne erneuten Login greifen (Rolle/Status werden pro Request aus der DB
nachgeladen statt dem eingefrorenen Token-Payload zu vertrauen).
"""

try:  # Testumgebung (isolierte DB/Secrets) vor App-Imports setzen
    from . import _bootstrap  # noqa: F401
except ImportError:  # pragma: no cover
    import _bootstrap  # noqa: F401

import unittest
import uuid

from shared.api_deps import enrich_session_permissions, verify_session_token
from shared.auth_store import admin_auth_manager
from shared.database import upsert_telegram_user_permission


def _register_user(role: str, is_allowed: int) -> tuple:
    tg_id = int(uuid.uuid4().int % 9_000_000_000 + 1_000_000_000)
    row = upsert_telegram_user_permission(
        identifier=str(tg_id),
        is_allowed=is_allowed,
        role=role,
        note="session revocation test",
    )
    return tg_id, int(row["id"])


class TestSessionRevocation(unittest.TestCase):
    def test_role_change_takes_effect_without_relogin(self):
        tg_id, _uid = _register_user(role="admin", is_allowed=1)
        token = admin_auth_manager.create_session_token(
            admin_label=f"tg_{tg_id}", role="admin", is_allowed=True, telegram_id=tg_id
        )
        payload = verify_session_token(token)
        self.assertIsNotNone(payload)
        self.assertEqual(payload["role"], "admin")

        # Herabstufung in der DB muss im NÄCHSTEN Request greifen:
        upsert_telegram_user_permission(identifier=str(tg_id), is_allowed=1, role="viewer")
        refreshed = verify_session_token(token)
        self.assertEqual(refreshed["role"], "viewer")

    def test_block_takes_effect_without_relogin(self):
        tg_id, _uid = _register_user(role="user", is_allowed=1)
        token = admin_auth_manager.create_session_token(
            admin_label=f"tg_{tg_id}", role="user", is_allowed=True, telegram_id=tg_id
        )
        payload = verify_session_token(token)
        self.assertEqual(int(payload["is_allowed"]), 1)

        upsert_telegram_user_permission(identifier=str(tg_id), is_allowed=-1, role="user")
        refreshed = verify_session_token(token)
        self.assertEqual(int(refreshed["is_allowed"]), -1)

    def test_otp_sessions_keep_token_role(self):
        # OTP-Sessions tragen KEINE telegram_id (sub = freigebender Admin).
        # Der Refresh darf hier nicht greifen, sonst erbte der Login-Nutzer
        # die Rechte des Approvers.
        tg_id, _uid = _register_user(role="viewer", is_allowed=1)
        token = admin_auth_manager.create_session_token(
            admin_label="@approving_admin", role="admin", is_allowed=True, telegram_id=None
        )
        payload = verify_session_token(token)
        self.assertEqual(payload["role"], "admin")
        self.assertNotIn("telegram_id", payload or {})

    def test_enrich_without_telegram_id_is_unchanged(self):
        payload = {"sub": "api_key", "role": "admin", "is_allowed": True}
        result = enrich_session_permissions(dict(payload))
        self.assertEqual(result["role"], "admin")
        self.assertTrue(result["is_allowed"])


if __name__ == "__main__":
    unittest.main()
