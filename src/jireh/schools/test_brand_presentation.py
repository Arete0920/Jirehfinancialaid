"""Presentation-only contract for the Jireh visual system v2.0."""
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

    def test_brand_tokens_match_light_palette_and_local_font_stack(self):
        source = (TEMPLATES / "brand_tokens.html").read_text(encoding="utf-8") if (TEMPLATES / "brand_tokens.html").exists() else ""
        for token, color in {
            "primary": "#0B3D91", "accent": "#D9ECFB", "background": "#F6F8FB",
            "text": "#25384A", "surface": "#FFFFFF", "border": "#D9E2EC",
        }.items():
            self.assertRegex(source, rf"--jireh-{token}:\s*{color}\s*;")
        self.assertIn('system-ui, -apple-system, "Segoe UI", sans-serif', source)
        self.assertIn("header { background: var(--jireh-surface)", source)
        self.assertIn("min-height: 44px", source)
        self.assertNotRegex(source, r"#123B32|#C49B52|#F7F4ED")
        self.assertNotRegex(source, r"@import|url\(")

    def test_text_and_control_contrast(self):
        source = (TEMPLATES / "brand_tokens.html").read_text(encoding="utf-8")
        colors = dict(re.findall(r"--jireh-([a-z-]+):\s*(#[0-9A-F]{6});", source))

        def luminance(color):
            channels = [int(color[i:i + 2], 16) / 255 for i in (1, 3, 5)]
            linear = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4
                      for c in channels]
            return sum(c * weight for c, weight in zip(linear, (0.2126, 0.7152, 0.0722)))

        for foreground, background, minimum in (
            ("text", "surface", 4.5), ("text", "background", 4.5),
            ("muted", "surface", 4.5), ("muted", "background", 4.5),
            ("primary", "surface", 4.5), ("primary", "accent", 4.5),
            ("success", "background", 4.5), ("warning", "background", 4.5),
            ("error", "surface", 4.5), ("control-border", "surface", 3),
            ("focus", "surface", 3), ("focus", "background", 3),
        ):
            with self.subTest(foreground=foreground, background=background):
                high, low = sorted((luminance(colors[foreground]), luminance(colors[background])), reverse=True)
                self.assertGreaterEqual((high + 0.05) / (low + 0.05), minimum)

    def test_logo_matches_light_master_without_external_requests(self):
        path = TEMPLATES / "brand_logo.html"
        self.assertTrue(path.is_file(), "Approved Jireh v2 artwork missing")
        data = path.read_bytes()
        self.assertEqual(hashlib.sha256(data).hexdigest(), "5b8550a298bdefc177683e71d6e6c7ff0f862488155ccdbfa504d6f41c64784e")
        svg = ElementTree.fromstring(data)
        self.assertEqual(svg.attrib["role"], "img")
        self.assertEqual(svg.find("{http://www.w3.org/2000/svg}title").text, "Jireh Financial Aid")
        for element in svg.iter():
            self.assertIn(element.tag.split("}")[-1], {"svg", "title", "desc", "g", "path"})
            self.assertFalse(any(key.lower().startswith("on") or "href" in key.lower() for key in element.attrib))

    def test_presenter_uses_tagline_and_preserves_fictional_disclosure(self):
        source = (TEMPLATES / "demo_page.html").read_text(encoding="utf-8")
        self.assertIn("Faith · Family · Opportunity", source)
        self.assertIn("LOCAL SYNTHETIC DEMO · NOT LIVE", source)
