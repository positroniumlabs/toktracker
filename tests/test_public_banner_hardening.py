"""S-09-Härtung: ``public_banner.btn_url`` nur als absolutes https:-Ziel.

Der Banner-Button auf ``/public`` wird serverseitig gerendert und zur Laufzeit
from ``static/public.js`` aktualisiert (Runtime-Prüfung:
``sanitizePublicBannerUrl``; serverseitige Allowlist in ``app.py``). Dieser
Test sichert die **Template-Ebene** ab und rendert ``templates/public.html``
direkt mit Jinja2 – bewusst ohne App-Import, damit er unabhängig vom
app.py-Kontext läuft:

- ``javascript:``, ``data:``, protocol-relative und relative URLs werden nicht
  als Button gerendert.
- Ein https:-Ziel wird mit ``rel="noopener noreferrer"`` gerendert.
- Ohne ``btn_url`` (oder ohne Banner) erscheint kein Button.
"""

try:  # Testumgebung (isolierte DB/Secrets) vor App-Imports setzen
    from . import _bootstrap  # noqa: F401
except ImportError:  # pragma: no cover
    import _bootstrap  # noqa: F401

import os
import re
import unittest
from types import SimpleNamespace

from jinja2 import Environment, FileSystemLoader

from shared.branding import brand_context

ROOT = os.environ.get("TOKTRACKER_PROJECT_ROOT") or os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..")
)
TEMPLATES = os.path.join(ROOT, "templates")


def _render_public(public_banner) -> str:
    """Rendert templates/public.html mit minimalem, realistischem Kontext."""
    env = Environment(loader=FileSystemLoader(TEMPLATES), autoescape=True)
    template = env.get_template("public.html")
    context = {
        **brand_context(),
        "request": SimpleNamespace(state=SimpleNamespace(base_path="")),
        "telegram_bot_username": "",
        "public_banner": public_banner,
    }
    return template.render(context)


def _banner(btn_url) -> dict:
    return {
        "enabled": True,
        "title": "Test-Titel",
        "text": "Test-Text",
        "style": "highlight",
        "btn_text": "Test-Button",
        "btn_url": btn_url,
    }


class TestPublicBannerTemplateHardening(unittest.TestCase):
    def test_non_https_schemes_are_never_rendered(self):
        for evil in (
            "javascript:alert(1)",
            "JaVaScRiPt:alert(1)",
            "data:text/html;base64,PHNjcmlwdD5hbGVydCgxKTwvc2NyaXB0Pg==",
            "//evil.example/x",
            "/relative/path",
            "http://insecure.example/x",
        ):
            with self.subTest(btn_url=evil):
                html = _render_public(_banner(evil))
                self.assertNotIn('id="pubBannerBtn"', html)
                self.assertNotIn("javascript:", html.lower())

    def test_https_url_is_rendered_with_noopener_noreferrer(self):
        html = _render_public(_banner("https://example.com/whitelist"))
        self.assertIn('id="pubBannerBtn"', html)
        self.assertIn('href="https://example.com/whitelist"', html)
        anchor = re.search(r"<a[^>]*id=\"pubBannerBtn\"[^>]*>", html)
        self.assertIsNotNone(anchor)
        self.assertIn('rel="noopener noreferrer"', anchor.group(0))
        self.assertIn('target="_blank"', anchor.group(0))

    def test_missing_or_empty_btn_url_renders_no_button(self):
        for banner in (None, _banner(""), _banner(None)):
            with self.subTest(banner=banner):
                html = _render_public(banner)
                self.assertNotIn('id="pubBannerBtn"', html)

    def test_banner_still_renders_without_button(self):
        # Titel/Text/Banner selbst bleiben bei fehlender URL sichtbar.
        html = _render_public(_banner("javascript:alert(1)"))
        self.assertIn('id="publicAnnouncementBanner"', html)
        self.assertIn("Test-Titel", html)


if __name__ == "__main__":
    unittest.main()
