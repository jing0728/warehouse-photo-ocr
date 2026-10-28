"""Remove pricing columns from NetSuite audit files already on disk.

The scraper reads a NetSuite line table that carries 47 columns, 18 of which
are pricing, tax or billing fields that nothing downstream uses. Captures taken
before the allowlist in ``scripts/netsuite_readonly.js`` landed still hold them
(RATE and AMOUNT among others), so this rewrites those files in place.

Run with --dry-run first to see what would change.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
AUDITS = ROOT / "data" / "audits"
KEEP = {
    "LINE ID", "ITEM", "DESCRIPTION", "QUANTITY", "UNITS",
    "COMMITTED", "PICKED", "PACKED", "FULFILLED", "BACK ORDERED", "CLOSED",
    "ON HAND", "AVAILABLE", "COMMIT", "INVENTORY DETAIL", "INVENTORY BIN DETAILS",
    "LOCATION", "EXPECTED SHIP DATE", "BOX SIZE", "CLASS", "DEPARTMENT",
    "ITEM UPC", "ALTERNATIVE PART", "ORIGINAL ITEM", "CUSTOMER PART NUMBER",
    "LENGTH", "WIDTH", "HEIGHT", "UNIT WEIGHT", "ITEM NOTES",
}


def strip_table(table: dict) -> tuple[dict, list[str]]:
    header = table.get("header") or []
    keep = [i for i, name in enumerate(header) if str(name).strip().upper() in KEEP]
    if not keep or len(keep) == len(header):
        return table, []
    dropped = [header[i] for i in range(len(header)) if i not in set(keep)]
    table["header"] = [header[i] for i in keep]
    table["rows"] = [[row[i] if i < len(row) else "" for i in keep] for row in table.get("rows", [])]
    return table, dropped


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
    dry_run = "--dry-run" in sys.argv
    changed = 0
    for path in sorted(AUDITS.glob("SO*-netsuite.json")):
        report = json.loads(path.read_text(encoding="utf-8"))
        dropped: set[str] = set()
        for table in [report.get("so", {}), *report.get("fulfillments", [])]:
            _table, removed = strip_table(table)
            dropped.update(removed)
        if not dropped:
            continue
        changed += 1
        print(f"{path.name}: dropping {len(dropped)} columns")
        if not dry_run:
            path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    verb = "would rewrite" if dry_run else "rewrote"
    print(f"{verb} {changed} file(s)")


if __name__ == "__main__":
    main()
