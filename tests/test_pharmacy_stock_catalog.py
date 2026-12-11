import os
import unittest
from types import SimpleNamespace
os.environ.setdefault('DATABASE_URL','sqlite://')
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from database import Base
from marketplace import (check_inventory, get_admin_products, inventory_stock, product_to_dict, BulkStockInput,
                         set_bulk_stock_balances)
from pharmacy_stock_catalog import migrate_packaged_blends, reconcile, family, Pool, Product, Variant
from pharmacy_stock_release import restore_pharmacy_reservation
import models

class CatalogTests(unittest.TestCase):
    def setUp(self):
        engine = create_engine('sqlite://')
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine, tables=[x.__table__ for x in (models.MarketplaceCategory, Product, Variant, Pool)])
        self.db = Session(engine, autoflush=False)
        self.addCleanup(self.db.close)
        self.admin = SimpleNamespace(role='pharmacy_admin', is_active=True)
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
        migrate_packaged_blends(self.db)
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
        migrate_packaged_blends(self.db)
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
        migrate_packaged_blends(self.db)
        self.db.commit()
        self.assertEqual(inventory_stock(blend), 10)
        check_inventory(self.db, [(blend, 2)], consume=True)
        self.db.commit()
        self.assertEqual(inventory_stock(blend), 8)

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
