import struct
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from SinSessionBot.qr_image import save_qr_png


class QRImageTests(unittest.TestCase):
    def test_png_is_generated_without_pillow(self):
        with TemporaryDirectory() as directory:
            path = save_qr_png("tg://login?token=test", Path(directory) / "qr.png")
            blob = path.read_bytes()
            self.assertTrue(blob.startswith(b"\x89PNG\r\n\x1a\n"))
            width, height = struct.unpack(">II", blob[16:24])
            self.assertEqual(width, height)
            self.assertGreater(width, 100)


if __name__ == "__main__":
    unittest.main()
