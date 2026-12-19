"""
Tests für F-12 (Tiklive-Bridge-Absicherung):

- Python-Client (services/ingest/tiklive_client.py): HMAC-Auth-Header werden
  korrekt gebaut (Format muss zu services/tiklive/src/server.ts passen),
  Cookie läuft ausschließlich über den x-tiktok-cookie Header (nie in der URL),
  ohne Shared Secret fail-fast mit klarer Meldung.
- Statische Regression Checks auf services/tiklive/src/server.ts: Cookie-Query-
  Parameter entfernt, HMAC-Prüfung (timingSafeEqual) und Connection-Limits
  vorhanden.
"""
try:  # Testumgebung (isolierte DB/Secrets) vor App-Imports setzen
    from . import _bootstrap  # noqa: F401
except ImportError:  # pragma: no cover
    import _bootstrap  # noqa: F401

import asyncio
import hashlib
import hmac
import json
import os
import unittest
from pathlib import Path
from unittest.mock import patch

from services.ingest.tiklive_client import (
    HEADER_TIKLIVE_CLIENT_ID,
    HEADER_TIKLIVE_SIGNATURE,
    HEADER_TIKLIVE_TIMESTAMP,
    TikliveBridgeClient,
    TikliveBridgeError,
    build_bridge_ws_url,
    build_tiklive_auth_headers,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
SERVER_TS = REPO_ROOT / "services" / "tiklive" / "src" / "server.ts"


class TestBuildAuthHeaders(unittest.TestCase):
    def test_signatur_format_und_header(self):
        url = build_bridge_ws_url("ws://tiklive:8090/ws", "@demo_user", room_id="12345")
        headers = build_tiklive_auth_headers("s3cret", "GET", url, client_id="client-1", now=1_700_000_000)

        self.assertEqual(headers[HEADER_TIKLIVE_TIMESTAMP], "1700000000")
        self.assertEqual(headers[HEADER_TIKLIVE_CLIENT_ID], "client-1")
        # Erwarteter Signatur-String: "<ts>\nGET\n/ws?handle=demo_user&roomId=12345"
        payload = "1700000000\nGET\n/ws?handle=demo_user&roomId=12345"
        expected = hmac.new(b"s3cret", payload.encode(), hashlib.sha256).hexdigest()
        self.assertEqual(headers[HEADER_TIKLIVE_SIGNATURE], expected)

    def test_signatur_ist_request_gebunden(self):
        url_a = build_bridge_ws_url("ws://tiklive:8090/ws", "user_a")
        url_b = build_bridge_ws_url("ws://tiklive:8090/ws", "user_b")
        h_a = build_tiklive_auth_headers("s3cret", "GET", url_a, now=1_700_000_000)
        h_b = build_tiklive_auth_headers("s3cret", "GET", url_b, now=1_700_000_000)
        self.assertNotEqual(h_a[HEADER_TIKLIVE_SIGNATURE], h_b[HEADER_TIKLIVE_SIGNATURE])

    def test_ohne_secret_fail_fast(self):
        with self.assertRaises(TikliveBridgeError) as ctx:
            build_tiklive_auth_headers("", "GET", "ws://tiklive:8090/ws?handle=x")
        self.assertEqual(ctx.exception.code, "AuthNotConfigured")

    def test_url_enthält_niemals_cookie(self):
        url = build_bridge_ws_url("ws://tiklive:8090/ws", "demo", room_id="1")
        self.assertNotIn("cookie", url.lower())


class _FakeWs:
    def __init__(self, messages):
        self._messages = messages

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        for msg in self._messages:
            yield msg

    async def close(self):
        pass


class _FakeConnect:
    def __init__(self, ws):
        self._ws = ws

    async def __aenter__(self):
        return self._ws

    async def __aexit__(self, *args):
        return False


class TestClientRunAuthHeaders(unittest.IsolatedAsyncioTestCase):
    async def _run_client(self, client: TikliveBridgeClient) -> dict:
        captured: dict = {}
        connected: list = []

        def fake_connect(url, **kwargs):
            captured["url"] = url
            captured["kwargs"] = kwargs
            ws = _FakeWs([json.dumps({"type": "connected", "roomId": "r1", "wsHost": "host1"})])
            return _FakeConnect(ws)

        async def on_connected(room_id, ws_host):
            connected.append((room_id, ws_host))

        async def noop(*args):
            return None

        with patch("services.ingest.tiklive_client.websockets.connect", fake_connect):
            await client.run(
                on_frame=lambda: None,
                on_connected=on_connected,
                on_event=noop,
                on_stream_end=noop,
                on_disconnected=noop,
            )
        captured["connected"] = connected
        return captured

    async def test_run_sendet_hmac_und_cookie_header(self):
        client = TikliveBridgeClient(
            "ws://tiklive:8090/ws",
            "demo_user",
            cookie_header="sessionid=abc; tt-target-idc=eu-ttp2",
            shared_secret="s3cret",
        )
        captured = await self._run_client(client)

        headers = captured["kwargs"]["additional_headers"]
        # Cookie ausschließlich als Header
        self.assertEqual(headers["x-tiktok-cookie"], "sessionid=abc; tt-target-idc=eu-ttp2")
        self.assertNotIn("cookie", captured["url"].lower())
        # HMAC-Header vorhanden und korrekt
        self.assertIn(HEADER_TIKLIVE_TIMESTAMP, headers)
        self.assertIn(HEADER_TIKLIVE_CLIENT_ID, headers)
        ts = headers[HEADER_TIKLIVE_TIMESTAMP]
        payload = f"{ts}\nGET\n/ws?handle=demo_user"
        expected = hmac.new(b"s3cret", payload.encode(), hashlib.sha256).hexdigest()
        self.assertEqual(headers[HEADER_TIKLIVE_SIGNATURE], expected)
        # Connected-Callback wurde mit Bridge-Daten aufgerufen
        self.assertEqual(captured["connected"], [("r1", "host1")])

    async def test_secret_aus_umgebung(self):
        with patch.dict(os.environ, {"TIKLIVE_SHARED_SECRET": "env-secret"}):
            client = TikliveBridgeClient("ws://tiklive:8090/ws", "demo_user")
            self.assertEqual(client.shared_secret, "env-secret")

    async def test_ohne_secret_fail_fast_vor_connect(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TIKLIVE_SHARED_SECRET", None)
            client = TikliveBridgeClient("ws://tiklive:8090/ws", "demo_user", shared_secret="")
            with self.assertRaises(TikliveBridgeError) as ctx:
                await self._run_client(client)
            self.assertEqual(ctx.exception.code, "AuthNotConfigured")


class TestServerTsRegression(unittest.TestCase):
    """Statische Guards, damit die Bridge-Absicherung nicht zurückbaut wird."""

    @classmethod
    def setUpClass(cls):
        cls.content = SERVER_TS.read_text(encoding="utf-8")

    def test_kein_cookie_query_parameter_mehr(self):
        self.assertNotIn('searchParams.get("cookie")', self.content)
        self.assertNotIn("searchParams.get('cookie')", self.content)

    def test_hmac_pruefung_vorhanden(self):
        self.assertIn("timingSafeEqual", self.content)
        self.assertIn("x-tiklive-signature", self.content)
        self.assertIn("createHmac", self.content)

    def test_connection_limits_vorhanden(self):
        self.assertIn("TIKLIVE_MAX_CONNECTIONS", self.content)
        self.assertIn("TIKLIVE_MAX_CONNECTIONS_PER_CLIENT", self.content)

    def test_cookie_weiterhin_als_header(self):
        self.assertIn("x-tiktok-cookie", self.content)


if __name__ == "__main__":
    unittest.main()
