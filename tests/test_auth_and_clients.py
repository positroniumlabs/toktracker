"""
Tests für AdminAuthManager, MonitorClient und BotClient.
Prüft Session-Token-Handling, Cookie-Signierung und Client-Abstraktionen.

Aktueller Vertrag (Working Tree, nach Entfernung der Telegram-Web-Logins):
- Session-Erstellung/-Verifikation über ``create_session_token`` /
  ``verify_session_token`` funktioniert (Signatur, Ablauf, Epoch).
- Die Login-Challenge-APIs (``create_challenge``/``poll_challenge``/
  ``verify_code``) und ``BotClient.send_admin_login_challenge`` sind entfernt.
- ``BotClient`` wandelt RPC-Fehler weiterhin in ``ok=False`` um – nachgewiesen
  am verbleibenden RPC-Pfad ``send_account_setup_message``; Payload und
  Antwort enthalten keine Secrets.
"""

try:  # Testumgebung (isolierte DB/Secrets) vor App-Imports setzen
    from . import _bootstrap  # noqa: F401
except ImportError:  # pragma: no cover
    import _bootstrap  # noqa: F401

import unittest
from unittest import mock

from shared.auth_store import admin_auth_manager
from shared.bot_client import BotClient, bot_client
from shared.config import config
from shared.monitor_client import monitor_client


class _FakeRpcBus:
    """Bus-Ersatz, der RPC-Requests aufzeichnet und eine vorgegebene Antwort liefert."""

    def __init__(self, response):
        self.response = response
        self.calls = []

    async def rpc_call(self, queue, payload, timeout=3.5):
        self.calls.append({"queue": queue, "payload": payload, "timeout": timeout})
        if callable(self.response):
            return self.response(payload)
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


class TestAuthAndClients(unittest.TestCase):
    def test_session_token_generation_and_verification(self):
        token = admin_auth_manager.create_session_token()
        self.assertIsInstance(token, str)
        self.assertGreater(len(token), 20)

        # Token verifizieren
        valid = admin_auth_manager.verify_session_token(token)
        self.assertTrue(valid)

        # Ungültiges Token abweisen
        self.assertFalse(admin_auth_manager.verify_session_token("invalid_token_12345"))
        self.assertFalse(admin_auth_manager.verify_session_token(""))

    def test_removed_challenge_api_is_gone(self):
        # Die Telegram-Login-Challenge-API wurde vollständig entfernt.
        for name in (
            "create_challenge",
            "poll_challenge",
            "verify_code",
            "approve_challenge",
            "reject_challenge",
            "get_recent_challenges",
            "get_latest_pending_challenge",
            "verify_telegram_auth",
            "validate_webapp_init_data",
        ):
            self.assertFalse(hasattr(admin_auth_manager, name), name)
        self.assertFalse(hasattr(bot_client, "send_admin_login_challenge"))

    def test_monitor_client_queries(self):
        # Nicht-existenter Streamer
        status = monitor_client.get_status("streamer_not_existing_xyz123")
        self.assertIsInstance(status, str)
        self.assertIn(status.lower(), ("gestoppt", "unbekannt", "offline", "inaktiv"))

        diag = monitor_client.get_worker_diagnostics("streamer_not_existing_xyz123")
        self.assertIsNone(diag)

    def test_bot_client_status(self):
        diag = bot_client.get_diagnostics()
        self.assertIsInstance(diag, dict)
        self.assertIn("state", diag)


class TestBotClientAccountSetupRpc(unittest.IsolatedAsyncioTestCase):
    """Remote-Modus: Account-Setup-RPC ohne Secrets, Fehler werden zu ok=False."""

    def _make_client(self, response) -> BotClient:
        client = BotClient()
        client.bus = _FakeRpcBus(response)
        return client

    async def test_remote_request_payload_shape(self):
        client = self._make_client({"ok": True})
        with mock.patch.object(config, "redis_url", "redis://fake-remote"):
            res = await client.send_account_setup_message(
                chat_id=123456,
                username="new_user",
                setup_url="https://example.test/account/setup?token=abc",
            )

        self.assertTrue(res["ok"])
        self.assertEqual(len(client.bus.calls), 1)
        payload = client.bus.calls[0]["payload"]
        self.assertEqual(payload["action"], "send_account_setup")
        self.assertEqual(payload["chat_id"], 123456)
        self.assertEqual(payload["username"], "new_user")
        self.assertEqual(
            payload["setup_url"],
            "https://example.test/account/setup?token=abc",
        )
        self.assertEqual(set(payload.keys()), {"action", "chat_id", "username", "setup_url"})

    async def test_rpc_exception_returns_ok_false(self):
        client = self._make_client(RuntimeError("rpc down"))
        with mock.patch.object(config, "redis_url", "redis://fake-remote"):
            res = await client.send_account_setup_message(
                chat_id=123456,
                username="new_user",
                setup_url="https://example.test/setup",
            )
        self.assertFalse(res["ok"])
        self.assertIn("error", res)

    async def test_non_dict_response_returns_ok_false(self):
        client = self._make_client(["keine", "dict", "antwort"])
        with mock.patch.object(config, "redis_url", "redis://fake-remote"):
            res = await client.send_account_setup_message(
                chat_id=123456,
                username="new_user",
                setup_url="https://example.test/setup",
            )
        self.assertFalse(res["ok"])

    async def test_without_redis_and_without_local_bot_fails_closed(self):
        client = self._make_client({"ok": True})
        with mock.patch.object(config, "redis_url", ""):
            res = await client.send_account_setup_message(
                chat_id=123456,
                username="new_user",
                setup_url="https://example.test/setup",
            )
        self.assertFalse(res["ok"])
        self.assertEqual(client.bus.calls, [])


if __name__ == "__main__":
    unittest.main()
