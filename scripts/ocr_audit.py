from __future__ import annotations

import json
import os
import re
import sys
import time
from collections import Counter
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "app"
sys.path.insert(0, str(APP))
os.environ.setdefault("WAREHOUSE_OCR_MODEL_HOME", str(Path.home() / ".warehouse-ocr-models"))
os.environ.setdefault("PADDLE_HOME", str(Path.home() / ".warehouse-ocr-models" / "paddle"))
os.environ.setdefault("PADDLE_PDX_CACHE_HOME", str(Path.home() / ".warehouse-ocr-models" / "paddlex"))

from core import evaluate_observation, so_candidate_review  # noqa: E402
from netsuite_readonly import _table_counts  # noqa: E402
from ocr_engine import ENGINE  # noqa: E402
from photo_library import download_image, fetch_packages  # noqa: E402


def load_master() -> set[str]:
    path = ROOT / "data" / "skus.txt"
    return {
        line.strip().upper().replace(" ", "")
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    }


def so_candidates(so: str) -> set[str]:
    """The item numbers NetSuite says this SO should contain.

    Read from the report ``scripts/netsuite_readonly.js`` already wrote, using
    the same fulfillment-first rule as ``netsuite_readonly.fetch_so_candidates``
    so the audit scores exactly what the server would have decided.
    """
    report_path = ROOT / "data" / "audits" / f"SO{so}-netsuite.json"
    if not report_path.exists():
        return set()
    report = json.loads(report_path.read_text(encoding="utf-8"))
    tables = report.get("fulfillments") or [report.get("so", {})]
    return {sku for table in tables for sku in _table_counts(table)}


# Bumped whenever a change makes new per-image results incomparable with the
# ones already in a checkpoint. A stale checkpoint is discarded rather than
# silently mixing two pipelines inside one SO's numbers.
PIPELINE = "so-vocabulary+candidate-guard"


def save_checkpoint(checkpoint: Path, payload: dict) -> None:
    """Write atomically so a crash mid-write never truncates the checkpoint."""
    temporary = checkpoint.with_name(checkpoint.name + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(checkpoint)


def main() -> None:
    so = re.sub(r"^SO", "", sys.argv[1].strip().upper())
    if not re.fullmatch(r"\d+", so):
        raise SystemExit("usage: python scripts/ocr_audit.py <SO number>")
    out_dir = ROOT / "data" / "audits" / f"SO{so}-photos"
    out_dir.mkdir(parents=True, exist_ok=True)
    checkpoint = ROOT / "data" / "audits" / f"SO{so}-ocr.json"
    # Two concurrent runs of the same SO silently clobber each other's
    # checkpoint. Take an exclusive lock for the duration of the run.
    lock_path = checkpoint.with_name(f"SO{so}-ocr.lock")
    # The lock's mtime is refreshed at every checkpoint (see run_audit), which
    # happens after each image. A lock not touched for far longer than one
    # image can take belongs to a process that was hard-killed (os.kill(pid, 0)
    # is unsafe on Windows, so staleness by mtime is the portable liveness test)
    # -- reclaim it so a crashed run can simply be re-run and resume.
    STALE_LOCK_SECONDS = 600
    try:
        lock_descriptor = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        age = time.time() - lock_path.stat().st_mtime
        if age <= STALE_LOCK_SECONDS:
            raise SystemExit(
                f"SO{so} is already being audited by another process "
                f"(delete {lock_path.name} if that run crashed)"
            )
        lock_path.unlink(missing_ok=True)
        lock_descriptor = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    os.write(lock_descriptor, str(os.getpid()).encode())
    os.close(lock_descriptor)
    try:
        run_audit(so, out_dir, checkpoint, lock_path)
    finally:
        lock_path.unlink(missing_ok=True)


def run_audit(so: str, out_dir: Path, checkpoint: Path, lock_path: Path | None = None) -> None:
    payload = json.loads(checkpoint.read_text(encoding="utf-8")) if checkpoint.exists() else {}
    if payload.get("pipeline") != PIPELINE:
        if payload:
            print(f"discarding checkpoint from pipeline {payload.get('pipeline')!r}", flush=True)
        payload = {"so_number": f"SO{so}", "packages": []}
    payload["pipeline"] = PIPELINE
    completed = {(p["package"], i["key"]) for p in payload["packages"] for i in p["images"]}
    candidates = so_candidates(so)
    # Same vocabulary the server gives a job: an SO item missing from the global
    # master (the 86xxx families) is still readable because the SO vouches for it.
    vocabulary = load_master() | candidates
    remote = fetch_packages(so)
    while len(payload["packages"]) < len(remote):
        payload["packages"].append({"package": len(payload["packages"]) + 1, "po_number": "", "images": []})

    started = time.perf_counter()
    for package_index, package in enumerate(remote, 1):
        target_package = payload["packages"][package_index - 1]
        target_package["po_number"] = package["po_number"]
        for photo_index, image in enumerate(package["images"], 1):
            if (package_index, image["key"]) in completed:
                continue
            target = out_dir / f"package-{package_index}-side-{image['side']}-photo-{photo_index}.jpg"
            if not target.exists():
                download_image(image["key"], target)
            t0 = time.perf_counter()
            lines = ENGINE.recognize(target, valid_skus=vocabulary)
            observations = []
            for line in lines:
                result = evaluate_observation(line["text"], line["confidence"], vocabulary, line.get("context"))
                record = {**line, **result.__dict__}
                # Mirror Store._apply_candidates: a reading that is not on this
                # SO cannot be auto-counted, however well it matches the master.
                if record["label_type"] == "product_label" and record["status"] != "excluded":
                    verdict = so_candidate_review(record["normalized_sku"], candidates)
                    if verdict is not None:
                        record["normalized_sku"], record["match_reason"] = verdict
                        record["status"] = "needs_review"
                observations.append(record)
            target_package["images"].append({
                "key": image["key"], "side": image["side"], "file": str(target),
                "seconds": round(time.perf_counter() - t0, 2), "observations": observations,
            })
            save_checkpoint(checkpoint, payload)
            if lock_path is not None:                # prove liveness for stale-lock reclaim
                lock_path.touch(exist_ok=True)
            print(f"Package {package_index} Side {image['side']} {photo_index}: {len(observations)} candidates, {time.perf_counter()-t0:.1f}s", flush=True)

    for package in payload["packages"]:
        raw = Counter()
        first_per_side = Counter()
        max_per_side = Counter()
        seen_sides = set()
        side_photo_counts: dict[int, list[Counter]] = {}
        for image in package["images"]:
            accepted = [o for o in image["observations"] if o["status"] == "auto_confirmed" and o["label_type"] == "product_label"]
            image_counts = Counter(o["normalized_sku"] for o in accepted)
            raw.update(image_counts)
            side_photo_counts.setdefault(image["side"], []).append(image_counts)
            if image["side"] not in seen_sides:
                first_per_side.update(image_counts)
                seen_sides.add(image["side"])
        for photo_counts in side_photo_counts.values():
            for sku in set().union(*(set(counts) for counts in photo_counts)):
                max_per_side[sku] += max(counts.get(sku, 0) for counts in photo_counts)
        package["counts_all_photos"] = dict(sorted(raw.items()))
        package["counts_first_photo_per_side"] = dict(sorted(first_per_side.items()))
        package["counts_max_per_side"] = dict(sorted(max_per_side.items()))
        # What a reviewer would actually see. Counted per side the same way the
        # box counts are, so a label seen twice on one side is one review row.
        review_rows: Counter[tuple[str, str]] = Counter()
        for side_images in {image["side"] for image in package["images"]}:
            per_photo = [
                Counter(
                    (o["normalized_sku"], o["match_reason"]) for o in image["observations"]
                    if o["status"] == "needs_review" and o["label_type"] == "product_label"
                )
                for image in package["images"] if image["side"] == side_images
            ]
            for key in set().union(*(set(counts) for counts in per_photo)) if per_photo else ():
                review_rows[key] += max(counts.get(key, 0) for counts in per_photo)
        reasons: Counter[str] = Counter()
        for (_sku, reason), count in review_rows.items():
            reasons[reason] += count
        package["review_queue"] = sum(review_rows.values())
        package["review_reasons"] = dict(sorted(reasons.items()))
    payload["elapsed_seconds"] = round(time.perf_counter() - started, 2)
    save_checkpoint(checkpoint, payload)
    print(checkpoint.name, flush=True)


if __name__ == "__main__":
    main()
