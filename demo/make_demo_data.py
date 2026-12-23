"""Generate made-up demo data for the Keter case study. No real company data."""
import json, random
from pathlib import Path
from PIL import Image, ImageDraw, ImageFilter, ImageFont

ROOT = Path(__file__).resolve().parent
DATA, PHOTOS = ROOT / "data", ROOT / "photos"
DATA.mkdir(exist_ok=True); PHOTOS.mkdir(exist_ok=True)

# Fake item master: deliberately full of one-character neighbours.
master = ["4445512", "445512", "4445517", "4455512", "4445513",
          "7718830", "771883", "7718838", "7718880",
          "3302291R", "3302291L", "330291R", "3302297R",
          "5560044", "556044", "5560045", "5566044",
          "6612209", "6612290", "612209", "8803315", "8803351"]
(DATA / "skus.txt").write_text("# Made-up demo item master\n" + "\n".join(sorted(master)) + "\n", encoding="utf-8")

# Fake sales order 900001 (stands in for the read-only NetSuite lookup).
order = {"900001": {"4445512": 2, "7718830": 1, "3302291R": 1, "5560044": 1}}
(ROOT / "demo_orders.json").write_text(json.dumps(order, indent=2), encoding="utf-8")

big = ImageFont.truetype("C:/Windows/Fonts/arialbd.ttf", 64)
small = ImageFont.truetype("C:/Windows/Fonts/arial.ttf", 26)
DESC = {"4445512": "STRUT ASSEMBLY", "7718830": "SHOCK ABSORBER", "3302291R": "CONTROL ARM - RIGHT",
        "5560044": "COIL SPRING", "445512": "STRUT ASSEMBLY"}

def box(draw, x, y, w, h, sku):
    draw.rectangle([x, y, x + w, y + h], fill=(176, 132, 84), outline=(120, 85, 50), width=4)
    lx, ly = x + 40, y + 60
    draw.rectangle([lx, ly, lx + 420, ly + 180], fill=(250, 250, 248), outline=(60, 60, 60), width=2)
    draw.text((lx + 20, ly + 12), "DEMO AUTO PARTS", font=small, fill=(30, 30, 30))
    draw.text((lx + 20, ly + 50), sku, font=big, fill=(0, 0, 0))
    draw.text((lx + 20, ly + 130), DESC.get(sku, "AUTO PART"), font=small, fill=(30, 30, 30))

def photo(name, skus):
    img = Image.new("RGB", (1600, 1200), (205, 205, 200))
    d = ImageDraw.Draw(img)
    d.rectangle([0, 1000, 1600, 1200], fill=(110, 80, 50))  # pallet
    for i, sku in enumerate(skus):
        box(d, 60 + (i % 3) * 510, 120 + (i // 3) * 430, 490, 400, sku)
    img = img.rotate(random.uniform(-2, 2), fillcolor=(205, 205, 200)).filter(ImageFilter.GaussianBlur(0.6))
    img.save(PHOTOS / name, quality=90)

random.seed(7)
photo("side1_front.jpg", ["4445512", "4445512", "7718830"])
photo("side2_right.jpg", ["3302291R", "5560044"])
# Simulates the most common real misread: one digit of a repeated run dropped.
photo("side3_misread_demo.jpg", ["445512"])
print("demo data written:", sorted(p.name for p in PHOTOS.iterdir()))
