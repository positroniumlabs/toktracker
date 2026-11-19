"""
Tests für das gebündelte Schreiben der API-Call-Analytics.
"""

try:  # Testumgebung (isolierte DB/Secrets) vor App-Imports setzen
    from . import _bootstrap  # noqa: F401
except ImportError:  # pragma: no cover
    import _bootstrap  # noqa: F401

import unittest
from datetime import datetime, timedelta

from shared.db import cleanup_old_api_calls, flush_api_calls, get_db
from shared.db.web_analytics import record_api_call


class TestApiCallBatching(unittest.TestCase):
    def test_buffered_call_is_written_on_flush(self):
        endpoint = "/api/test-batching"
        record_api_call(
            endpoint=endpoint,
            method="GET",
            status_code=200,
            response_time_ms=1.23,
            client_ip="127.0.0.1",
            ip_hash="abc123",
            user_agent="pytest",
            auth_type="api_key",
            api_key_name="test",
            is_external=1,
            query_params="x=1",
        )
        flush_api_calls()

        with get_db() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM api_calls WHERE endpoint = ?",
                (endpoint,),
            ).fetchone()
        self.assertGreaterEqual(int(row["cnt"]), 1)

    def test_cleanup_removes_only_old_rows(self):
        now = datetime.now()
        old_ts = (now - timedelta(days=60)).strftime("%Y-%m-%d %H:%M:%S")
        new_ts = now.strftime("%Y-%m-%d %H:%M:%S")
        with get_db() as conn:
            for endpoint, created_at in (
                ("/api/test-retention-old", old_ts),
                ("/api/test-retention-new", new_ts),
            ):
                conn.execute(
                    """
                    INSERT INTO api_calls (
                        endpoint, method, status_code, response_time_ms, client_ip,
                        ip_hash, user_agent, auth_type, api_key_name, is_external,
                        query_params, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (endpoint, "GET", 200, 1.0, "", "", "", "none", "", 1, "", created_at),
                )

        cleanup_old_api_calls(days=30)

        with get_db() as conn:
            old = conn.execute(
                "SELECT COUNT(*) AS cnt FROM api_calls WHERE endpoint = ?",
                ("/api/test-retention-old",),
            ).fetchone()
            new = conn.execute(
                "SELECT COUNT(*) AS cnt FROM api_calls WHERE endpoint = ?",
                ("/api/test-retention-new",),
            ).fetchone()
        self.assertEqual(int(old["cnt"]), 0)
        self.assertGreaterEqual(int(new["cnt"]), 1)

    def test_cleanup_disabled_with_zero_days(self):
        self.assertEqual(cleanup_old_api_calls(days=0), 0)


if __name__ == "__main__":
    unittest.main()
