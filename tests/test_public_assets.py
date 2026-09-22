from __future__ import annotations

import asyncio
import importlib.util
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "docs" / "assets"

_spec = importlib.util.spec_from_file_location(
    "render_public_assets",
    ROOT / "scripts" / "render_public_assets.py",
)
assert _spec is not None and _spec.loader is not None
renderer = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(renderer)


class PublicAssetTests(unittest.TestCase):
    def test_checked_in_assets_match_deterministic_generation(self) -> None:
        expected = renderer.generated_assets()
        expected["status-demo.svg"] = asyncio.run(renderer.dashboard_svg())
        for name, content in expected.items():
            with self.subTest(name=name):
                self.assertEqual(
                    (ASSETS / name).read_text(encoding="utf-8"),
                    content,
                )

    def test_public_assets_are_self_contained_and_synthetic(self) -> None:
        for path in sorted(ASSETS.glob("*.svg")):
            with self.subTest(path=path.name):
                text = path.read_text(encoding="utf-8")
                self.assertNotIn("<script", text.casefold())
                self.assertNotRegex(text, r"(?:href=|url\()[^>]*(?:https?://)")
                self.assertNotRegex(text, r"/(?:home|Users)/[^/\s]+/")
                self.assertNotIn("telegram.token", text.casefold())
                self.assertIn("synthetic", text.casefold())

    def test_wordmark_keeps_face_only_byte_identity(self) -> None:
        text = (ASSETS / "byte-wordmark.svg").read_text(encoding="utf-8")
        self.assertIn("/\\_/\\", text)
        self.assertIn("( o.o )", text)
        self.assertIn("&gt; ^ &lt;", text)
        for body_word in ("arm", "leg", "body"):
            self.assertNotRegex(text.casefold(), rf"\b{body_word}\b")

    def test_byte_face_rows_share_one_center_anchor(self) -> None:
        import xml.etree.ElementTree as ET

        face_rows = {"/\\_/\\", "( o.o )", "( O.O )", "( ^.^ )", "> ^ <"}
        for name in ("byte-wordmark.svg", "dashboard-demo.svg", "telegram-preview.svg"):
            root = ET.fromstring((ASSETS / name).read_text(encoding="utf-8"))
            byte_rows = [
                element
                for element in root.iter("{http://www.w3.org/2000/svg}text")
                if (element.text or "") in face_rows
            ]
            with self.subTest(asset=name):
                self.assertGreaterEqual(len(byte_rows), 3)
                self.assertTrue(all(row.attrib.get("text-anchor") == "middle" for row in byte_rows))

    def test_activity_demo_teaches_the_three_glance_states(self) -> None:
        text = (ASSETS / "dashboard-demo.svg").read_text(encoding="utf-8")
        for phrase in (
            "reading files · RUNNING",
            "waiting for permission",
            "response ready · DONE",
        ):
            self.assertIn(phrase, text)
        self.assertIn("never transcript or private reasoning", text)


if __name__ == "__main__":
    unittest.main()
