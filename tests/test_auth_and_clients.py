"""
Tests für AdminAuthManager, MonitorClient und BotClient.
Prüft Challenge-Handling, Cookie-Signierung und Client-Abstraktionen.

Aktueller Vertrag (Working Tree):
- ``verify_code``/``poll_challenge`` benötigen challenge_id UND client_token.
- Im Remote-Modus erzeugt der Bot die Login-Challenge in seinem eigenen Prozess;
  weder RPC-Request noch RPC-Response dürfen ein Klartext-OTP enthalten.
  Ein erfolgreiches RPC-Result muss challenge_id und client_token tragen.
"""

try:  # Testumgebung (isolierte DB/Secrets) vor App-Imports setzen
    from . import _bootstrap  # noqa: F401
except ImportError:  # pragma: no cover
    import _bootstrap  # noqa: F401

import json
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
        return self.response


class TestAuthAndClients(unittest.TestCase):
    def test_admin_auth_challenge_flow(self):
        # 1. Challenge erstellen (Code & Client-Token werden genau einmal geliefert)
        ch = admin_auth_manager.create_challenge(client_info="Unit-Test-Runner")
        self.assertIn("challenge_id", ch)
        self.assertIn("code", ch)
        self.assertIn("client_token", ch)
        self.assertEqual(len(ch["code"]), 6)
        cid = ch["challenge_id"]
        token = ch["client_token"]

        # 2. Challenge abrufen (mit Browser-Token)
        loaded = admin_auth_manager.poll_challenge(cid, token)
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded["status"], "pending")

        # Falsches Browser-Token wird abgewiesen, ohne die Challenge zu veraendern.
        self.assertEqual(
            admin_auth_manager.poll_challenge(cid, "falsch-" + "x" * 20)["status"],
            "unauthorized",
        )
        self.assertEqual(admin_auth_manager.poll_challenge(cid, token)["status"], "pending")

        # 3. Freigabe durch Admin
        admin_auth_manager.approve_challenge(cid, admin_label="admin_test_bot")
        approved = admin_auth_manager.poll_challenge(cid, token)
        self.assertIsNotNone(approved)
        self.assertEqual(approved["status"], "approved")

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


class TestBotClientRemoteRpc(unittest.IsolatedAsyncioTestCase):
    """Remote-Modus: Der Bot erzeugt die Challenge selbst – kein OTP über RPC."""

    def _make_client(self, response) -> BotClient:
        client = BotClient()
        client.bus = _FakeRpcBus(response)
        return client

    async def test_remote_request_contains_no_otp(self):
        client = self._make_client(
            {"ok": True, "delivered_count": 1, "challenge_id": "abc12345", "client_token": "t" * 32}
        )
        with mock.patch.object(config, "redis_url", "redis://fake-remote"):
            res = await client.send_admin_login_challenge(identifier_hint="@admin", client_info="pytest")

        self.assertTrue(res["ok"])
        self.assertEqual(len(client.bus.calls), 1)
        payload = client.bus.calls[0]["payload"]
        # Der Request darf weder OTP noch eine API-seitige Challenge-ID tragen:
        # der Bot erzeugt die Challenge in seinem eigenen Prozess.
        self.assertEqual(payload["action"], "send_login_challenge")
        self.assertEqual(payload["identifier_hint"], "@admin")
        self.assertNotIn("code", payload)
        self.assertNotIn("otp", payload)
        self.assertNotIn("challenge_id", payload)
        self.assertNotIn("client_token", payload)
        for value in payload.values():
            self.assertNotRegex(str(value), r"^\d{6}$")

    async def test_remote_response_strips_code(self):
        # Selbst wenn der Bot ein OTP mitschickt, darf es nie in der API ankommen.
        client = self._make_client(
            {
                "ok": True,
                "delivered_count": 2,
                "challenge_id": "abc12345",
                "client_token": "t" * 32,
                "code": "123456",
            }
        )
        with mock.patch.object(config, "redis_url", "redis://fake-remote"):
            res = await client.send_admin_login_challenge()

        self.assertTrue(res["ok"])
        self.assertNotIn("code", res)
        self.assertEqual(res["challenge_id"], "abc12345")
        self.assertEqual(res["client_token"], "t" * 32)

    async def test_remote_response_without_credentials_fails_closed(self):
        # Erfolg nur mit challenge_id UND client_token UND echter Zustellung.
        responses = (
            {"ok": True, "delivered_count": 1, "challenge_id": "abc12345"},  # client_token fehlt
            {"ok": True, "delivered_count": 1, "client_token": "t" * 32},  # challenge_id fehlt
            {"ok": True, "delivered_count": 0, "challenge_id": "abc12345", "client_token": "t" * 32},
            {"ok": False, "error": "nicht zustellbar"},
        )
        for response in responses:
            with self.subTest(response=response):
                client = self._make_client(response)
                with mock.patch.object(config, "redis_url", "redis://fake-remote"):
                    res = await client.send_admin_login_challenge()
                self.assertFalse(res["ok"])
                self.assertNotIn("code", res)
                self.assertNotIn("client_token", res)
                self.assertNotIn("challenge_id", res)

    async def test_remote_failure_rejects_challenge(self):
        # Schlägt die Zustellung fehl, muss die Challenge invalidiert werden,
        # damit kein verwaister Login stehen bleibt.
        with mock.patch.object(config, "redis_url", "redis://fake-remote"):
            ch = admin_auth_manager.create_challenge(client_info="remote-rpc-test")
            client = self._make_client(
                {"ok": False, "error": "kein Admin-Chat", "challenge_id": ch["challenge_id"]}
            )
            res = await client.send_admin_login_challenge()
            self.assertFalse(res["ok"])
            poll = admin_auth_manager.poll_challenge(ch["challenge_id"], ch["client_token"])
            self.assertEqual(poll["status"], "rejected")

    async def test_remote_flow_end_to_end_without_otp(self):
        """Der Bot (hier als RPC-Handler imitiert) erzeugt die Challenge selbst.

        Die vom Client zurueckgegebenen Credentials muessen gegen den Auth-Store
        funktionieren, ohne dass das OTP jemals den RPC-Kanal passiert.
        """
        created = {}

        def bot_handler(payload):
            # Entspricht services/bot/main.py: Challenge entsteht im Bot-Prozess.
            self.assertNotIn("code", payload)
            challenge = admin_auth_manager.create_challenge(
                client_info=payload.get("client_info", "Web-Browser")
            )
            created["challenge"] = challenge
            return {
                "ok": True,
                "delivered_count": 1,
                "challenge_id": challenge["challenge_id"],
                "client_token": challenge["client_token"],
                "expires_in": 600,
            }

        with mock.patch.object(config, "redis_url", "redis://fake-remote"):
            client = self._make_client(bot_handler)
            res = await client.send_admin_login_challenge(client_info="remote-e2e")

            self.assertTrue(res["ok"])
            self.assertNotIn("code", res)
            ch = created["challenge"]
            # Das OTP existiert nur im Bot-Prozess und in keiner RPC-Nachricht.
            self.assertNotIn(ch["code"], json.dumps(client.bus.calls[0]["payload"]))
            self.assertNotIn(ch["code"], json.dumps(res))

            cid, token = res["challenge_id"], res["client_token"]
            self.assertEqual(cid, ch["challenge_id"])
            self.assertEqual(admin_auth_manager.poll_challenge(cid, token)["status"], "pending")
            self.assertEqual(
                admin_auth_manager.poll_challenge(cid, "falsch-" + "y" * 20)["status"],
                "unauthorized",
            )

            # Die OTP-Verifikation funktioniert mit den remote gelieferten Credentials.
            label = admin_auth_manager.verify_code(
                ch["code"], challenge_id=cid, client_token=token
            )
            self.assertIsNotNone(label)
            self.assertEqual(admin_auth_manager.poll_challenge(cid, token)["status"], "consumed")


if __name__ == "__main__":
    unittest.main()
