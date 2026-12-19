"""Persistence-Tests fuer die Live-Alert-Delivery-Queue (F-11).

Laeuft wie die uebrigen DB-Tests gegen eine isolierte MariaDB. Geprueft werden
idempotentes Enqueue, Retry-Backoff, terminale Status, Abo-Deaktivierung,
Session-Filter, Cascade-Delete und Retention. FLV-/HLS-URLs duerfen nicht in
der Tabelle landen.
"""

try:  # Testumgebung (isolierte DB/Secrets) vor App-Imports setzen
    from . import _bootstrap  # noqa: F401
except ImportError:  # pragma: no cover
    import _bootstrap  # noqa: F401

import unittest
from datetime import datetime, timedelta

from shared.db._base import get_db
from shared.db.alerts import (
    add_streamer_alert,
    cleanup_old_live_alert_deliveries,
    enqueue_live_alert_deliveries,
    list_pending_live_alert_deliveries,
    mark_live_alert_delivery_failed,
    mark_live_alert_delivery_sent,
    mark_live_alert_delivery_skipped,
)
from shared.db.streamers import start_stream_session, upsert_streamer


class TestLiveAlertDeliveryStore(unittest.TestCase):
    def setUp(self):
        self._cleanup()
        self.streamer = upsert_streamer(
            "alert_delivery_probe", display_name="Alert Probe"
        )
        self.streamer_id = int(self.streamer["id"])
        self.session_id = start_stream_session(
            self.streamer_id, room_id="alert-room", title="Alert Title"
        )
        self.alert = add_streamer_alert(
            self.streamer_id,
            chat_id=910000001,
            chat_title="Alert Testchat",
            created_by_telegram_id=42,
            created_by_username="tester",
        )
        self.alert_id = int(self.alert["id"])
        self.payload = {
            "type": "live_status",
            "streamer_id": self.streamer_id,
            "session_id": self.session_id,
            "username": "alert_delivery_probe",
            "display_name": "Alert Probe Live",
            "avatar_url": "https://example.invalid/avatar.jpg",
            "title": "Persistent Title",
            "room_id": "alert-room",
            "timestamp": datetime.now().isoformat(timespec="seconds"),
            "flv_url": "https://example.invalid/secret.flv",
            "hls_url": "https://example.invalid/secret.m3u8",
        }

    def tearDown(self):
        self._cleanup()

    def _cleanup(self):
        with get_db() as conn:
            conn.execute(
                "DELETE FROM streamers WHERE username LIKE 'alert_delivery_probe%'"
            )

    def _raw_delivery(self):
        with get_db() as conn:
            return conn.execute(
                "SELECT * FROM live_alert_deliveries WHERE alert_id = ? AND session_id = ?",
                (self.alert_id, self.session_id),
            ).fetchone()

    def test_enqueue_is_idempotent_and_never_stores_stream_urls(self):
        self.assertEqual(enqueue_live_alert_deliveries(self.payload), 1)
        self.assertEqual(enqueue_live_alert_deliveries(self.payload), 0)

        pending = list_pending_live_alert_deliveries(session_id=self.session_id)
        self.assertEqual(len(pending), 1)
        row = pending[0]
        self.assertEqual(int(row["alert_id"]), self.alert_id)
        self.assertEqual(int(row["streamer_id"]), self.streamer_id)
        self.assertEqual(int(row["chat_id"]), 910000001)
        self.assertEqual(int(row["alert_enabled"]), 1)
        self.assertEqual(row["display_name"], "Alert Probe Live")
        self.assertEqual(row["title"], "Persistent Title")
        self.assertEqual(row["status"], "pending")
        self.assertEqual(int(row["attempts"]), 0)
        self.assertNotIn("flv_url", row)
        self.assertNotIn("hls_url", row)

        raw = self._raw_delivery()
        self.assertIsNotNone(raw)
        self.assertNotIn("flv_url", raw.keys())
        self.assertNotIn("hls_url", raw.keys())
        self.assertNotIn("secret.flv", str(raw))
        self.assertNotIn("secret.m3u8", str(raw))

    def test_failed_delivery_waits_for_retry_then_becomes_sent(self):
        enqueue_live_alert_deliveries(self.payload)
        delivery_id = int(
            list_pending_live_alert_deliveries(session_id=self.session_id)[0][
                "delivery_id"
            ]
        )

        self.assertTrue(mark_live_alert_delivery_failed(delivery_id, "telegram down"))
        self.assertEqual(
            list_pending_live_alert_deliveries(session_id=self.session_id), []
        )
        failed = self._raw_delivery()
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(int(failed["attempts"]), 1)
        self.assertEqual(failed["last_error"], "telegram down")

        with get_db() as conn:
            conn.execute(
                "UPDATE live_alert_deliveries SET available_at = NOW() WHERE id = ?",
                (delivery_id,),
            )
        self.assertEqual(
            len(list_pending_live_alert_deliveries(session_id=self.session_id)), 1
        )
        self.assertTrue(mark_live_alert_delivery_sent(delivery_id))
        self.assertFalse(mark_live_alert_delivery_sent(delivery_id))
        self.assertFalse(mark_live_alert_delivery_failed(delivery_id, "spaeter Fehler"))

        sent = self._raw_delivery()
        self.assertEqual(sent["status"], "sent")
        self.assertEqual(int(sent["attempts"]), 2)
        self.assertEqual(sent["last_error"], "")
        self.assertIsNotNone(sent["sent_at"])
        self.assertEqual(
            list_pending_live_alert_deliveries(session_id=self.session_id), []
        )

    def test_disabled_alert_is_visible_and_can_be_skipped(self):
        enqueue_live_alert_deliveries(self.payload)
        with get_db() as conn:
            conn.execute(
                "UPDATE streamer_alerts SET enabled = 0 WHERE id = ?",
                (self.alert_id,),
            )

        pending = list_pending_live_alert_deliveries(session_id=self.session_id)
        self.assertEqual(len(pending), 1)
        self.assertEqual(int(pending[0]["alert_enabled"]), 0)
        delivery_id = int(pending[0]["delivery_id"])
        self.assertTrue(mark_live_alert_delivery_skipped(delivery_id, "Abo deaktiviert"))
        self.assertEqual(self._raw_delivery()["status"], "skipped")
        self.assertEqual(
            list_pending_live_alert_deliveries(session_id=self.session_id), []
        )
        # Auch ein spaeteres Re-Enqueue setzt einen terminalen Status nicht zurueck.
        with get_db() as conn:
            conn.execute(
                "UPDATE streamer_alerts SET enabled = 1 WHERE id = ?",
                (self.alert_id,),
            )
        self.assertEqual(enqueue_live_alert_deliveries(self.payload), 0)
        self.assertEqual(self._raw_delivery()["status"], "skipped")

    def test_session_filter_limit_and_invalid_payload(self):
        second = add_streamer_alert(
            self.streamer_id, chat_id=910000002, chat_title="Zweitchat"
        )
        self.assertEqual(enqueue_live_alert_deliveries(self.payload), 2)
        self.assertEqual(
            len(list_pending_live_alert_deliveries(session_id=self.session_id)), 2
        )
        self.assertEqual(
            len(
                list_pending_live_alert_deliveries(
                    limit=1, session_id=self.session_id
                )
            ),
            1,
        )
        self.assertEqual(
            list_pending_live_alert_deliveries(session_id=self.session_id + 999999),
            [],
        )
        self.assertEqual(enqueue_live_alert_deliveries({"streamer_id": self.streamer_id}), 0)
        self.assertEqual(
            enqueue_live_alert_deliveries(
                {"streamer_id": "invalid", "session_id": self.session_id}
            ),
            0,
        )
        with get_db() as conn:
            conn.execute("DELETE FROM streamer_alerts WHERE id = ?", (int(second["id"]),))

    def test_alert_delete_cascades_and_retention_removes_old_rows(self):
        enqueue_live_alert_deliveries(self.payload)
        delivery_id = int(
            list_pending_live_alert_deliveries(session_id=self.session_id)[0][
                "delivery_id"
            ]
        )
        mark_live_alert_delivery_sent(delivery_id)
        old = datetime.now() - timedelta(days=31)
        with get_db() as conn:
            conn.execute(
                "UPDATE live_alert_deliveries SET updated_at = ? WHERE id = ?",
                (old, delivery_id),
            )
        self.assertEqual(cleanup_old_live_alert_deliveries(days=0), 0)
        self.assertEqual(cleanup_old_live_alert_deliveries(days=30), 1)
        self.assertIsNone(self._raw_delivery())

        enqueue_live_alert_deliveries(self.payload)
        with get_db() as conn:
            conn.execute("DELETE FROM streamer_alerts WHERE id = ?", (self.alert_id,))
            count = conn.execute(
                "SELECT COUNT(*) AS c FROM live_alert_deliveries WHERE alert_id = ?",
                (self.alert_id,),
            ).fetchone()
        self.assertEqual(int(count["c"]), 0)


if __name__ == "__main__":
    unittest.main()
