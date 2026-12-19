"""
Tests fuer die persistente Live-Alert-Zustellung (F-11 Teil 3).

Alle DB-Funktionen (``enqueue_live_alert_deliveries``,
``list_pending_live_alert_deliveries``, ``mark_live_alert_delivery_*``) und der
Telegram-Versand sind gemockt – die Tests laufen bewusst OHNE die neue
``live_alert_deliveries``-Tabelle, bis der Parent sie integriert.

Geprüft werden:
- PubSub-Pfad: enqueue + Versand + ``sent``-Markierung,
- Exception: ``failed``-Markierung und späterer Retry mit ``sent``,
- Dedup-/Min-Offline-Skips werden mit ``skipped`` quittiert (kein Doppelversand),
- Start-Catch-up bzw. ``_retry_live_alert_deliveries`` verarbeitet pending Rows,
- eine fehlerhafte Row blockiert nicht die nächste,
- FLV/HLS werden beim Retry best effort aus Redis nachgeladen (nie in der DB),
- ohne ``_delivery``/ohne Persistenz bleibt das Legacy-Verhalten erhalten.
"""

try:  # Testumgebung (isolierte DB/Secrets) vor App-Imports setzen
    from . import _bootstrap  # noqa: F401
except ImportError:  # pragma: no cover
    import _bootstrap  # noqa: F401

import inspect
import json
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import AsyncMock, MagicMock, patch

# Übergangsphase (F-11 Teil 3): Der Parent integriert die Delivery-DB-Funktionen
# gerade in shared/db. Solange sie auf der ``database``-Fassade noch fehlen,
# stubben wir sie hier auf Modulebene, damit telegram_service/tiktok_service
# importierbar bleiben. Sobald der Parent sie bereitstellt, greift die
# hasattr-Prüfung nicht mehr und die echten Funktionen werden verwendet; die
# Tests patchen ohnehin auf telegram_service-Ebene.
import database as _db_facade

_DELIVERY_DB_NAMES = (
    "enqueue_live_alert_deliveries",
    "list_pending_live_alert_deliveries",
    "mark_live_alert_delivery_sent",
    "mark_live_alert_delivery_failed",
    "mark_live_alert_delivery_skipped",
)
for _name in _DELIVERY_DB_NAMES:
    if not hasattr(_db_facade, _name):
        setattr(_db_facade, _name, lambda *args, **kwargs: None)

import telegram_service as ts
from shared.contracts import PREFIX_ALERT_STREAMS


class FakeDeliveryStore:
    """Ersatz fuer die Parent-DB-Funktionen – ganz ohne Delivery-Tabelle."""

    def __init__(self) -> None:
        self.enqueued: List[Dict[str, Any]] = []
        self.pending: List[Dict[str, Any]] = []
        self.sent: List[int] = []
        self.failed: List[Tuple[int, str]] = []
        self.skipped: List[Tuple[int, str]] = []

    def enqueue(self, payload: Dict[str, Any]) -> int:
        self.enqueued.append(dict(payload))
        return len(self.pending)

    def list_pending(
        self, limit: int = 50, session_id: Optional[int] = None
    ) -> List[Dict[str, Any]]:
        rows = self.pending
        if session_id is not None:
            rows = [r for r in rows if int(r.get("session_id") or 0) == int(session_id)]
        return list(rows[:limit])

    def mark_sent(self, delivery_id: int) -> bool:
        self.sent.append(int(delivery_id))
        return True

    def mark_failed(self, delivery_id: int, error: str) -> bool:
        self.failed.append((int(delivery_id), str(error)))
        return True

    def mark_skipped(self, delivery_id: int, reason: str) -> bool:
        self.skipped.append((int(delivery_id), str(reason)))
        return True


class FakeBus:
    def __init__(self, kv: Optional[Dict[str, str]] = None) -> None:
        self.kv: Dict[str, str] = kv or {}

    async def get_kv(self, key: str) -> Optional[str]:
        return self.kv.get(key)

    async def set_kv(self, key: str, value: str, ttl: Optional[int] = None) -> None:
        self.kv[key] = value


def _row(delivery_id: int = 1, **overrides: Any) -> Dict[str, Any]:
    row: Dict[str, Any] = {
        "delivery_id": delivery_id,
        "alert_id": 100 + delivery_id,
        "streamer_id": 42,
        "session_id": 5001,
        "chat_id": 7000 + delivery_id,
        "chat_title": "Testchat",
        "last_notified_session_id": None,
        "last_notified_at": None,
        "username": "streamer42",
        "display_name": "Streamer 42",
        "avatar_url": "",
        "title": "Live!",
        "room_id": "123456",
        "timestamp": "2026-01-01T12:00:00",
        "status": "pending",
        "attempts": 0,
    }
    row.update(overrides)
    return row


def _payload(**overrides: Any) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "type": "live_status",
        "streamer_id": 42,
        "session_id": 5001,
        "username": "streamer42",
        "display_name": "Streamer 42",
        "avatar_url": "",
        "title": "Live!",
        "room_id": "123456",
        "timestamp": "2026-01-01T12:00:00",
        "flv_url": "",
        "hls_url": "",
    }
    payload.update(overrides)
    return payload


class LiveAlertDeliveryTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.store = FakeDeliveryStore()
        self.bus = FakeBus()
        self.mark_notified = MagicMock(return_value=True)
        self._patches = [
            patch.object(ts, "enqueue_live_alert_deliveries", self.store.enqueue),
            patch.object(ts, "list_pending_live_alert_deliveries", self.store.list_pending),
            patch.object(ts, "mark_live_alert_delivery_sent", self.store.mark_sent),
            patch.object(ts, "mark_live_alert_delivery_failed", self.store.mark_failed),
            patch.object(ts, "mark_live_alert_delivery_skipped", self.store.mark_skipped),
            patch.object(ts, "mark_streamer_alert_notified", self.mark_notified),
            patch.object(ts, "get_previous_stream_session", MagicMock(return_value=None)),
            patch.object(ts, "get_bus", MagicMock(return_value=self.bus)),
            patch.object(ts.config, "live_alert_min_offline_minutes", 0),
            patch.object(ts.config, "resolve_public_base_url", return_value=""),
        ]
        for patcher in self._patches:
            patcher.start()
        self.addCleanup(self._stop_patches)

    def _stop_patches(self) -> None:
        for patcher in self._patches:
            patcher.stop()

    def _service(self) -> ts.TelegramBotService:
        service = ts.TelegramBotService()
        service._state = "running"
        service._app = SimpleNamespace(
            bot=SimpleNamespace(send_message=AsyncMock(), send_photo=AsyncMock())
        )
        return service

    def _bot(self, service: ts.TelegramBotService) -> Any:
        return service._app.bot


class TestPubSubDeliveryPath(LiveAlertDeliveryTestCase):
    async def test_pubsub_enqueue_und_sent_markiert(self):
        self.store.pending = [_row(delivery_id=1)]
        service = self._service()
        payload = _payload()

        await service._send_live_status_alert(payload)

        # 1) Zunaechst persistent angelegt (idempotent pro Abo+Session).
        self.assertEqual(self.store.enqueued, [payload])
        # 2) Genau die eine pending Row wurde zugestellt.
        bot = self._bot(service)
        bot.send_message.assert_awaited_once()
        self.assertEqual(bot.send_message.call_args.kwargs["chat_id"], 7001)
        # 3) Nach erfolgreichem Versand: notified + sent.
        self.mark_notified.assert_called_once_with(101, 5001)
        self.assertEqual(self.store.sent, [1])
        self.assertEqual(self.store.failed, [])
        self.assertEqual(self.store.skipped, [])

    async def test_exception_failed_und_spaeter_retry_sent(self):
        self.store.pending = [_row(delivery_id=1)]
        service = self._service()
        bot = self._bot(service)
        bot.send_message.side_effect = RuntimeError("telegram down")

        await service._send_live_status_alert(_payload())

        # Fehler quittiert als failed, niemals als sent.
        self.assertEqual(self.store.failed, [(1, "telegram down")])
        self.assertEqual(self.store.sent, [])
        self.mark_notified.assert_not_called()

        # Spaeterer Retry (Row ist weiter pending) stellt zu.
        bot.send_message.side_effect = None
        bot.send_message.reset_mock()
        await service._retry_live_alert_deliveries()

        bot.send_message.assert_awaited_once()
        self.assertEqual(bot.send_message.call_args.kwargs["chat_id"], 7001)
        self.assertEqual(self.store.sent, [1])
        self.mark_notified.assert_called_once_with(101, 5001)

    async def test_dedup_skip_verhindert_doppelversand(self):
        self.store.pending = [_row(delivery_id=1, last_notified_session_id=5001)]
        service = self._service()

        await service._send_live_status_alert(_payload())

        self._bot(service).send_message.assert_not_awaited()
        self.assertEqual(self.store.sent, [])
        self.assertEqual(len(self.store.skipped), 1)
        self.assertEqual(self.store.skipped[0][0], 1)
        self.assertIn("bereits", self.store.skipped[0][1])
        self.mark_notified.assert_not_called()

    async def test_deaktiviertes_abo_wird_als_skipped_quittiert(self):
        # Parent liefert alert_enabled=0 fuer deaktivierte Abos; der Bot darf
        # nicht senden, sondern quittiert als skipped (kein endloser Retry).
        self.store.pending = [_row(delivery_id=1, alert_enabled=0)]
        service = self._service()

        await service._send_live_status_alert(_payload())

        self._bot(service).send_message.assert_not_awaited()
        self.assertEqual(self.store.sent, [])
        self.assertEqual(len(self.store.skipped), 1)
        self.assertEqual(self.store.skipped[0][0], 1)
        self.assertIn("deaktiviert", self.store.skipped[0][1].lower())
        self.mark_notified.assert_not_called()

    async def test_min_offline_skip_wird_quittiert(self):
        self.store.pending = [
            _row(
                delivery_id=1,
                last_notified_session_id=4999,
                last_notified_at=datetime.now().isoformat(timespec="seconds"),
            )
        ]
        previous = {
            "id": 4999,
            "ended_at": (datetime.now() - timedelta(seconds=30)).isoformat(
                timespec="seconds"
            ),
        }
        service = self._service()
        with (
            patch.object(ts.config, "live_alert_min_offline_minutes", 5),
            patch.object(ts, "get_previous_stream_session", MagicMock(return_value=previous)),
        ):
            await service._send_live_status_alert(_payload())

        self._bot(service).send_message.assert_not_awaited()
        self.assertEqual(self.store.sent, [])
        self.assertEqual(len(self.store.skipped), 1)
        self.assertEqual(self.store.skipped[0][0], 1)
        self.assertIn("offline", self.store.skipped[0][1])


class TestRetryDeliveries(LiveAlertDeliveryTestCase):
    async def test_start_catchup_verarbeitet_pending_row(self):
        self.store.pending = [_row(delivery_id=3, chat_id=7003)]
        service = self._service()

        # Der Start ruft genau diese Methode als Catch-up auf (siehe Source-Check).
        await service._retry_live_alert_deliveries()

        bot = self._bot(service)
        bot.send_message.assert_awaited_once()
        self.assertEqual(bot.send_message.call_args.kwargs["chat_id"], 7003)
        self.assertEqual(self.store.sent, [3])

    async def test_start_registriert_retry_job_und_catchup(self):
        source = inspect.getsource(ts.TelegramBotService.start)
        self.assertIn("_scheduled_live_alert_retry_job", source)
        self.assertIn("timedelta(seconds=15)", source)
        self.assertIn('name="live_alert_delivery_retry"', source)
        # Catch-up erst nach dem Running-State (Dispatch verwirft sonst still).
        state_pos = source.index('self._state = "running"')
        catchup_pos = source.index("await self._retry_live_alert_deliveries()")
        self.assertLess(state_pos, catchup_pos)

    async def test_fehlerhafte_row_blockiert_nicht_die_naechste(self):
        self.store.pending = [
            _row(delivery_id=1, chat_id=7001),
            _row(delivery_id=2, chat_id=7002),
        ]
        service = self._service()
        bot = self._bot(service)

        async def send_side_effect(**kwargs: Any) -> None:
            if int(kwargs.get("chat_id") or 0) == 7001:
                raise RuntimeError("chat verboten")

        bot.send_message.side_effect = send_side_effect

        await service._retry_live_alert_deliveries()

        # Row 1 schlug fehl, Row 2 wurde trotzdem zugestellt.
        self.assertEqual([d for d, _ in self.store.failed], [1])
        self.assertEqual(self.store.sent, [2])
        self.assertEqual(bot.send_message.await_count, 2)

    async def test_retry_laedt_flv_hls_aus_redis_nach(self):
        self.bus.kv[f"{PREFIX_ALERT_STREAMS}5001"] = json.dumps(
            {
                "username": "streamer42",
                "display_name": "Streamer 42",
                "room_id": "123456",
                "flv_url": "https://cdn.example.invalid/live.flv",
                "hls_url": "https://cdn.example.invalid/live.m3u8",
            }
        )
        self.store.pending = [_row(delivery_id=1)]
        service = self._service()

        await service._retry_live_alert_deliveries()

        bot = self._bot(service)
        bot.send_message.assert_awaited_once()
        markup = bot.send_message.call_args.kwargs["reply_markup"]
        buttons = [b for row in markup.inline_keyboard for b in row]
        urls = {b.text: b.url for b in buttons if getattr(b, "url", None)}
        self.assertEqual(urls.get("📺 FLV"), "https://cdn.example.invalid/live.flv")
        self.assertEqual(urls.get("📡 HLS"), "https://cdn.example.invalid/live.m3u8")
        self.assertEqual(self.store.sent, [1])
        # Die Row selbst enthaelt niemals FLV/HLS (keine URL-Speicherung in der DB).
        self.assertNotIn("flv_url", self.store.pending[0])
        self.assertNotIn("hls_url", self.store.pending[0])

    async def test_retry_ohne_redis_meta_sendet_weiterhin(self):
        # Redis-Eintrag abgelaufen: Alert geht ohne Stream-Buttons raus.
        self.store.pending = [_row(delivery_id=1)]
        service = self._service()

        await service._retry_live_alert_deliveries()

        bot = self._bot(service)
        bot.send_message.assert_awaited_once()
        markup = bot.send_message.call_args.kwargs["reply_markup"]
        buttons = [b for row in markup.inline_keyboard for b in row]
        self.assertFalse(any(getattr(b, "text", "") == "📺 FLV" for b in buttons))
        self.assertEqual(self.store.sent, [1])


class TestLegacyBehaviourPreserved(LiveAlertDeliveryTestCase):
    async def test_dispatch_ohne_delivery_unveraendert(self):
        legacy_alerts = [
            {
                "id": 101,
                "chat_id": 7001,
                "last_notified_session_id": None,
                "last_notified_at": None,
            }
        ]
        service = self._service()
        with patch.object(
            ts, "list_streamer_alert_subscriptions", MagicMock(return_value=legacy_alerts)
        ) as list_mock:
            await service._dispatch_live_status_alert(_payload())

        list_mock.assert_called_once()
        self._bot(service).send_message.assert_awaited_once()
        self.mark_notified.assert_called_once_with(101, 5001)
        # Keine Delivery-Markierungen im Legacy-Pfad.
        self.assertEqual(self.store.sent, [])
        self.assertEqual(self.store.failed, [])
        self.assertEqual(self.store.skipped, [])
        self.assertEqual(self.store.enqueued, [])

    async def test_persistenz_inaktiv_nutzt_direktverhalten(self):
        # Übergangsphase vor der Parent-Integration: Funktionen sind None.
        legacy_alerts = [
            {
                "id": 101,
                "chat_id": 7001,
                "last_notified_session_id": None,
                "last_notified_at": None,
            }
        ]
        service = self._service()
        with (
            patch.object(ts, "enqueue_live_alert_deliveries", None),
            patch.object(ts, "list_pending_live_alert_deliveries", None),
            patch.object(
                ts, "list_streamer_alert_subscriptions", MagicMock(return_value=legacy_alerts)
            ),
        ):
            await service._send_live_status_alert(_payload())
            await service._retry_live_alert_deliveries()  # No-op ohne Persistenz

        self._bot(service).send_message.assert_awaited_once()
        self.mark_notified.assert_called_once_with(101, 5001)
        self.assertEqual(self.store.enqueued, [])

    async def test_enqueue_fehler_faellt_auf_direktversand_zurueck(self):
        legacy_alerts = [
            {
                "id": 101,
                "chat_id": 7001,
                "last_notified_session_id": None,
                "last_notified_at": None,
            }
        ]
        service = self._service()
        with (
            patch.object(
                ts,
                "enqueue_live_alert_deliveries",
                MagicMock(side_effect=RuntimeError("db down")),
            ),
            patch.object(
                ts, "list_streamer_alert_subscriptions", MagicMock(return_value=legacy_alerts)
            ),
        ):
            await service._send_live_status_alert(_payload())

        # Benachrichtigung geht trotz Persistenz-Fehlers sofort raus.
        self._bot(service).send_message.assert_awaited_once()
        self.mark_notified.assert_called_once_with(101, 5001)
        self.assertEqual(self.store.sent, [])


if __name__ == "__main__":
    unittest.main()
