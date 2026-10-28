from __future__ import annotations

import json
import sys
import tempfile
from collections import Counter
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

from core import Store  # noqa: E402
from netsuite_readonly import _table_counts  # noqa: E402


def main() -> None:
    so = str(sys.argv[1]).upper().removeprefix("SO")
    ocr = json.loads((ROOT / "data/audits" / f"SO{so}-ocr.json").read_text(encoding="utf-8"))
    ns = json.loads((ROOT / "data/audits" / f"SO{so}-netsuite.json").read_text(encoding="utf-8"))
    master = {
        line.strip().upper().replace(" ", "")
        for line in (ROOT / "data/skus.txt").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    }
    total: Counter[str] = Counter()
    appearances: Counter[str] = Counter()
    for fulfillment in ns["fulfillments"]:
        counts = _table_counts(fulfillment)
        total.update(counts)
        appearances.update(counts.keys())
    candidates = {sku: {"quantity": qty, "fulfillment_count": appearances[sku]} for sku, qty in total.items()}
    with tempfile.TemporaryDirectory() as directory:
        store = Store(Path(directory) / "replay.sqlite3")
        for package in ocr["packages"]:
            job = store.create_job(so)
            for image_number, image in enumerate(package["images"], 1):
                stored = store.add_image(job["id"], image["side"], f"photo-{image_number}.jpg", image["file"])
                for observation in image["observations"]:
                    store.add_observation(
                        job["id"], stored["id"], observation["text"], observation["confidence"], master,
                        observation.get("context"), observation.get("polygon"),
                    )
            store.auto_deduplicate_job(job["id"])
        before = sum(store.get_job(job["id"])["summary"]["box_count"] for job in store.jobs_for_so(so))
        store.set_so_candidates(so, candidates)
        guard = store.apply_so_quantity_guard(so)
        jobs = [store.get_job(job["id"]) for job in store.jobs_for_so(so)]
        after = sum(job["summary"]["box_count"] for job in jobs)
        flagged = Counter(
            item["normalized_sku"]
            for job in jobs for item in job["observations"] if item.get("cross_side_review")
        )
        suggestions = [
            {"raw": item["raw_text"], "suggested": item["normalized_sku"], "reason": item["match_reason"]}
            for job in jobs for item in job["observations"]
            if item["match_reason"] == "netsuite_unique_fuzzy_review"
        ]
        print(json.dumps({"before_guard": before, "after_guard": after, "guard": guard, "flagged_observations": flagged, "suggestions": suggestions}, ensure_ascii=True, indent=2))


if __name__ == "__main__":
    main()
