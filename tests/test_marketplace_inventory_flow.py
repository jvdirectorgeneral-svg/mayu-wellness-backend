"""Exercise the dashboard and public catalog handlers on an isolated database."""

import os
import sys
import unittest
from types import ModuleType
from types import SimpleNamespace

from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from fastapi import HTTPException

os.environ.setdefault("DATABASE_URL", "sqlite://")

# The isolated handler test does not exercise authentication.  Stubbing this
# dependency also lets the test run with the macOS system Python (3.9), while
# production uses datetime.UTC through the real authentication module.
dependencies = ModuleType("dependencies")
dependencies.get_current_user = dependencies.get_checkout_user = lambda: None
sys.modules.setdefault("dependencies", dependencies)
for module_name, names in {
    "marketing_contacts": ["upsert_marketing_contact"],
    "notification_service": [
        "SHIPPING_CALL_NOTICE", "shipment_notes", "notify_pharmacy_new_order", "add_tracking_history", "mayu_email_header", "notify_customer_order",
        "safe_send_email", "safe_send_push_to_roles", "pharmacy_order_date",
        "notify_pharmacy_purchase_confirmed", "send_pharmacy_order_received_email",
    ],
    "pharmacy_loyalty": [
        "credit_marketplace_order_if_paid",
        "sync_marketplace_loyalty_wallet_after_commit",
    ],
    "doctor_prescribers": [
        "safe_send_doctor_apple_wallet_update_pushes",
        "safe_update_doctor_google_wallet_object",
    ],
}.items():
    module = ModuleType(module_name)
    for name in names:
        setattr(module, name, lambda *args, **kwargs: None)
    sys.modules.setdefault(module_name, module)

import models
from database import Base
from marketplace import (
    StockBalanceInput, StockPoolInput, check_inventory, configure_stock_pool,
    get_admin_products, get_public_products, set_stock_balance,
)


class MarketplaceInventoryFlowTests(unittest.TestCase):
    def test_pharmacy_balance_drives_public_stock_and_mixed_orders(self):
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        tables = [model.__table__ for model in (
            models.MarketplaceCategory, models.MarketplaceProduct,
            models.MarketplaceStockPool, models.MarketplaceStockPresentation,
        )]
        Base.metadata.create_all(engine, tables=tables)
        pharmacy = SimpleNamespace(role="pharmacy_admin", is_active=True,
                                   pharmacy_modules=frozenset({"marketplace"}))
        variants = [
            ("Aceite esencial de Juniper", "5 ml", 1, 5),
            ("Aceite esencial de Juniper — 30 ml", "30 ml", 1, 30),
            ("Cápsulas", "60 cápsulas", 2, 60),
            ("Polvo", "100 g", 3, 100),
            ("Crema", "1 unidad", 4, 1),
        ]
        with Session(engine) as db:
            db.add_all([models.MarketplaceCategory(id=i, name=name) for i, name in
                        enumerate(["Aceites Esenciales", "Cápsulas", "Polvos", "Cosméticos"], 1)])
            db.add_all([models.MarketplaceProduct(id=i, name=name, category_id=category,
                        presentation=label, stock=99, price=10, active=True)
                        for i, (name, label, category, _) in enumerate(variants, 1)])
            db.commit()

            def public_stock():
                return {p["id"]: p["stock"] for p in get_public_products(
                    category_id=None, search=None, db=db)["items"]}

            self.assertEqual(public_stock()[1], 0)
            for unit, ids, balance in (
                ("ml", [1, 2], 300), ("capsule", [3], 125),
                ("g", [4], 350), ("unit", [5], 8),
            ):
                pool_id = configure_stock_pool(StockPoolInput(
                    name=variants[ids[0]-1][0], unit=unit,
                    presentations=[{"product_id": i, "amount": variants[i-1][3]} for i in ids],
                ), db=db, current_user=pharmacy)["id"]
                self.assertEqual(public_stock()[ids[0]], 0)
                set_stock_balance(pool_id, StockBalanceInput(balance=balance),
                                  db=db, current_user=pharmacy)

            self.assertEqual(public_stock(), {1: 60, 2: 10, 3: 2, 4: 3, 5: 8})
            small, large = [db.get(models.MarketplaceProduct, i) for i in (1, 2)]
            with self.assertRaises(HTTPException):
                check_inventory(db, [(small, 1), (large, 10)])
            check_inventory(db, [(small, 2), (large, 1)], consume=True)
            db.commit()
            self.assertEqual((public_stock()[1], public_stock()[2]), (52, 8))
            admin = get_admin_products(db=db, current_user=pharmacy)["items"]
            self.assertEqual(next(p for p in admin if p["id"] == 2)["inventory"]["balance"], 260)
