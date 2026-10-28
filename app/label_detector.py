from __future__ import annotations

from pathlib import Path


def _read_image(image_path: Path):
    """Read an image without relying on OpenCV's Windows path handling.

    ``cv2.imread`` can fail for otherwise valid paths containing Chinese
    characters.  Reading the bytes first keeps label detection working when
    the project or a user's upload directory has a non-ASCII name.
    """
    import cv2
    import numpy as np

    try:
        encoded = np.fromfile(str(image_path), dtype=np.uint8)
    except (OSError, ValueError):
        return None
    # OpenCV applies the phone's EXIF orientation.  OCR cropping explicitly
    # does the same, so all polygons and label boxes share display coordinates.
    return cv2.imdecode(encoded, cv2.IMREAD_COLOR) if encoded.size else None


def detect_white_label_boxes(image_path: Path, roi: dict | None = None, limit: int = 40) -> list[dict]:
    """Find bright, low-saturation rectangular label candidates inside ROI."""
    import cv2

    image = _read_image(image_path)
    if image is None:
        return []
    height, width = image.shape[:2]
    if roi:
        left = max(0, int(roi["x"] * width)); top = max(0, int(roi["y"] * height))
        right = min(width, int((roi["x"] + roi["width"]) * width))
        bottom = min(height, int((roi["y"] + roi["height"]) * height))
    else:
        left, top, right, bottom = 0, 0, width, height
    crop = image[top:bottom, left:right]
    if crop.size == 0:
        return []
    hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)
    mask = cv2.inRange(hsv, (0, 0, 145), (180, 105, 255))
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (7, 5))
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel, iterations=2)
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    roi_h, roi_w = crop.shape[:2]
    candidates: list[dict] = []
    for contour in contours:
        x, y, w, h = cv2.boundingRect(contour)
        area = w * h
        # Small BARE labels can occupy well below 0.1% of a 12MP phone photo.
        # Keep them for the crop-and-enlarge OCR pass, while the foreground
        # ranking below prevents distant shelf labels from consuming the cap.
        if w < roi_w * .010 or h < roi_h * .006 or area < roi_w * roi_h * .00008 or w > roi_w * .28 or h > roi_h * .20:
            continue
        aspect = w / max(h, 1)
        if not .60 <= aspect <= 2.8:
            continue
        fill = cv2.contourArea(contour) / max(area, 1)
        if fill < .45:
            continue
        absolute_x, absolute_y = x + left, y + top
        center_x = absolute_x + w / 2
        center_y = absolute_y + h / 2
        center_distance = abs(center_x - width / 2) / max(width / 2, 1)
        area_ratio = area / max(roi_w * roi_h, 1)
        # Product pallets normally occupy the centre/lower foreground.  Area
        # and vertical position are stronger evidence than a tiny perfectly
        # white rectangle in a distant storage rack.
        foreground_score = (
            min(area_ratio / .0025, 1.0) * .48
            + (center_y / max(height, 1)) * .30
            + max(0.0, 1.0 - center_distance) * .12
            + float(fill) * .10
        )
        candidates.append({
            "x": absolute_x, "y": absolute_y, "width": w, "height": h,
            "score": round(float(fill), 3),
            "foreground_score": round(float(foreground_score), 4),
        })

    # Prefer likely foreground labels and remove boxes that overlap.  The old
    # area-ascending order selected distant shelf labels before pallet labels.
    kept: list[dict] = []
    for box in sorted(candidates, key=lambda item: (-item["foreground_score"], -item["score"])):
        bx1, by1 = box["x"], box["y"]
        bx2, by2 = bx1 + box["width"], by1 + box["height"]
        if any(
            max(0, min(bx2, other["x"] + other["width"]) - max(bx1, other["x"]))
            * max(0, min(by2, other["y"] + other["height"]) - max(by1, other["y"]))
            / max(min(box["width"] * box["height"], other["width"] * other["height"]), 1) > .55
            for other in kept
        ):
            continue
        kept.append(box)
        if len(kept) >= limit:
            break
    return kept
