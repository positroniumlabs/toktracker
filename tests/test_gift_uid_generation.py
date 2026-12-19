"""Regressionstests für die Gift-UID-Genese außerhalb der DB-Deduplikation."""

try:
    from . import _bootstrap  # noqa: F401
except ImportError:  # pragma: no cover
    import _bootstrap  # noqa: F401

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from tiktok_service import StreamerWorker


def _event(*, sender_id="user-1", username="alice", create_time=0, fan_tickets=0):
    return SimpleNamespace(
        gift=SimpleNamespace(id=5655, name="Rose", diamond_count=1, icon=None, image=None),
        gift_id=5655,
        repeat_count=1,
        combo_count=1,
        group_id="",
        room_fan_ticket_count=fan_tickets,
        user=SimpleNamespace(id=sender_id, unique_id=username, nickname=username.title()),
        common=SimpleNamespace(msg_id="", create_time=0),
        create_time=create_time,
        user_is_super_fan=False,
        streaking=False,
        log_id="",
    )


class TestGiftUidGeneration(unittest.TestCase):
    def setUp(self):
        self.worker = StreamerWorker(987654, "uid-test")

    def _uid(self, event, now):
        with patch("tiktok_service.time.time", return_value=now), patch(
            "tiktok_service.config.tiktok_gift_fallback_window_seconds", 10
        ):
            return self.worker._extract_gift_metadata(event)["event_uid"]

    def test_fallback_is_stable_inside_window_and_changes_at_boundary(self):
        first = self._uid(_event(), now=100)
        redelivery = self._uid(_event(), now=104)
        next_window = self._uid(_event(), now=110)
        self.assertEqual(first, redelivery)
        self.assertNotEqual(first, next_window)

    def test_transport_timestamp_survives_reconnect_without_wall_clock(self):
        first = self._uid(_event(create_time=1767225600), now=100)
        redelivery = self._uid(_event(create_time=1767225600), now=999999)
        self.assertEqual(first, redelivery)

    def test_stable_sender_id_and_transport_values_separate_real_events(self):
        baseline = self._uid(_event(sender_id="user-1", username="same"), now=100)
        other_sender = self._uid(_event(sender_id="user-2", username="same"), now=100)
        other_fan_tickets = self._uid(_event(fan_tickets=99), now=100)
        self.assertNotEqual(baseline, other_sender)
        self.assertNotEqual(baseline, other_fan_tickets)


class TestGiftBattleAssignment(unittest.TestCase):
    def setUp(self):
        self.worker = StreamerWorker(987654, "uid-test")

    def _commit(self):
        self.worker._commit_gift(
            session_id=444,
            sender_user_id="user-1",
            sender_username="alice",
            sender_nickname="Alice",
            is_super_fan=False,
            gift_id=5655,
            gift_name="Rose",
            gift_icon_url="",
            diamond_count=1,
            repeat_count=2,
            combo_count=2,
            group_id="",
            room_fan_tickets=0,
            event_uid="battle-gift-1",
        )

    def test_commit_passes_active_battle_db_id(self):
        self.worker._active_battle = {"db_id": 777, "coins_earned": 0}
        with (
            patch(
                "tiktok_service.record_gift_event",
                return_value=({"total_coins": 2}, True),
            ) as record,
            patch("tiktok_service.get_donor_tier", return_value=None),
        ):
            self._commit()
        self.assertEqual(record.call_args.kwargs["battle_id"], 777)
        self.assertEqual(self.worker._active_battle["coins_earned"], 2)

    def test_battle_switch_during_commit_does_not_credit_new_battle(self):
        previous = {"db_id": 777, "coins_earned": 0}
        current = {"db_id": 888, "coins_earned": 0}
        self.worker._active_battle = previous

        def switch_battle(**kwargs):
            self.worker._active_battle = current
            return ({"total_coins": 2}, True)

        with (
            patch("tiktok_service.record_gift_event", side_effect=switch_battle) as record,
            patch("tiktok_service.get_donor_tier", return_value=None),
        ):
            self._commit()
        self.assertEqual(record.call_args.kwargs["battle_id"], 777)
        self.assertEqual(current["coins_earned"], 0)


if __name__ == "__main__":
    unittest.main()
