from __future__ import annotations

import json
import importlib.util
import os
import re
import tempfile
import threading
from pathlib import Path

from core import looks_like_certification_mark, normalize_sku
from label_templates import DISPLAY_BRANDS, printed_brand, split_display_brand
from label_detector import detect_white_label_boxes
from master_data import load_master_skus


DATA = Path(os.environ.get("WAREHOUSE_OCR_DATA", Path(__file__).resolve().parents[1] / "data"))
_MASTER_CACHE: tuple[float, set[str]] | None = None


def master_skus() -> set[str]:
    """Item master used to rescue bare item numbers, reloaded when it changes.

    92% of the catalogue is a bare number with no brand prefix, and the
    supplied label templates include "bare" variants for most families, so the
    master is the only reliable way to recognise those anchors.
    """
    global _MASTER_CACHE
    path = DATA / "skus.txt"
    try:
        stamp = path.stat().st_mtime
    except OSError:
        return set()
    if _MASTER_CACHE is None or _MASTER_CACHE[0] != stamp:
        _MASTER_CACHE = (stamp, load_master_skus(path))
    return _MASTER_CACHE[1]


SKU_FRAGMENT = re.compile(
    r"(?:(?:PICC|XXX|OPT|MP)[\s_-]*[A-Z]?[0-9OIBS]{4,10}[A-Z]{0,2}|"
    r"[A-Z]{2,5}[\s_-]*[0-9OIBS]{4,10}[A-Z]{0,2})",
    re.IGNORECASE,
)
BARE_SKU = re.compile(r"^[A-Z]?[0-9OIBS]{5,10}[LR]?$", re.IGNORECASE)
# Warehouse address blocks: street-type words, or the structural US
# "state + ZIP" tail ('TEMPLE HILLS MD 20748', 'ALBANY GA31707') that survives
# even when OCR mangles the street name beyond any keyword list.
ADDRESS_WORDS_RE = re.compile(r"\b(AVE|AVENUE|STREET|ROAD|BLVD|HWY|SUITE|BOHEMIA|ZIP)\b")
STATE_ZIP_RE = re.compile(r"\b[A-Z]{2}\s?[0-9]{5}(?:-[0-9]{4})?\b")
MIN_SKU_WIDTH_RATIO = 0.020
MIN_SKU_HEIGHT_RATIO = 0.0045
# Photos at least this wide/tall are split into 4 overlapping tiles before
# detection. Disabled by default: a 16-SO paired regression (2026-08-18,
# 176 images, arms interleaved per SO) measured recall parity within noise
# (boxes 1054 vs 1053 of 1134; exact-SKU 659 vs 657 of 714) at a median 1.49x
# per-image cost for tiling -- PP-OCRv5 det keeps native resolution anyway
# (limit_type=min), so the tiles buy no detail. Set to 2400 to re-enable.
TILE_MIN_SIDE = int(os.environ.get("WAREHOUSE_OCR_TILE_MIN_SIDE", "999999"))


def _bounds(polygon) -> tuple[float, float, float, float] | None:
    if not polygon:
        return None
    try:
        xs = [float(point[0]) for point in polygon]
        ys = [float(point[1]) for point in polygon]
    except (TypeError, ValueError, IndexError):
        return None
    return min(xs), min(ys), max(xs), max(ys)


def _label_context(candidate: dict, all_lines: list[dict]) -> str:
    """Collect text that is likely printed on the same physical label.

    The SKU line is used as an anchor. Requiring horizontal overlap keeps text
    from an adjacent box out of the template decision, while the vertical
    expansion captures Part No./Location/Date/Qty rows on outer-carton labels.
    """
    box = _bounds(candidate.get("polygon"))
    if not box:
        return candidate["text"]
    x1, y1, x2, y2 = box
    width, height = max(x2 - x1, 1.0), max(y2 - y1, 1.0)
    nearby: list[tuple[float, str]] = []
    for line in all_lines:
        other = _bounds(line.get("polygon"))
        if not other:
            continue
        ox1, oy1, ox2, oy2 = other
        overlap = max(0.0, min(x2, ox2) - max(x1, ox1))
        other_width = max(ox2 - ox1, 1.0)
        horizontally_aligned = overlap >= min(width, other_width) * 0.20
        close_center = abs(((ox1 + ox2) / 2) - ((x1 + x2) / 2)) <= width * 0.65
        vertical_distance = min(abs(oy1 - y2), abs(y1 - oy2), abs(((oy1 + oy2) / 2) - ((y1 + y2) / 2)))
        if (horizontally_aligned or close_center) and vertical_distance <= height * 8:
            nearby.append((oy1, line["text"]))
    return " ".join(text for _, text in sorted(nearby)) or candidate["text"]


def _merge_split_sku_lines(all_lines: list[dict]) -> list[dict]:
    """Merge small-label layouts where brand and item are separate rows."""
    merged: list[dict] = []
    brand_lines = [line for line in all_lines if printed_brand(line["text"])]
    for number_line in all_lines:
        number = re.sub(r"[\s_-]+", "", number_line["text"].upper())
        if not BARE_SKU.fullmatch(number):
            continue
        number_box = _bounds(number_line.get("polygon"))
        if not number_box:
            continue
        nx1, ny1, nx2, ny2 = number_box
        nw, nh = max(nx2 - nx1, 1), max(ny2 - ny1, 1)
        choices: list[tuple[float, dict, tuple[float, float, float, float]]] = []
        for brand in brand_lines:
            brand_box = _bounds(brand.get("polygon"))
            if not brand_box:
                continue
            bx1, by1, bx2, by2 = brand_box
            bw, bh = max(bx2 - bx1, 1), max(by2 - by1, 1)
            overlap = max(0, min(nx2, bx2) - max(nx1, bx1))
            vertical_gap = ny1 - by2
            if overlap >= min(nw, bw) * .20 and -nh <= vertical_gap <= max(nh, bh) * 4:
                choices.append((abs(vertical_gap), brand, brand_box))
        if not choices:
            continue
        _, brand, (bx1, by1, bx2, by2) = min(choices, key=lambda item: item[0])
        brand_name = printed_brand(brand["text"])
        merged.append({
            "text": f"{brand_name} {number}",
            "confidence": min(float(brand.get("confidence", 0)), float(number_line.get("confidence", 0))),
            "polygon": [[min(nx1, bx1), min(ny1, by1)], [max(nx2, bx2), min(ny1, by1)],
                        [max(nx2, bx2), max(ny2, by2)], [min(nx1, bx1), max(ny2, by2)]],
        })
    return merged


def extract_label_candidates(all_lines: list[dict], image_width: int, image_height: int,
                             valid_skus: set[str] | None = None) -> list[dict]:
    """Return SKU anchors that are large enough to belong to the foreground pallet."""
    if valid_skus is None:
        valid_skus = master_skus()
    candidates: list[dict] = []
    anchors = all_lines + _merge_split_sku_lines(all_lines)
    for line in anchors:
        upper = line["text"].upper()
        # A brand prefix is a printing convention, not part of the item number:
        # the "bare" label templates omit it entirely. Accept any text that is
        # itself a known item number, then apply the same size/context filters.
        _brand, master_key = split_display_brand(upper)
        is_master_item = master_key in valid_skus
        # Certification text is printed on many product boxes. It is never a
        # SKU candidate and should not create a review row of its own -- and
        # OCR mangles it often enough that only fuzzy matching catches it.
        if not is_master_item and looks_like_certification_mark(upper):
            continue
        # Address heuristics, but a confirmed master item or a branded anchor is
        # immune: 'MP 95010' (brand MP + item) is indistinguishable from a
        # state+ZIP tail by shape alone, and the master has real XX+5-digit
        # families (SC/DT/...). Street-word addresses are dropped regardless;
        # the looser state+ZIP shape only drops unbranded, unknown anchors.
        if not is_master_item and _brand is None:
            if ADDRESS_WORDS_RE.search(upper) or STATE_ZIP_RE.search(upper):
                continue
        # Template field rows can resemble a SKU (for example DATE 260620),
        # but can never themselves be the product-number anchor.
        if any(field in upper for field in ("PART NO", "LOCATION", "DATE", "QTY")):
            continue
        if not SKU_FRAGMENT.search(line["text"]) and not is_master_item:
            continue
        # SKU_FRAGMENT's [0-9OIBS] run can be satisfied by letters alone, so
        # all-letter words off box artwork ('PRDEESSIONAL') sneak through --
        # more so now that the orientation classifier reads sideways print.
        # A real item number always keeps at least one literal digit.
        if not is_master_item and not re.search(r"[0-9]", upper):
            continue
        box = _bounds(line.get("polygon"))
        if box and image_width and image_height:
            x1, y1, x2, y2 = box
            if (x2 - x1) / image_width < MIN_SKU_WIDTH_RATIO or (y2 - y1) / image_height < MIN_SKU_HEIGHT_RATIO:
                continue
        candidates.append({**line, "context": _label_context(line, all_lines)})
    # Overlap alone decides here: one physical label can only be one item,
    # regardless of whether a misread happened to spell it differently.
    return _deduplicate_lines(candidates, require_same_key=False, valid_skus=valid_skus)


def _item_key(text: str) -> str:
    """Compare anchors by item number, ignoring any printed brand prefix.

    "XXX 341512" and a bare "341512" on the same label are one physical item,
    so the branded and bare readings must not both survive as candidates.
    """
    return split_display_brand(text)[1]


def _deduplicate_lines(lines: list[dict], require_same_key: bool = True,
                       valid_skus: set[str] | None = None) -> list[dict]:
    """Collapse anchors that occupy the same physical spot on the label.

    With ``require_same_key`` (the raw-OCR-line pass) only textually equal
    anchors merge, which is safe when this runs over every detected text
    fragment on the photo. The final SKU-candidate pass below instead calls
    this with ``require_same_key=False``: a misread of the same physical
    label produces a *different* string at virtually the same coordinates
    (e.g. 'XXX1336302' vs 'XXX 61336302'), and keeping both let one real box
    get silently double-counted downstream in ``Store.auto_deduplicate_side``,
    where the misread's phantom instance desyncs the cross-photo pairing.

    OCR confidence is not a reliable arbiter between two overlapping readings:
    real example, 'XXX233467L' (conf .984, a misread missing a digit) beat
    'XXX2333467L' (conf .927, the actual master item) on confidence alone,
    which discarded the correct reading. A candidate that matches the item
    master outranks confidence; only unresolved ties fall back to it.

    The master check runs the real ``normalize_sku`` fuzzy-correction pipeline,
    not a plain membership test: 'XXX S1333319R' has a stray character that
    only fuzzy correction resolves to the true master item '1333319R', and a
    plain-membership check missed it -- silently keeping an unrelated,
    coincidentally-valid master item ('133319R') that just had higher OCR
    confidence, and losing the real one with no second photo to recover it.
    """
    kept: list[dict] = []
    def sort_key(item: dict) -> tuple[bool, float, bool]:
        matches_master = bool(valid_skus) and normalize_sku(item["text"], valid_skus)[1] in {
            "master_exact", "master_unique_correction", "master_unique_fuzzy_review",
        }
        # Prefer the branded reading on a tie: it carries more label context.
        return (matches_master, float(item.get("confidence", 0)), split_display_brand(item["text"])[0] is not None)
    ordered = sorted(lines, key=sort_key, reverse=True)
    for line in ordered:
        box = _bounds(line.get("polygon"))
        compact = _item_key(line["text"])
        duplicate = False
        for existing in kept:
            if require_same_key and compact != _item_key(existing["text"]):
                continue
            other = _bounds(existing.get("polygon"))
            if not box or not other:
                continue
            x1, y1, x2, y2 = box
            ox1, oy1, ox2, oy2 = other
            intersection = max(0, min(x2, ox2) - max(x1, ox1)) * max(0, min(y2, oy2) - max(y1, oy1))
            area = max((x2 - x1) * (y2 - y1), 1)
            other_area = max((ox2 - ox1) * (oy2 - oy1), 1)
            if intersection / min(area, other_area) >= .35:
                duplicate = True
                break
        if not duplicate:
            kept.append(line)
    return kept


class PaddleOCREngine:
    """Lazy, process-local PaddleOCR adapter.

    Model loading and prediction are serialized because the CPU predictor is
    shared by concurrent upload requests.
    """

    def __init__(self) -> None:
        self._model = None
        self._lock = threading.Lock()
        self.error: str | None = None

    @property
    def available(self) -> bool:
        ready = importlib.util.find_spec("paddle") is not None and importlib.util.find_spec("paddleocr") is not None
        self.error = None if ready else "PaddlePaddle/PaddleOCR is not installed in the project environment"
        return ready

    def _load(self):
        if self._model is None:
            # Paddle's legacy dataset module resolves ~/.cache during import.
            # Redirect only that import-time expansion into this project's data
            # directory without changing the process/user HOME environment.
            model_home = Path(os.environ["WAREHOUSE_OCR_MODEL_HOME"]).resolve()
            model_home.mkdir(parents=True, exist_ok=True)
            original_expanduser = os.path.expanduser

            def project_expanduser(path) -> str:
                path_text = os.fspath(path)
                if path_text == "~" or path_text.startswith("~/") or path_text.startswith("~\\"):
                    suffix = path_text[2:] if len(path_text) > 1 else ""
                    return str(model_home / suffix) if suffix else str(model_home)
                return original_expanduser(path)

            os.path.expanduser = project_expanduser
            try:
                from paddleocr import PaddleOCR
                self._model = PaddleOCR(
                    lang="en",
                    device="cpu",
                    text_detection_model_name="PP-OCRv5_mobile_det",
                    text_recognition_model_name="PP-OCRv5_mobile_rec",
                    use_doc_orientation_classify=False,
                    use_doc_unwarping=False,
                    # Boxes are stacked upside-down or on their side often
                    # enough that unreadable-when-rotated labels were a real
                    # failure mode. The per-line classifier flips 180-degree
                    # text before recognition; sideways lines come in as
                    # vertical detector quads and get rotated by the pipeline.
                    use_textline_orientation=True,
                    # One 12MP photo yields ~250 text lines; recognising them
                    # one at a time wastes most of the batch. Measured 26.3 ->
                    # 24.9 s/img with byte-identical candidates on 8 photos.
                    text_recognition_batch_size=16,
                )
            finally:
                os.path.expanduser = original_expanduser
        return self._model

    def recognize(self, image_path: Path, roi: dict | None = None,
                  valid_skus: set[str] | None = None) -> list[dict]:
        # valid_skus is the recognition vocabulary: the global master, optionally
        # extended with the job's NetSuite SO items so SO-specific numbers
        # missing from the master still survive candidate extraction.
        if valid_skus is None:
            valid_skus = master_skus()
        lines: list[dict] = []
        image_width = image_height = 0
        temp_tiles = None
        label_boxes: list[dict] = []
        try:
            from PIL import Image, ImageOps
            with Image.open(image_path) as source:
                image = ImageOps.exif_transpose(source).convert("RGB")
                image_width, image_height = image.size
                if roi:
                    base_left = max(0, int(roi["x"] * image_width))
                    base_top = max(0, int(roi["y"] * image_height))
                    base_right = min(image_width, int((roi["x"] + roi["width"]) * image_width))
                    base_bottom = min(image_height, int((roi["y"] + roi["height"]) * image_height))
                else:
                    base_left, base_top, base_right, base_bottom = 0, 0, image_width, image_height
                base_width, base_height = base_right - base_left, base_bottom - base_top
                # High-resolution warehouse photos are tiled so small labels
                # are not destroyed by the detector's whole-image resize.
                if max(base_width, base_height) >= TILE_MIN_SIDE:
                    overlap = .12
                    x_cut, y_cut = base_left + base_width // 2, base_top + base_height // 2
                    x_pad, y_pad = int(base_width * overlap / 2), int(base_height * overlap / 2)
                    regions = [
                        (base_left, base_top, min(base_right, x_cut + x_pad), min(base_bottom, y_cut + y_pad)),
                        (max(base_left, x_cut - x_pad), base_top, base_right, min(base_bottom, y_cut + y_pad)),
                        (base_left, max(base_top, y_cut - y_pad), min(base_right, x_cut + x_pad), base_bottom),
                        (max(base_left, x_cut - x_pad), max(base_top, y_cut - y_pad), base_right, base_bottom),
                    ]
                else:
                    regions = [(base_left, base_top, base_right, base_bottom)]
                if len(regions) == 1 and not roi:
                    inputs = [(regions[0], str(image_path))]
                else:
                    # PaddleX's ndarray route can return polygons in its
                    # internal resized coordinate system. File inputs preserve
                    # crop pixel coordinates, which can safely map to the
                    # original photograph.
                    temp_tiles = tempfile.TemporaryDirectory(prefix="warehouse-ocr-tiles-")
                    inputs = []
                    for index, region in enumerate(regions):
                        tile_path = Path(temp_tiles.name) / f"tile-{index}.png"
                        image.crop(region).save(tile_path, format="PNG")
                        inputs.append((region, str(tile_path)))
                label_boxes = detect_white_label_boxes(image_path, roi)
        except Exception:
            inputs = [((0, 0, 0, 0), str(image_path))]

        try:
            with self._lock:
                model = self._load()
                def append_prediction_lines(model_input, left: float, top: float) -> None:
                    predictions = list(model.predict(model_input))
                    for prediction in predictions:
                        payload = getattr(prediction, "json", prediction)
                        if isinstance(payload, str):
                            payload = json.loads(payload)
                        result = payload.get("res", payload) if isinstance(payload, dict) else {}
                        texts = result.get("rec_texts", [])
                        scores = result.get("rec_scores", [])
                        polys = result.get("rec_polys", result.get("dt_polys", []))
                        for index, text in enumerate(texts):
                            text = str(text).strip()
                            score = float(scores[index]) if index < len(scores) else 0.0
                            polygon = polys[index].tolist() if index < len(polys) and hasattr(polys[index], "tolist") else (polys[index] if index < len(polys) else None)
                            if polygon:
                                polygon = [[float(point[0]) + left, float(point[1]) + top] for point in polygon]
                            lines.append({"text": text, "confidence": score, "polygon": polygon})
                for (left, top, _right, _bottom), model_input in inputs:
                    append_prediction_lines(model_input, left, top)
                candidates = extract_label_candidates(_deduplicate_lines(lines), image_width, image_height, valid_skus)
                unread_boxes = []
                for box in label_boxes:
                    if any(
                        (bounds := _bounds(candidate.get("polygon")))
                        and box["x"] <= (bounds[0] + bounds[2]) / 2 <= box["x"] + box["width"]
                        and box["y"] <= (bounds[1] + bounds[3]) / 2 <= box["y"] + box["height"]
                        for candidate in candidates
                    ):
                        continue
                    unread_boxes.append(box)
                if unread_boxes:
                    from PIL import Image, ImageOps
                    if temp_tiles is None:
                        temp_tiles = tempfile.TemporaryDirectory(prefix="warehouse-ocr-labels-")
                    selected = unread_boxes[:24]
                    columns, cell_w, cell_h = 4, 400, 250
                    rows = (len(selected) + columns - 1) // columns
                    contact = Image.new("RGB", (columns * cell_w, rows * cell_h), "white")
                    placements = []
                    with Image.open(image_path) as original:
                        original = ImageOps.exif_transpose(original).convert("RGB")
                        for index, box in enumerate(selected):
                            pad_x, pad_y = int(box["width"] * .08), int(box["height"] * .10)
                            x1 = max(0, box["x"] - pad_x); y1 = max(0, box["y"] - pad_y)
                            x2 = min(image_width, box["x"] + box["width"] + pad_x)
                            y2 = min(image_height, box["y"] + box["height"] + pad_y)
                            if x2 <= x1 or y2 <= y1:
                                continue
                            crop = original.crop((x1, y1, x2, y2))
                            scale = min(350 / max(crop.width, 1), 205 / max(crop.height, 1))
                            resized = crop.resize((max(1, int(crop.width * scale)), max(1, int(crop.height * scale))))
                            dx = (index % columns) * cell_w + (cell_w - resized.width) // 2
                            dy = (index // columns) * cell_h + (cell_h - resized.height) // 2
                            contact.paste(resized, (dx, dy))
                            placements.append({"dx": dx, "dy": dy, "w": resized.width, "h": resized.height,
                                               "scale": scale, "x": x1, "y": y1})
                    contact_path = Path(temp_tiles.name) / "label-contact-sheet.png"
                    contact.save(contact_path, format="PNG")
                    for prediction in model.predict(str(contact_path)):
                        payload = getattr(prediction, "json", prediction)
                        if isinstance(payload, str): payload = json.loads(payload)
                        result = payload.get("res", payload) if isinstance(payload, dict) else {}
                        texts = result.get("rec_texts", []); scores = result.get("rec_scores", [])
                        polys = result.get("rec_polys", result.get("dt_polys", []))
                        for index, text in enumerate(texts):
                            polygon = polys[index].tolist() if index < len(polys) and hasattr(polys[index], "tolist") else (polys[index] if index < len(polys) else None)
                            if not polygon: continue
                            cx = sum(float(point[0]) for point in polygon) / len(polygon)
                            cy = sum(float(point[1]) for point in polygon) / len(polygon)
                            placement = next((p for p in placements if p["dx"] <= cx <= p["dx"] + p["w"] and p["dy"] <= cy <= p["dy"] + p["h"]), None)
                            if not placement: continue
                            mapped = [[(float(point[0]) - placement["dx"]) / placement["scale"] + placement["x"],
                                       (float(point[1]) - placement["dy"]) / placement["scale"] + placement["y"]] for point in polygon]
                            lines.append({"text": str(text).strip(), "confidence": float(scores[index]) if index < len(scores) else 0.0,
                                          "polygon": mapped})
                    candidates = extract_label_candidates(_deduplicate_lines(lines), image_width, image_height, valid_skus)
                # Safety fallback: a preprocessing or tiling regression must
                # never silently turn a previously readable image into zero
                # results. Retry once using the proven whole-file path.
                if not candidates and len(inputs) > 1 and not roi:
                    lines.clear()
                    append_prediction_lines(str(image_path), 0, 0)
                    candidates = extract_label_candidates(_deduplicate_lines(lines), image_width, image_height, valid_skus)
            return candidates
        finally:
            if temp_tiles is not None:
                temp_tiles.cleanup()


ENGINE = PaddleOCREngine()
