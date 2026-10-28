from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def fulfillment_counts(item: dict) -> dict[str, int]:
    header = [str(x).strip().upper() for x in item["header"]]
    item_index = header.index("ITEM")
    quantity_index = header.index("QUANTITY")
    counts = Counter()
    for row in item["rows"]:
        sku = str(row[item_index]).strip().upper().replace(" ", "")
        quantity = int(str(row[quantity_index]).replace(",", "").strip() or "0")
        if sku and quantity:
            counts[sku] += quantity
    return dict(counts)


def difference(expected: dict[str, int], actual: dict[str, int]) -> dict:
    keys = sorted(set(expected) | set(actual))
    rows = []
    for sku in keys:
        delta = actual.get(sku, 0) - expected.get(sku, 0)
        if delta:
            rows.append({"sku": sku, "expected": expected.get(sku, 0), "ocr": actual.get(sku, 0), "delta": delta})
    return {
        "expected_boxes": sum(expected.values()), "ocr_boxes": sum(actual.values()),
        "exact_skus": sum(expected.get(sku) == actual.get(sku) for sku in expected),
        "expected_skus": len(expected), "differences": rows,
        "absolute_box_error": sum(abs(row["delta"]) for row in rows),
    }


def _hungarian(cost: list[list[int]]) -> list[int]:
    """Minimum-cost assignment of every row to a distinct column (rows <= cols)."""
    n, m = len(cost), len(cost[0])
    infinity = float("inf")
    u, v = [0.0] * (n + 1), [0.0] * (m + 1)
    parent, way = [0] * (m + 1), [0] * (m + 1)
    for i in range(1, n + 1):
        parent[0] = i
        column = 0
        minimum = [infinity] * (m + 1)
        used = [False] * (m + 1)
        while True:
            used[column] = True
            row, delta, next_column = parent[column], infinity, -1
            for j in range(1, m + 1):
                if not used[j]:
                    current = cost[row - 1][j - 1] - u[row] - v[j]
                    if current < minimum[j]:
                        minimum[j], way[j] = current, column
                    if minimum[j] < delta:
                        delta, next_column = minimum[j], j
            for j in range(m + 1):
                if used[j]:
                    u[parent[j]] += delta
                    v[j] -= delta
                else:
                    minimum[j] -= delta
            column = next_column
            if parent[column] == 0:
                break
        while column:
            previous = way[column]
            parent[column] = parent[previous]
            column = previous
    assignment = [0] * n
    for j in range(1, m + 1):
        if parent[j]:
            assignment[parent[j] - 1] = j - 1
    return assignment


def best_assignment(expected: list[dict], actual: list[dict]) -> tuple[list, list[dict], int]:
    """Pair every photo package with a distinct fulfillment, minimising box error.

    The previous exhaustive permutation search was O(n!) and could not finish
    once an SO had more than about ten packages -- SO9000001 has 14, i.e. 8.7e10
    orderings. This solves the same assignment exactly in polynomial time, and
    tolerates having more photo packages than fulfillments instead of crashing.
    """
    if not actual:
        return [], [], 0
    padded = list(expected) + [{}] * max(0, len(actual) - len(expected))
    cost = [[difference(candidate, counts)["absolute_box_error"] for candidate in padded] for counts in actual]
    columns = _hungarian(cost)
    comparisons = [difference(padded[columns[index]], counts) for index, counts in enumerate(actual)]
    assignment = [column if column < len(expected) else None for column in columns]
    return assignment, comparisons, sum(row["absolute_box_error"] for row in comparisons)


def main() -> None:
    so = str(sys.argv[1]).upper().removeprefix("SO")
    ns = json.loads((ROOT / "data" / "audits" / f"SO{so}-netsuite.json").read_text(encoding="utf-8"))
    ocr = json.loads((ROOT / "data" / "audits" / f"SO{so}-ocr.json").read_text(encoding="utf-8"))
    expected = [fulfillment_counts(x) for x in ns["fulfillments"]]
    report = {"so_number": f"SO{so}", "netSuite_read_only": True, "modes": {}}
    for mode in ("counts_all_photos", "counts_first_photo_per_side", "counts_max_per_side"):
        actual = [p.get(mode, {}) for p in ocr["packages"]]
        assignment, comparisons, score = best_assignment(expected, actual)
        report["modes"][mode] = {
            "package_to_fulfillment": [None if index is None else index + 1 for index in assignment],
            "absolute_box_error": score,
            "packages": comparisons,
        }
    out = ROOT / "data" / "audits" / f"SO{so}-comparison.json"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=True, indent=2))


if __name__ == "__main__":
    main()
