from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections import Counter
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "netsuite_readonly.js"


def _node_runtime() -> tuple[str, str | None]:
    configured = os.environ.get("WAREHOUSE_NODE")
    candidates = [configured, shutil.which("node")]
    user = Path(os.environ.get("USERPROFILE", "C:/Users/<user>"))
    bundled = user / ".cache/codex-runtimes/codex-primary-runtime/dependencies/node"
    candidates.append(str(bundled / "bin/node.exe"))
    node = next((str(Path(value)) for value in candidates if value and Path(value).is_file()), None)
    if not node:
        raise RuntimeError("node_runtime_not_found")
    node_modules = bundled / "node_modules"
    return node, str(node_modules) if node_modules.is_dir() else None


def _table_counts(table: dict) -> dict[str, int]:
    header = [str(value).strip().upper() for value in table.get("header", [])]
    if "ITEM" not in header or "QUANTITY" not in header:
        return {}
    item_index, quantity_index = header.index("ITEM"), header.index("QUANTITY")
    counts: Counter[str] = Counter()
    for row in table.get("rows", []):
        try:
            sku = str(row[item_index]).strip().upper().replace(" ", "")
            quantity = int(float(str(row[quantity_index]).replace(",", "").strip() or "0"))
        except (IndexError, TypeError, ValueError):
            continue
        if sku and quantity > 0:
            counts[sku] += quantity
    return dict(counts)


def _table_upcs(table: dict) -> dict[str, str]:
    """Item -> UPC from the SO line table (fulfillment tables lack the column).

    The printed label barcode is this exact UPC (verified against label crops),
    so the pair feeds the close-up barcode verification map.
    """
    header = [str(value).strip().upper() for value in table.get("header", [])]
    if "ITEM" not in header or "ITEM UPC" not in header:
        return {}
    item_index, upc_index = header.index("ITEM"), header.index("ITEM UPC")
    upcs: dict[str, str] = {}
    for row in table.get("rows", []):
        try:
            sku = str(row[item_index]).strip().upper().replace(" ", "")
            upc = str(row[upc_index]).strip()
        except (IndexError, TypeError):
            continue
        if sku and upc.isdigit() and 8 <= len(upc) <= 14:
            upcs[sku] = upc
    return upcs


# An item whose smallest cross-section is under this, or whose box is under
# this volume, is too small to carry a readable pallet label. Measured against
# 403 items across the regression SOs: the rule exempts the 84xxx/86xxx
# families (cross-section 0.63-0.87in, 0.26-0.93lb) and nothing the camera ever
# managed to count -- the smallest successfully counted item is 2.56in square
# and 142 cubic inches, so the two populations are separated by a wide gap and
# the exact thresholds below are not fitted to it.
MIN_LABELABLE_CROSS_SECTION_IN = 2.0
MIN_LABELABLE_VOLUME_IN3 = 100.0


def _table_dimensions(table: dict) -> dict[str, tuple[float, float, float]]:
    header = [str(value).strip().upper() for value in table.get("header", [])]
    if not {"ITEM", "LENGTH", "WIDTH", "HEIGHT"} <= set(header):
        return {}
    item_index = header.index("ITEM")
    axes = [header.index(name) for name in ("LENGTH", "WIDTH", "HEIGHT")]
    sizes: dict[str, tuple[float, float, float]] = {}
    for row in table.get("rows", []):
        try:
            sku = str(row[item_index]).strip().upper().replace(" ", "")
            length, width, height = (float(str(row[axis]).strip() or 0) for axis in axes)
        except (IndexError, TypeError, ValueError):
            continue
        if sku and length and width and height:
            sizes.setdefault(sku, (length, width, height))
    return sizes


def photo_exempt(size: tuple[float, float, float] | None) -> bool:
    """Whether this item is too small for the camera to count off a pallet.

    Such items keep going through the barcode scanner, so counting them as a
    photo shortfall would raise an alert on every SO that contains them and
    train operators to ignore the shortfall list entirely.
    """
    if not size:
        return False
    length, width, height = size
    return (min(width, height) < MIN_LABELABLE_CROSS_SECTION_IN
            or length * width * height < MIN_LABELABLE_VOLUME_IN3)


def fetch_so_candidates(so_number: str, timeout_seconds: int = 180) -> tuple[dict[str, dict], dict]:
    so = so_number.strip().upper().removeprefix("SO")
    if not so.isdigit():
        raise ValueError("invalid_so_number")
    node, node_modules = _node_runtime()
    env = os.environ.copy()
    if node_modules:
        env["NODE_PATH"] = node_modules
    completed = subprocess.run(
        [node, str(SCRIPT), so], cwd=ROOT, env=env,
        capture_output=True, text=True, timeout=timeout_seconds,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if completed.returncode:
        message = (completed.stderr or completed.stdout or "netsuite_read_failed").strip()
        raise RuntimeError(message[-2000:])
    report_path = ROOT / "data" / "audits" / f"SO{so}-netsuite.json"
    report = json.loads(report_path.read_text(encoding="utf-8"))
    if report.get("so_number") != f"SO{so}":
        raise RuntimeError("netsuite_so_mismatch")
    fulfillment_counts = [_table_counts(item) for item in report.get("fulfillments", [])]
    sources = fulfillment_counts or [_table_counts(report.get("so", {}))]
    total: Counter[str] = Counter()
    appearances: Counter[str] = Counter()
    for counts in sources:
        total.update(counts)
        appearances.update(counts.keys())
    upcs = _table_upcs(report.get("so", {}))
    sizes = _table_dimensions(report.get("so", {}))
    candidates = {
        sku: {"quantity": quantity, "fulfillment_count": appearances[sku],
              "upc": upcs.get(sku, ""), "photo_exempt": photo_exempt(sizes.get(sku))}
        for sku, quantity in sorted(total.items())
    }
    exempt = {sku: info for sku, info in candidates.items() if info["photo_exempt"]}
    return candidates, {
        "so_number": f"SO{so}", "po_number": report.get("po_number", ""),
        "fulfillments": len(report.get("fulfillments", [])),
        "candidate_skus": len(candidates), "expected_quantity": sum(total.values()),
        "scanner_only_skus": sorted(exempt),
        "scanner_only_quantity": sum(info["quantity"] for info in exempt.values()),
    }
