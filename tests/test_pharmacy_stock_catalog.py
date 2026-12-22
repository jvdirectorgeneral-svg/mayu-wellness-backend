import os
import unittest
from types import SimpleNamespace
os.environ.setdefault('DATABASE_URL','sqlite://')
from fastapi import HTTPException
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from database import Base
from marketplace import (check_inventory, delete_product, get_admin_products, get_public_products, inventory_stock, product_to_dict, BulkStockInput,
                         set_bulk_stock_balances)
from pharmacy_stock_catalog import migrate_packaged_products, reconcile, family, Pool, Product, Variant
from pharmacy_stock_release import restore_pharmacy_reservation
from marketplace import get_admin_categories, get_public_categories
from reclassify_pharmacy_catalog import migrate_fitocannabinoides, move_fitocannabinoides
from rename_shilajit import migrate_shilajit_name
import models

class CatalogTests(unittest.TestCase):
    def setUp(self):
        engine = create_engine('sqlite://')
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine, tables=[x.__table__ for x in (models.MarketplaceCategory, Product, Variant, Pool)])
        self.db = Session(engine, autoflush=False)
        self.addCleanup(self.db.close)
        self.admin = SimpleNamespace(role='pharmacy_admin', is_active=True,
                                     pharmacy_modules=frozenset({"marketplace"}))
        for k,n in [(1,'Aceites esenciales'),(2,'Polvos'),(3,'Cápsulas'),(4,'Otros')]:
            self.db.add(models.MarketplaceCategory(id=k,name=n))
        self.db.commit()

    def p(self, name, label, cat, stock=99):
        row = Product(name=f'{name} — {label}', presentation=label, category_id=cat, price=2, stock=stock)
        self.db.add(row)
        self.db.flush()
        return row

    def count(self,p,n,old=None):
        set_bulk_stock_balances(BulkStockInput(changes=[dict(id=p.stock_presentation.pool_id,
             kind='pool',expected=old,balance=n)]),self.db,self.admin)

    def fito_categories(self):
        self.db.execute(text("CREATE TABLE app_cleanup_log (cleanup_key TEXT PRIMARY KEY)"))
        self.db.add_all([models.MarketplaceCategory(id=5, name="Fitocannabinoides"),
                         models.MarketplaceCategory(id=14, name="Cápsulas con fitocannabinoides")])
        self.db.commit()

    def test_shilajit_rename_preserves_stock_and_reservation(self):
        self.fito_categories()
        products = [self.p("Shilajit - cápsulas", f"{size} cáp", 3)
                    for size in (30, 60, 90)]
        reconcile(self.db)
        self.db.commit()
        self.count(products[0], 390)
        debits = check_inventory(self.db, [(products[0], 1)], consume=True)
        self.db.commit()
        before = [(p.id, p.price, p.presentation, p.stock_presentation.pool_id,
                   inventory_stock(p)) for p in products]
        migrate_shilajit_name(self.db)
        reconcile(self.db)
        self.db.commit()
        self.assertEqual(before, [(p.id, p.price, p.presentation,
                                   p.stock_presentation.pool_id, inventory_stock(p))
                                  for p in products])
        self.assertTrue(all(p.name.startswith("Shilajit purificado - cápsulas") for p in products))
        self.assertTrue(all(family(p)[0] == p.stock_presentation.pool.catalog_key for p in products))
        self.assertEqual(products[0].stock_presentation.pool.name, "Shilajit purificado - cápsulas")
        restore_pharmacy_reservation(self.db, {"inventory_reserved": True, "inventory_debits": debits})
        self.db.commit()
        self.assertEqual(products[0].stock_presentation.pool.balance, 390)
        new_size = self.p("Shilajit purificado - cápsulas", "120 cáp", 3)
        reconcile(self.db)
        self.assertEqual(new_size.stock_presentation.pool_id, products[0].stock_presentation.pool_id)
        migrate_shilajit_name(self.db)
        self.db.commit()
        self.assertEqual(products[0].stock_presentation.pool.balance, 390)

    def test_fito_families_keep_counts_reservations_and_future_sizes(self):
        self.fito_categories()
        names = ["Magnesio", "Neuro Assistant", "Turmeric", "Urodemanosa", "Inmunoannua", "PEA"]
        products = [self.p(f"{n} + Fitocannabinoides CBD + CBG - cápsulas", f"{size} cáp", 14)
                    for n in names for size in (30, 60, 90)]
        plain = self.p("Turmeric - cápsulas", "30 cáp", 3)
        oil = self.p("Cáñamo CBD + Oil", "30 ml", 5)
        reconcile(self.db)
        for i, p in enumerate(products[::3]):
            p.stock_presentation.pool.balance = 210 + i
        self.db.commit()
        debits = check_inventory(self.db, [(products[0], 1)], consume=True)
        self.db.commit()
        def snapshot(p):
            v = p.stock_presentation
            return (p.id, p.name, p.presentation, p.price, p.stock, p.active, p.image_url,
                    v.pool_id, v.amount, v.pool.balance, v.pool.count_revision, inventory_stock(p))
        before = [snapshot(p) for p in products]
        self.assertEqual(len(move_fitocannabinoides(self.db)), 18)
        self.assertEqual({p.category_id for p in products}, {14})
        migrate_fitocannabinoides(self.db)
        reconcile(self.db)
        self.db.commit()
        self.assertEqual([snapshot(p) for p in products], before)
        self.assertEqual((plain.category_id, oil.category_id), (3, 5))
        self.assertEqual({p.category_id for p in products}, {5})
        self.assertEqual(len({p.stock_presentation.pool_id for p in products}), 6)
        self.assertTrue(all(family(p)[0] == p.stock_presentation.pool.catalog_key for p in products))
        self.assertEqual(get_public_products(category_id=14, db=self.db)["items"], [])
        self.assertEqual(len(get_public_products(category_id=5, db=self.db)["items"]), 19)
        self.assertNotIn(14, {c["id"] for c in get_public_categories(self.db)["items"]})
        self.assertIn(14, {c["id"] for c in get_admin_categories(self.db, self.admin)["items"]})
        restore_pharmacy_reservation(self.db, {"inventory_reserved": True, "inventory_debits": debits})
        self.db.commit()
        self.assertEqual(products[0].stock_presentation.pool.balance, 210)
        new_size = self.p("Magnesio + Fitocannabinoides CBD + CBG - cápsulas", "120 cáp", 5)
        reconcile(self.db)
        self.assertEqual(new_size.stock_presentation.pool_id, products[0].stock_presentation.pool_id)

    def test_fito_matching_archives_and_later_edits(self):
        self.fito_categories()
        other = self.p("Extracto + fitosteroles", "10 g", 14)
        short = self.p("Fórmula +FITOS", "30 cáp", 3)
        retired = self.p("Retirado + Fitocannabinoides", "30 cáp", 14)
        retired.archived_at = retired.created_at
        self.db.commit()
        migrate_fitocannabinoides(self.db)
        self.db.commit()
        self.assertEqual((other.category_id, short.category_id, retired.category_id), (14, 5, 14))
        self.assertIn(14, {c["id"] for c in get_public_categories(self.db)["items"]})
        short.category_id = 3
        self.db.commit()
        migrate_fitocannabinoides(self.db)
        self.db.commit()
        self.assertEqual(short.category_id, 3)

    def test_fito_move_must_not_merge_separate_balances(self):
        self.fito_categories()
        a = self.p("PEA + Fitocannabinoides", "30 cáp", 14)
        b = self.p("PEA + Fitocannabinoides", "60 cáp", 5)
        reconcile(self.db)
        self.db.commit()
        with self.assertRaises(ValueError):
            migrate_fitocannabinoides(self.db)
        self.db.rollback()
        self.assertEqual((a.category_id, b.category_id), (14, 5))
        self.assertNotEqual(a.stock_presentation.pool_id, b.stock_presentation.pool_id)

    def test_remove_one_presentation_with_pending_reservation(self):
        first = self.p("Polvo de prueba", "10 g", 2)
        other = self.p("Polvo de prueba", "20 g", 2)
        hidden = self.p("Otra fórmula", "10 g", 2)
        hidden.active = False
        self.db.commit()
        reconcile(self.db)
        self.db.commit()
        self.count(first, 100)
        debits = check_inventory(self.db, [(first, 2)], consume=True)
        self.db.commit()
        with self.assertRaises(HTTPException) as forbidden:
            delete_product(first.id, self.db, SimpleNamespace(role="member", is_active=True))
        self.assertEqual(forbidden.exception.status_code, 403)
        delete_product(first.id, self.db, self.admin)
        stamp = first.archived_at
        delete_product(first.id, self.db, self.admin)
        self.assertEqual(first.archived_at, stamp)
        self.assertEqual({row["id"] for row in get_admin_products(self.db, self.admin)["items"]}, {other.id, hidden.id})
        self.assertEqual({row["id"] for row in get_public_products(db=self.db)["items"]}, {other.id})
        with self.assertRaises(HTTPException):
            check_inventory(self.db, [(first, 1)], consume=True)
        self.assertEqual(other.stock_presentation.pool.balance, 80)
        restore_pharmacy_reservation(self.db, dict(inventory_reserved=True, inventory_debits=debits))
        self.db.commit()
        self.assertEqual(other.stock_presentation.pool.balance, 100)

    def test_sealed_blends_are_individual_products_and_old_reservations_return_packages(self):
        self.db.add(models.MarketplaceCategory(id=9,name="Mezclas de aceites esenciales"))
        blend = self.p("Sinusitis Plus", "10 ml", 9, stock=0)
        old = Pool(name="Sinusitis Plus", unit="ml", balance=50)
        self.db.add(old)
        self.db.flush()
        blend.stock_presentation = Variant(pool_id=old.id, amount=10)
        self.db.commit()
        legacy = check_inventory(self.db, [(blend, 2)], consume=True)
        self.db.commit()
        migrate_packaged_products(self.db)
        reconcile(self.db)
        self.db.commit()
        self.assertEqual(inventory_stock(blend), 30)
        self.assertIsNone(blend.stock_presentation)
        self.assertEqual(product_to_dict(blend)["presentation"], "1 unidad de 10 ml")
        self.assertEqual(product_to_dict(blend, admin=True)["presentation"], "10 ml")
        restore_pharmacy_reservation(self.db, dict(inventory_reserved=True, inventory_debits=legacy))
        self.db.commit()
        self.assertEqual(inventory_stock(blend), 32)
        after = check_inventory(self.db, [(blend, 2)], consume=True)
        self.assertEqual(after, [dict(kind="product", id=blend.id, amount=2, unit="unit")])
        self.db.commit()
        self.assertEqual(inventory_stock(blend), 30)
        with self.assertRaises(HTTPException):
            set_bulk_stock_balances(BulkStockInput(changes=[dict(kind="pool", id=old.id,expected=30,balance=40)]), self.db,self.admin)
        set_bulk_stock_balances(BulkStockInput(changes=[dict(kind="product", id=blend.id,expected=30,balance=17)]), self.db,self.admin)
        migrate_packaged_products(self.db)
        self.assertEqual(inventory_stock(blend), 17)
        new = self.p("Otra mezcla", "10 ml", 9, stock=8)
        oil = self.p("Lavanda", "10 ml", 1)
        reconcile(self.db)
        self.db.commit()
        self.assertIsNone(new.stock_presentation)
        self.assertEqual(oil.stock_presentation.pool.unit, "ml")

    def test_blend_count_entered_as_packages_keeps_exact_count(self):
        self.db.add(models.MarketplaceCategory(id=9,name="Mezclas de aceites esenciales"))
        blend = self.p("Juntiva", "10 ml", 9, stock=0)
        pool = Pool(name="Juntiva", unit="ml", balance=10)
        self.db.add(pool)
        self.db.flush()
        blend.stock_presentation = Variant(pool_id=pool.id, amount=10)
        self.db.commit()
        migrate_packaged_products(self.db)
        self.db.commit()
        self.assertEqual(inventory_stock(blend), 10)
        check_inventory(self.db, [(blend, 2)], consume=True)
        self.db.commit()
        self.assertEqual(inventory_stock(blend), 8)

    def test_chocolate_and_cosmetics_use_entered_piece_counts(self):
        self.db.add_all([models.MarketplaceCategory(id=15, name="Alimentos funcionales"),
                         models.MarketplaceCategory(id=16, name="Cosméticos")])
        examples = [
            (284, "Chocomedical", 15, "50 gr", "g", 50, 108),
            (285, "Chocomedical + Melena de León", 15, "50 gr", "g", 50, 102),
            (87, "Urea 10% + Coloidal Antifugyx", 16, "50 gr", "g", 50, 0),
            (287, "Cannacutis Care · Belleza radiante", 16, "30 ml", "ml", 30, 7),
            (288, "Cannawell · Ungüento tópico", 16, "50 gr", "g", 50, None),
        ]
        historical = []
        for sku, name, cat, size, unit, amount, balance in examples:
            product = Product(id=sku, name=f"{name} — {size}", presentation=size, category_id=cat, price=5, stock=3)
            pool = Pool(name=name, unit=unit, balance=balance, catalog_key=str(sku))
            self.db.add_all([product, pool])
            self.db.flush()
            product.stock_presentation = Variant(pool_id=pool.id, amount=amount)
            if sku in (284, 287):
                historical.append(dict(kind="pool", id=pool.id, unit=unit, amount=2 * amount))
        self.db.commit()
        adjacent = self.p("Otro cosmético a granel", "50 gr", 16)
        migrate_packaged_products(self.db)
        reconcile(self.db)
        self.db.commit()
        for sku, name, _, size, _, _, balance in examples:
            product = self.db.get(Product, sku)
            public = product_to_dict(product)
            admin = product_to_dict(product, admin=True)
            self.assertEqual((public["name"], public["presentation"], public["stock_unit"]),
                             (f"{name} — 1 unidad", "1 unidad", "unit"))
            self.assertEqual(public["stock"], 3 if balance is None else balance)
            self.assertEqual((admin["presentation"], admin["stock_unit"]), (size, "unit"))
            self.assertNotIn("inventory", admin)
        self.assertEqual(adjacent.stock_presentation.pool.unit, "g")
        restore_pharmacy_reservation(self.db, dict(inventory_reserved=True, inventory_debits=historical))
        self.db.commit()
        chocolate, cosmetic = (self.db.get(Product, sku) for sku in (284, 287))
        self.assertEqual((chocolate.stock, cosmetic.stock), (110, 9))
        debits = check_inventory(self.db, [(chocolate, 2), (cosmetic, 1)], consume=True)
        self.db.commit()
        self.assertEqual([(d["unit"], d["amount"]) for d in debits], [("unit", 2), ("unit", 1)])
        migrate_packaged_products(self.db)
        reconcile(self.db)
        self.db.commit()
        self.assertEqual((chocolate.stock, cosmetic.stock), (108, 8))
        self.assertEqual(self.db.get(Product, 285).stock, 102)
        with self.assertRaises(HTTPException):
            check_inventory(self.db, [(self.db.get(Product, 87), 1)], consume=True)

    def test_counts_remain_available_until_validated_and_then_shared(self):
        a,b,c=[self.p('D3 Plus 10,000 UI', f'{size} cáp',3) for size in (30,60,90)]
        other=self.p('D3 Plus 5,000 UI','30 cáp',3)
        powder=self.p('D3 Plus 10,000 UI','30 gr',2)
        reconcile(self.db); reconcile(self.db); self.db.commit()
        admin=get_admin_products(self.db,self.admin)['items']
        rows=[i['inventory'] for i in admin if i['id'] in {a.id,b.id,c.id}]
        self.assertEqual(len({r['id'] for r in rows}),1)
        self.assertTrue(all(r['pending_count'] and r['balance'] is None and r['reference_balance']==99 for r in rows))
        self.assertEqual([inventory_stock(p) for p in (a,b,c)], [99]*3)
        old_debits=check_inventory(self.db,[(b,2)],consume=True); self.db.commit()
        self.assertEqual(inventory_stock(b),97)
        self.count(a,300)
        check_inventory(self.db,[(b,2)],consume=True); self.db.commit()
        self.assertEqual(b.stock_presentation.pool.balance,180)
        self.assertEqual([inventory_stock(p) for p in (a,b,c)], [6,3,2])
        restore_pharmacy_reservation(self.db,dict(inventory_reserved=True,inventory_debits=old_debits))
        self.db.commit()
        self.assertEqual(b.stock_presentation.pool.balance,300)
        with self.assertRaises(HTTPException):
            check_inventory(self.db,[(a,6),(b,3)],consume=True)
        self.assertEqual(b.stock_presentation.pool.balance,300)
        self.assertEqual(inventory_stock(other),99); self.assertEqual(inventory_stock(powder),99)

    def test_ml_grams_different_stock_and_manual_balance(self):
        a=self.p('Lavanda','10 ml',1); b=self.p('Lavanda','30 ml',1,20)
        c=self.p('Palo Santo','10 ml',1)
        g=self.p('Polvo A','50 gr',2); h=self.p('Polvo A','100 gr',2,11)
        tea=self.p('Té','10 fundas',4)
        pool=Pool(name='Palo Santo',unit='ml',balance=317); self.db.add(pool);self.db.flush()
        c.stock_presentation=Variant(pool_id=pool.id,amount=10)
        reconcile(self.db);self.db.commit()
        self.assertEqual(inventory_stock(a),0)
        self.assertEqual(inventory_stock(c),31)
        self.assertIsNone(a.stock_presentation.pool.opening_reference)
        self.assertIsNone(tea.stock_presentation)
        self.assertEqual(inventory_stock(h),11)
        d=check_inventory(self.db,[(g,1)],consume=True);self.db.commit()
        restore_pharmacy_reservation(self.db,dict(inventory_reserved=True,inventory_debits=d));self.db.commit()
        self.assertEqual(inventory_stock(g),99)
        self.count(a,100);self.count(g,350)
        changes=check_inventory(self.db,[(a,1),(g,1),(h,2)],consume=True);self.db.commit()
        self.assertEqual((a.stock_presentation.pool.balance,g.stock_presentation.pool.balance),(90,100))
        self.assertEqual(c.stock_presentation.pool.balance,317)
        restore_pharmacy_reservation(self.db,dict(inventory_reserved=True,inventory_debits=changes));self.db.commit()
        self.assertEqual((a.stock_presentation.pool.balance,g.stock_presentation.pool.balance),(100,350))
        self.count(a,0,old=100)
        self.assertEqual(inventory_stock(b),0)
        with self.assertRaises(HTTPException): self.count(a,99)
        self.assertIsNone(family(tea))

    def test_partially_configured_pool_preserves_both_sales_until_next_count(self):
        old=self.p('Extracto A','30 ml',4,11); pending=self.p('Extracto A','10 ml',4,99)
        pool=Pool(name='Extracto A',unit='ml',balance=105)
        self.db.add(pool);self.db.flush()
        old.stock_presentation=Variant(pool_id=pool.id,amount=30)
        reconcile(self.db);self.db.commit()
        self.assertEqual(pending.stock_presentation.pool_id,pool.id)
        self.assertEqual((inventory_stock(old),inventory_stock(pending)),(3,99))
        debits=check_inventory(self.db,[(pending,2)],consume=True); self.db.commit()
        self.assertEqual(pool.balance,105)
        self.count(old,310,105)
        self.assertEqual((inventory_stock(old),inventory_stock(pending)),(10,31))
        restore_pharmacy_reservation(self.db,dict(inventory_reserved=True,inventory_debits=debits))
        self.db.commit()
        self.assertEqual(pool.balance,330)
