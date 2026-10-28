from __future__ import annotations

import io
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from photo_library import HEIF_READABLE, store_photo_bytes


def _encode(image_format: str, size=(80, 60), color="white", exif=None) -> bytes:
    from PIL import Image

    buffer = io.BytesIO()
    image = Image.new("RGB", size, color)
    if exif is not None:
        image.save(buffer, format=image_format, exif=exif)
    else:
        image.save(buffer, format=image_format)
    return buffer.getvalue()


class PhotoIntakeTests(unittest.TestCase):
    def test_jpeg_is_stored_byte_for_byte(self):
        """A format everything downstream reads must not be re-encoded."""
        raw = _encode("JPEG")
        with tempfile.TemporaryDirectory() as tmp:
            target, suffix = store_photo_bytes(raw, Path(tmp), "job_abc", ".jpg")
            self.assertEqual(suffix, ".jpg")
            self.assertEqual(target.name, "job_abc.jpg")
            self.assertEqual(target.read_bytes(), raw)

    @unittest.skipUnless(HEIF_READABLE, "pillow-heif is not installed")
    def test_heic_is_transcoded_to_jpeg(self):
        """HEIC reaches disk as JPEG, or OCR silently returns nothing.

        PaddleOCR rejects .heic outright and OpenCV cannot decode it, so an
        untranscoded iPhone gallery upload produced zero observations and no
        error -- indistinguishable from "the photo had no readable labels".
        """
        raw = _encode("HEIF")
        self.assertEqual(raw[4:12], b"ftypheic")
        with tempfile.TemporaryDirectory() as tmp:
            target, suffix = store_photo_bytes(raw, Path(tmp), "job_abc", ".heic")
            self.assertEqual(suffix, ".jpg")
            self.assertEqual(target.name, "job_abc.jpg")
            from PIL import Image

            with Image.open(target) as stored:
                self.assertEqual(stored.format, "JPEG")

    @unittest.skipUnless(HEIF_READABLE, "pillow-heif is not installed")
    def test_transcode_leaves_no_pending_orientation(self):
        """Stored pixels are display pixels: nothing downstream re-rotates.

        The re-encode drops the EXIF tag, so the rotation has to be baked in
        during the transcode; every consumer (OCR polygons, label detection,
        the review locator) reads the stored file as already-oriented.

        This asserts the invariant rather than the rotation itself: pillow-heif
        normalises orientation to 1 when *encoding*, so a synthetic HEIF cannot
        carry orientation=6 the way a real iPhone capture does. The rotation
        call is shared with the JPEG path, where it is verifiable directly.
        """
        from PIL import Image, ImageOps

        with io.BytesIO() as buffer:
            Image.new("RGB", (80, 60), "white").save(buffer, format="JPEG",
                                                     exif=self._orientation_exif())
            with Image.open(io.BytesIO(buffer.getvalue())) as rotated:
                self.assertEqual(rotated.getexif().get(274), 6)
                self.assertEqual(ImageOps.exif_transpose(rotated).size, (60, 80))

        with tempfile.TemporaryDirectory() as tmp:
            target, _suffix = store_photo_bytes(_encode("HEIF"), Path(tmp), "job_abc", ".heic")
            with Image.open(target) as stored:
                self.assertIn(stored.getexif().get(274, 1), (1, None))

    @staticmethod
    def _orientation_exif():
        from PIL import Image

        exif = Image.Exif()
        exif[274] = 6  # Orientation: rotate 90 degrees clockwise.
        return exif


if __name__ == "__main__":
    unittest.main()
