from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
AUDITS = ROOT / "data" / "audits"
DEFAULT_SOS = [
    "1388827", "1389057", "1389058", "1389062", "1389067",
    "1389134", "1393992", "1393993", "1393994", "1394066",
    "1394897", "1394909", "1389129", "1394058", "1389111",
    "1389113", "1389674", "1389675", "1389694", "1394044",
]


def run(command: list[str]) -> None:
    completed = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="backslashreplace")
    if completed.returncode:
        detail = (completed.stderr or completed.stdout or "unknown_error")[-1200:]
        raise RuntimeError(f"command_failed:{completed.returncode}:{Path(command[0]).name}:{detail}")


def scanner_only_skus(so: str) -> set[str]:
    """Items too small to carry a pallet label, from the SO's own dimensions.

    Photographs can never count these, so leaving them in the denominator caps
    the score at something no amount of recognition work can reach.
    """
    sys.path.insert(0, str(ROOT / "app"))
    from netsuite_readonly import _table_dimensions, photo_exempt
    report = json.loads((AUDITS / f"SO{so}-netsuite.json").read_text(encoding="utf-8"))
    sizes = _table_dimensions(report.get("so", {}))
    return {sku for sku, size in sizes.items() if photo_exempt(size)}


def summarize(so: str) -> dict:
    comparison = json.loads((AUDITS / f"SO{so}-comparison.json").read_text(encoding="utf-8"))
    ocr = json.loads((AUDITS / f"SO{so}-ocr.json").read_text(encoding="utf-8"))
    exempt = scanner_only_skus(so)
    mode = comparison["modes"]["counts_max_per_side"]
    expected_boxes = recognized_expected_boxes = expected_skus = exact_skus = 0
    outside_candidates = raw_ocr_boxes = over_counted_boxes = scanner_only_boxes = 0
    review_queue = sum(package.get("review_queue", 0) for package in ocr["packages"])
    differences = []
    for package_number, package in enumerate(mode["packages"], 1):
        expected_boxes += package["expected_boxes"]
        raw_ocr_boxes += package["ocr_boxes"]
        expected_skus += package["expected_skus"]
        exact_skus += package["exact_skus"]
        missing = sum(-row["delta"] for row in package["differences"] if row["expected"] > 0 and row["delta"] < 0)
        recognized_expected_boxes += package["expected_boxes"] - missing
        scanner_only_boxes += sum(
            -row["delta"] for row in package["differences"]
            if row["expected"] > 0 and row["delta"] < 0 and row["sku"] in exempt
        )
        over_counted_boxes += sum(row["delta"] for row in package["differences"] if row["delta"] > 0)
        outside_candidates += sum(row["delta"] for row in package["differences"] if row["expected"] == 0 and row["delta"] > 0)
        for row in package["differences"]:
            differences.append({"package": package_number, **row})
    return {
        "so_number": f"SO{so}",
        "packages": len(mode["packages"]),
        "expected_boxes": expected_boxes,
        "recognized_expected_boxes": recognized_expected_boxes,
        "box_recall": round(recognized_expected_boxes / expected_boxes, 6) if expected_boxes else 0,
        # Boxes that photographs could plausibly have counted, i.e. excluding
        # items whose dimensions rule out a readable pallet label.
        "scanner_only_boxes": scanner_only_boxes,
        "photo_attainable_recall": round(
            recognized_expected_boxes / (expected_boxes - scanner_only_boxes), 6
        ) if expected_boxes - scanner_only_boxes else 0,
        "expected_skus": expected_skus,
        "exact_skus": exact_skus,
        "exact_sku_rate": round(exact_skus / expected_skus, 6) if expected_skus else 0,
        "raw_ocr_boxes": raw_ocr_boxes,
        "outside_candidates_blocked": outside_candidates,
        # A matching box total is not a correct count: a dropped character that
        # lands on another valid item number loses one box and invents another,
        # and the two cancel. Track both sides separately, never just the net.
        "over_counted_boxes": over_counted_boxes,
        "misplaced_boxes": expected_boxes - recognized_expected_boxes + over_counted_boxes,
        "review_queue": review_queue,
        "ocr_seconds": ocr.get("elapsed_seconds", 0),
        "differences": differences,
    }


def write_report(started: float, rows: list[dict], failures: list[dict]) -> None:
    expected = sum(row["expected_boxes"] for row in rows)
    recognized = sum(row["recognized_expected_boxes"] for row in rows)
    expected_skus = sum(row["expected_skus"] for row in rows)
    exact_skus = sum(row["exact_skus"] for row in rows)
    report = {
        "blind_test": True,
        "netSuite_read_only": True,
        "requested_sos": DEFAULT_SOS,
        "completed": len(rows),
        "failures": failures,
        "elapsed_seconds": round(time.perf_counter() - started, 2),
        "aggregate": {
            "expected_boxes": expected,
            "recognized_expected_boxes": recognized,
            "box_recall": round(recognized / expected, 6) if expected else 0,
            "scanner_only_boxes": sum(row["scanner_only_boxes"] for row in rows),
            "photo_attainable_recall": round(
                recognized / (expected - sum(row["scanner_only_boxes"] for row in rows)), 6
            ) if expected - sum(row["scanner_only_boxes"] for row in rows) else 0,
            "expected_skus": expected_skus,
            "exact_skus": exact_skus,
            "exact_sku_rate": round(exact_skus / expected_skus, 6) if expected_skus else 0,
            "outside_candidates_blocked": sum(row["outside_candidates_blocked"] for row in rows),
            "over_counted_boxes": sum(row["over_counted_boxes"] for row in rows),
            "misplaced_boxes": sum(row["misplaced_boxes"] for row in rows),
            "review_queue": sum(row["review_queue"] for row in rows),
            "perfect_sos": sum(row["box_recall"] == 1 and row["exact_sku_rate"] == 1 for row in rows),
        },
        "results": rows,
    }
    (AUDITS / "blind-20-regression.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
    started = time.perf_counter()
    rows: list[dict] = []
    failures: list[dict] = []
    bundled_node = Path.home() / ".cache" / "codex-runtimes" / "codex-primary-runtime" / "dependencies" / "node" / "bin" / "node.exe"
    node = shutil.which("node") or (str(bundled_node) if bundled_node.exists() else "node")
    bundled_modules = bundled_node.parents[1] / "node_modules"
    if bundled_modules.exists():
        os.environ.setdefault("NODE_PATH", str(bundled_modules))
    python = sys.executable
    for index, so in enumerate(DEFAULT_SOS, 1):
        print(f"\n=== [{index}/{len(DEFAULT_SOS)}] SO{so} ===", flush=True)
        try:
            netsuite = AUDITS / f"SO{so}-netsuite.json"
            if not netsuite.exists():
                last_error = None
                for attempt in range(3):
                    try:
                        run([node, str(ROOT / "scripts" / "netsuite_readonly.js"), so])
                        last_error = None
                        break
                    except Exception as error:
                        last_error = error
                        if attempt < 2:
                            time.sleep(3)
                if last_error:
                    raise last_error
            run([python, str(ROOT / "scripts" / "ocr_audit.py"), so])
            run([python, str(ROOT / "scripts" / "compare_audit.py"), so])
            result = summarize(so)
            rows.append(result)
            print(
                f"RESULT SO{so}: {result['recognized_expected_boxes']}/{result['expected_boxes']} boxes; "
                f"{result['exact_skus']}/{result['expected_skus']} exact SKU counts; "
                f"over={result['over_counted_boxes']}; misplaced={result['misplaced_boxes']}; "
                f"review={result['review_queue']}", flush=True,
            )
        except Exception as error:
            failures.append({"so_number": f"SO{so}", "error": str(error)})
            print(f"FAILED SO{so}: {error}", flush=True)
        write_report(started, rows, failures)
    print("\nblind-20-regression.json", flush=True)


if __name__ == "__main__":
    main()
