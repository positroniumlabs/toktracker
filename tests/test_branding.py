"""Guards für das TT-INTELLIGENCE-Branding.

Sichert ab, dass die sichtbare Marke zentral definiert ist, die Mini-App
das Industrial-Design lädt und technische Bezeichner (Cookies, Storage-Keys)
aus Kompatibilitätsgründen unverändert bleiben.
"""

import os
import unittest

from shared import bot_format as bf
from shared.branding import (
    BRAND_LEGACY,
    BRAND_NAME,
    BRAND_SHORT,
    BRAND_TAGLINE,
    LEGACY_SESSION_COOKIE,
    LEGACY_STORAGE_PREFIX,
)

ROOT = os.environ.get("TOKTRACKER_PROJECT_ROOT") or os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..")
)


def _read(*parts: str) -> str:
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as handle:
        return handle.read()


class TestBrandingConstants(unittest.TestCase):
    def test_brand_is_uppercase(self):
        self.assertEqual(BRAND_NAME, "TT-INTELLIGENCE")
        self.assertEqual(BRAND_SHORT, "TT-I")
        self.assertEqual(BRAND_TAGLINE, "LIVE EARNINGS INTELLIGENCE")
        self.assertEqual(BRAND_LEGACY, "toktracker")

    def test_technical_identifiers_are_unchanged(self):
        self.assertEqual(LEGACY_SESSION_COOKIE, "toktracker_session")
        self.assertEqual(LEGACY_STORAGE_PREFIX, "toktracker_")


class TestMiniAppBranding(unittest.TestCase):
    def test_miniapp_uses_shared_tokens(self):
        base = _read("templates", "base.html")
        self.assertIn("static/brand.css", base)
        template = _read("templates", "miniapp.html")
        self.assertIn('{% extends "base.html" %}', template)
        self.assertIn("brand_wordmark", template)
        self.assertIn("brand_tagline", template)
        self.assertNotIn("toktracker Mini-App", template)

    def test_miniapp_keeps_legacy_storage_key(self):
        script = _read("static", "miniapp.js")
        self.assertIn('"toktracker_admin_token"', script)

    def test_miniapp_is_dark_only(self):
        styles = _read("static", "miniapp.css")
        self.assertNotIn('[data-theme="light"]', styles)


class TestGlobalDesignSystem(unittest.TestCase):
    def test_base_loads_brand_css_before_page_styles(self):
        base = _read("templates", "base.html")
        self.assertIn("static/brand.css", base)
        self.assertIn("static/common.js", base)
        self.assertLess(base.index("brand.css"), base.index("common.js"))

    def test_brand_css_defines_light_theme_and_fonts(self):
        styles = _read("static", "brand.css")
        self.assertIn('[data-theme="light"]', styles)
        self.assertIn("@font-face", styles)
        self.assertIn("fonts/inter-latin-var.woff2", styles)
        self.assertIn("fonts/jetbrains-mono-latin-var.woff2", styles)

    def test_visible_legacy_name_is_gone_from_templates(self):
        import re
        offenders = []
        for name in os.listdir(os.path.join(ROOT, "templates")):
            if not name.endswith(".html"):
                continue
            source = _read("templates", name)
            if re.search(r"toktracker(?!_)", source, re.IGNORECASE):
                offenders.append(name)
        self.assertEqual(offenders, [], "Sichtbarer Legacy-Name: " + ", ".join(offenders))

    def test_shared_app_header_is_used_by_internal_pages(self):
        for name in (
            "index.html",
            "public.html",
            "stats.html",
            "access.html",
            "donor_radar.html",
            "chat_intelligence.html",
            "site_analytics.html",
        ):
            with self.subTest(template=name):
                source = _read("templates", name)
                self.assertIn("partials/app_header.html", source)
                self.assertIn("app_header(", source)



class TestBotFormatting(unittest.TestCase):
    def test_header_uses_brand_and_escapes(self):
        out = bf.header(1, "Finanzen")
        self.assertIn("TT-INTELLIGENCE", out)
        self.assertIn("Finanzen", out)
        self.assertNotIn("// TT-INTELLIGENCE", out)

    def test_kv_table_is_monospace_and_escaped(self):
        out = bf.kv_table([("Netto", "€ 1,00"), ("Name", "<script>")])
        self.assertTrue(out.startswith("<pre>"))
        self.assertIn("Netto", out)
        self.assertIn("&lt;script&gt;", out)

    def test_chunking_keeps_messages_below_limit(self):
        text = "\n\n".join(f"Absatz {i} " + ("x" * 500) for i in range(20))
        chunks = bf.chunk_message(text, limit=1000)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(chunk) <= 1000 for chunk in chunks))

    def test_section_registry_is_unique_and_ordered(self):
        sections = [
            bf.SEC_ALERT,
            bf.SEC_PUBLIC,
            bf.SEC_STATS,
            bf.SEC_RADAR,
            bf.SEC_ADMIN,
        ]
        self.assertEqual(len(sections), len(set(sections)))
        self.assertEqual(sections, sorted(sections))

    def test_notice_follows_uniform_anatomy(self):
        out = bf.notice(bf.SEC_ADMIN, bf.AREA_ADMIN, "ok", "Gespeichert", "• Body")
        lines = out.split("\n")
        self.assertIn("<b>TT-INTELLIGENCE</b>", lines[0])
        self.assertIn("✅", lines[1])
        self.assertIn("<b>Gespeichert</b>", lines[1])
        self.assertEqual(lines[2], "• Body")
        self.assertIn("TT-INTELLIGENCE ·", lines[-1])

    def test_notice_escapes_title_and_skips_empty_body(self):
        out = bf.notice(bf.SEC_PUBLIC, bf.AREA_PUBLIC, "error", "<b>x</b>")
        self.assertIn("&lt;b&gt;x&lt;/b&gt;", out)
        self.assertNotIn("•", out.split("\n")[2])

    def test_usage_renders_bullets(self):
        out = bf.usage(bf.SEC_STATS, bf.AREA_STATS, ["<code>/a</code>", "<code>/b</code>"])
        self.assertIn("<b>Verwendung</b>", out)
        self.assertIn("• <code>/a</code>", out)
        self.assertIn("• <code>/b</code>", out)


class TestVersioning(unittest.TestCase):
    def test_version_is_central_and_semver(self):
        from pathlib import Path

        from shared.branding import brand_context
        from shared.version import VERSION, __version__

        expected = (Path(__file__).resolve().parent.parent / "VERSION").read_text(encoding="utf-8").strip()
        self.assertRegex(__version__, r"^\d+\.\d+\.\d+$")
        self.assertEqual(VERSION, __version__)
        self.assertEqual(__version__, expected)
        self.assertEqual(brand_context()["app_version"], __version__)

    def test_footer_shows_version(self):
        for parts in (
            ("templates", "partials", "footer.html"),
            ("templates", "index.html"),
            ("templates", "landing.html"),
        ):
            with self.subTest(template="/".join(parts)):
                self.assertIn("app_version", _read(*parts))


if __name__ == "__main__":
    unittest.main()
