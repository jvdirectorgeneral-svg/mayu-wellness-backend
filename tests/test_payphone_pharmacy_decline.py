"""Synthetic PayPhone cart reservations. No provider requests, email, or production data."""
import asyncio
import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from datetime import datetime

os.environ.setdefault("DATABASE_URL", "sqlite://")
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import models
from database import Base
from marketplace import check_inventory
from routers import payphone as api


class PharmacyDeclineTests(unittest.TestCase):
    def setUp(self):
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine, tables=[cls.__table__ for cls in (
            models.MarketplaceCategory, models.MarketplaceProduct, models.MarketplaceStockPresentation,
            models.MarketplaceStockPool, models.MembershipPayment, models.MarketplaceOrder)])
        self.db = db = Session(engine, autoflush=False)
        self.addCleanup(db.close)
        self.admin = SimpleNamespace(id=5, role="pharmacy_admin", is_active=True,
                                     pharmacy_modules=frozenset({"pharmacy_admin"}))
        db.add_all([models.MarketplaceCategory(id=1, name="Aceites esenciales"),
                    models.MarketplaceCategory(id=2, name="Alimentos funcionales"),
                    models.MarketplaceStockPool(id=1, unit="ml", name="Aceite", balance=100)])
        for i in range(1, 4):
            db.add(models.MarketplaceProduct(id=i, name=f"Demo {i}", category_id=2 if i==3 else 1, stock=9, price=1))
            if i < 3:
                db.add(models.MarketplaceStockPresentation(product_id=i, pool_id=1, amount=5 if i==1 else 30))
        db.commit()
        self.lines = [(db.get(models.MarketplaceProduct, i), q) for i, q in [(1,2),(2,1),(3,1),(3,2)]]
        self.items = [{"product_id": p.id, "quantity": n} for p,n in self.lines]

    def payment(self, *, legacy=False, reserved=True, status="created"):
        market={"items":self.items}
        if reserved:
            market["inventory_reserved"] = True
            debits=check_inventory(self.db,self.lines,consume=True)
            if not legacy:
                market["inventory_debits"]=debits
        p=models.MembershipPayment(user_id=5, provider="payphone", payment_type="marketplace_pharmacy",
            amount=10, status=status, payment_reference="DEMO-1", paypal_order_id="DEMO-1",
            raw_payload=json.dumps({"previous_payload":json.dumps({"marketplace":market})}))
        self.db.add(p)
        self.db.commit()
        return p

    def balances(self):
        return (self.db.get(models.MarketplaceStockPool,1).balance,self.db.get(models.MarketplaceProduct,3).stock)

    def decline(self,p):
        return api.admin_decline_pharmacy_payphone_payment(p.id,self.db,self.admin)

    def test_release_once_and_remove_from_pending(self):
        p=self.payment()
        self.assertEqual(self.balances(), (60,6))
        self.assertTrue(self.decline(p)["inventory_released"])
        self.assertEqual(self.balances(), (100,9))
        self.assertTrue(self.decline(p)["already_declined"])
        self.assertEqual(self.balances(), (100,9))
        queue = api.list_pending_pharmacy_payphone_payments(self.db,self.admin)
        self.assertEqual(queue["total"], 0)
        self.assertEqual(queue["declined"], [{"reference": "DEMO-1"}])
        self.assertEqual(queue["expired"], [])
        self.assertEqual(self.db.query(models.MarketplaceOrder).count(),0)
        with self.assertRaises(HTTPException) as exc:
            api.admin_confirm_pharmacy_payphone_payment(p.id,self.db,self.admin)
        self.assertEqual(exc.exception.status_code,409)

    def test_legacy_reserved_and_old_link_without_reservation(self):
        p=self.payment(legacy=True)
        self.assertTrue(self.decline(p)["inventory_released"])
        self.assertEqual(self.balances(), (100,9))

    def test_link_without_reservation_does_not_increase_inventory(self):
        p=self.payment(reserved=False)
        self.assertFalse(self.decline(p)["inventory_released"])
        self.assertEqual(self.balances(), (100,9))

    def test_conflict_changes_neither_status_nor_stock(self):
        p=self.payment()
        self.db.get(models.MarketplaceStockPool,1).balance=None
        self.db.commit()
        with self.assertRaises(HTTPException) as ctx: self.decline(p)
        self.assertEqual(ctx.exception.status_code,409)
        self.assertEqual(self.balances(),(None,6))
        self.assertEqual(p.status,"created")

    def test_paid_or_non_authorized_cannot_release(self):
        p=self.payment()
        with self.assertRaises(HTTPException) as ctx:
            api.admin_decline_pharmacy_payphone_payment(p.id,self.db,SimpleNamespace(role="member",is_active=True))
        self.assertEqual(ctx.exception.status_code,403)
        for status in ("paid","verified"):
            p.status=status
            self.db.commit()
            with self.assertRaises(HTTPException) as ctx: self.decline(p)
            self.assertEqual(ctx.exception.status_code,409)
        p.status="pending"; p.paid_at=datetime.utcnow(); self.db.commit()
        with self.assertRaises(HTTPException): self.decline(p)
        self.assertEqual(self.balances(),(60,6))

    def test_late_callbacks_cannot_reopen_or_fulfill(self):
        p=self.payment()
        self.decline(p)
        for state in ("pending","approved","pending"):
            asyncio.run(api.payphone_webhook({"clientTransactionId":"DEMO-1","status":state},self.db))
        with patch.object(api,"confirm_payphone_button_transaction",return_value={"status":"approved"}):
            response=api.payphone_response(1,"DEMO-1",db=self.db)
            self.assertIn("payphone=review",response.headers["location"])
        with self.assertRaises(HTTPException):
            api.confirm_marketplace_payphone_payment(api.PayphoneConfirmRequest(clientTransactionId="DEMO-1"),self.db)
        self.assertEqual(p.status,"not_confirmed")
        self.assertIn("approval_after_decline",json.loads(p.raw_payload))
        self.assertEqual(self.balances(),(100,9))
        self.assertEqual(self.db.query(models.MarketplaceOrder).count(),0)
