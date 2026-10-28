from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.training_data import build_yolo_dataset, export_review_queue


def main() -> None:
    parser = argparse.ArgumentParser(description="Export and build warehouse label training data")
    subparsers = parser.add_subparsers(dest="command", required=True)
    export = subparsers.add_parser("export", help="export candidate crops for human review")
    export.add_argument("--data", type=Path, default=ROOT / "data")
    export.add_argument("--output", type=Path, default=ROOT / "data" / "training-review")
    build = subparsers.add_parser("build", help="build YOLO dataset from reviewed CSV")
    build.add_argument("--review", type=Path, default=ROOT / "data" / "training-review" / "review.csv")
    build.add_argument("--manifest", type=Path, default=ROOT / "data" / "training-review" / "manifest.jsonl")
    build.add_argument("--output", type=Path, default=ROOT / "data" / "yolo-labels")
    args = parser.parse_args()
    if args.command == "export":
        result = export_review_queue(args.data / "warehouse_ocr.sqlite3", args.data, args.output)
        payload = result.__dict__
    else:
        payload = build_yolo_dataset(args.review, args.manifest, args.output)
    print(json.dumps(payload, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
