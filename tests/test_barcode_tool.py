from __future__ import annotations

import io
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from barcode_tool import decode_barcodes


def _upc_png(value: str, rotate: int = 0) -> bytes:
    import zxingcpp
    from PIL import Image

    image = zxingcpp.write_barcode(zxingcpp.BarcodeFormat.UPCA, value, width=400, height=160)
    pil = Image.fromarray(image).convert("RGB")
    if rotate:
        pil = pil.rotate(rotate, expand=True, fillcolor="white")
    buffer = io.BytesIO()
    pil.save(buffer, format="PNG")
    return buffer.getvalue()


class BarcodeToolTests(unittest.TestCase):
    def test_decoded_upc_resolves_through_the_store(self):
        """The decoder may report UPC-A as EAN-13 (a leading zero); the whole
        verification chain has to absorb that, so the invariant tested is
        decode -> Store.resolve_upc -> item, not the literal string."""
        import tempfile

        from core import Store

        decoded = decode_barcodes(_upc_png("013964160611"))
        self.assertEqual(len(decoded), 1)
        self.assertIn(decoded[0]["text"], {"013964160611", "0013964160611"})
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "test.sqlite3")
            store.upsert_upcs({"013964160611": "1332367L"}, source="test")
            hit = store.resolve_upc(decoded[0]["text"])
            self.assertEqual(hit["sku"], "1332367L")

    def test_decodes_rotated_labels(self):
        """Boxes arrive upside-down or on their side; the decoder must not care."""
        for angle in (90, 180, 270):
            decoded = decode_barcodes(_upc_png("013964160611", rotate=angle))
            self.assertEqual(len(decoded), 1, f"rot{angle}")
            self.assertIn(decoded[0]["text"], {"013964160611", "0013964160611"}, f"rot{angle}")

    def test_no_barcode_returns_empty(self):
        from PIL import Image

        buffer = io.BytesIO()
        Image.new("RGB", (400, 200), "white").save(buffer, format="PNG")
        self.assertEqual(decode_barcodes(buffer.getvalue()), [])


if __name__ == "__main__":
    unittest.main()
