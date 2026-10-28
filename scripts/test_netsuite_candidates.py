from __future__ import annotations

import json
import sys
import tempfile
import time
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

from core import Store  # noqa: E402
from netsuite_readonly import fetch_so_candidates  # noqa: E402


def load_master() -> set[str]:
    return {
        line.strip().upper().replace(" ", "")
        for line in (ROOT / "data" / "skus.txt").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    }


def rule_check(so: str, candidates: dict[str, dict], master: set[str]) -> dict:
    exact = next((sku for sku in candidates if sku in master), None)
    outside = next((sku for sku in master if sku not in candidates), None)
    if not exact or not outside:
        raise AssertionError("unable_to_build_candidate_rule_test")
    with tempfile.TemporaryDirectory() as directory:
        store = Store(Path(directory) / "test.sqlite3")
        job = store.create_job(so)
        accepted = store.add_observation(job["id"], None, exact, .99, master)
        blocked = store.add_observation(job["id"], None, outside, .99, master)
        store.set_so_candidates(so, candidates)
        accepted = store.get_observation(accepted["id"])
        blocked = store.get_observation(blocked["id"])
        if accepted["status"] != "auto_confirmed":
            raise AssertionError(f"SO candidate was blocked: {exact}")
        if blocked["status"] != "needs_review":
            raise AssertionError(f"outside-SO master SKU was not blocked: {outside}")
        return {"accepted_sku": exact, "blocked_sku": outside, "blocked_reason": blocked["match_reason"]}


def main() -> None:
    sales_orders = [value.upper().removeprefix("SO") for value in sys.argv[1:]]
    if not sales_orders:
        raise SystemExit("provide one or more SO numbers")
    master = load_master()
    report = {"read_only": True, "sales_orders": [], "failures": []}
    for so in sales_orders:
        started = time.perf_counter()
        try:
            candidates, summary = fetch_so_candidates(so, timeout_seconds=180)
            if not candidates or summary["expected_quantity"] <= 0:
                raise AssertionError("empty_candidates_or_quantity")
            missing_master = sorted(set(candidates) - master)
            rules = rule_check(so, candidates, master)
            entry = {
                **summary, "seconds": round(time.perf_counter() - started, 2),
                "candidate_skus_missing_from_master": missing_master,
                "rule_check": rules, "status": "passed" if not missing_master else "warning",
            }
            report["sales_orders"].append(entry)
            print(f"{summary['so_number']}: {entry['status']} | {summary['fulfillments']} IF | {summary['candidate_skus']} SKUs | {summary['expected_quantity']} qty", flush=True)
        except Exception as exc:
            report["failures"].append({"so_number": f"SO{so}", "error": str(exc)})
            print(f"SO{so}: FAILED | {exc}", flush=True)
    report["passed"] = len(report["sales_orders"])
    report["failed"] = len(report["failures"])
    output = ROOT / "data" / "audits" / "netsuite-candidate-regression.json"
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(output.name, flush=True)
    if report["failures"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
