"""Display labels for six oils. Inventory families continue to use the original names."""

from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import and_, or_


PHOTO_DIR = Path(__file__).resolve().parent / "assets" / "pharmacy-canamo"
PHOTO_PATH = "/fotos/canamo-v1"
PHOTO_BASE = "https://mayu-wellness-backend-v1.onrender.com/marketplace" + PHOTO_PATH


@dataclass(frozen=True)
class Label:
    original: str
    size: str
    name: str
    detail: str
    photo: str
    original_photo: str


def _labels():
    # Explicit whitelist of 10, 20 and 30 ml SKUs, in that order.
    for ids, percent, isolated, previous in (
        ((292, 293, 294), 4, False, "30d7a27d1e86da8087ff6525"),
        ((295, 296, 297), 10, False, "6590b3d344f2bbf4f6320207"),
        ((298, 299, 300), 20, False, "b1722e8fd1b777c48d281cad"),
        ((301, 302, 303), 4, True, "69cf53ac5f18bab54d599338"),
        ((304, 305, 306), 10, True, "2b4e50da55e23d3e06369773"),
        ((307, 308, 309), 20, True, "d266156e24302f87ceec4b14"),
    ):
        kind = "Aislado" if isolated else "Full Spectrum"
        qualifier = " · 0% THC" if isolated else ""
        slug = "aislado" if isolated else "full-spectrum"
        for sku, size in zip(ids, ("10 ml", "20 ml", "30 ml")):
            yield sku, Label(
                original=f"CBD Cannabidiol {kind} {percent}%{qualifier} - extracto oleoso — {size}",
                size=size,
                name=f"Cáñamo {percent}% {kind}{qualifier} — {size}",
                detail=f"Cáñamo Oil (CBD {percent}%)",
                photo=f"canamo-{percent}-{slug}.webp",
                original_photo=f"https://mayuwellnesclub.com/fotos-productos/{previous}.webp",
            )


LABELS = dict(_labels())
PHOTOS = frozenset(label.photo for label in LABELS.values())


def public_listing(row):
    """Only modify the public response. Respect later edits made by the pharmacy."""
    label = LABELS.get(row["id"])
    if (not label or row["category_id"] != 5 or row["name"] != label.original
            or row["presentation"] != label.size):
        return row
    row["name"] = label.name
    if row["image_url"] == label.original_photo:
        row["image_url"] = f"{PHOTO_BASE}/{label.photo}"
    # The storefront renders short_description only inside "Ver ficha".
    if not row["short_description"]:
        row["short_description"] = label.detail
    return row


def search_products(product, search):
    """Keep existing searches and also support the storefront names."""
    match = product.name.ilike(f"%{search}%")
    key = search.casefold()
    aliases = [
        and_(product.id == sku, product.category_id == 5, product.name == label.original,
             product.presentation == label.size)
        for sku, label in LABELS.items()
        if key in label.name.casefold() or key in label.detail.casefold()
    ]
    return or_(match, *aliases)
