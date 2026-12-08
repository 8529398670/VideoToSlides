"""The app's accent and monogram (app/core/brand.py, app/routes/brand.py).
Go's twin is server/brand/brand_test.go."""
from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import unittest
from dataclasses import asdict
from pathlib import Path

from app.core import brand
from app.routes.brand import OWN_ICON, PATHS, Icons
from app.tests.route_support import RoutesTestCase

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"


class BrandTest(unittest.TestCase):
    def test_initials(self) -> None:
        cases = {
            "TodoBoard": "TB",
            "Todo board": "TB",
            "inventory": "I",
            "my-cool app thing": "MC",
            "Émile zola": "EZ",
            "2048 game": "2G",
            "!!": "A",
            "": "A",
        }
        for name, want in cases.items():
            self.assertEqual(brand.initials_of(name), want, name)

    def test_the_same_name_gets_the_same_accent(self) -> None:
        self.assertEqual(brand.palette_accent("TodoBoard"), brand.palette_accent(" todoboard "))
        self.assertIn(brand.palette_accent("TodoBoard"), brand.PALETTES[brand.LOOK_STYLE1])
        # FNV-32a, as in Go, so an app gets the same color in either language,
        # at the same place in each look's palette.
        self.assertEqual(brand.from_settings("Petal Sample ZX").accent, "#97a7f5")
        self.assertEqual(brand.from_settings("Petal Sample ZX", look="style2").accent, "#7c3aed")
        self.assertEqual(brand.from_settings("x", look="other").look, "style1")

    def test_settings_win(self) -> None:
        made = brand.from_settings("TodoBoard", "#7AB8EF", "xy")
        self.assertEqual((made.accent, made.initials), ("#7ab8ef", "XY"))

    def test_validation(self) -> None:
        for value in ("", "#7ab8ef", "#ABCDEF"):
            self.assertTrue(brand.valid_accent(value), value)
        for value in ("7ab8ef", "#7ab8e", "#7ab8eg", "blue"):
            self.assertFalse(brand.valid_accent(value), value)
        for value in ("", "A", "tb", "AB1"):
            self.assertTrue(brand.valid_initials(value), value)
        for value in ("ABCD", "A B", "É", "!"):
            self.assertFalse(brand.valid_initials(value), value)

    def test_ink_reads_on_every_accent(self) -> None:
        for look, palette in brand.PALETTES.items():
            for accent in palette:
                made = brand.from_settings("x", accent, look=look)
                self.assertGreaterEqual(brand.contrast(made.ink, made.accent), 4.5, (look, accent))

    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_every_accent_is_readable(self) -> None:
        """theme.js builds the Mono theme from the accent; check_themes.js
        holds it to every readability check, in light and dark."""
        brands = [
            asdict(brand.from_settings("x", accent, look=look))
            for look, palette in brand.PALETTES.items()
            for accent in palette
        ]
        result = subprocess.run(
            ["node", str(SCRIPTS / "check_themes.js"), json.dumps(brands)],
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_every_file_is_made(self) -> None:
        files = brand.build(brand.from_settings("Petal Check"))
        self.assertEqual(set(files), set(PATHS))
        self.assertTrue(files["/icon-512.png"][0].startswith(b"\x89PNG"))
        self.assertEqual(brand.png_size(files["/icon-192.png"][0]), 192)
        self.assertEqual(brand.png_size(files["/apple-touch-icon.png"][0]), 180)
        self.assertEqual(files["/favicon.ico"][0][:6], b"\x00\x00\x01\x00\x03\x00")
        self.assertIn(b"<svg", files["/icon.svg"][0])
        self.assertEqual(json.loads(files["/site.webmanifest"][0])["theme_color"], brand.palette_accent("Petal Check"))
        self.assertIn(b"const Brand = {", files["/js/brand.js"][0])
        self.assertIn(b'"look":"style1"', files["/js/brand.js"][0])

    def test_the_name_cannot_close_the_script(self) -> None:
        script = brand.from_settings("</script><b>&").script()
        self.assertNotIn(b"</script>", script)
        self.assertNotIn(b"<b>", script)

    def test_own_icon_is_used(self) -> None:
        own = brand.picture(brand.from_settings("Logo", "#000000"), 64)
        with tempfile.TemporaryDirectory() as directory:
            icons = Icons(Path(directory))
            before = icons.current("Logo", "", "")
            Path(directory, OWN_ICON).write_bytes(own)
            after = icons.current("Logo", "", "")
        self.assertNotEqual(before["/icon-512.png"], after["/icon-512.png"])
        self.assertEqual(after["/icon-512.png"][0], own)
        self.assertIn(b"data:image/png;base64,", after["/icon.svg"][0])


class BrandRoutesTest(RoutesTestCase):
    def test_every_path_answers_and_revalidates(self) -> None:
        for path in PATHS:
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200, path)
            self.assertEqual(response.headers["cache-control"], "private, no-cache", path)
            again = self.client.get(path, headers={"if-none-match": response.headers["etag"]})
            self.assertEqual(again.status_code, 304, path)

    def test_a_setting_changes_the_icon(self) -> None:
        before = self.client.get("/js/brand.js").text
        self.set_config(accent="#7ab8ef", initials="QQ", look="style2")
        after = self.client.get("/js/brand.js").text
        self.assertNotEqual(before, after)
        self.assertIn('"accent":"#7ab8ef"', after)
        self.assertIn('"initials":"QQ"', after)
        self.assertIn('"look":"style2"', after)
