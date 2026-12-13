"""Local-only order lifecycle tests. No provider, email or stock service is contacted."""
import asyncio
import json
import os
import unittest
from pharmacy_checkout_privacy import VERSION
from types import SimpleNamespace
from unittest.mock import patch
os.environ.setdefault("DATABASE_URL", "sqlite://")
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
import marketplace as market
import marketplace_paypal as fulfillment
import models
from routers import payphone as pay

class ManualPayments(unittest.TestCase):
    def setUp(self):
        eng = create_engine("sqlite://")
        self.addCleanup(eng.dispose)
        for cls in (models.MarketplaceCategory,models.MarketplaceProduct,models.MarketplaceStockPool,
                    models.MarketplaceStockPresentation,models.MarketplaceOrder,models.MarketplaceOrderItem,
                    models.MarketplaceOrderTrackingHistory,models.MembershipPayment):
            cls.__table__.create(eng)
        self.db = self.enterContext(Session(eng, autoflush=False))
        self.admin = SimpleNamespace(id=3,role="pharmacy_admin", is_active=True)
        self.buyer = SimpleNamespace(id=8,role="customer",is_active=True)
        self.stockroom = SimpleNamespace(id=4, role="pharmacy_logistics",is_active=True)
        self.db.add(models.MarketplaceCategory(id=2,name="Ficticia"))
        self.db.add(models.MarketplaceProduct(id=1,name="Prueba",category_id=2,price=3,stock=15))
        self.db.commit()
        for mod, attr in ((market,"upsert_marketing_contact"),(market,"send_marketplace_order_received_email"),
              (market,"notify_customer_order"),(market,"safe_send_push_to_roles"),(pay,"safe_send_push_to_roles"),
              (fulfillment,"safe_send_push_to_roles"),(fulfillment,"upsert_marketing_contact")):
            self.enterContext(patch.object(mod,attr))
        self.team_wa=self.enterContext(patch.object(market,"notify_pharmacy_new_order"))
        self.team_card=self.enterContext(patch.object(pay,"notify_pharmacy_new_order"))
        self.mail_wa=self.enterContext(patch.object(market,"notify_pharmacy_purchase_confirmed"))
        self.mail_card=self.enterContext(patch.object(pay,"notify_pharmacy_purchase_confirmed"))

    def wa(self, owner=True):
        result = market.create_marketplace_order(market.MarketplaceOrderCreate(checkout_privacy_version=VERSION, checkout_total_cents=1000, city="Cayambe, Pichincha",
            items=[{"product_id":1,"quantity":2}],customer_name="Prueba",customer_phone="000",
            customer_email="demo@example.invalid"), self.db, self.buyer if owner else None)
        row = self.db.get(models.MarketplaceOrder, result["order"]["id"])
        self.assertEqual(json.loads(row.raw_payment_payload)["marketplace"]["checkout_privacy"]["version"], VERSION)
        self.assertEqual((row.total, result["order"]["shipping_fee"]), (10, 4))
        self.assertIn("Envío: $4.00 USD", row.whatsapp_message)
        return result["order"]["id"]

    def act(self, id, state, **kw):
        return market.update_order_by_pharmacy_admin(id,market.MarketplaceOrderAdminUpdate(
            status=state,shipping_notes="Prueba de operación",**kw),self.db,self.admin)["order"]

    def stock(self):
        return self.db.get(models.MarketplaceProduct,1).stock

    def test_holiday_prices_match_both_channels_and_survive_manual_confirmation(self):
        from pharmacy_offers import CHRISTMAS
        for sku, price in [(284, 4.57), (285, 4.5), (282, 37.01)]:
            self.db.add(models.MarketplaceProduct(id=sku, name=f"Prueba {sku}", category_id=2, price=price, stock=25))
        self.db.commit()
        for module in (market, pay):
            self.enterContext(patch.object(module, "active_offers", return_value=CHRISTMAS))
            self.enterContext(patch.object(module, "validate_member_discount_code", return_value={
                "discount_code":"TEST","discount_percent":10,"user":self.buyer}))
        common = dict(checkout_privacy_version=VERSION, checkout_total_cents=3911, discount_code="TEST",
            city="Cayambe, Pichincha", items=[{"product_id":284,"quantity":2},
            {"product_id":282,"quantity":1},{"product_id":284,"quantity":2}])
        result = market.create_marketplace_order(market.MarketplaceOrderCreate(
            customer_name="Prueba",customer_phone="000",**common), self.db, self.buyer)
        whatsapp = self.db.get(models.MarketplaceOrder, result["order"]["id"])
        self.assertEqual((whatsapp.total,whatsapp.subtotal,whatsapp.discount_amount),(39.11,39.57,0.46))
        self.assertIn("$14.57 USD",whatsapp.whatsapp_message)
        with patch.object(pay,"payphone_headers"), patch.object(pay,"PAYPHONE_STORE_ID","fake"), patch.object(
                pay,"send_pharmacy_order_received_email"), patch.object(pay,"send_pharmacy_payphone_request_alert"), patch.object(
                pay,"resolve_marketplace_buyer_user",return_value=SimpleNamespace(id=8,name="Demo",phone="000",email="demo@example.invalid")):
            cart=pay.build_marketplace_payphone_payment(pay.PayphoneMarketplaceCartRequest(
                buyer_name="Prueba",buyer_phone="000",**common), self.db,buyer_account_id=8)
        self.assertEqual(cart["amount"],39.11)
        with patch.object(pay,"create_payphone_link",return_value={"link":"https://example.invalid/pay"}):
            pay.start_pharmacy_reservation(cart["payment_id"],cart["payment_url"].split("#")[1],self.db)
        self.db.get(models.MarketplaceProduct,284).price=8
        self.db.commit()
        with patch.object(fulfillment,"credit_marketplace_order_if_paid",return_value=None):
            pay.admin_confirm_pharmacy_payphone_payment(cart["payment_id"],self.db,self.admin)
        card=self.db.query(models.MarketplaceOrder).filter_by(payment_method="payphone").one()
        self.assertEqual((card.subtotal, card.total, card.discount_amount),(39.57,39.11,0.46))
        for order in [card,whatsapp]:
            self.assertEqual(sorted(i.total_snapshot for i in order.items),[14.57,25])
            self.assertEqual(json.loads(order.raw_payment_payload)["marketplace"]["offer_cents"],{"282":2500,"284":1000})
        self.assertEqual(self.db.get(models.MarketplaceProduct,284).stock,17)
        self.assertEqual(self.db.get(models.MarketplaceProduct,282).stock,23)

    def test_stale_coordinated_delivery_quote_never_creates_orders_or_consumes_inventory(self):
        for city in ("Santa Cruz, Galápagos", "San Cristobal, Galápagos"):
            common = dict(city=city, address="Calle de prueba", checkout_privacy_version=VERSION,
                          items=[{"product_id": 1, "quantity": 8}], checkout_total_cents=2400)
            whatsapp = market.MarketplaceOrderCreate(customer_name="Prueba", customer_phone="000", **common)
            card = pay.PayphoneMarketplaceCartRequest(buyer_name="Prueba", buyer_phone="000", **common)
            for handler, payload in ((market.create_marketplace_order, whatsapp),
                                     (pay.build_marketplace_payphone_payment, card)):
                with self.subTest(city=city, channel=handler.__name__), self.assertRaises(HTTPException) as exc:
                    handler(payload, self.db)
                self.assertEqual(exc.exception.status_code, 409)
        self.assertEqual(self.stock(), 15)
        self.assertEqual(self.db.query(models.MarketplaceOrder).count(), 0)
        self.assertEqual(self.db.query(models.MembershipPayment).count(), 0)
        self.team_wa.assert_not_called()
        self.team_card.assert_not_called()

    def test_coordinated_delivery_charges_five_and_accepts_both_channels(self):
        common = dict(city="Santa Cruz, Galápagos", address="Sector de prueba",
                      checkout_privacy_version=VERSION, items=[{"product_id": 1, "quantity": 7}],
                      checkout_total_cents=2600)
        whatsapp = market.create_marketplace_order(market.MarketplaceOrderCreate(
            customer_name="Prueba", customer_phone="000", **common), self.db, self.buyer)["order"]
        with patch.object(pay, "payphone_headers"), patch.object(pay, "PAYPHONE_STORE_ID", "fake"), \
                patch.object(pay, "send_pharmacy_order_received_email"), \
                patch.object(pay, "send_pharmacy_payphone_request_alert"), \
                patch.object(pay, "resolve_marketplace_buyer_user", return_value=self.buyer):
            self.buyer.name, self.buyer.phone, self.buyer.email = "Prueba", "000", "demo@example.invalid"
            card = pay.build_marketplace_payphone_payment(pay.PayphoneMarketplaceCartRequest(
                buyer_name="Prueba", buyer_phone="000", buyer_email=self.buyer.email, **common),
                self.db, buyer_account_id=self.buyer.id)
        self.assertEqual((whatsapp["total"], whatsapp["shipping_fee"]), (26, 5))
        self.assertIn("Envío: $5.00 USD", whatsapp["whatsapp_message"])
        self.assertEqual((card["amount"], card["shipping_fee"]), (26, 5))
        self.assertEqual(self.stock(), 1)

    def test_outside_coverage_accepts_only_whatsapp_and_preserves_sector(self):
        common = dict(city="Fuera de cobertura: Sector de prueba, Guayas", address="Calle de prueba",
                      items=[{"product_id": 1, "quantity": 7}], checkout_total_cents=2600,
                      checkout_privacy_version=VERSION)
        card = pay.PayphoneMarketplaceCartRequest(buyer_name="Prueba", buyer_phone="000", **common)
        with self.assertRaises(HTTPException) as refused:
            pay.build_marketplace_payphone_payment(card, self.db)
        self.assertEqual(refused.exception.status_code, 422)
        self.assertEqual(self.stock(), 15)
        self.assertEqual(self.db.query(models.MembershipPayment).count(), 0)
        order = market.create_marketplace_order(market.MarketplaceOrderCreate(
            customer_name="Prueba", customer_phone="000", **common), self.db, self.buyer)["order"]
        self.assertEqual((order["shipping_fee"], order["total"], order["city"]), (5, 26, common["city"]))
        self.assertIn("confirmen la entrega", order["whatsapp_message"])
        self.assertEqual(self.stock(), 8)

    def test_test_order_cancellation_never_credits_new_physical_inventory(self):
        from sqlalchemy import text
        from pharmacy_stock_catalog import reconcile
        from pharmacy_stock_launch import initialize_real_inventory
        db=self.db
        order_id=self.wa()
        product=db.get(models.MarketplaceProduct,1)
        product.presentation='60 cáp'
        db.execute(text("CREATE TABLE app_cleanup_log (cleanup_key VARCHAR PRIMARY KEY, details TEXT)"))
        reconcile(db);db.commit()
        initialize_real_inventory(db);db.commit()
        pool=product.stock_presentation.pool
        self.assertEqual(pool.balance,0)
        self.act(order_id,'cancelled')
        self.assertEqual(pool.balance,0)
        market.set_stock_balance(pool.id,market.StockBalanceInput(balance=180),db,self.admin)
        live=self.wa()
        self.assertEqual(pool.balance,60)
        self.act(live,'cancelled')
        self.assertEqual(pool.balance,180)

    def test_whatsapp_manual_cancellation_and_ownership(self):
        i=self.wa()
        self.assertEqual(market.get_marketplace_order(i,self.db,self.buyer)["payment_status"],"pending")
        self.assertEqual(market.get_admin_orders(self.db,self.stockroom)["items"],[])
        with self.assertRaises(HTTPException):
            market.get_marketplace_order(i,self.db,SimpleNamespace(id=9,role="customer"))
        guest=self.wa(False)
        with self.assertRaises(HTTPException):
            market.get_marketplace_order(guest,self.db,self.buyer)
        self.assertEqual(self.stock(),11)
        for _ in range(2):
            self.assertEqual(self.act(i,"cancelled")["payment_status"],"not_confirmed")
        self.assertEqual(self.stock(),13)
        self.mail_wa.assert_not_called()
        with self.assertRaises(HTTPException): self.act(i,"admin_approved",payment_status="paid")

    def test_manual_shipped_return_and_refund_require_separate_decisions(self):
        for restock in (True,False):
            start=self.stock()
            i=self.wa()
            for _ in range(2): self.act(i,"admin_approved",payment_status="paid")
            self.assertTrue(any(o["id"]==i for o in market.get_admin_orders(self.db,self.stockroom)["items"]))
            for state,info in (("prepared",{}),("shipped",{"carrier":"Prueba","tracking_number":"TEST","tracking_url":"https://example.invalid/guia"})):
                market.update_order_by_pharmacy_logistics(i,market.MarketplaceOrderLogisticsUpdate(status=state,**info),self.db,self.stockroom)
            with self.assertRaises(HTTPException): self.act(i,"cancelled")
            with self.assertRaises(HTTPException): self.act(i,"returned")
            for _ in range(2): self.assertEqual(self.act(i,"returned",restock_return=restock)["payment_status"],"refund_pending")
            with self.assertRaises(HTTPException): self.act(i,"refunded")
            for _ in range(2): self.assertEqual(self.act(i,"refunded",refund_reference="TEST-ref")["payment_status"],"refunded")
            self.assertEqual(self.stock(),start if restock else start-2)
        self.assertEqual(self.mail_wa.call_count,2)
        self.assertEqual(self.team_wa.call_count,2)
        self.team_card.assert_not_called()

    def test_payphone_only_operator_can_move_the_order_and_credit_once(self):
        with patch.object(pay,"payphone_headers"), patch.object(pay,"PAYPHONE_STORE_ID","fake"), patch.object(
              pay,"send_pharmacy_order_received_email"), patch.object(pay,"send_pharmacy_payphone_request_alert"), patch.object(
              pay,"resolve_marketplace_buyer_user",return_value=SimpleNamespace(id=8,name="Demo",phone="000",email="demo@example.invalid")):
            cart=pay.build_marketplace_payphone_payment(pay.PayphoneMarketplaceCartRequest(checkout_privacy_version=VERSION, checkout_total_cents=1000, city="Cayambe, Pichincha", buyer_name="Demo",
                 buyer_phone="000",buyer_email="demo@example.invalid",items=[{"product_id":1,"quantity":2}]),self.db,buyer_account_id=8)
        self.team_card.assert_called_once()
        self.assertEqual((cart["shipping_fee"], cart["amount"]), (4, 10))
        ref=cart["clientTransactionId"]
        p=self.db.get(models.MembershipPayment,cart["payment_id"])
        with patch.object(pay,"create_payphone_link",return_value={"link":"https://example.invalid/pay"}):
            pay.start_pharmacy_reservation(p.id,cart["payment_url"].split("#")[1],self.db)
        for status in ("approved","pending"):
            asyncio.run(pay.payphone_webhook({"clientTransactionId":ref,"status":status},self.db))
        with patch.object(pay,"confirm_payphone_button_transaction",return_value={"status":"approved","transactionId":"TEST"}):
            response=pay.payphone_response(123,ref,db=self.db)
        self.assertIn("Pago en revisión",response.body.decode())
        self.assertEqual(self.db.query(models.MarketplaceOrder).count(),0)
        self.mail_card.assert_not_called()
        with self.assertRaises(HTTPException): pay.confirm_marketplace_payphone_payment(pay.PayphoneConfirmRequest(clientTransactionId=ref),self.db)
        self.db.get(models.MarketplaceProduct,1).price=5
        self.db.commit()
        with self.assertRaises(HTTPException):
            pay.admin_confirm_pharmacy_payphone_payment(p.id,self.db,self.stockroom)
        for _ in range(2): pay.admin_confirm_pharmacy_payphone_payment(p.id,self.db,self.admin)
        o=self.db.query(models.MarketplaceOrder).one()
        self.assertEqual((o.status,o.total,o.buyer_account_id,self.stock()),("admin_approved",10,8,13))
        self.mail_card.assert_called_once()
        self.team_card.assert_called_once()
        self.assertEqual(json.loads(o.raw_payment_payload)["marketplace"]["checkout_privacy"]["version"], VERSION)
        public=pay.confirm_marketplace_payphone_payment(pay.PayphoneConfirmRequest(clientTransactionId=ref),self.db)
        self.assertEqual(public["pharmacy_fulfillment"],{"marketplace_order_code":o.order_code})
        for _ in range(2): self.assertEqual(self.act(o.id,"cancelled")["payment_status"],"refund_pending")
        self.assertEqual(self.stock(),15)
        with self.assertRaises(HTTPException): pay.admin_confirm_pharmacy_payphone_payment(p.id,self.db,self.admin)
        self.act(o.id,"refunded",refund_reference="TEST-ref")
        self.assertEqual(self.stock(),15)
