from __future__ import annotations

import re


# Derived from the supplied BarTender 11.4 templates. These are display
# brands, not part of the canonical NetSuite item number: no master-data entry
# starts with any of them.
DISPLAY_BRANDS = ("PICC", "XXX", "OPT", "MP", "AOD")

# How a brand is actually printed on the label, mapped to the display brand.
# The AOD family prints "AODTECH" rather than the bare brand code.
BRAND_PRINTED_FORMS = {
    "PICC": "PICC", "XXX": "XXX", "OPT": "OPT", "MP": "MP",
    "AOD": "AOD", "AODTECH": "AOD",
}

TEMPLATE_SIZES_MM = {
    "small": (47.5, 50.0),
    "medium": (70.0, 60.0),
    "large": (107.5, 67.5),
}

# The supplied .btw inventory, by family and size. "bare" variants print the
# item number on its own, with no brand prefix beside it -- which is why a
# candidate must never be required to carry a brand.
LABEL_TEMPLATES = {
    "XXX": {"large", "medium_bare", "small_bare"},
    "PICC": {"large", "medium_bare", "small_bare"},
    "OPT": {"large", "small_bare"},
    "MP": {"large", "medium", "small"},
    "AOD": {"large", "small"},
    "heavy_truck": {"large", "medium", "small"},
}
BARE_TEMPLATE_FAMILIES = ("XXX", "PICC", "OPT", "AOD", "heavy_truck")


def printed_brand(value: str) -> str | None:
    """Map label text to a display brand, tolerating printed forms like AODTECH."""
    return BRAND_PRINTED_FORMS.get(re.sub(r"[^A-Z]", "", value.upper()))

PRODUCT_FOOTER_MARKS = (
    "MADE IN CHINA", "MADE IN TURKEY", "OWNED BY XXX", "INTERCHANGES",
)


def compact_text(value: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", value.upper())


def split_display_brand(value: str) -> tuple[str | None, str]:
    """Separate a printed brand prefix from the canonical item number."""
    compact = compact_text(value)
    for brand in DISPLAY_BRANDS:
        if compact.startswith(brand) and len(compact) > len(brand):
            return brand, compact[len(brand):]
    return None, compact


def product_template_reason(raw_text: str, context: str | None = None) -> str:
    combined = f"{raw_text} {context or ''}".upper()
    brand, _item = split_display_brand(raw_text)
    if "INTERCHANGES" in combined:
        family = "heavy_truck"
    elif brand:
        family = brand.lower()
    elif any(mark in combined for mark in PRODUCT_FOOTER_MARKS):
        family = "unbranded_product"
    else:
        family = "master_item"
    return f"bartender_template:{family}"
