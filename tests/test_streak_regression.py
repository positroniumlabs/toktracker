"""Regressionstests für delta-basierte Streak-Commits und TikLive-Connect-Timeouts."""

try:  # Testumgebung (isolierte DB/Secrets) vor App-Imports setzen
    from . import _bootstrap  # noqa: F401
except ImportError:  # pragma: no cover
    import _bootstrap  # noqa: F401

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from services.ingest.tiklive_client import TikliveBridgeError
from tiktok_service import StreamerWorker


class _GiftStore:
    """In-memory Dedup wie gift_events.event_uid, ohne weitere DB-Abhängigkeiten."""

    def __init__(self) -> None:
        self.rows = []
        self.calls = 0
        self.fail_next = False

    def __call__(self, **kwargs):
        self.calls += 1
        if self.fail_next:
            self.fail_next = False
            raise RuntimeError("temporary DB failure")
        event_uid = kwargs["event_uid"]
        if any(row["event_uid"] == event_uid for row in self.rows):
            return None, False
        row = dict(kwargs)
        row["total_coins"] = int(kwargs["diamond_count"]) * int(kwargs["repeat_count"])
        self.rows.append(row)
        return dict(row), True

    @property
    def repeat_total(self) -> int:
        return sum(int(row["repeat_count"]) for row in self.rows)


def _gift_event(repeat_count: int, streaking: bool, group_id: str = "", msg_id: str = ""):
    return SimpleNamespace(
        gift_id=5655,
        gift=SimpleNamespace(
            id=5655,
            name="Rose",
            diamond_count=1,
            icon=SimpleNamespace(url_list=[]),
        ),
        repeat_count=repeat_count,
        combo_count=repeat_count,
        group_id=group_id,
        room_fan_ticket_count=0,
        user=SimpleNamespace(id="user-1", unique_id="alice", nickname="Alice"),
        user_is_super_fan=False,
        common=SimpleNamespace(msg_id=msg_id),
        log_id="",
        streaking=streaking,
    )


class TestStreakDeltaRegression(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.worker = StreamerWorker(streamer_id=901, username="@streak_regression")
        self.worker.STREAK_TIMEOUT_SECONDS = 0.0
        self.store = _GiftStore()
        record_patcher = patch("tiktok_service.record_gift_event", side_effect=self.store)
        donor_patcher = patch("tiktok_service.get_donor_tier", return_value="")
        record_patcher.start()
        donor_patcher.start()
        self.addCleanup(record_patcher.stop)
        self.addCleanup(donor_patcher.stop)

    def _assert_delta_uids(self) -> None:
        self.assertEqual([5, 3], [row["repeat_count"] for row in self.store.rows])
        self.assertEqual([5, 3], [row["combo_count"] for row in self.store.rows])
        self.assertEqual(8, self.store.repeat_total)
        self.assertEqual(
            ["1:5", "6:8"],
            [row["event_uid"].rsplit(":delta:", 1)[1] for row in self.store.rows],
        )
        base_uids = {row["event_uid"].split(":delta:", 1)[0] for row in self.store.rows}
        self.assertEqual(1, len(base_uids))

    async def test_group_id_five_pause_eight_final_totals_exactly_eight(self) -> None:
        await self.worker._process_gift_event(
            _gift_event(5, True, group_id="group-1", msg_id="msg-1")
        )
        self.worker._flush_expired_streaks()
        self.assertEqual(5, self.store.repeat_total)

        calls_after_flush = self.store.calls
        self.worker._flush_expired_streaks()
        self.assertEqual(calls_after_flush, self.store.calls)

        await self.worker._process_gift_event(
            _gift_event(8, False, group_id="group-1", msg_id="msg-2")
        )
        self._assert_delta_uids()
        self.assertFalse(self.worker._pending_streaks)

        calls_after_final = self.store.calls
        self.worker._flush_all_pending_streaks()
        self.assertEqual(calls_after_final, self.store.calls)
        self.assertEqual(8, self.store.repeat_total)

    async def test_msg_id_five_pause_eight_disconnect_totals_exactly_eight(self) -> None:
        await self.worker._process_gift_event(_gift_event(5, True, msg_id="msg-1"))
        self.worker._flush_expired_streaks()
        calls_after_flush = self.store.calls
        self.worker._flush_expired_streaks()
        self.assertEqual(calls_after_flush, self.store.calls)

        await self.worker._process_gift_event(_gift_event(8, True, msg_id="msg-2"))
        pending = next(iter(self.worker._pending_streaks.values()))
        self.assertEqual(5, pending.committed_repeat_count)
        self.worker._flush_all_pending_streaks()

        self._assert_delta_uids()
        self.assertFalse(self.worker._pending_streaks)
        calls_after_disconnect = self.store.calls
        self.worker._flush_all_pending_streaks()
        self.assertEqual(calls_after_disconnect, self.store.calls)
        self.assertEqual(8, self.store.repeat_total)

    async def test_failed_flush_keeps_pending_and_retries_without_advancing(self) -> None:
        await self.worker._process_gift_event(
            _gift_event(5, True, group_id="group-retry", msg_id="msg-retry-1")
        )
        self.store.fail_next = True
        self.worker._flush_expired_streaks()

        pending = next(iter(self.worker._pending_streaks.values()))
        self.assertEqual(0, pending.committed_repeat_count)
        self.assertEqual([], self.store.rows)

        self.worker._flush_expired_streaks()
        self.assertEqual(5, self.store.repeat_total)
        self.assertEqual(5, pending.committed_repeat_count)
        calls_after_retry = self.store.calls
        self.worker._flush_expired_streaks()
        self.assertEqual(calls_after_retry, self.store.calls)


class _HangingBridge:
    open_timeout = 0.01

    def __init__(self) -> None:
        self.disconnected = False
        self.run_task = None

    async def run(self, **kwargs) -> None:
        self.run_task = asyncio.current_task()
        await asyncio.sleep(60)

    async def disconnect(self) -> None:
        self.disconnected = True


class TestTikliveConnectTimeout(unittest.IsolatedAsyncioTestCase):
    async def test_connect_wait_is_bounded_and_cleans_up(self) -> None:
        worker = StreamerWorker(streamer_id=902, username="@connect_timeout")
        bridge = _HangingBridge()
        with (
            patch("tiktok_service.TikliveBridgeClient", return_value=bridge),
            patch("tiktok_service.TIKLIVE_CONNECT_BUFFER_SECONDS", 0.01),
            self.assertRaises(TikliveBridgeError) as raised,
        ):
            await asyncio.wait_for(worker._start_tiklive_session(), timeout=1.0)

        self.assertEqual("ConnectTimeout", raised.exception.code)
        self.assertIn("@connect_timeout", str(raised.exception))
        self.assertTrue(bridge.disconnected)
        self.assertIsNotNone(bridge.run_task)
        self.assertTrue(bridge.run_task.cancelled())
        self.assertIsNone(worker._client)


if __name__ == "__main__":
    unittest.main()
