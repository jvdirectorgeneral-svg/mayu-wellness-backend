import os
import unittest
from urllib.parse import urlsplit

os.environ.setdefault("DATABASE_URL", "sqlite://")

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from database import Base
from marketplace import get_public_products, product_to_dict, router
from models import MarketplaceCategory, MarketplaceProduct, MarketplaceStockPool, MarketplaceStockPresentation
from pharmacy_public_oils import public_listing
from pharmacy_stock_catalog import reconcile


class PublicOilTests(unittest.TestCase):
    def setUp(self):
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine, tables=[model.__table__ for model in (
            MarketplaceCategory, MarketplaceProduct, MarketplaceStockPool, MarketplaceStockPresentation,
        )])
        self.db = self.enterContext(Session(engine))
        self.db.add(MarketplaceCategory(id=5, name="Fitocannabinoides"))
        for sku in range(292, 310):
            size = f"{(sku - 292) % 3 * 10 + 10} ml"
            percent = (4, 10, 20)[(sku - 292) // 3 % 3]
            kind = f"Full Spectrum {percent}%" if sku < 301 else f"Aislado {percent}% · 0% THC"
            self.db.add(MarketplaceProduct(
                id=sku, category_id=5, presentation=size, active=True, price=sku/10,
                name=f"CBD Cannabidiol {kind} - extracto oleoso — {size}", description="Original",
                stock=30, image_url="https://mayuwellnesclub.com/fotos-productos/30d7a27d1e86da8087ff6525.webp"
            ))
        self.db.flush()
        reconcile(self.db)
        for pool in self.db.query(MarketplaceStockPool):
            pool.balance = 120
        self.db.commit()

    def test_six_distinct_groups_without_inventory_changes(self):
        rows = get_public_products(db=self.db)["items"]
        self.assertEqual(len(rows), 18)
        groups = {}
        pools = set()
        for row in rows:
            sku = row["id"]
            product = self.db.get(MarketplaceProduct, sku)
            percent = (4, 10, 20)[(sku - 292) // 3 % 3]
            kind = "Full Spectrum" if sku < 301 else "Aislado · 0% THC"
            name = f"Cáñamo {percent}% {kind}"
            self.assertEqual(row["name"], name+" — "+product.presentation)
            self.assertEqual(row["short_description"], f"Cáñamo Oil (CBD {percent}%)")
            groups.setdefault(name, set()).add(row["presentation"])
            self.assertEqual(row["stock"], 120 // int(product.presentation.split()[0]))
            self.assertEqual(row["price"], product.price)
            self.assertEqual(row["description"], "Original")
            pools.add(product.stock_presentation.pool_id)
            admin = product_to_dict(product, admin=True)
            self.assertTrue(admin["name"].startswith("CBD Cannabidiol"))
            self.assertIsNone(admin["short_description"])
            self.assertEqual(admin["image_url"], product.image_url)
        self.assertEqual(len(pools), 6)
        self.assertEqual(len(groups), 6)
        self.assertTrue(all(sizes == {"10 ml", "20 ml", "30 ml"} for sizes in groups.values()))
        self.assertFalse(self.db.dirty)

    def test_search_and_exclusions(self):
        def search(term, cat=None):
            return {p["id"] for p in get_public_products(search=term, category_id=cat, db=self.db)["items"]}
        self.assertEqual(search("cáñamo 4%"), {292,293,294,301,302,303})
        self.assertEqual(search("Cáñamo Oil (CBD 20%)"), {298,299,300,307,308,309})
        self.assertEqual(len(search("CBD Cannabidiol")), 18)
        self.assertFalse(search("Cáñamo", 7))
        self.db.get(MarketplaceProduct, 292).active = False
        self.assertEqual(search("Cáñamo 4% Full Spectrum"), {293,294})
        original = product_to_dict(self.db.get(MarketplaceProduct, 293))
        for patch in (dict(id=282), dict(id=289), dict(presentation="5 ml"), dict(category_id=7),
                      dict(name="CBG Aislado 10% — 20 ml")):
            row = {**original, **patch}
            self.assertEqual(public_listing(row.copy()), row)
        original.update(image_url="new.webp", short_description="Manual")
        result = public_listing(original.copy())
        self.assertEqual(result["image_url"], "new.webp")
        self.assertEqual(result["short_description"], "Manual")

    def test_photo_route(self):
        app = FastAPI()
        app.include_router(router)
        with TestClient(app) as client:
            from pharmacy_public_oils import LABELS, PHOTO_BASE
            photos = set()
            for sku, label in LABELS.items():
                row = product_to_dict(self.db.get(MarketplaceProduct, sku))
                row["image_url"] = label.original_photo
                url = public_listing(row)["image_url"]
                self.assertTrue(url.startswith(PHOTO_BASE + "/canamo-"))
                self.assertNotIn("cbd", url)
                photos.add(url)
            self.assertEqual(len(photos), 6)
            contents = set()
            for url in photos:
                response = client.get(urlsplit(url).path)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.headers["content-type"], "image/webp")
                self.assertEqual(response.headers["access-control-allow-origin"], "*")
                self.assertEqual(response.content[8:12], b"WEBP")
                contents.add(response.content)
            self.assertEqual(len(contents), 6)
            self.assertEqual(client.get(urlsplit(PHOTO_BASE).path + "/other.webp").status_code, 404)
