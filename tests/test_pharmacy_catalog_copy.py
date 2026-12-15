import json
from pathlib import Path
import unittest

from sqlalchemy import create_engine, text

from pharmacy_catalog_copy import (
    BENEFITS, DESCRIPTION, PREVIOUS_BENEFITS, PREVIOUS_DESCRIPTION, update_beta_glucan_copy,
    update_fitocannabinoides_copy,
)


class CatalogCopyTests(unittest.TestCase):
    def setUp(self):
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        self.db = self.enterContext(engine.begin())
        self.db.execute(text("CREATE TABLE app_cleanup_log (cleanup_key TEXT PRIMARY KEY)"))
        self.db.execute(text("""
            CREATE TABLE marketplace_products (
                id INTEGER PRIMARY KEY, name TEXT, category_id INTEGER, archived_at TIMESTAMP,
                description TEXT, benefits TEXT, price REAL, stock INTEGER, updated_at TIMESTAMP,
                active BOOLEAN NOT NULL DEFAULT TRUE
            )
        """))
        self.db.execute(text("""
            INSERT INTO marketplace_products
                (id, name, category_id, archived_at, description, benefits, price, stock, updated_at) VALUES
                (:id, :name, 13, NULL, :description, :benefits, :price, 17, NULL)
        """), [
            dict(id=pid, name=f"Beta glucano - cápsulas — {size} cáp",
                 description=PREVIOUS_DESCRIPTION, benefits=PREVIOUS_BENEFITS, price=size/4)
            for pid, size in ((258, 30), (259, 60), (260, 90), (958, 30))
        ])

    def rows(self):
        return self.db.execute(text("SELECT * FROM marketplace_products ORDER BY id")).mappings().all()

    def test_fitocannabinoides_concentrations_by_formula(self):
        file = Path(__file__).resolve().parents[1] / "assets" / "pharmacy_fitocannabinoides_20261215.json"
        formulas = json.loads(file.read_text(encoding="utf-8"))
        self.assertEqual(len(formulas), 17)
        by_id = {}
        for formula in formulas.values():
            for sku in formula["variants"]:
                self.assertNotIn(int(sku), by_id)
                by_id[int(sku)] = formula["description"]
        expected = {57, 58, 59, 71, 72, 73, 75, 76, 77, 282} | set(range(261, 279)) | set(range(289, 310))
        self.assertEqual(set(by_id), expected)
        self.assertEqual({i for i, d in by_id.items() if "0,005" in d}, {75, 76, 77, 282})
        for i in (75, 76, 77, 282):
            self.assertIn("THC 0,005 % (menor al 1 %)", by_id[i])
        for i in range(289, 292):
            self.assertIn("cannabigerol (CBG) al 10 %", by_id[i])
            self.assertIn("CBG aislado", by_id[i])
        for i in range(292, 310):
            concentration = (4, 10, 20)[((i - 292) // 3) % 3]
            self.assertIn(f"al {concentration} %", by_id[i])
            self.assertEqual("THC 0 %" in by_id[i], i >= 301)

    def test_fitocannabinoides_only_description_once(self):
        original = "Extracto oleoso de CBG (cannabigerol) aislado al 10%."
        self.db.execute(text("""
            INSERT INTO marketplace_products (id, name, category_id, description, benefits, price, stock)
            VALUES (:id, :name, 5, :description, 'Conservar', 38, 10)
        """), [dict(id=i, name=f"CBG Cannabigerol aislado 10% - extracto oleoso — {size} ml",
                    description=original) for i, size in [(289, 10), (290, 20), (291, 30), (989, 10)]])
        self.db.execute(text("UPDATE marketplace_products SET description='Texto nuevo' WHERE id=290"))
        self.db.execute(text("UPDATE marketplace_products SET archived_at=CURRENT_TIMESTAMP WHERE id=291"))
        before = self.rows()
        update_fitocannabinoides_copy(self.db)
        for old, new in zip(before, self.rows()):
            if old.id == 289:
                self.assertEqual({k for k in old if old[k] != new[k]}, {"description", "updated_at"})
                self.assertIn("CBG aislado", new.description)
            else:
                self.assertEqual(old, new)
        self.db.execute(text("UPDATE marketplace_products SET description=:old WHERE id=289"), {"old": original})
        restored = self.rows()
        update_fitocannabinoides_copy(self.db)
        self.assertEqual(self.rows(), restored)

    def test_only_three_capsule_presentations_once(self):
        before = self.rows()
        update_beta_glucan_copy(self.db)
        after = self.rows()
        self.assertEqual(before[3], after[3])
        for old, new in zip(before[:3], after[:3]):
            self.assertEqual({k for k in old if old[k] != new[k]}, {"description", "benefits", "updated_at"})
            self.assertEqual((new.description, new.benefits), (DESCRIPTION, BENEFITS))
        self.assertIn("Saccharomyces cerevisiae", DESCRIPTION)
        self.assertIn("natural killer (NK)", BENEFITS)
        self.assertNotRegex((DESCRIPTION + BENEFITS).lower(), "cerveza|panadería|microbiota|hongos|cabello|uñas|antioxidante")
        self.db.execute(text("UPDATE marketplace_products SET description=:d, benefits=:b WHERE id=258"),
                        dict(d=PREVIOUS_DESCRIPTION, b=PREVIOUS_BENEFITS))
        restored = self.rows()
        update_beta_glucan_copy(self.db)
        self.assertEqual(restored, self.rows())

    def test_respect_manual_edits_archived_and_reassigned_ids(self):
        self.db.execute(text("UPDATE marketplace_products SET benefits='Edición de Farmacia' WHERE id=258"))
        self.db.execute(text("UPDATE marketplace_products SET archived_at=CURRENT_TIMESTAMP WHERE id=259"))
        self.db.execute(text("UPDATE marketplace_products SET name='Otro producto' WHERE id=260"))
        before = self.rows()
        update_beta_glucan_copy(self.db)
        self.assertEqual(before, self.rows())
