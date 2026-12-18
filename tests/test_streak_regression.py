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

    async def _commit_initial_five(self, group_id: str = "") -> None:
        await self.worker._process_gift_event(
            _gift_event(5, True, group_id=group_id, msg_id="old-5")
        )
        self.worker._flush_expired_streaks()
        self.assertEqual(5, self.store.repeat_total)
        self.assertFalse(self.worker._gift_event_queue)

    async def _assert_reset_from_five_to_two(self, group_id: str = "") -> None:
        await self._commit_initial_five(group_id)
        await self.worker._process_gift_event(
            _gift_event(1, True, group_id=group_id, msg_id="new-1")
        )
        pending = next(iter(self.worker._pending_streaks.values()))
        self.assertEqual(1, pending.repeat_count)
        self.assertEqual(0, pending.committed_repeat_count)

        await self.worker._process_gift_event(
            _gift_event(2, False, group_id=group_id, msg_id="new-2")
        )

        self.assertEqual([5, 2], [row["repeat_count"] for row in self.store.rows])
        self.assertEqual(7, self.store.repeat_total)
        self.assertFalse(self.worker._pending_streaks)
        self.assertFalse(self.worker._gift_event_queue)
        base_uids = {row["event_uid"].split(":delta:", 1)[0] for row in self.store.rows}
        self.assertEqual(2, len(base_uids))

    async def test_group_id_streak_reset_five_to_one_to_final_two(self) -> None:
        await self._assert_reset_from_five_to_two("group-reset")

    async def test_msg_id_streak_reset_five_to_one_to_final_two(self) -> None:
        await self._assert_reset_from_five_to_two()

    async def test_single_gift_after_committed_pending_is_retried_not_swallowed(self) -> None:
        group_id = "group-single"
        await self._commit_initial_five(group_id)
        self.store.fail_next = True

        await self.worker._process_gift_event(
            _gift_event(1, False, group_id=group_id, msg_id="single-1")
        )
        self.assertEqual(5, self.store.repeat_total)
        self.assertEqual(1, len(self.worker._gift_event_queue))
        self.assertFalse(self.worker._pending_streaks)

        self.worker._flush_expired_streaks()
        self.assertEqual([5, 1], [row["repeat_count"] for row in self.store.rows])
        self.assertEqual(6, self.store.repeat_total)
        self.assertFalse(self.worker._gift_event_queue)

    async def test_reset_waits_for_old_uncommitted_delta_after_db_failure(self) -> None:
        group_id = "group-reset-retry"
        await self._commit_initial_five(group_id)
        await self.worker._process_gift_event(
            _gift_event(8, True, group_id=group_id, msg_id="old-8")
        )
        old_pending = next(iter(self.worker._pending_streaks.values()))
        self.assertEqual(5, old_pending.committed_repeat_count)
        self.assertEqual(8, old_pending.repeat_count)

        self.store.fail_next = True
        await self.worker._process_gift_event(
            _gift_event(1, True, group_id=group_id, msg_id="new-1")
        )
        self.assertEqual(5, self.store.repeat_total)
        self.assertEqual(1, len(self.worker._gift_event_queue))
        self.assertIs(old_pending, next(iter(self.worker._pending_streaks.values())))
        self.assertEqual(5, old_pending.committed_repeat_count)
        self.assertEqual(8, old_pending.repeat_count)

        # Der Queue-Drain retry'ed den alten Rest unabhängig vom Timeout. Der neue
        # Streak soll danach noch pending sein und nicht vor dem alten Rest committen.
        self.worker.STREAK_TIMEOUT_SECONDS = 3600.0
        self.worker._flush_expired_streaks()
        self.assertEqual([5, 3], [row["repeat_count"] for row in self.store.rows])
        self.assertEqual(8, self.store.repeat_total)
        self.assertFalse(self.worker._gift_event_queue)
        new_pending = next(iter(self.worker._pending_streaks.values()))
        self.assertIsNot(old_pending, new_pending)
        self.assertEqual(1, new_pending.repeat_count)
        self.assertEqual(0, new_pending.committed_repeat_count)

        await self.worker._process_gift_event(
            _gift_event(2, False, group_id=group_id, msg_id="new-2")
        )
        self.assertEqual([5, 3, 2], [row["repeat_count"] for row in self.store.rows])
        self.assertEqual(10, self.store.repeat_total)

    async def test_reset_racing_with_timeout_flush_does_not_duplicate(self) -> None:
        group_id = "group-reset-race"
        await self._commit_initial_five(group_id)
        await self.worker._process_gift_event(
            _gift_event(8, True, group_id=group_id, msg_id="old-8")
        )

        reset_task = asyncio.create_task(
            self.worker._process_gift_event(
                _gift_event(1, True, group_id=group_id, msg_id="new-1")
            )
        )
        flush_task = asyncio.create_task(
            asyncio.to_thread(self.worker._flush_expired_streaks)
        )
        await asyncio.gather(reset_task, flush_task)
        await self.worker._process_gift_event(
            _gift_event(2, False, group_id=group_id, msg_id="new-2")
        )
        self.worker._flush_all_pending_streaks()

        self.assertEqual(10, self.store.repeat_total)
        event_uids = [row["event_uid"] for row in self.store.rows]
        self.assertEqual(len(event_uids), len(set(event_uids)))
        self.assertFalse(self.worker._gift_event_queue)
        self.assertFalse(self.worker._pending_streaks)

    async def _assert_duplicate_zero_delta_final(self, group_id: str = "") -> None:
        await self.worker._process_gift_event(
            _gift_event(8, True, group_id=group_id, msg_id="streak-8")
        )
        self.worker._flush_expired_streaks()
        self.assertEqual(8, self.store.repeat_total)

        # Die Final-msg_id darf sich von der letzten Streak-msg_id unterscheiden.
        await self.worker._process_gift_event(
            _gift_event(8, False, group_id=group_id, msg_id="final-8")
        )
        self.assertEqual(8, self.store.repeat_total)
        self.assertFalse(self.worker._pending_streaks)

        calls_after_final = self.store.calls
        await self.worker._process_gift_event(
            _gift_event(8, False, group_id=group_id, msg_id="final-8")
        )
        self.assertEqual(8, self.store.repeat_total)
        self.assertEqual(calls_after_final, self.store.calls)
        self.assertFalse(self.worker._gift_event_queue)

    async def test_duplicate_zero_delta_final_group_id_is_deduped(self) -> None:
        await self._assert_duplicate_zero_delta_final("group-final")

    async def test_duplicate_zero_delta_final_msg_id_is_deduped(self) -> None:
        await self._assert_duplicate_zero_delta_final()

    async def test_duplicate_positive_delta_final_is_deduped(self) -> None:
        await self.worker._process_gift_event(_gift_event(5, True, msg_id="old-5"))
        self.worker._flush_expired_streaks()
        await self.worker._process_gift_event(_gift_event(8, False, msg_id="final-8"))
        self.assertEqual(8, self.store.repeat_total)

        calls_after_final = self.store.calls
        await self.worker._process_gift_event(_gift_event(8, False, msg_id="final-8"))
        self.assertEqual(8, self.store.repeat_total)
        self.assertEqual(calls_after_final, self.store.calls)

    async def test_equal_count_group_id_distinguishes_new_group_from_duplicate(self) -> None:
        await self.worker._process_gift_event(
            _gift_event(1, True, group_id="group-a", msg_id="old-1")
        )
        self.worker._flush_expired_streaks()

        # Gleiche Gruppe: gleiches Streak-/Final-Dedup trotz neuer msg_id.
        await self.worker._process_gift_event(
            _gift_event(1, False, group_id="group-a", msg_id="new-msg-same-group")
        )
        self.assertEqual(1, self.store.repeat_total)

        # Neue Gruppe: eigenständiger Einzel-Gift mit gleichem repeat_count.
        await self.worker._process_gift_event(
            _gift_event(1, False, group_id="group-b", msg_id="new-msg-new-group")
        )
        self.assertEqual(2, self.store.repeat_total)
        await self.worker._process_gift_event(
            _gift_event(1, False, group_id="group-b", msg_id="new-msg-new-group")
        )
        self.assertEqual(2, self.store.repeat_total)

    async def test_gift_queue_backpressure_releases_after_drain(self) -> None:
        self.worker.GIFT_EVENT_QUEUE_MAX_SIZE = 1
        self.worker.GIFT_EVENT_QUEUE_BACKPRESSURE_SECONDS = 0.01
        with (
            patch.object(self.worker, "_process_gift_meta_locked", return_value=False) as process_meta,
            patch.object(self.worker, "_log") as log,
        ):
            await self.worker._process_gift_event(_gift_event(1, True, msg_id="queued-1"))
            self.assertEqual(1, len(self.worker._gift_event_queue))

            blocked = asyncio.create_task(
                self.worker._process_gift_event(_gift_event(2, True, msg_id="queued-2"))
            )
            await asyncio.sleep(0.05)
            self.assertFalse(blocked.done())
            self.assertEqual(1, len(self.worker._gift_event_queue))

            process_meta.return_value = True
            drain = asyncio.create_task(asyncio.to_thread(self.worker._drain_gift_event_queue))
            await asyncio.wait_for(asyncio.gather(blocked, drain), timeout=1.0)

        self.assertFalse(self.worker._gift_event_queue)
        self.assertGreaterEqual(process_meta.call_count, 2)
        messages = [call.args[1] for call in log.call_args_list]
        self.assertTrue(any("Backpressure" in message for message in messages))

    async def test_gift_queue_full_stop_drop_is_logged(self) -> None:
        self.worker.GIFT_EVENT_QUEUE_MAX_SIZE = 1
        self.worker.GIFT_EVENT_QUEUE_BACKPRESSURE_SECONDS = 0.01
        with (
            patch.object(self.worker, "_process_gift_meta_locked", return_value=False),
            patch.object(self.worker, "_log") as log,
        ):
            await self.worker._process_gift_event(_gift_event(1, True, msg_id="queued-1"))
            blocked = asyncio.create_task(
                self.worker._process_gift_event(_gift_event(2, True, msg_id="queued-2"))
            )
            await asyncio.sleep(0.05)
            self.worker._stop_event.set()
            await asyncio.wait_for(blocked, timeout=1.0)

        self.assertEqual(1, len(self.worker._gift_event_queue))
        messages = [call.args[1] for call in log.call_args_list]
        self.assertTrue(any("Backpressure" in message for message in messages))
        self.assertTrue(any("verworfen" in message for message in messages))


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
