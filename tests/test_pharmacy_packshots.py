import os
import unittest
from urllib.parse import urlsplit

os.environ.setdefault("DATABASE_URL", "sqlite://")

from fastapi import FastAPI
from fastapi.testclient import TestClient

from marketplace import router
from pharmacy_packshots import PHOTO_BASE, PHOTOS, _REPLACEMENTS, public_listing


class CatalogPhotoTests(unittest.TestCase):
    def test_only_approved_products_change_photo(self):
        ids = {i + n for i in (71, 75, 165, 261, 264, 273, 276, 289) for n in range(3)}
        ids.update((282, 283, 286))
        self.assertEqual({sku for sku, _, _ in _REPLACEMENTS}, ids)
        self.assertEqual(len(_REPLACEMENTS), 27)
        self.assertEqual(len(PHOTOS), 11)
        for (sku, category, photo), filename in _REPLACEMENTS.items():
            row = dict(id=sku, category_id=category, image_url=photo, stock=7, name="Envase", price=18)
            self.assertEqual(public_listing(row.copy()), {**row, "image_url": f"{PHOTO_BASE}/{filename}"})
            for other in (dict(category_id=1), dict(image_url="new.webp"), dict(image_url=None),
                          *(dict(id=i) for i in (284, 285, 287, 288)), *(dict(id=i) for i in range(292, 310))):
                original = {**row, **other}
                self.assertEqual(public_listing(original.copy()), original)

    def test_decorative_leaves_only_when_the_original_photo_matches(self):
        for sku, category, original, new in (
            (282, 5, "899b32315649da23929479c4", "canamo-oil-30"),
            (283, 15, "4005720451c149ddfac4a4b6", "gummies-40"),
            (286, 15, "0ccf2851e64179008d30ec43", "cannabrain-tea"),
        ):
            row = dict(id=sku, category_id=category,
                       image_url=f"https://mayuwellnesclub.com/fotos-productos/{original}.webp")
            self.assertEqual(public_listing(row.copy())["image_url"], f"{PHOTO_BASE}/{new}.webp")
            for other in (282, 283, 286):
                if other != sku:
                    changed = {**row, "id": other}
                    self.assertEqual(public_listing(changed.copy()), changed)

    def test_public_route_only_serves_the_approved_webp_files(self):
        app = FastAPI()
        app.include_router(router)
        path = urlsplit(PHOTO_BASE).path
        with TestClient(app) as client:
            contents = set()
            for photo in PHOTOS:
                response = client.get(f"{path}/{photo}")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.headers["content-type"], "image/webp")
                self.assertEqual(response.headers["access-control-allow-origin"], "*")
                self.assertEqual(response.content[8:12], b"WEBP")
                contents.add(response.content)
            self.assertEqual(len(contents), 11)
            for other in ("other.webp", "canamo-4-full-spectrum.webp", "marketplace.py"):
                self.assertEqual(client.get(f"{path}/{other}").status_code, 404)
