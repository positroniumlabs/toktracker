"""Speicher- und Paginierungstests für die Revenue-Bestandsmigration."""

try:
    from . import _bootstrap  # noqa: F401
except ImportError:  # pragma: no cover
    import _bootstrap  # noqa: F401

import unittest
from contextlib import contextmanager
from unittest.mock import patch

import migrate_revenue_model as migration


class _FakeCursor:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows


class _FakeConnection:
    def __init__(self, rows):
        self.rows = rows
        self.calls = []

    def execute(self, sql, params):
        cutoff, last_id, limit = params
        self.calls.append((sql, cutoff, last_id, limit))
        selected = [row for row in self.rows if int(row["id"]) > last_id][:limit]
        return _FakeCursor(selected)


@contextmanager
def _fake_get_db(conn):
    yield conn


class TestRevenueMigrationBatching(unittest.TestCase):
    def test_keyset_batches_cover_every_row_once(self):
        conn = _FakeConnection([{"id": value} for value in range(1, 6)])
        with patch.object(migration, "get_db", side_effect=lambda: _fake_get_db(conn)):
            batches = list(migration._iter_gift_batches("2026-11-01", batch_size=2))

        self.assertEqual(
            [[int(row["id"]) for row in batch] for batch in batches],
            [[1, 2], [3, 4], [5]],
        )
        self.assertEqual([call[2] for call in conn.calls], [0, 2, 4])
        self.assertTrue(all(call[3] == 2 for call in conn.calls))
        self.assertTrue(all("id > ?" in call[0] for call in conn.calls))
        self.assertTrue(all("LIMIT ?" in call[0] for call in conn.calls))

    def test_empty_result_returns_no_batches(self):
        conn = _FakeConnection([])
        with patch.object(migration, "get_db", side_effect=lambda: _fake_get_db(conn)):
            self.assertEqual(list(migration._iter_gift_batches("2026-11-01")), [])
        self.assertEqual(len(conn.calls), 1)

    def test_invalid_batch_size_is_rejected(self):
        with self.assertRaises(ValueError):
            list(migration._iter_gift_batches("2026-11-01", batch_size=0))


if __name__ == "__main__":
    unittest.main()
