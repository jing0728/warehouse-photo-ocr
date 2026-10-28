from __future__ import annotations

import csv
import json
import random
import shutil
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageOps

from .label_detector import detect_white_label_boxes


LABEL_CLASSES = (
    "product_label",
    "outer_carton_label",
    "background_label",
    "unclear_label",
)


def polygon_box(polygon) -> dict | None:
    if not polygon:
        return None
    try:
        xs = [float(point[0]) for point in polygon]
        ys = [float(point[1]) for point in polygon]
    except (TypeError, ValueError, IndexError):
        return None
    x1, y1, x2, y2 = min(xs), min(ys), max(xs), max(ys)
    if x2 <= x1 or y2 <= y1:
        return None
    return {"x": x1, "y": y1, "width": x2 - x1, "height": y2 - y1}


def intersection_over_smaller(a: dict, b: dict) -> float:
    x1, y1 = max(a["x"], b["x"]), max(a["y"], b["y"])
    x2 = min(a["x"] + a["width"], b["x"] + b["width"])
    y2 = min(a["y"] + a["height"], b["y"] + b["height"])
    intersection = max(0.0, x2 - x1) * max(0.0, y2 - y1)
    smaller = min(a["width"] * a["height"], b["width"] * b["height"])
    return intersection / max(smaller, 1.0)


def merge_candidates(detected: list[dict], observations: list[dict]) -> list[dict]:
    """Merge visual label proposals with OCR anchors without losing misses."""
    candidates = [{**box, "source": "white_detector", "suggested_class": "unknown"} for box in detected]
    for observation in observations:
        box = polygon_box(observation.get("polygon"))
        if not box:
            continue
        label_type = observation.get("label_type")
        suggested = "product_label" if label_type == "product_label" else "unknown"
        matched = next((item for item in candidates if intersection_over_smaller(item, box) >= .35), None)
        if matched:
            matched["source"] = "white_detector+ocr"
            matched["suggested_class"] = suggested
            matched["raw_text"] = observation.get("raw_text", "")
            matched["normalized_sku"] = observation.get("normalized_sku", "")
            matched["ocr_confidence"] = observation.get("confidence", 0)
        else:
            candidates.append({
                **box,
                "source": "ocr",
                "suggested_class": suggested,
                "raw_text": observation.get("raw_text", ""),
                "normalized_sku": observation.get("normalized_sku", ""),
                "ocr_confidence": observation.get("confidence", 0),
            })
    return sorted(candidates, key=lambda item: (item["y"], item["x"]))


def yolo_line(class_id: int, box: dict, width: int, height: int) -> str:
    cx = (box["x"] + box["width"] / 2) / width
    cy = (box["y"] + box["height"] / 2) / height
    bw, bh = box["width"] / width, box["height"] / height
    values = [min(1.0, max(0.0, value)) for value in (cx, cy, bw, bh)]
    return f"{class_id} " + " ".join(f"{value:.6f}" for value in values)


@dataclass
class ExportSummary:
    images: int = 0
    candidates: int = 0
    product_suggestions: int = 0
    unknown_suggestions: int = 0


def export_review_queue(db_path: Path, data_dir: Path, output_dir: Path) -> ExportSummary:
    """Create crop review queue from the application's SQLite database."""
    import sqlite3

    output_dir.mkdir(parents=True, exist_ok=True)
    crops_dir = output_dir / "crops"
    crops_dir.mkdir(exist_ok=True)
    manifest_path = output_dir / "manifest.jsonl"
    review_path = output_dir / "review.csv"
    summary = ExportSummary()

    with sqlite3.connect(db_path) as db, manifest_path.open("w", encoding="utf-8") as manifest, review_path.open(
        "w", newline="", encoding="utf-8-sig"
    ) as review:
        db.row_factory = sqlite3.Row
        writer = csv.DictWriter(review, fieldnames=[
            "candidate_id", "so_number", "package_number", "side", "photo", "crop_path",
            "suggested_class", "reviewed_class", "entity_id", "raw_text", "normalized_sku", "notes",
        ])
        writer.writeheader()
        rows = db.execute(
            """SELECT images.*, jobs.so_number, jobs.package_number
               FROM images JOIN jobs ON jobs.id=images.job_id
               ORDER BY jobs.so_number, jobs.package_number, images.side, images.created_at"""
        ).fetchall()
        photo_counts: dict[tuple[str, int], int] = {}
        for image_row in rows:
            source = data_dir / image_row["stored_path"]
            if not source.exists():
                continue
            key = (image_row["job_id"], image_row["side"])
            photo_counts[key] = photo_counts.get(key, 0) + 1
            photo_number = photo_counts[key]
            observations = []
            for row in db.execute("SELECT * FROM observations WHERE image_id=?", (image_row["id"],)):
                item = dict(row)
                item["polygon"] = json.loads(item.get("polygon_json") or "null")
                observations.append(item)
            detected = detect_white_label_boxes(source, limit=100)
            candidates = merge_candidates(detected, observations)
            with Image.open(source) as opened:
                image = ImageOps.exif_transpose(opened).convert("RGB")
                image_width, image_height = image.size
                summary.images += 1
                for index, box in enumerate(candidates, 1):
                    candidate_id = f"{image_row['id']}-{index:03d}"
                    pad_x = max(6, int(box["width"] * .12))
                    pad_y = max(6, int(box["height"] * .18))
                    x1 = max(0, int(box["x"] - pad_x)); y1 = max(0, int(box["y"] - pad_y))
                    x2 = min(image_width, int(box["x"] + box["width"] + pad_x))
                    y2 = min(image_height, int(box["y"] + box["height"] + pad_y))
                    crop_rel = Path("crops") / f"{candidate_id}.jpg"
                    image.crop((x1, y1, x2, y2)).save(output_dir / crop_rel, quality=92)
                    record = {
                        "candidate_id": candidate_id,
                        "image_id": image_row["id"],
                        "image_path": str(source.resolve()),
                        "image_width": image_width,
                        "image_height": image_height,
                        "so_number": image_row["so_number"],
                        "package_number": image_row["package_number"],
                        "side": image_row["side"],
                        "photo": photo_number,
                        "box": {name: round(float(box[name]), 2) for name in ("x", "y", "width", "height")},
                        "crop_path": crop_rel.as_posix(),
                        "source": box.get("source", ""),
                        "suggested_class": box.get("suggested_class", "unknown"),
                        "raw_text": box.get("raw_text", ""),
                        "normalized_sku": box.get("normalized_sku", ""),
                        "ocr_confidence": box.get("ocr_confidence", 0),
                    }
                    manifest.write(json.dumps(record, ensure_ascii=False) + "\n")
                    writer.writerow({key: record.get(key, "") for key in writer.fieldnames})
                    summary.candidates += 1
                    if record["suggested_class"] == "product_label":
                        summary.product_suggestions += 1
                    else:
                        summary.unknown_suggestions += 1
    (output_dir / "classes.txt").write_text("\n".join(LABEL_CLASSES) + "\n", encoding="utf-8")
    _write_review_page(output_dir)
    return summary


def _write_review_page(output_dir: Path) -> None:
    """Write a dependency-free local review UI that exports the reviewed CSV."""
    records = [json.loads(line) for line in (output_dir / "manifest.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    payload = json.dumps(records, ensure_ascii=False).replace("</", "<\\/")
    options = "".join(f'<option value="{name}">{name}</option>' for name in LABEL_CLASSES)
    html = f"""<!doctype html><html lang="zh"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>仓库标签训练数据复核</title><style>
body{{font-family:system-ui;margin:0;background:#f4f6f3;color:#17211b}}header{{position:sticky;top:0;background:#174c38;color:white;padding:12px 18px;z-index:2}}
.tools{{display:flex;gap:8px;flex-wrap:wrap;align-items:center}}button,select,input{{font:inherit;padding:8px;border-radius:7px;border:1px solid #aab8af}}button{{background:#246b50;color:white;border:0}}
#grid{{display:grid;grid-template-columns:repeat(auto-fill,minmax(240px,1fr));gap:12px;padding:14px}}.card{{background:white;border:2px solid transparent;border-radius:10px;padding:9px;box-shadow:0 1px 4px #0002}}
.card.done{{border-color:#41a173}}img{{width:100%;height:150px;object-fit:contain;background:#202522}}small{{display:block;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;margin:5px 0}}
.row{{display:flex;gap:5px}}.row select{{min-width:0;flex:1}}.row input{{width:70px}}@media(max-width:600px){{#grid{{grid-template-columns:1fr 1fr;padding:7px;gap:7px}}img{{height:110px}}}}
</style></head><body><header><div class="tools"><strong>标签复核</strong><span id="progress"></span>
<select id="filter"><option value="all">全部</option><option value="pending">仅未复核</option>{options}</select>
<button onclick="applySuggested()">接受当前页建议</button><button onclick="downloadCsv()">下载 review.csv</button></div></header><main id="grid"></main>
<script>const records={payload}; const classes={json.dumps(LABEL_CLASSES)}; const state=JSON.parse(localStorage.getItem('warehouse-label-review')||'{{}}');
const esc=s=>String(s??'').replace(/[&<>\"]/g,c=>({{'&':'&amp;','<':'&lt;','>':'&gt;','\"':'&quot;'}}[c]));
function save(){{localStorage.setItem('warehouse-label-review',JSON.stringify(state));renderProgress()}}
function setValue(id,key,value){{state[id]=state[id]||{{}};state[id][key]=value;save();document.getElementById('c-'+id).classList.toggle('done',!!state[id].reviewed_class)}}
function visible(r){{const f=document.getElementById('filter').value,v=state[r.candidate_id]?.reviewed_class||'';return f==='all'||(f==='pending'&&!v)||v===f}}
function render(){{grid.innerHTML=records.filter(visible).map(r=>{{const s=state[r.candidate_id]||{{}},selected=s.reviewed_class||'';return `<article class="card ${{selected?'done':''}}" id="c-${{r.candidate_id}}"><img loading="lazy" src="${{esc(r.crop_path)}}"><small>${{esc(r.so_number)}} · P${{r.package_number}} · Side ${{r.side}} · 照片${{r.photo}}</small><small title="${{esc(r.raw_text)}}">OCR: ${{esc(r.raw_text||'未识别')}} / 建议: ${{esc(r.suggested_class)}}</small><div class="row"><select onchange="setValue('${{r.candidate_id}}','reviewed_class',this.value)"><option value="">待复核</option>{options}</select><input placeholder="实体ID" value="${{esc(s.entity_id||'')}}" onchange="setValue('${{r.candidate_id}}','entity_id',this.value)"></div></article>`}}).join('');
document.querySelectorAll('.card select').forEach((el,i)=>{{const r=records.filter(visible)[i],v=state[r.candidate_id]?.reviewed_class||'';el.value=v}});renderProgress()}}
function renderProgress(){{const n=records.filter(r=>state[r.candidate_id]?.reviewed_class).length;progress.textContent=`${{n}} / ${{records.length}} 已复核`}}
function applySuggested(){{records.filter(visible).forEach(r=>{{if(!state[r.candidate_id]?.reviewed_class&&r.suggested_class!=='unknown'){{state[r.candidate_id]=state[r.candidate_id]||{{}};state[r.candidate_id].reviewed_class=r.suggested_class}}}});save();render()}}
function q(v){{return '"'+String(v??'').replaceAll('"','""')+'"'}} function downloadCsv(){{const h=['candidate_id','so_number','package_number','side','photo','crop_path','suggested_class','reviewed_class','entity_id','raw_text','normalized_sku','notes'];let rows=[h.join(',')];records.forEach(r=>{{const s=state[r.candidate_id]||{{}};rows.push(h.map(k=>q(k==='reviewed_class'?s.reviewed_class||'':k==='entity_id'?s.entity_id||'':r[k]||'')).join(','))}});const a=document.createElement('a');a.href=URL.createObjectURL(new Blob(['\ufeff'+rows.join('\n')],{{type:'text/csv'}}));a.download='review.csv';a.click()}}
filter.onchange=render;render();</script></body></html>"""
    (output_dir / "review.html").write_text(html, encoding="utf-8")


def build_yolo_dataset(review_csv: Path, manifest_path: Path, output_dir: Path, seed: int = 20260814) -> dict:
    """Build train/val YOLO data only from rows explicitly reviewed by a person."""
    records = {json.loads(line)["candidate_id"]: json.loads(line) for line in manifest_path.read_text(encoding="utf-8").splitlines() if line.strip()}
    reviewed: dict[str, list[tuple[str, dict]]] = {}
    with review_csv.open(encoding="utf-8-sig", newline="") as stream:
        for row in csv.DictReader(stream):
            label = row.get("reviewed_class", "").strip()
            if label not in LABEL_CLASSES:
                continue
            record = records.get(row["candidate_id"])
            if record:
                reviewed.setdefault(record["image_path"], []).append((label, record))
    images = sorted(reviewed)
    random.Random(seed).shuffle(images)
    validation_count = max(1, round(len(images) * .2)) if len(images) >= 5 else 0
    validation = set(images[:validation_count])
    if output_dir.exists():
        shutil.rmtree(output_dir)
    for split in ("train", "val"):
        (output_dir / "images" / split).mkdir(parents=True, exist_ok=True)
        (output_dir / "labels" / split).mkdir(parents=True, exist_ok=True)
    counts = {"train_images": 0, "val_images": 0, "boxes": 0}
    for index, source_text in enumerate(images):
        split = "val" if source_text in validation else "train"
        source = Path(source_text)
        target_name = f"image-{index:06d}{source.suffix.lower()}"
        shutil.copy2(source, output_dir / "images" / split / target_name)
        first = reviewed[source_text][0][1]
        lines = [
            yolo_line(LABEL_CLASSES.index(label), record["box"], first["image_width"], first["image_height"])
            for label, record in reviewed[source_text]
        ]
        (output_dir / "labels" / split / Path(target_name).with_suffix(".txt")).write_text("\n".join(lines) + "\n", encoding="utf-8")
        counts[f"{split}_images"] += 1
        counts["boxes"] += len(lines)
    yaml = "path: .\ntrain: images/train\nval: images/val\nnames:\n" + "".join(
        f"  {index}: {name}\n" for index, name in enumerate(LABEL_CLASSES)
    )
    (output_dir / "dataset.yaml").write_text(yaml, encoding="utf-8")
    return counts
