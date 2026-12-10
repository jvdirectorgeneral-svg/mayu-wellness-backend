import os, json, unittest
os.environ.setdefault("DATABASE_URL","sqlite://")
from sqlalchemy import create_engine,text
from sqlalchemy.orm import Session
from database import Base
import models
from pharmacy_stock_catalog import reconcile,Pool,Product,Variant
from pharmacy_stock_launch import initialize_real_inventory,was_test,KEY
from marketplace import inventory_stock, check_inventory

class LaunchTest(unittest.TestCase):
    def test_backup_once_and_keep_real_count_after_restarts(self):
        e=create_engine("sqlite://")
        self.addCleanup(e.dispose)
        Base.metadata.create_all(e,tables=[m.__table__ for m in (Product,Pool,Variant,models.MarketplaceCategory,models.MarketplaceOrder,models.MembershipPayment)])
        with Session(e) as db:
            db.execute(text('CREATE TABLE app_cleanup_log(cleanup_key VARCHAR PRIMARY KEY,details TEXT)'))
            db.add(models.MarketplaceCategory(id=3,name='Polvos'))
            p=Product(id=1,name='Fibra — 50 gr',presentation='50 gr',price=1,stock=99,category_id=3)
            u=Product(id=2,name='Bolsa',presentation='1 bolsa',price=2,stock=6,category_id=3)
            db.add_all([p,u]);reconcile(db);db.commit()
            db.add(models.MembershipPayment(id=17,user_id=1,provider='payphone',payment_type='marketplace_pharmacy',amount=1,status='pending'))
            db.commit()
            self.assertTrue(initialize_real_inventory(db))
            db.commit()
            self.assertEqual((inventory_stock(p),u.stock,p.stock),(0,0,0))
            self.assertTrue(was_test(db,payment_id=17))
            self.assertFalse(was_test(db,payment_id=18))
            self.assertEqual(json.loads(db.execute(text('SELECT details FROM app_cleanup_log WHERE cleanup_key=:k'),{'k':KEY}).scalar())['products'],[[1,99],[2,6]])
            p.stock_presentation.pool.balance=220;db.commit()
            self.assertFalse(initialize_real_inventory(db))
            check_inventory(db,[(p,2)],consume=True);db.commit()
            self.assertEqual(p.stock_presentation.pool.balance,120)
