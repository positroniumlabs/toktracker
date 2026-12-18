"""
Tests für Live-Alert-Abonnements (Telegram-Gruppen) und Session-Helfer.
"""

try:  # Testumgebung (isolierte DB/Secrets) vor App-Imports setzen
    from . import _bootstrap  # noqa: F401
except ImportError:  # pragma: no cover
    import _bootstrap  # noqa: F401

import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from shared.contracts import CHANNEL_LIVE_STATUS, EVENT_LIVE_STATUS
from shared.database import (
    add_streamer_alert,
    end_stream_session,
    get_active_stream_session,
    get_db,
    list_streamer_alert_subscriptions,
    mark_streamer_alert_notified,
    remove_streamer_alert,
    start_stream_session,
    upsert_streamer,
)


class TestStreamerAlerts(unittest.TestCase):
    def setUp(self):
        self.streamer = upsert_streamer(
            "alert_test_streamer",
            display_name="Alert Test",
            avatar_url="https://example.invalid/avatar.jpg",
        )
        self.streamer_id = int(self.streamer["id"])
        self.chat_a = -1009000000001
        self.chat_b = -1009000000002

    def _clear(self):
        remove_streamer_alert(self.streamer_id, self.chat_a)
        remove_streamer_alert(self.streamer_id, self.chat_b)

    def test_add_and_list_alerts(self):
        self._clear()
        add_streamer_alert(
            self.streamer_id,
            self.chat_a,
            chat_title="Testgruppe A",
            created_by_telegram_id=123,
            created_by_username="admin",
        )
        add_streamer_alert(
            self.streamer_id,
            self.chat_b,
            chat_title="Testgruppe B",
        )

        by_streamer = list_streamer_alert_subscriptions(streamer_id=self.streamer_id)
        self.assertEqual(len(by_streamer), 2)
        self.assertEqual({int(a["chat_id"]) for a in by_streamer}, {self.chat_a, self.chat_b})
        self.assertEqual(by_streamer[0]["streamer_username"], "alert_test_streamer")

        by_chat = list_streamer_alert_subscriptions(chat_id=self.chat_a)
        self.assertEqual(len(by_chat), 1)
        self.assertEqual(int(by_chat[0]["streamer_id"]), self.streamer_id)
        self.assertEqual(by_chat[0]["chat_title"], "Testgruppe A")

    def test_duplicate_subscription_is_updated_not_duplicated(self):
        self._clear()
        first = add_streamer_alert(self.streamer_id, self.chat_a, chat_title="Alt")
        second = add_streamer_alert(self.streamer_id, self.chat_a, chat_title="Neu")
        self.assertEqual(int(first["id"]), int(second["id"]))
        self.assertEqual(second["chat_title"], "Neu")

        subscriptions = list_streamer_alert_subscriptions(chat_id=self.chat_a)
        self.assertEqual(len(subscriptions), 1)

    def test_remove_alert(self):
        self._clear()
        add_streamer_alert(self.streamer_id, self.chat_a, chat_title="Test")
        self.assertTrue(remove_streamer_alert(self.streamer_id, self.chat_a))
        self.assertFalse(remove_streamer_alert(self.streamer_id, self.chat_a))
        self.assertEqual(list_streamer_alert_subscriptions(chat_id=self.chat_a), [])

    def test_mark_notified_is_idempotent_per_session(self):
        self._clear()
        alert = add_streamer_alert(self.streamer_id, self.chat_a, chat_title="Test")

        self.assertTrue(mark_streamer_alert_notified(int(alert["id"]), 4242))
        self.assertFalse(mark_streamer_alert_notified(int(alert["id"]), 4242))
        self.assertTrue(mark_streamer_alert_notified(int(alert["id"]), 4243))

        subscriptions = list_streamer_alert_subscriptions(chat_id=self.chat_a)
        self.assertEqual(int(subscriptions[0]["last_notified_session_id"]), 4243)


class TestActiveStreamSession(unittest.TestCase):
    def test_active_session_lifecycle(self):
        streamer = upsert_streamer("alert_session_streamer")
        streamer_id = int(streamer["id"])

        self.assertIsNone(get_active_stream_session(streamer_id))

        session_id = start_stream_session(streamer_id, room_id="room-1", title="Test")
        active = get_active_stream_session(streamer_id)
        self.assertIsNotNone(active)
        self.assertEqual(int(active["id"]), int(session_id))

        # Erneuter Aufruf mit gleichem Room liefert die bestehende Session.
        same_session_id = start_stream_session(streamer_id, room_id="room-1", title="Test")
        self.assertEqual(int(same_session_id), int(session_id))

        end_stream_session(streamer_id, session_id)
        self.assertIsNone(get_active_stream_session(streamer_id))


class FakeBot:
    def __init__(self):
        self.messages = []

    async def send_message(self, **kwargs):
        self.messages.append(kwargs)

    async def send_photo(self, **kwargs):
        self.messages.append(kwargs)


class FakeApp:
    def __init__(self):
        self.bot = FakeBot()


class TestTelegramAlertDispatch(unittest.IsolatedAsyncioTestCase):
    async def test_send_and_deduplicate_live_alert(self):
        from telegram_service import TelegramBotService

        streamer = upsert_streamer(
            "alert_dispatch_streamer",
            display_name="Dispatch Test",
            avatar_url="",
        )
        streamer_id = int(streamer["id"])
        chat_id = -1009000000100
        remove_streamer_alert(streamer_id, chat_id)
        add_streamer_alert(streamer_id, chat_id, chat_title="Dispatch Gruppe")

        service = TelegramBotService()
        service._state = "running"
        service._app = FakeApp()

        payload = {
            "type": EVENT_LIVE_STATUS,
            "streamer_id": streamer_id,
            "username": "alert_dispatch_streamer",
            "display_name": "Dispatch Test",
            "avatar_url": "",
            "room_id": "room-dispatch",
            "session_id": 9001,
            "title": "Dispatch Stream",
            "timestamp": "2026-11-08T16:00:00",
        }

        await service._send_live_status_alert(payload)
        self.assertEqual(len(service._app.bot.messages), 1)
        message = service._app.bot.messages[0]
        self.assertEqual(int(message["chat_id"]), chat_id)
        self.assertIn("Live-Alert", message["text"])
        self.assertIn("@alert_dispatch_streamer", message["text"])

        # Derselbe Session-Alert darf nicht doppelt verschickt werden.
        await service._send_live_status_alert(payload)
        self.assertEqual(len(service._app.bot.messages), 1)

        subscriptions = list_streamer_alert_subscriptions(chat_id=chat_id)
        self.assertEqual(int(subscriptions[0]["last_notified_session_id"]), 9001)
        remove_streamer_alert(streamer_id, chat_id)

    def _dispatch_payload(self, streamer_id, username, session_id):
        return {
            "type": EVENT_LIVE_STATUS,
            "streamer_id": streamer_id,
            "username": username,
            "display_name": username,
            "avatar_url": "",
            "room_id": "room-test",
            "session_id": session_id,
            "title": "Teststream",
            "timestamp": datetime.now().isoformat(timespec="seconds"),
        }

    async def test_skips_alert_when_offline_gap_is_too_short(self):
        from config import config
        from telegram_service import TelegramBotService

        streamer = upsert_streamer("alert_min_offline_short")
        streamer_id = int(streamer["id"])
        chat_existing = -1009000000101
        chat_new = -1009000000111
        remove_streamer_alert(streamer_id, chat_existing)
        remove_streamer_alert(streamer_id, chat_new)
        existing_alert = add_streamer_alert(streamer_id, chat_existing, chat_title="Short Gap")
        add_streamer_alert(streamer_id, chat_new, chat_title="Brand New Sub")

        previous_id = start_stream_session(streamer_id, room_id="room-prev")
        mark_streamer_alert_notified(int(existing_alert["id"]), previous_id)
        end_stream_session(streamer_id, previous_id)
        current_id = start_stream_session(streamer_id, room_id="room-current")

        service = TelegramBotService()
        service._state = "running"
        service._app = FakeApp()

        with patch.object(config, "live_alert_min_offline_minutes", 30):
            await service._send_live_status_alert(
                self._dispatch_payload(streamer_id, "alert_min_offline_short", current_id)
            )

        # Bestehendes Abo wurde kürzlich benachrichtigt -> übersprungen;
        # neues Abo ohne bisherigen Alert -> bekommt trotzdem den ersten Alert.
        self.assertEqual(len(service._app.bot.messages), 1)
        self.assertEqual(int(service._app.bot.messages[0]["chat_id"]), chat_new)
        subs_existing = list_streamer_alert_subscriptions(chat_id=chat_existing)
        self.assertEqual(int(subs_existing[0]["last_notified_session_id"]), previous_id)
        subs_new = list_streamer_alert_subscriptions(chat_id=chat_new)
        self.assertEqual(int(subs_new[0]["last_notified_session_id"]), current_id)
        remove_streamer_alert(streamer_id, chat_existing)
        remove_streamer_alert(streamer_id, chat_new)

    async def test_skipped_alert_does_not_chain_block_later_session(self):
        from config import config
        from telegram_service import TelegramBotService

        streamer = upsert_streamer("alert_no_chain_block")
        streamer_id = int(streamer["id"])
        chat_id = -1009000000112
        remove_streamer_alert(streamer_id, chat_id)
        alert = add_streamer_alert(streamer_id, chat_id, chat_title="No Chain")

        s1 = start_stream_session(streamer_id, room_id="room-1")
        mark_streamer_alert_notified(int(alert["id"]), s1)
        # Letzter Alert liegt bereits 15 Min. zurück (> 10 Min. Cooldown).
        old_alert_time = (datetime.now() - timedelta(minutes=15)).isoformat(timespec="seconds")
        with get_db() as conn:
            conn.execute(
                "UPDATE streamer_alerts SET last_notified_at = ? WHERE id = ?",
                (old_alert_time, int(alert["id"])),
            )
        end_stream_session(streamer_id, s1)

        # Eine kurze Zwischensession s2 endete erst vor 3 Min., wurde aber nicht gemeldet.
        s2 = start_stream_session(streamer_id, room_id="room-2")
        end_stream_session(streamer_id, s2)
        s3 = start_stream_session(streamer_id, room_id="room-3")

        service = TelegramBotService()
        service._state = "running"
        service._app = FakeApp()

        with patch.object(config, "live_alert_min_offline_minutes", 10):
            await service._send_live_status_alert(
                self._dispatch_payload(streamer_id, "alert_no_chain_block", s3)
            )

        self.assertEqual(len(service._app.bot.messages), 1)
        subs = list_streamer_alert_subscriptions(chat_id=chat_id)
        self.assertEqual(int(subs[0]["last_notified_session_id"]), s3)
        remove_streamer_alert(streamer_id, chat_id)

    async def test_sends_alert_after_offline_gap(self):
        from config import config
        from telegram_service import TelegramBotService

        streamer = upsert_streamer("alert_min_offline_long")
        streamer_id = int(streamer["id"])
        chat_id = -1009000000102
        remove_streamer_alert(streamer_id, chat_id)
        add_streamer_alert(streamer_id, chat_id, chat_title="Long Gap")

        previous_id = start_stream_session(streamer_id, room_id="room-prev")
        end_stream_session(streamer_id, previous_id)
        old_end = (datetime.now() - timedelta(minutes=31)).isoformat(timespec="seconds")
        with get_db() as conn:
            conn.execute(
                "UPDATE stream_sessions SET ended_at = ? WHERE id = ?",
                (old_end, previous_id),
            )
        current_id = start_stream_session(streamer_id, room_id="room-current")

        service = TelegramBotService()
        service._state = "running"
        service._app = FakeApp()

        with patch.object(config, "live_alert_min_offline_minutes", 30):
            await service._send_live_status_alert(
                self._dispatch_payload(streamer_id, "alert_min_offline_long", current_id)
            )

        self.assertEqual(len(service._app.bot.messages), 1)
        subscriptions = list_streamer_alert_subscriptions(chat_id=chat_id)
        self.assertEqual(int(subscriptions[0]["last_notified_session_id"]), current_id)
        remove_streamer_alert(streamer_id, chat_id)

    async def test_concurrent_duplicate_event_sends_once(self):
        import asyncio

        from telegram_service import TelegramBotService

        streamer = upsert_streamer("alert_concurrent_dispatch")
        streamer_id = int(streamer["id"])
        chat_id = -1009000000103
        remove_streamer_alert(streamer_id, chat_id)
        add_streamer_alert(streamer_id, chat_id, chat_title="Concurrent")

        session_id = start_stream_session(streamer_id, room_id="room-concurrent")
        service = TelegramBotService()
        service._state = "running"
        service._app = FakeApp()
        payload = self._dispatch_payload(
            streamer_id, "alert_concurrent_dispatch", session_id
        )

        await asyncio.gather(
            service._send_live_status_alert(payload),
            service._send_live_status_alert(payload),
        )

        self.assertEqual(len(service._app.bot.messages), 1)
        remove_streamer_alert(streamer_id, chat_id)


class TestAlertCommand(unittest.IsolatedAsyncioTestCase):
    async def test_alert_command_add_list_and_remove(self):
        from telegram_service import TelegramBotService

        streamer = upsert_streamer("alert_command_streamer", display_name="Command Test")
        streamer_id = int(streamer["id"])
        chat_id = -1009000000200
        remove_streamer_alert(streamer_id, chat_id)

        replies = []
        message = SimpleNamespace(reply_text=AsyncMock(side_effect=lambda text, **kw: replies.append(text)))
        update = SimpleNamespace(
            effective_message=message,
            effective_chat=SimpleNamespace(id=chat_id, title="Command Gruppe", type="group"),
            effective_user=SimpleNamespace(id=555, username="admin"),
        )
        context = SimpleNamespace(args=["@alert_command_streamer"])

        service = TelegramBotService()
        service._authorize = AsyncMock(return_value={"permissions": {"streamers.manage"}})

        await service._cmd_alert(update, context)
        self.assertIn("aktiviert", replies[-1])
        subscriptions = list_streamer_alert_subscriptions(chat_id=chat_id)
        self.assertEqual(len(subscriptions), 1)

        context.args = ["list"]
        await service._cmd_alert(update, context)
        self.assertIn("@alert_command_streamer", replies[-1])

        context.args = ["off", "@alert_command_streamer"]
        await service._cmd_alert(update, context)
        self.assertIn("deaktiviert", replies[-1])
        self.assertEqual(list_streamer_alert_subscriptions(chat_id=chat_id), [])


class TestLiveStatusEvent(unittest.IsolatedAsyncioTestCase):
    async def test_publish_live_status_payload(self):
        from tiktok_service import StreamerWorker

        captured = {}

        class FakeBus:
            def publish_sync(self, channel, message):
                captured["channel"] = channel
                captured["message"] = message

        worker = StreamerWorker(streamer_id=42, username="@AlertStreamer")
        with patch("tiktok_service.get_bus", return_value=FakeBus()):
            await worker._publish_live_status_event(
                session_id=777,
                room_id="room-42",
                title="Teststream",
                display_name="Alert Streamer",
                avatar_url="https://example.invalid/alert.jpg",
                timestamp="2026-11-08T15:00:00",
            )

        self.assertEqual(captured["channel"], CHANNEL_LIVE_STATUS)
        payload = captured["message"]
        self.assertEqual(payload["type"], EVENT_LIVE_STATUS)
        self.assertEqual(payload["streamer_id"], 42)
        self.assertEqual(payload["username"], "alertstreamer")
        self.assertEqual(payload["session_id"], 777)
        self.assertEqual(payload["room_id"], "room-42")
        self.assertEqual(payload["title"], "Teststream")
        self.assertEqual(payload["flv_url"], "")
        self.assertEqual(payload["hls_url"], "")

    async def test_extract_stream_urls_and_publish_with_streams(self):
        import json as _json

        from tiktok_service import StreamerWorker, _extract_stream_urls

        room_info_sdk = {
            "stream_url": {
                "live_core_sdk_data": {
                    "pull_data": {
                        "stream_data": _json.dumps({
                            "data": {
                                "hd": {
                                    "main": {
                                        "flv": "https://cdn.example.invalid/hd.flv",
                                        "hls": "https://cdn.example.invalid/hd.m3u8",
                                    }
                                },
                                "origin": {
                                    "main": {
                                        "flv": "https://cdn.example.invalid/origin.flv",
                                        "hls": "https://cdn.example.invalid/origin.m3u8",
                                    }
                                },
                            }
                        })
                    }
                }
            }
        }
        extracted = _extract_stream_urls(room_info_sdk)
        self.assertEqual(extracted["flv_url"], "https://cdn.example.invalid/origin.flv")
        self.assertEqual(extracted["hls_url"], "https://cdn.example.invalid/origin.m3u8")

        room_info_fallback = {
            "stream_url": {
                "flv_pull_url": {"HD1": "https://cdn.example.invalid/fallback.flv"},
                "hls_pull_url": "https://cdn.example.invalid/fallback.m3u8",
            }
        }
        extracted_fb = _extract_stream_urls(room_info_fallback)
        self.assertEqual(extracted_fb["flv_url"], "https://cdn.example.invalid/fallback.flv")
        self.assertEqual(extracted_fb["hls_url"], "https://cdn.example.invalid/fallback.m3u8")
        self.assertEqual(_extract_stream_urls({}), {})

        captured = {"kv": {}}

        class FakeBus:
            def set_kv_sync(self, key, value, ttl=None):
                captured["kv"][key] = (value, ttl)

            def publish_sync(self, channel, message):
                captured["message"] = message

        worker = StreamerWorker(streamer_id=43, username="@StreamUrlUser")
        with patch("tiktok_service.get_bus", return_value=FakeBus()):
            await worker._publish_live_status_event(
                session_id=888,
                room_id="123456",
                title="Stream mit URLs",
                display_name="Stream User",
                avatar_url="",
                timestamp="2026-11-08T15:00:00",
                flv_url=extracted["flv_url"],
                hls_url=extracted["hls_url"],
            )

        self.assertEqual(captured["message"]["flv_url"], "https://cdn.example.invalid/origin.flv")
        self.assertEqual(captured["message"]["hls_url"], "https://cdn.example.invalid/origin.m3u8")
        self.assertIn("tt:alert:streams:888", captured["kv"])


class TestLiveAlertStreamButtons(unittest.IsolatedAsyncioTestCase):
    async def test_dispatch_includes_flv_hls_m3u_and_copy_buttons(self):
        from shared.config import config
        from telegram_service import TelegramBotService

        streamer = upsert_streamer("alert_stream_buttons_user", display_name="Stream Buttons")
        streamer_id = int(streamer["id"])
        chat_id = -1009000000301
        remove_streamer_alert(streamer_id, chat_id)
        add_streamer_alert(streamer_id, chat_id, chat_title="Buttons Gruppe")
        session_id = start_stream_session(streamer_id, room_id="998877")

        kv_store = {}

        class FakeBus:
            async def set_kv(self, key, value, ttl=None):
                kv_store[key] = value

            async def get_kv(self, key):
                return kv_store.get(key)

        service = TelegramBotService()
        service._state = "running"
        service._app = FakeApp()

        payload = {
            "type": EVENT_LIVE_STATUS,
            "streamer_id": streamer_id,
            "username": "alert_stream_buttons_user",
            "display_name": "Stream Buttons",
            "avatar_url": "",
            "room_id": "998877",
            "session_id": session_id,
            "title": "Stream mit VLC",
            "timestamp": datetime.now().isoformat(timespec="seconds"),
            "flv_url": "https://cdn.example.invalid/live.flv",
            "hls_url": "https://cdn.example.invalid/live.m3u8",
        }

        with (
            patch("telegram_service.get_bus", return_value=FakeBus()),
            patch.object(config, "resolve_public_base_url", return_value="https://tracker.example.invalid/track"),
        ):
            await service._send_live_status_alert(payload)

        self.assertEqual(len(service._app.bot.messages), 1)
        sent = service._app.bot.messages[0]
        rows = sent["reply_markup"].inline_keyboard
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0][0].url, "https://tracker.example.invalid/track/go/live/alert_stream_buttons_user?room_id=998877")
        self.assertEqual(rows[1][0].url, "https://cdn.example.invalid/live.flv")
        self.assertEqual(rows[1][1].url, "https://cdn.example.invalid/live.m3u8")
        self.assertIn("/go/stream/", rows[2][0].url)
        self.assertEqual(rows[2][1].callback_data, f"alert_urls:{session_id}")

        # Callback-Test: kopierbare Code-Blöcke
        replies = []
        answered = []
        query = SimpleNamespace(
            data=f"alert_urls:{session_id}",
            message=SimpleNamespace(reply_text=AsyncMock(side_effect=lambda txt, **kw: replies.append(txt))),
            answer=AsyncMock(side_effect=lambda txt="", **kw: answered.append(txt)),
        )
        update = SimpleNamespace(callback_query=query)
        with patch("telegram_service.get_bus", return_value=FakeBus()):
            await service._on_alert_urls_callback(update, SimpleNamespace())

        self.assertEqual(len(replies), 1)
        self.assertIn("https://cdn.example.invalid/live.m3u8", replies[0])
        self.assertIn("https://cdn.example.invalid/live.flv", replies[0])
        self.assertEqual(answered[-1], "Stream-URLs gesendet.")

        remove_streamer_alert(streamer_id, chat_id)

    async def test_public_go_endpoints_and_access_gate(self):
        import json as _json

        from fastapi.testclient import TestClient

        from app import app
        from shared.access_gate import is_exempt_path
        from shared.stream_links import sign_stream_token

        self.assertTrue(is_exempt_path("/go/live/testuser"))
        self.assertTrue(is_exempt_path("/go/stream/123.m3u"))

        kv_store = {
            "tt:alert:streams:555": _json.dumps({
                "username": "testuser",
                "display_name": "Test User",
                "flv_url": "https://cdn.example.invalid/test.flv",
                "hls_url": "https://cdn.example.invalid/test.m3u8",
            })
        }

        class FakeBus:
            async def get_kv(self, key):
                return kv_store.get(key)

        client = TestClient(app)
        resp_live = client.get("/go/live/testuser?room_id=123456", follow_redirects=False)
        self.assertEqual(resp_live.status_code, 200)
        self.assertIn("tiktok://live?room_id=123456", resp_live.text)

        resp_redirect = client.get("/go/live/testuser", follow_redirects=False)
        self.assertEqual(resp_redirect.status_code, 302)
        self.assertEqual(resp_redirect.headers["location"], "https://www.tiktok.com/@testuser/live")

        resp_forbidden = client.get("/go/stream/555.m3u?token=wrong")
        self.assertEqual(resp_forbidden.status_code, 403)

        token = sign_stream_token(555)
        with patch("routers.alerts.get_bus", return_value=FakeBus()):
            resp_m3u = client.get(f"/go/stream/555.m3u?token={token}")
        self.assertEqual(resp_m3u.status_code, 200)
        self.assertIn("#EXTM3U", resp_m3u.text)
        self.assertIn("https://cdn.example.invalid/test.m3u8", resp_m3u.text)
        self.assertIn("https://cdn.example.invalid/test.flv", resp_m3u.text)

    async def test_cmd_streamurl_on_demand(self):
        from shared.config import config
        from shared.permissions import PERM_BOT_STREAMURL_VIEW
        from telegram_service import TelegramBotService

        streamer = upsert_streamer("streamurl_cmd_user", display_name="Cmd Stream User")
        session_id = start_stream_session(int(streamer["id"]), room_id="112233")

        replies = []
        message = SimpleNamespace(
            reply_text=AsyncMock(side_effect=lambda txt, **kw: replies.append((txt, kw)))
        )
        update = SimpleNamespace(
            effective_message=message,
            effective_chat=SimpleNamespace(id=-1009000000401, title="Test Gruppe", type="group"),
            effective_user=SimpleNamespace(id=777, username="admin"),
        )
        context = SimpleNamespace(args=["@streamurl_cmd_user"])

        service = TelegramBotService()
        service._authorize = AsyncMock(return_value={"permissions": {PERM_BOT_STREAMURL_VIEW}})

        kv_store = {}

        class FakeBus:
            async def set_kv(self, key, value, ttl=None):
                kv_store[key] = value

        mock_res = {
            "ok": True,
            "username": "streamurl_cmd_user",
            "display_name": "Cmd Stream User",
            "room_id": "112233",
            "title": "On-Demand Test",
            "flv_url": "https://cdn.example.invalid/ondemand.flv",
            "hls_url": "https://cdn.example.invalid/ondemand.m3u8",
        }
        with (
            patch("telegram_service.fetch_live_stream_urls", AsyncMock(return_value=mock_res)),
            patch("telegram_service.get_bus", return_value=FakeBus()),
            patch.object(config, "resolve_public_base_url", return_value="https://tracker.example.invalid/track"),
        ):
            await service._cmd_streamurl(update, context)

        service._authorize.assert_awaited_once()
        self.assertEqual(len(replies), 1)
        text, kw = replies[0]
        self.assertIn("https://cdn.example.invalid/ondemand.m3u8", text)
        self.assertIn("https://cdn.example.invalid/ondemand.flv", text)
        rows = kw["reply_markup"].inline_keyboard
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[1][0].url, "https://cdn.example.invalid/ondemand.flv")
        self.assertEqual(rows[1][1].url, "https://cdn.example.invalid/ondemand.m3u8")
        self.assertIn(f"/go/stream/{session_id}.m3u", rows[2][0].url)


if __name__ == "__main__":
    unittest.main()
