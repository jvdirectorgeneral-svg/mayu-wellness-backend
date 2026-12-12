"""Apply the approved white-background product photographs once, atomically."""
import json
from pathlib import Path

from sqlalchemy import text


def update_catalog_photos(db):
    claimed = db.execute(text(
        "INSERT INTO app_cleanup_log (cleanup_key) VALUES (:key) "
        "ON CONFLICT (cleanup_key) DO NOTHING RETURNING cleanup_key"
    ), {"key": "pharmacy_white_product_photos_20261211"}).scalar()
    if claimed is None:
        return

    manifest = Path(__file__).parent / "assets" / "pharmacy_white_photos.json"
    replacements = json.loads(manifest.read_text(encoding="utf-8"))
    db.execute(text(
        "UPDATE marketplace_products SET image_url = :photo WHERE image_url = :original"
    ), [{"original": original, "photo": photo} for original, photo in replacements.items()])
