"""Presentation-only contract for the approved Jireh Brand Canon v1.0."""
import hashlib
from pathlib import Path
import re
from unittest import TestCase
from xml.etree import ElementTree


TEMPLATES = Path(__file__).parent / "templates" / "jireh"
PAGES = (
    "customer_portal_auth.html", "customer_workspace.html", "demo_director_planning.html",
    "demo_director_summary.html", "demo_page.html", "demo_platform_operations.html",
    "operator_portal.html",
)


class BrandPresentationTests(TestCase):
    def test_each_surface_uses_shared_brand_under_existing_style_nonce(self):
        for name in PAGES:
            with self.subTest(name=name):
                source = (TEMPLATES / name).read_text(encoding="utf-8")
                style = re.search(r'<style nonce="\{\{ csp_nonce \}\}">([\s\S]*?)</style>', source)
                self.assertIsNotNone(style)
                self.assertIn('{% include "jireh/brand_tokens.html" %}', style.group(1))
                self.assertIn('{% include "jireh/brand_logo.html" %}', source)
                self.assertNotRegex(source, r'JIREH(?:<span>\.</span>|\.)')

    def test_brand_tokens_match_approved_palette_and_local_font_stacks(self):
        source = (TEMPLATES / "brand_tokens.html").read_text(encoding="utf-8") if (TEMPLATES / "brand_tokens.html").exists() else ""
        for token, color in {
            "evergreen": "#123B32", "gold": "#C49B52", "ivory": "#F7F4ED",
            "ink": "#192B29", "sage": "#DDE9E2", "white": "#FFFFFF",
        }.items():
            self.assertRegex(source, rf"--jireh-{token}:\s*{color}\s*;")
        self.assertIn('"EB Garamond", Georgia, serif', source)
        self.assertIn('Lato, system-ui', source)
        self.assertNotRegex(source, r"@import|url\(")

    def test_logo_matches_approved_reversed_master_without_external_requests(self):
        path = TEMPLATES / "brand_logo.html"
        self.assertTrue(path.is_file(), "Approved Open Gateway artwork missing")
        data = path.read_bytes()
        self.assertEqual(hashlib.sha256(data).hexdigest(), "4d0b4a564aaab19dd892a278caba7f981be4232671489679f20a6fee44e0d83d")
        svg = ElementTree.fromstring(data)
        self.assertEqual(svg.attrib["role"], "img")
        self.assertEqual(svg.find("{http://www.w3.org/2000/svg}title").text, "Jireh Financial Aid")
        for element in svg.iter():
            self.assertIn(element.tag.split("}")[-1], {"svg", "title", "desc", "g", "path"})
            self.assertFalse(any(key.lower().startswith("on") or "href" in key.lower() for key in element.attrib))

    def test_presenter_uses_tagline_and_preserves_fictional_disclosure(self):
        source = (TEMPLATES / "demo_page.html").read_text(encoding="utf-8")
        self.assertIn("Faithful stewardship. Greater opportunity.", source)
        self.assertIn("LOCAL SYNTHETIC DEMO · NOT LIVE", source)
