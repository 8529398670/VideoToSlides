"""Slide-area detection (app/pipeline/crop.py) on synthetic recordings.

Run from the project root:  .venv/bin/python -m unittest discover -s app/tests -t .

Each "recording" is a set of captures with the slide in one fixed rectangle
on a static backdrop (with a logo that never changes), and a webcam pane
whose picture changes in every capture -- beside the slide, or on top of it.
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from app.pipeline import crop, runner

W, H = 1280, 720
SLIDE = (60, 80, 980, 598)       # x0, y0, x1, y1 of the slide on the backdrop
CAM_BESIDE = (1000, 400, 1260, 640)
CAM_ON = (800, 440, 1040, 640)   # over the slide's bottom-right corner
FONT = ImageFont.load_default(size=30)
TITLE_FONT = ImageFont.load_default(size=42)
TITLES = ["Introduction", "Market supply", "Market demand", "Equilibrium", "Price controls", "Summary"]


def capture(n: int, slide: tuple[int, int, int, int], cam: tuple[int, int, int, int] | None,
            header: bool = False) -> Image.Image:
    image = Image.new("RGB", (W, H), (38, 52, 84))
    draw = ImageDraw.Draw(image)
    draw.text((1010, 40), "UNIVERSITY", fill=(220, 220, 220), font=FONT)
    x0, y0, x1, y1 = slide
    draw.rectangle((x0, y0, x1 - 1, y1 - 1), fill=(255, 255, 255))
    if header:
        # A template's header bar: the same on every slide.
        draw.rectangle((x0, y0, x1 - 1, y0 + 30), fill=(200, 60, 40))
    left, top = x0 + 50, y0 + 40
    draw.text((left, top), TITLES[n % len(TITLES)], fill=(30, 40, 150), font=TITLE_FONT)
    for i in range(1 + n % 4):
        draw.text((left + 30, top + 100 + i * 60), f"- point {n}.{i} about the topic", fill=(20, 20, 20), font=FONT)
    if cam is not None:
        cw, ch = cam[2] - cam[0], cam[3] - cam[1]
        noise = np.random.default_rng(n).integers(0, 255, (ch // 10, cw // 10, 3), dtype=np.uint8)
        image.paste(Image.fromarray(noise).resize((cw, ch), Image.NEAREST), cam[:2])
    return image


def motion_for(cam: tuple[int, int, int, int] | None) -> np.ndarray:
    """What the scan would report: the webcam pane moves in every sample."""
    motion = np.zeros((90, 160), dtype=np.float32)
    if cam is not None:
        motion[cam[1] * 90 // H: cam[3] * 90 // H + 1, cam[0] * 160 // W: cam[2] * 160 // W + 1] = 0.9
    return motion


class SlideBoxTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.root = Path(self.dir.name)

    def tearDown(self) -> None:
        self.dir.cleanup()

    def detect(self, images: list[Image.Image], motion: np.ndarray | None) -> crop.CropResult:
        paths = []
        for i, image in enumerate(images):
            path = self.root / f"c{i:03d}.jpg"
            image.save(path, "JPEG", quality=88)
            paths.append(path)
        return crop.find_slide_box(paths, motion)

    def pixels(self, result: crop.CropResult) -> tuple[int, int, int, int]:
        self.assertIsNotNone(result.box, result.reason)
        return crop.pixel_box(result.box, W, H)

    def assertNear(self, found: tuple[int, ...], expected: tuple[int, ...], tolerance: int = 6) -> None:
        for got, want in zip(found, expected):
            self.assertLessEqual(abs(got - want), tolerance, f"{found} vs {expected}")

    def test_webcam_beside_the_slide(self) -> None:
        result = self.detect([capture(n, SLIDE, CAM_BESIDE) for n in range(6)], motion_for(CAM_BESIDE))
        self.assertNear(self.pixels(result), SLIDE)

    def test_without_a_webcam(self) -> None:
        result = self.detect([capture(n, SLIDE, None) for n in range(6)], motion_for(None))
        self.assertNear(self.pixels(result), SLIDE)

    def test_webcam_on_the_slide_is_cut_away(self) -> None:
        result = self.detect([capture(n, SLIDE, CAM_ON) for n in range(6)], motion_for(CAM_ON))
        x0, y0, x1, y1 = self.pixels(result)
        self.assertTrue(x1 <= CAM_ON[0] or y1 <= CAM_ON[1], (x0, y0, x1, y1))
        # The rest of the slide is kept.
        self.assertNear((x0, y0), SLIDE[:2])

    def test_static_header_bar_is_kept(self) -> None:
        result = self.detect([capture(n, SLIDE, CAM_BESIDE, header=True) for n in range(6)], motion_for(CAM_BESIDE))
        self.assertNear(self.pixels(result), SLIDE)

    def test_full_frame_slides_are_not_cropped(self) -> None:
        result = self.detect([capture(n, (0, 0, W, H), None) for n in range(6)], None)
        self.assertIsNone(result.box)

    def test_one_capture_is_not_enough(self) -> None:
        self.assertIsNone(self.detect([capture(0, SLIDE, CAM_BESIDE)], motion_for(CAM_BESIDE)).box)

    def test_crop_image_writes_the_box(self) -> None:
        source = self.root / "full.jpg"
        capture(1, SLIDE, CAM_BESIDE).save(source, "JPEG", quality=95)
        box = (SLIDE[0] / W, SLIDE[1] / H, SLIDE[2] / W, SLIDE[3] / H)
        size = crop.crop_image(source, self.root / "cropped.jpg", box)
        self.assertEqual(size, (SLIDE[2] - SLIDE[0], SLIDE[3] - SLIDE[1]))


class RecropTests(unittest.TestCase):
    """runner.recrop: the first crop moves the captures to slides_full/ and
    writes cropped copies to slides/; removing it moves them back."""

    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        self.out = Path(self.dir.name)
        slides = self.out / runner.SLIDES_DIR
        slides.mkdir()
        self.names = [runner.slide_name(n) for n in (1, 2)]
        for n, name in enumerate(self.names):
            capture(n, SLIDE, CAM_BESIDE).save(slides / name, "JPEG", quality=95)

    def tearDown(self) -> None:
        self.dir.cleanup()

    def size(self, folder: str, name: str) -> tuple[int, int]:
        with Image.open(self.out / folder / name) as image:
            return image.size

    def test_crop_recrop_and_undo(self) -> None:
        box = (SLIDE[0] / W, SLIDE[1] / H, SLIDE[2] / W, SLIDE[3] / H)
        cropped = (SLIDE[2] - SLIDE[0], SLIDE[3] - SLIDE[1])
        self.assertEqual(runner.recrop(self.out, self.names, box), cropped)
        for name in self.names:
            self.assertEqual(self.size(runner.SLIDES_DIR, name), cropped)
            self.assertEqual(self.size(runner.SLIDES_FULL_DIR, name), (W, H))
        self.assertEqual(runner.frames_dir(self.out), self.out / runner.SLIDES_FULL_DIR)

        # A second crop is cut from the originals, not from the first crop.
        self.assertEqual(runner.recrop(self.out, self.names, (0.0, 0.0, 0.5, 0.5)), (W // 2, H // 2))

        self.assertEqual(runner.recrop(self.out, self.names, None), (W, H))
        self.assertFalse((self.out / runner.SLIDES_FULL_DIR).exists())
        self.assertEqual(self.size(runner.SLIDES_DIR, self.names[1]), (W, H))


class ParseBoxTests(unittest.TestCase):
    def test_valid_box_is_clamped(self) -> None:
        self.assertEqual(crop.parse_box([-0.1, 0.1, 0.9, 1.2]), (0.0, 0.1, 0.9, 1.0))

    def test_bad_boxes(self) -> None:
        for raw in (None, [0, 0, 1], [0, 0, "1", 1], [0, 0, True, 1], [0.5, 0.5, 0.52, 0.9], [0, 0, float("nan"), 1]):
            with self.assertRaises(ValueError, msg=repr(raw)):
                crop.parse_box(raw)


if __name__ == "__main__":
    unittest.main()
