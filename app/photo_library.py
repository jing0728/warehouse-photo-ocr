from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import quote
from urllib.request import Request, urlopen


PORTAL_API = "https://xxx.zmley.com/api/portal/packages/"
IMAGE_CDN = "https://d15bbbuhlka59l.cloudfront.net/"
SAFE_KEY = re.compile(r"^SO[0-9A-Z_-]+/[A-Za-z0-9._-]+$")

# Formats nothing downstream can read: PaddleOCR rejects them outright, OpenCV
# cannot decode them for label detection, and no browser but Safari renders the
# stored file as a thumbnail. Transcoded to JPEG on the way in instead.
TRANSCODE_SUFFIXES = {".heic", ".heif"}

try:  # iPhone photos picked from the gallery are HEIC unless Safari converts.
    import pillow_heif

    pillow_heif.register_heif_opener()
    HEIF_READABLE = True
except Exception:  # pragma: no cover - depends on the installed environment
    HEIF_READABLE = False


def store_photo_bytes(raw: bytes, directory: Path, stem: str, suffix: str) -> tuple[Path, str]:
    """Write an uploaded photo, transcoding HEIC/HEIF to JPEG.

    Returns the stored path and the suffix actually used. Without this a HEIC
    upload succeeded, displayed a broken thumbnail and recognized zero labels,
    reporting no error anywhere -- which reads as "OCR found nothing" rather
    than "this file was never decodable".
    """
    if suffix.lower() in TRANSCODE_SUFFIXES:
        if not HEIF_READABLE:
            raise ValueError("heic_unsupported: install pillow-heif, or upload JPEG")
        import io

        from PIL import Image, ImageOps

        target = directory / f"{stem}.jpg"
        with Image.open(io.BytesIO(raw)) as opened:
            # Bake in the orientation now: the EXIF tag does not survive the
            # re-encode, and every downstream consumer assumes display pixels.
            ImageOps.exif_transpose(opened).convert("RGB").save(target, format="JPEG", quality=92)
        return target, ".jpg"
    target = directory / f"{stem}{suffix}"
    target.write_bytes(raw)
    return target, suffix


def fetch_packages(so_number: str) -> list[dict]:
    so = re.sub(r"^SO", "", so_number.strip().upper())
    if not re.fullmatch(r"[0-9A-Z_-]+", so):
        raise ValueError("invalid_so_number")
    request = Request(PORTAL_API + quote(so), headers={"User-Agent": "WarehouseOCR/0.1"})
    with urlopen(request, timeout=20) as response:
        payload = json.load(response)
    if not isinstance(payload, list):
        raise ValueError("invalid_photo_library_response")
    packages = []
    for remote in payload:
        images = []
        for item in remote.get("images", []):
            key = str(item.get("imageKey", ""))
            side = int(item.get("side", 0))
            if side not in (1, 2, 3, 4) or not SAFE_KEY.fullmatch(key):
                continue
            images.append({"id": str(item.get("_id", "")), "side": side, "key": key})
        packages.append({
            "id": str(remote.get("_id", "")),
            "po_number": str(remote.get("poNumber", "")),
            "images": images,
        })
    return packages


def download_image(image_key: str, target: Path) -> None:
    if not SAFE_KEY.fullmatch(image_key):
        raise ValueError("invalid_photo_key")
    request = Request(IMAGE_CDN + quote(image_key, safe="/"), headers={"User-Agent": "WarehouseOCR/0.1"})
    with urlopen(request, timeout=30) as response:
        data = response.read(30 * 1024 * 1024 + 1)
    if not data or len(data) > 30 * 1024 * 1024:
        raise ValueError("invalid_photo_size")
    target.write_bytes(data)
