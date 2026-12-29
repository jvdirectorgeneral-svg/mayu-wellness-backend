"""Public catalog photos without decorative leaves. Keep pharmacy uploads authoritative."""

from pathlib import Path


PHOTO_DIR = Path(__file__).resolve().parent / "assets" / "pharmacy-packshots"
PHOTO_PATH = "/fotos/envases-v1"
PHOTO_BASE = "https://mayu-wellness-backend-v1.onrender.com/marketplace" + PHOTO_PATH

# Only replace an existing photo on the listed presentations of its product.
# Future uploads, other categories and the inventory records are unaffected.
_GROUPS = (
    ((71, 72, 73), 5, "d9e5a19c4481f6bc23430725", "cbn-10.webp"),
    ((75, 76, 77), 5, "da9c2c46bb3aa3bf34e60e5d", "resina-amplio-espectro.webp"),
    ((165, 166, 167), 15, "f07c3892ae7ea5ecebef5e56", "hemp-hearts.webp"),
    ((261, 262, 263), 5, "994e13a1d58255b052aa5323", "magnesio.webp"),
    ((264, 265, 266), 5, "7e42e49c9b4fce581433077e", "neuro-assistant.webp"),
    ((273, 274, 275), 5, "5c98dcd041101114e2534af0", "inmunoannua.webp"),
    ((276, 277, 278), 5, "851664453bb6a01a0f298a80", "pea.webp"),
    ((282,), 5, "899b32315649da23929479c4", "canamo-oil-30.webp"),
    ((283,), 15, "4005720451c149ddfac4a4b6", "gummies-40.webp"),
    ((286,), 15, "0ccf2851e64179008d30ec43", "cannabrain-tea.webp"),
    ((289, 290, 291), 5, "40066bd3eda55acaf1ded56f", "cbg-10.webp"),
)
PHOTOS = frozenset(filename for _, _, _, filename in _GROUPS)
_REPLACEMENTS = {
    (sku, category, f"https://mayuwellnesclub.com/fotos-productos/{original}.webp"): filename
    for ids, category, original, filename in _GROUPS
    for sku in ids
}


def public_listing(row):
    filename = _REPLACEMENTS.get((row["id"], row["category_id"], row["image_url"]))
    if filename:
        row["image_url"] = f"{PHOTO_BASE}/{filename}"
    return row
