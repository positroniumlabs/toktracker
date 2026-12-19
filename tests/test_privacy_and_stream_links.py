"""Regressionstests für rekursive Public-Privacy und Stream-Token-Ablauf."""

try:
    from . import _bootstrap  # noqa: F401
except ImportError:  # pragma: no cover
    import _bootstrap  # noqa: F401

import time
import unittest

from shared.privacy import apply_public_privacy
from shared.stream_links import sign_stream_token, verify_stream_token


class TestRecursivePublicPrivacy(unittest.TestCase):
    def test_nested_battle_mvp_and_partner_identities_are_masked(self):
        payload = {
            "battles": [
                {
                    "username": "streamer_visible",
                    "streamer_mvp_name": "donorsecret",
                    "streamer_mvp_avatar": "https://img.invalid/donor.png",
                    "opponent_mvp_name": "opponentsecret",
                    "streamer_a": {
                        "username": "team_member_visible",
                        "mvp_name": "nesteddonor",
                        "mvp_user_id": "12345",
                    },
                    "partner_battle": {
                        "opponent_mvp_name": "partnerdonor",
                        "partner_mvp_avatar_url": "https://img.invalid/partner.png",
                    },
                }
            ],
            "top_gifters": [
                {"username": "gifters ecret", "nickname": "Nickname", "user_id": "777"}
            ],
        }
        result = apply_public_privacy(payload, show_donors=False)
        battle = result["battles"][0]
        self.assertEqual(battle["username"], "streamer_visible")
        self.assertNotEqual(battle["streamer_mvp_name"], "donorsecret")
        self.assertEqual(battle["streamer_mvp_avatar"], "")
        self.assertNotEqual(battle["opponent_mvp_name"], "opponentsecret")
        self.assertEqual(battle["streamer_a"]["username"], "team_member_visible")
        self.assertNotEqual(battle["streamer_a"]["mvp_name"], "nesteddonor")
        self.assertEqual(battle["streamer_a"]["mvp_user_id"], "")
        self.assertNotEqual(
            battle["partner_battle"]["opponent_mvp_name"], "partnerdonor"
        )
        self.assertEqual(battle["partner_battle"]["partner_mvp_avatar_url"], "")
        self.assertNotEqual(result["top_gifters"][0]["username"], "gifters ecret")
        self.assertEqual(result["top_gifters"][0]["user_id"], "")

    def test_show_donors_leaves_payload_unchanged(self):
        payload = {"sender_username": "visible"}
        self.assertIs(apply_public_privacy(payload, show_donors=True), payload)


class TestStreamTokenExpiry(unittest.TestCase):
    def test_valid_token_and_tampering(self):
        now = int(time.time())
        token = sign_stream_token(42, expires_at=now + 600)
        self.assertTrue(verify_stream_token(42, token, now=now))
        self.assertFalse(verify_stream_token(43, token, now=now))
        self.assertFalse(verify_stream_token(42, token + "x", now=now))

    def test_expired_and_legacy_tokens_are_rejected(self):
        now = int(time.time())
        expired = sign_stream_token(42, expires_at=now - 1)
        self.assertFalse(verify_stream_token(42, expired, now=now))
        self.assertFalse(verify_stream_token(42, "a" * 24, now=now))


if __name__ == "__main__":
    unittest.main()
