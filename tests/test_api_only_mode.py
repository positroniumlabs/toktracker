"""
Tests für den API-Only-Modus (API_ONLY=1).

Die Routen-Registrierung hängt vom Flag beim App-Import ab. Deshalb startet der
Integrationstest die App isoliert in einem Subprozess mit ``API_ONLY=1``; so
bleibt die normale Testsuite (Flag aus) unberührt.
"""

try:  # Testumgebung (isolierte DB/Secrets) vor App-Imports setzen
    from . import _bootstrap  # noqa: F401
except ImportError:  # pragma: no cover
    import _bootstrap  # noqa: F401

import json
import os
import subprocess
import sys
import unittest

UI_PATHS = (
    "/",
    "/public",
    "/panel",
    "/miniapp",
    "/webapp",
    "/app",
    "/login",
    "/admin",
    "/access",
    "/site-analytics",
    "/stats",
    "/donor-radar",
    "/chat-intelligence",
    "/static/brand.css",
    "/pictures/bot_avatar.jpg",
)

_SUBPROCESS_CODE = r"""
import json

from fastapi.testclient import TestClient

from app import app

client = TestClient(app)
result = {
    "ui": {path: client.get(path).status_code for path in UI_PATHS},
    "health": client.get("/api/health").status_code,
    "robots": client.get("/robots.txt").text,
    "api_without_key": client.get("/api/settings").status_code,
}
print(json.dumps(result))
"""


class TestApiOnlyMode(unittest.TestCase):
    def test_ui_and_static_routes_are_not_registered(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        code = _SUBPROCESS_CODE.replace(
            "from app import app",
            "from app import app\nUI_PATHS = " + repr(UI_PATHS),
        )

        env = dict(os.environ, API_ONLY="1")
        proc = subprocess.run(
            [sys.executable, "-c", code],
            cwd=root,
            env=env,
            capture_output=True,
            text=True,
            timeout=180,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

        payload = json.loads(proc.stdout.strip().splitlines()[-1])
        for path, status in payload["ui"].items():
            self.assertEqual(status, 404, f"{path} -> {status}")

        # API bleibt erreichbar und geschützt.
        self.assertEqual(payload["health"], 200)
        self.assertEqual(payload["api_without_key"], 401)

        # Ohne Weboberfläche bleibt robots.txt gesperrt.
        self.assertIn("Disallow: /", payload["robots"])
        self.assertNotIn("Allow: /", payload["robots"])


if __name__ == "__main__":
    unittest.main()
