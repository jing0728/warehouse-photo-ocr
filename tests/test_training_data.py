from __future__ import annotations

import unittest

from app.training_data import intersection_over_smaller, merge_candidates, polygon_box, yolo_line


class TrainingDataTests(unittest.TestCase):
    def test_polygon_box(self):
        self.assertEqual(
            polygon_box([[10, 20], [30, 20], [30, 50], [10, 50]]),
            {"x": 10.0, "y": 20.0, "width": 20.0, "height": 30.0},
        )

    def test_merge_keeps_unread_visual_proposal(self):
        detected = [{"x": 10, "y": 10, "width": 50, "height": 30}, {"x": 100, "y": 100, "width": 30, "height": 20}]
        observations = [{
            "polygon": [[12, 12], [58, 12], [58, 38], [12, 38]],
            "label_type": "product_label", "raw_text": "XXX12345", "normalized_sku": "12345", "confidence": .9,
        }]
        merged = merge_candidates(detected, observations)
        self.assertEqual(len(merged), 2)
        self.assertEqual(merged[0]["suggested_class"], "product_label")
        self.assertEqual(merged[1]["suggested_class"], "unknown")

    def test_yolo_line(self):
        self.assertEqual(yolo_line(0, {"x": 10, "y": 20, "width": 20, "height": 20}, 100, 100), "0 0.200000 0.300000 0.200000 0.200000")

    def test_overlap_uses_smaller_box(self):
        outer = {"x": 0, "y": 0, "width": 100, "height": 100}
        inner = {"x": 20, "y": 20, "width": 20, "height": 20}
        self.assertEqual(intersection_over_smaller(outer, inner), 1.0)


if __name__ == "__main__":
    unittest.main()
