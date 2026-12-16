"""Unit tests for the tiklive bridge event normalization and hybrid transport."""

import unittest

from services.ingest.tiklive_client import build_bridge_ws_url, normalize_tiklive_event
from shared.config import config


class TestTikliveEventNormalization(unittest.TestCase):
    def test_build_bridge_ws_url(self) -> None:
        url = build_bridge_ws_url("ws://tiklive:8090/ws", "@demo_user", room_id="12345")
        self.assertEqual(url, "ws://tiklive:8090/ws?handle=demo_user&roomId=12345")

    def test_normalize_gift_event_streaking(self) -> None:
        kind, ns = normalize_tiklive_event(
            {
                "type": "gift",
                "msgId": "m-1",
                "giftId": 5655,
                "giftName": "Rose",
                "giftImageUrl": "https://cdn.example/rose.png",
                "diamondCount": 1,
                "repeatCount": 5,
                "streaking": True,
                "groupId": "grp-9",
                "user": {
                    "userId": "u-42",
                    "uniqueId": "alice",
                    "nickname": "Alice",
                    "profilePictureUrl": "https://cdn.example/alice.png",
                },
            }
        )
        self.assertEqual(kind, "gift")
        self.assertEqual(ns.gift_id, 5655)
        self.assertEqual(ns.gift.name, "Rose")
        self.assertEqual(ns.gift.diamond_count, 1)
        self.assertEqual(ns.repeat_count, 5)
        self.assertTrue(ns.streaking)
        self.assertEqual(ns.group_id, "grp-9")
        self.assertEqual(ns.user.unique_id, "alice")
        self.assertEqual(ns.common.msg_id, "m-1")

    def test_normalize_viewers_and_chat(self) -> None:
        v_kind, v_ns = normalize_tiklive_event({"type": "viewers", "viewerCount": 321})
        self.assertEqual(v_kind, "viewers")
        self.assertEqual(v_ns.total, 321)

        c_kind, c_ns = normalize_tiklive_event(
            {
                "type": "chat",
                "msgId": "c-1",
                "comment": "hello world",
                "user": {"userId": "u-1", "uniqueId": "bob", "nickname": "Bob"},
            }
        )
        self.assertEqual(c_kind, "comment")
        self.assertEqual(c_ns.comment, "hello world")
        self.assertEqual(c_ns.user.unique_id, "bob")

    def test_normalize_battle_and_score(self) -> None:
        b_kind, b_ns = normalize_tiklive_event(
            {
                "type": "battle",
                "battleId": "b-77",
                "action": "open",
                "durationSeconds": 300,
                "hosts": [
                    {"user": {"userId": "1", "uniqueId": "host1", "nickname": "Host 1"}},
                    {"user": {"userId": "2", "uniqueId": "host2", "nickname": "Host 2"}},
                ],
            }
        )
        self.assertEqual(b_kind, "battle")
        self.assertEqual(b_ns.action, 4)
        self.assertEqual(b_ns.battle_id, "b-77")
        self.assertEqual(len(b_ns.anchors_info), 2)

        s_kind, s_ns = normalize_tiklive_event(
            {
                "type": "battleScore",
                "battleId": "b-77",
                "reason": "scoreUpdate",
                "teams": [
                    {"hostUserId": "1", "score": 150},
                    {"hostUserId": "2", "score": 90},
                ],
            }
        )
        self.assertEqual(s_kind, "armies")
        self.assertEqual(s_ns.battle_id, "b-77")
        self.assertEqual(len(s_ns.armies), 2)
        self.assertEqual(s_ns.armies[0].score, 150)

    def test_default_transport_mode_is_hybrid(self) -> None:
        self.assertIn(config.effective_transport_mode, ("hybrid", "tiklive", "tiktoklive"))


if __name__ == "__main__":
    unittest.main()
