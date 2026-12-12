"""Apply approved catalog photo replacements once per release."""
import json
from pathlib import Path

from sqlalchemy import text


def update_catalog_photos(db):
    _replace_photos(db, "pharmacy_white_product_photos_20261211", "pharmacy_white_photos.json")
    _replace_photos(db, "pharmacy_hd_product_photos_20261211", "pharmacy_hd_photos.json")
    _replace_photos(db, "pharmacy_studio_jars_20261211", "pharmacy_studio_jars.json")


def _replace_photos(db, key, filename):
    claimed = db.execute(text(
        "INSERT INTO app_cleanup_log (cleanup_key) VALUES (:key) "
        "ON CONFLICT (cleanup_key) DO NOTHING RETURNING cleanup_key"
    ), {"key": key}).scalar()
    if claimed is None:
        return

    manifest = Path(__file__).parent / "assets" / filename
    replacements = json.loads(manifest.read_text(encoding="utf-8"))
    db.execute(text(
        "UPDATE marketplace_products SET image_url = :photo WHERE image_url = :original"
    ), [{"original": original, "photo": photo} for original, photo in replacements.items()])
