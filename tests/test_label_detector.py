from __future__ import annotations

import tempfile
import unittest
from pathlib import Path


class LabelDetectorTests(unittest.TestCase):
    def test_reads_unicode_path_and_finds_small_white_label(self):
        try:
            import cv2
            import numpy as np
        except ImportError:
            self.skipTest("OpenCV is not installed")

        from app.label_detector import detect_white_label_boxes

        with tempfile.TemporaryDirectory() as folder:
            target_dir = Path(folder) / "照片"
            target_dir.mkdir()
            target = target_dir / "托盘.jpg"
            image = np.zeros((1000, 800, 3), dtype=np.uint8)
            image[650:710, 330:430] = 245
            ok, encoded = cv2.imencode(".jpg", image)
            self.assertTrue(ok)
            encoded.tofile(str(target))

            boxes = detect_white_label_boxes(target)

        self.assertTrue(boxes)
        self.assertTrue(any(box["x"] <= 380 <= box["x"] + box["width"] for box in boxes))

    def test_foreground_box_ranks_before_distant_box(self):
        try:
            import cv2
            import numpy as np
        except ImportError:
            self.skipTest("OpenCV is not installed")

        from app.label_detector import detect_white_label_boxes

        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "ranking.jpg"
            image = np.zeros((1000, 800, 3), dtype=np.uint8)
            image[80:130, 40:120] = 245
            image[650:710, 330:430] = 245
            ok, encoded = cv2.imencode(".jpg", image)
            self.assertTrue(ok)
            encoded.tofile(str(target))

            boxes = detect_white_label_boxes(target)

        self.assertGreaterEqual(len(boxes), 2)
        self.assertGreater(boxes[0]["y"], boxes[1]["y"])


if __name__ == "__main__":
    unittest.main()
