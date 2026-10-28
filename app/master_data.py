from __future__ import annotations

import io
import re
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path

from label_templates import split_display_brand


def load_master_skus(path: Path) -> set[str]:
    """Read the stored item master, one canonical item number per line."""
    if not path.exists():
        return set()
    return {
        line.strip().upper().replace(" ", "")
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    }


NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
HEADER_WORDS = {
    "货号", "产品货号", "零件号", "产品编号", "物料编码", "型号", "编码",
    "SKU", "ITEM", "ITEMID", "ITEMNUMBER", "ITEMNO", "PARTNO", "PARTNUMBER",
}
# The sales workbook groups item numbers by product/label family and uses
# headings such as ``XXX#`` and ``MP #`` rather than a generic Item Number.
# Every one of these columns belongs in the item master, so import all of them.
PRODUCT_COLUMN_HEADERS = {
    "XXX", "MP", "PICC", "OPT", "AOD", "重卡", "重卡气囊", "HEAVYTRUCK",
}
SKU_PATTERN = re.compile(r"^[A-Z]{0,3}[0-9]{5,9}[A-Z]{0,2}$")


def _column(reference: str) -> str:
    match = re.match(r"[A-Z]+", reference.upper())
    return match.group(0) if match else ""


def _header_key(value: str) -> str:
    return re.sub(r"[^A-Z0-9\u4e00-\u9fff]", "", value.upper())


def _is_item_header(value: str) -> bool:
    key = _header_key(value)
    return (
        key in HEADER_WORDS
        or key in PRODUCT_COLUMN_HEADERS
        or any(word in key for word in ("货号", "ITEMNUMBER", "ITEMNO", "PARTNO", "SKU"))
    )


def canonical_sku(value) -> str | None:
    if value is None:
        return None
    _brand, compact = split_display_brand(str(value).strip())
    if SKU_PATTERN.fullmatch(compact):
        return compact
    return None


def extract_skus_from_xlsx(raw: bytes) -> tuple[set[str], dict]:
    """Extract the item master from column B of every worksheet.

    The XXX sales master has one product-number list per tab and column B is
    the authoritative item-number column. Other columns can contain SOs,
    dates, quantities, or comparison lists and must never enter the master, so
    there is deliberately no fallback to another column.
    """
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        shared: list[str] = []
        if "xl/sharedStrings.xml" in archive.namelist():
            root = ET.fromstring(archive.read("xl/sharedStrings.xml"))
            for item in root.findall(f"{NS}si"):
                shared.append("".join(node.text or "" for node in item.iter(f"{NS}t")))

        sheets = sorted(name for name in archive.namelist() if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", name))
        found: set[str] = set()
        sources: list[dict] = []
        for sheet_name in sheets:
            root = ET.fromstring(archive.read(sheet_name))
            rows: list[dict[str, str]] = []
            for row in root.iter(f"{NS}row"):
                values: dict[str, str] = {}
                for cell in row.findall(f"{NS}c"):
                    ref, kind = cell.get("r", ""), cell.get("t", "")
                    value_node = cell.find(f"{NS}v")
                    if kind == "inlineStr":
                        value = "".join(node.text or "" for node in cell.iter(f"{NS}t"))
                    elif value_node is None:
                        value = ""
                    elif kind == "s":
                        index = int(value_node.text or 0)
                        value = shared[index] if 0 <= index < len(shared) else ""
                    else:
                        value = value_node.text or ""
                    values[_column(ref)] = value
                rows.append(values)
            values = [row.get("B", "").strip() for row in rows if row.get("B", "").strip()]
            items = {sku for value in values if (sku := canonical_sku(value))}
            if items:
                found.update(items)
                header = next((value for value in values[:20] if not canonical_sku(value)), "")
                sources.append({
                    "sheet": sheet_name, "column": "B", "header": header,
                    "count": len(items), "sample": sorted(items)[:5],
                })
        if not found:
            raise ValueError("no_valid_item_numbers_in_column_b")
        return found, {"sources": sources, "count": len(found)}
