"""
Tests für Config-Härtung (SESSION_SECRET) und Datenschutz-Maskierung.
"""

try:  # Testumgebung (isolierte DB/Secrets) vor App-Imports setzen
    from . import _bootstrap  # noqa: F401
except ImportError:  # pragma: no cover
    import _bootstrap  # noqa: F401

import unittest

from shared.config import AppConfig
from shared.privacy import apply_public_privacy, mask_donor_rows, mask_name


class TestSessionSecretHardening(unittest.TestCase):
    def test_short_secret_is_rejected(self):
        with self.assertRaises(ValueError):
            AppConfig(session_secret="zu-kurz")

    def test_explicit_secret_has_env_source(self):
        cfg = AppConfig(session_secret="s" * 40)
        self.assertEqual(cfg.session_secret_source, "env")
        self.assertEqual(cfg.session_secret, "s" * 40)

    def test_credentials_never_derive_session_secret(self):
        first = AppConfig(session_secret="", telegram_bot_token="123:abc", api_key="key")
        second = AppConfig(session_secret="", telegram_bot_token="123:abc", api_key="key")
        self.assertEqual(first.session_secret_source, "ephemeral")
        self.assertEqual(second.session_secret_source, "ephemeral")
        self.assertEqual(len(first.session_secret), 64)
        self.assertNotEqual(first.session_secret, second.session_secret)

    def test_ephemeral_secret_is_random_per_instance(self):
        first = AppConfig(session_secret="", telegram_bot_token="", api_key="")
        second = AppConfig(session_secret="", telegram_bot_token="", api_key="")
        self.assertEqual(first.session_secret_source, "ephemeral")
        self.assertEqual(len(first.session_secret), 64)
        self.assertNotEqual(first.session_secret, second.session_secret)

    def test_invalid_cookie_secure_value_falls_back_to_auto(self):
        cfg = AppConfig(session_secret="s" * 40, session_cookie_secure="unsinn")
        self.assertEqual(cfg.session_cookie_secure, "auto")


class TestApiAnalyticsConfig(unittest.TestCase):
    def test_sample_rate_is_clamped(self):
        self.assertEqual(AppConfig(api_analytics_sample_rate=2.0).api_analytics_sample_rate, 1.0)
        self.assertEqual(AppConfig(api_analytics_sample_rate=-1.0).api_analytics_sample_rate, 0.0)
        self.assertEqual(AppConfig(api_analytics_sample_rate=0.25).api_analytics_sample_rate, 0.25)


class TestRetentionConfig(unittest.TestCase):
    def test_values_are_clamped(self):
        cfg = AppConfig(
            analytics_stale_ttl_seconds=-2,
            api_calls_retention_days=-5,
            chat_retention_days=-1,
        )
        self.assertEqual(cfg.analytics_stale_ttl_seconds, 0)
        self.assertEqual(cfg.api_calls_retention_days, 0)
        self.assertEqual(cfg.chat_retention_days, 0)


class TestTimezone(unittest.TestCase):
    def test_config_exposes_default_timezone(self):
        self.assertEqual(AppConfig().app_timezone, "Europe/Berlin")

    def test_apply_timezone_sets_process_timezone(self):
        import os
        import time

        from shared.config import apply_timezone, config

        original = os.environ.get("TZ")
        try:
            apply_timezone("Europe/Berlin")
            self.assertEqual(os.environ["TZ"], "Europe/Berlin")
            self.assertIn(time.strftime("%z"), ("+0100", "+0200"))
        finally:
            apply_timezone(original or config.app_timezone)


class TestCookieSecureFlag(unittest.TestCase):
    """Secure-Flag des Session-Cookies: Auto-Erkennung hinter Nginx (X-Forwarded-Proto)."""

    @staticmethod
    def _request(scheme="http", forwarded_proto=None):
        from starlette.requests import Request

        headers = []
        if forwarded_proto is not None:
            headers.append((b"x-forwarded-proto", forwarded_proto.encode()))
        return Request({
            "type": "http",
            "method": "GET",
            "scheme": scheme,
            "path": "/",
            "raw_path": b"/",
            "query_string": b"",
            "headers": headers,
            "client": ("127.0.0.1", 1234),
            "server": ("testserver", 80),
        })

    def test_auto_enables_secure_behind_https_proxy(self):
        from app import _cookie_secure_flag

        self.assertTrue(_cookie_secure_flag(self._request(scheme="http", forwarded_proto="https")))
        self.assertTrue(_cookie_secure_flag(self._request(scheme="https")))

    def test_auto_keeps_local_http_working(self):
        from app import _cookie_secure_flag

        self.assertFalse(_cookie_secure_flag(self._request(scheme="http")))
        self.assertFalse(_cookie_secure_flag(None))

    def test_explicit_setting_wins(self):
        from app import _cookie_secure_flag
        from shared.config import config

        original = config.session_cookie_secure
        try:
            config.session_cookie_secure = "1"
            self.assertTrue(_cookie_secure_flag(self._request(scheme="http")))
            config.session_cookie_secure = "0"
            self.assertFalse(_cookie_secure_flag(self._request(scheme="https")))
        finally:
            config.session_cookie_secure = original


class TestPrivacyMasking(unittest.TestCase):
    def test_mask_name_keeps_shape_but_hides_identity(self):
        self.assertEqual(mask_name("maxmuster"), "m*******r")
        self.assertEqual(mask_name("abc"), "a**")
        self.assertEqual(mask_name("ab"), "a*")
        self.assertEqual(mask_name(""), "")
        self.assertEqual(mask_name(None), "")

    def test_mask_is_deterministic(self):
        self.assertEqual(mask_name("donor123"), mask_name("donor123"))

    def test_mask_donor_rows_does_not_mutate_input(self):
        rows = [{"sender_username": "maxmuster", "sender_nickname": "Max", "total_coins": 10}]
        masked = mask_donor_rows(rows)
        self.assertEqual(rows[0]["sender_username"], "maxmuster")
        self.assertNotEqual(masked[0]["sender_username"], "maxmuster")
        self.assertEqual(masked[0]["total_coins"], 10)

    def test_apply_public_privacy_masks_top_gifters_only(self):
        payload = {
            "top_gifters": [{"sender_username": "donor123"}],
            "streamer": {"username": "streamer_public"},
            "totals": {"total_coins": 5},
        }
        masked = apply_public_privacy(payload, show_donors=False)
        self.assertNotEqual(masked["top_gifters"][0]["sender_username"], "donor123")
        self.assertEqual(masked["streamer"]["username"], "streamer_public")
        self.assertEqual(masked["totals"], {"total_coins": 5})

    def test_apply_public_privacy_is_noop_when_enabled(self):
        payload = {"top_gifters": [{"sender_username": "donor123"}]}
        self.assertEqual(apply_public_privacy(payload, show_donors=True)["top_gifters"][0]["sender_username"], "donor123")


class TestMariaDBOnlyConfig(unittest.TestCase):
    def test_legacy_sqlite_engine_is_rejected(self):
        import os
        from unittest import mock

        with mock.patch.dict(os.environ, {"DB_ENGINE": "sqlite"}, clear=False), \
                self.assertRaises(RuntimeError) as ctx:
            AppConfig(session_secret="s" * 40)
        self.assertIn("nicht mehr unterstützt", str(ctx.exception))

    def test_mysql_engine_alias_is_accepted(self):
        import os
        from unittest import mock

        with mock.patch.dict(os.environ, {"DB_ENGINE": "mysql", "DATABASE_URL": ""}, clear=False):
            cfg = AppConfig(session_secret="s" * 40)
        self.assertEqual(cfg.public_summary()["db_engine"], "mariadb")

    def test_public_summary_reports_mariadb_target(self):
        cfg = AppConfig(session_secret="s" * 40, mysql_user="u", mysql_host="h", mysql_port=3306, mysql_database="d")
        summary = cfg.public_summary()
        self.assertEqual(summary["db_engine"], "mariadb")
        self.assertEqual(summary["db_target"], "u@h:3306/d")


if __name__ == "__main__":
    unittest.main()
