"""
Mini-App-/Telegram-Login-Entfernung – Template-/Asset-Seite.

Die Telegram Mini-App sowie der Telegram-OAuth-/OTP-Web-Login wurden
vollständig entfernt (User-Entscheidung); der lokale Passwort-Login und das
normale Dashboard bleiben. Diese Tests sichern genau diese Seite ab:

- ``templates/miniapp.html``, ``static/miniapp.js`` und ``static/miniapp.css``
  existieren nicht mehr.
- Die zugehörigen Templates (login/public/landing/partials) enthalten keine
  Mini-App-Referenzen mehr.
- ``/public`` rendert ohne Mini-App-Links, ``/login`` ohne Telegram-Widget
  (``telegram-widget.js``, ``data-telegram-login``, ``onTelegramAuth``) und
  behält das lokale Passwort-Formular.

Die zugehörigen Routen (``/miniapp``, ``/app``, ``/webapp``, ``/api/miniapp/*``)
liegen in ``app.py`` und werden dort entfernt; deren Verhalten ist nicht mehr
Gegenstand dieser Datei.
"""

try:  # Testumgebung (isolierte DB/Secrets) vor App-Imports setzen
    from . import _bootstrap  # noqa: F401
except ImportError:  # pragma: no cover
    import _bootstrap  # noqa: F401

import os
import re
import unittest

import httpx

from app import app

ROOT = os.environ.get("TOKTRACKER_PROJECT_ROOT") or os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..")
)

MINIAPP_ASSETS = (
    ("templates", "miniapp.html"),
    ("static", "miniapp.js"),
    ("static", "miniapp.css"),
)

# Templates dieser Änderung (Ownership); site_analytics.html wird separat
# bereinigt und ist hier bewusst nicht Teil der Prüfung.
OWNED_TEMPLATES = ("login.html", "public.html", "landing.html")


def _read(*parts: str) -> str:
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as handle:
        return handle.read()


class TestMiniAppAssetsRemoved(unittest.TestCase):
    def test_miniapp_files_are_deleted(self):
        for parts in MINIAPP_ASSETS:
            with self.subTest(asset="/".join(parts)):
                self.assertFalse(
                    os.path.exists(os.path.join(ROOT, *parts)),
                    f"{ '/'.join(parts) } existiert noch",
                )

    def test_owned_templates_have_no_miniapp_references(self):
        targets = [("templates", name) for name in OWNED_TEMPLATES]
        partials_dir = os.path.join(ROOT, "templates", "partials")
        targets += [
            ("templates", "partials", name)
            for name in sorted(os.listdir(partials_dir))
            if name.endswith(".html")
        ]
        offenders = []
        for parts in targets:
            source = _read(*parts)
            if re.search(r"miniapp|mini-app", source, re.IGNORECASE):
                offenders.append("/".join(parts))
        self.assertEqual(offenders, [], "Mini-App-Referenzen: " + ", ".join(offenders))


class TestRenderedPagesWithoutMiniAppAndTelegramLogin(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.transport = httpx.ASGITransport(app=app)
        self.client = httpx.AsyncClient(transport=self.transport, base_url="http://testserver")

    async def asyncTearDown(self):
        await self.client.aclose()

    async def test_public_page_renders_without_miniapp_links(self):
        res = await self.client.get("/public")
        self.assertEqual(res.status_code, 200)
        self.assertNotIn('href="miniapp"', res.text)
        self.assertNotIn("Mini-App", res.text)
        self.assertNotIn("miniapp.js", res.text)
        self.assertNotIn("miniapp.css", res.text)

    async def test_login_page_has_no_telegram_widget(self):
        res = await self.client.get("/login")
        self.assertEqual(res.status_code, 200)
        for forbidden in (
            "telegram-widget.js",
            "data-telegram-login",
            "onTelegramAuth",
            "data-onauth",
            "telegramWidgetWrap",
        ):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, res.text)

    async def test_login_page_keeps_local_password_login(self):
        res = await self.client.get("/login")
        self.assertEqual(res.status_code, 200)
        self.assertIn('id="formLocalLogin"', res.text)
        self.assertIn('id="inputLoginUsername"', res.text)
        self.assertIn('id="inputLoginPassword"', res.text)
        self.assertIn('withNext("api/auth/password"', res.text)


if __name__ == "__main__":
    unittest.main()
