import tempfile
import unittest
from pathlib import Path

from PIL import Image

from deviantart_downloader import _make_deviantart_logo_mask, detect_watermark


class WatermarkDetectorTests(unittest.TestCase):
    def test_plain_image_stays_low(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            image_path = Path(temp_dir) / "plain.jpg"
            Image.new("RGB", (800, 1000), (120, 120, 120)).save(image_path)

            result = detect_watermark(image_path, use_ocr=False)

        self.assertFalse(result["watermarked"])
        self.assertEqual(result["confidence"], "low")

    def test_bottom_right_logo_mark_is_suspect(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            image_path = Path(temp_dir) / "corner-logo.jpg"
            image = Image.new("RGB", (800, 1000), (80, 80, 80))
            mark = Image.new("RGB", (80, 84), (80, 80, 80))
            mask = _make_deviantart_logo_mask(mark.size)
            mark.paste((240, 240, 240), mask=mask)
            image.paste(mark, (800 - 28 - mark.width, 1000 - 28 - mark.height))
            image.save(image_path)

            result = detect_watermark(image_path, use_ocr=False)

        self.assertFalse(result["watermarked"])
        self.assertEqual(result["confidence"], "suspect")
        self.assertGreaterEqual(result["corner_logo_score"], 0.05)


if __name__ == "__main__":
    unittest.main()
