"""Backfill the global UPC -> item map from stored NetSuite audit files.

Every past read-only sync saved the SO line table, whose ITEM UPC column is the
exact barcode printed on the product label. This replays those files into the
item_upc table so close-up barcode verification works without re-fetching
anything from NetSuite.

    .\\.venv\\Scripts\\python.exe scripts\\backfill_upc.py
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

from core import Store  # noqa: E402
from netsuite_readonly import _table_upcs  # noqa: E402

DATA = Path(os.environ.get("WAREHOUSE_OCR_DATA", ROOT / "data"))


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
    store = Store(DATA / "warehouse_ocr.sqlite3")
    audits = sorted((ROOT / "data" / "audits").glob("SO*-netsuite.json"))
    total: dict[str, str] = {}
    conflicts: list[tuple[str, str, str]] = []
    for path in audits:
        report = json.loads(path.read_text(encoding="utf-8"))
        pairs = _table_upcs(report.get("so", {}))
        upcs = {upc: sku for sku, upc in pairs.items()}
        for upc, sku in upcs.items():
            if upc in total and total[upc] != sku:
                conflicts.append((upc, total[upc], sku))
            total[upc] = sku
        store.upsert_upcs(upcs, source=f"backfill:{path.stem.removesuffix('-netsuite')}")
        print(f"{path.name:34} {len(upcs):4} pairs")
    print(f"\n{len(audits)} files, {len(total)} distinct UPCs backfilled")
    if conflicts:
        print("CONFLICTS (same UPC, different item — inspect before trusting):")
        for upc, first, second in conflicts:
            print(f"  {upc}: {first} vs {second}")
    else:
        print("no UPC mapped to two different items")


if __name__ == "__main__":
    main()
