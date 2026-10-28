from __future__ import annotations

"""Close-up barcode verification.

Whole-row photos cannot resolve the label barcodes (measured: 0 decodes across
2MP phone uploads and 12MP originals; ~1.6px per UPC module is below the
physical decode floor). Close-ups can. So the barcode is not part of the main
counting pipeline: it settles individual needs_review observations, where a
deterministic read beats any OCR confidence.
"""

import io


def decode_barcodes(raw: bytes) -> list[dict]:
    """Decode every barcode in an uploaded close-up photo.

    Rotation is handled by the decoder itself (try_rotate), so upside-down or
    sideways labels need no special casing here. Results keep their pixel
    positions so a caller could disambiguate multiple codes in one frame.
    """
    import zxingcpp
    from PIL import Image, ImageOps

    with Image.open(io.BytesIO(raw)) as opened:
        image = ImageOps.exif_transpose(opened).convert("L")
        results = zxingcpp.read_barcodes(image, try_rotate=True, try_downscale=True)
    decoded = []
    for result in results:
        text = (result.text or "").strip()
        if not text:
            continue
        position = result.position
        decoded.append({
            "text": text,
            "format": result.format.name,
            "center_x": (position.top_left.x + position.bottom_right.x) / 2,
            "center_y": (position.top_left.y + position.bottom_right.y) / 2,
        })
    return decoded
