import unittest

from sqlalchemy import create_engine, text

from pharmacy_catalog_copy import (
    BENEFITS, DESCRIPTION, PREVIOUS_BENEFITS, PREVIOUS_DESCRIPTION, update_beta_glucan_copy,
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
                description TEXT, benefits TEXT, price REAL, stock INTEGER, updated_at TIMESTAMP
            )
        """))
        self.db.execute(text("""
            INSERT INTO marketplace_products VALUES
                (:id, :name, 13, NULL, :description, :benefits, :price, 17, NULL)
        """), [
            dict(id=pid, name=f"Beta glucano - cápsulas — {size} cáp",
                 description=PREVIOUS_DESCRIPTION, benefits=PREVIOUS_BENEFITS, price=size/4)
            for pid, size in ((258, 30), (259, 60), (260, 90), (958, 30))
        ])

    def rows(self):
        return self.db.execute(text("SELECT * FROM marketplace_products ORDER BY id")).mappings().all()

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
