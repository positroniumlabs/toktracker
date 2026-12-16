"""
Tests für das Collagen-Studio im Admin-Panel (/api/collages/render).
"""

try:  # Testumgebung (isolierte DB/Secrets) vor App-Imports setzen
    from . import _bootstrap  # noqa: F401
except ImportError:  # pragma: no cover
    import _bootstrap  # noqa: F401

import base64
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import app
from shared.config import config


class TestWebCollagesAPI(unittest.TestCase):
    def setUp(self) -> None:
        self.client = TestClient(app)
        self._orig_api_key = config.api_key
        config.api_key = "test-collage-api-key"
        self.headers = {"X-API-Key": "test-collage-api-key"}

    def tearDown(self) -> None:
        config.api_key = self._orig_api_key
        app.dependency_overrides.clear()

    def test_requires_permission(self):
        res = self.client.post("/api/collages/render", json={"mode": "charts"})
        self.assertIn(res.status_code, (401, 403))

    def test_render_charts_collage(self):
        fake_collage = SimpleNamespace(
            png=b"\x89PNG\r\n\x1a\nfake",
            width=1600,
            height=800,
            digest="abc123",
            caption="CAP",
            cols=2,
            rows=2,
            tiles=[1, 2, 3, 4],
        )
        with patch("routers.collages.build_chart_collage", return_value=fake_collage) as builder:
            res = self.client.post(
                "/api/collages/render",
                headers=self.headers,
                json={
                    "mode": "charts",
                    "scope_type": "all",
                    "period": "7d",
                    "metric": "eur",
                    "views": ["timeline", "streamers", "timeofday", "gifts"],
                    "layout": "2x2",
                    "title": "Test",
                },
            )
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(base64.b64decode(data["image_base64"]), b"\x89PNG\r\n\x1a\nfake")
        self.assertEqual(data["cols"], 2)
        self.assertEqual(data["rows"], 2)
        self.assertEqual(data["tile_count"], 4)
        builder.assert_called_once()

    def test_render_cards_collage(self):
        fake_grid = SimpleNamespace(
            png=b"\x89PNG\r\n\x1a\ncards",
            width=1400,
            height=900,
            digest="grid123",
            caption="GRID",
            count=6,
        )
        with patch("routers.collages.build_streamer_grid", return_value=fake_grid):
            res = self.client.post(
                "/api/v1/collages/render",
                headers=self.headers,
                json={"mode": "cards", "period": "all", "metric": "coins"},
            )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["tile_count"], 6)

    def test_render_sql_collage(self):
        fake_collage = SimpleNamespace(
            png=b"\x89PNG\r\n\x1a\nsql",
            width=1600,
            height=400,
            digest="sql123",
            caption="SQL",
            cols=2,
            rows=1,
            tiles=[1, 2],
        )
        with patch("routers.collages.build_chart_collage", return_value=fake_collage):
            res = self.client.post(
                "/api/collages/render",
                headers=self.headers,
                json={
                    "mode": "sql",
                    "sql": "SELECT verlauf, stundenlohn FROM ALL WHERE 7d AND eur GRID 2x1",
                },
            )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["cols"], 2)

    def test_invalid_views_returns_400(self):
        res = self.client.post(
            "/api/collages/render",
            headers=self.headers,
            json={"mode": "charts", "views": []},
        )
        self.assertEqual(res.status_code, 400)


if __name__ == "__main__":
    unittest.main()
