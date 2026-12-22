import asyncio
import json
import os
import unittest
from pharmacy_checkout_privacy import VERSION
from contextlib import ExitStack
from datetime import timedelta
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch
os.environ.setdefault("DATABASE_URL", "sqlite://")

from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
import models
from database import Base
from routers import payphone as api
from routers.payphone import create_payphone_link
import pharmacy_payment_window as window


class CheckoutWindowTests(unittest.TestCase):
    def setUp(self):
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        self.sessions = sessionmaker(bind=engine, autoflush=False)
        Base.metadata.create_all(engine, tables=[c.__table__ for c in (
            models.MarketplaceCategory, models.MarketplaceProduct, models.MarketplaceStockPool,
            models.MarketplaceStockPresentation, models.MembershipPayment, models.MarketplaceOrder)])
        self.db = self.sessions()
        self.addCleanup(self.db.close)
        self.db.add_all([
            models.MarketplaceCategory(id=1, name="Aceites"),
            models.MarketplaceCategory(id=2, name="Alimentos funcionales"),
            models.MarketplaceProduct(id=1, name="Aceite de prueba", category_id=1, stock=0,price=2),
            models.MarketplaceStockPool(id=1,name="Aceite",unit="ml",balance=100),
            models.MarketplaceStockPresentation(product_id=1,pool_id=1,amount=10),
            models.MarketplaceProduct(id=2,name="Producto de prueba",category_id=2,stock=7,price=3),
        ])
        self.db.commit()
        self.user = SimpleNamespace(id=1,name="Demo",phone="000",email="demo@example.invalid",role="pharmacy_admin",is_active=True,
                                    pharmacy_modules=frozenset({"pharmacy_admin"}))
        st = self.enterContext(ExitStack())
        for name in ("notify_pharmacy_new_order","send_pharmacy_order_received_email","send_pharmacy_payphone_request_alert","payphone_headers"):
            st.enter_context(patch.object(api,name,return_value={}))
        st.enter_context(patch.object(api,"resolve_marketplace_buyer_user",return_value=self.user))
        st.enter_context(patch.object(api,"PAYPHONE_STORE_ID","fake"))
        self.provider=st.enter_context(patch.object(api,"create_payphone_link",return_value={"link":"https://example.invalid/pay"}))
        self.cart=api.build_marketplace_payphone_payment(api.PayphoneMarketplaceCartRequest(checkout_privacy_version=VERSION, checkout_total_cents=1700, city="Cayambe, Pichincha",
            buyer_name="Demo", buyer_phone="000", buyer_email="demo@example.invalid",
            items=[{"product_id":1,"quantity":2},{"product_id":2,"quantity":3}]),self.db)
        self.id=self.cart["payment_id"]
        self.p=self.db.get(models.MembershipPayment,self.id)
        self.at=self.p.created_at
        self.key=urlsplit(self.cart["payment_url"]).fragment
        self.ref=self.cart["clientTransactionId"]

    def balances(self):
        self.db.expire_all()
        return self.db.get(models.MarketplaceProduct,2).stock,self.db.get(models.MarketplaceStockPool,1).balance

    def sweep(self,seconds):
        return window.sweep(api.restore_pharmacy_reservation,sessions=self.sessions,now=self.at+timedelta(seconds=seconds))

    def start_link(self):
        self.provider.return_value = {"link": "https://example.invalid/pay", "sent_body": {
            "oneTime": True, "expireIn": 1, "clientTransactionId": self.ref}}
        with patch.object(window, "utcnow", return_value=self.at):
            self.start_response = api.start_pharmacy_reservation(self.id, self.key, self.db)

    def reconcile(self, seconds, response):
        with patch.object(api.requests, "get") as get:
            get.return_value.status_code = 200
            get.return_value.json.return_value = response
            result = api.reconcile_due_pharmacy_payment(self.sessions, self.at + timedelta(seconds=seconds))
        self.db.expire_all()
        return result

    def sale(self, **changes):
        return {**{"statusCode": 2, "transactionStatus": "Canceled", "amount": 1700,
                   "clientTransactionId": self.ref, "transactionId": 123, "currency": "USD"}, **changes}


    def enable_handoff(self):
        import marketplace as market
        import marketplace_paypal as fulfillment
        for cls in (models.MarketplaceOrderItem, models.MarketplaceOrderTrackingHistory):
            cls.__table__.create(self.db.get_bind())
        for mod, attr in [(market, "notify_customer_order"),(market,"credit_marketplace_order_if_paid"),
                          (market,"credit_marketplace_doctor_if_paid"),(market,"upsert_marketing_contact"),
                          (api,"notify_pharmacy_purchase_confirmed"),(fulfillment,"credit_marketplace_order_if_paid"),
                          (fulfillment,"credit_marketplace_doctor_if_paid")]:
            self.enterContext(patch.object(mod, attr, return_value=None))
        self.mail = self.enterContext(patch.object(market,"notify_pharmacy_purchase_confirmed"))
        self.lookup = self.enterContext(patch.object(api, "provider_sale_outcome",return_value=("provider_failed", ["123"])))
        self.start_link()

    def transfer(self):
        return api.continue_via_whatsapp(self.id, self.key, self.db)

    def approve(self, order, cancel=False):
        import marketplace as market
        data = market.MarketplaceOrderAdminUpdate(status="cancelled" if cancel else "admin_approved",
            payment_status=None if cancel else "paid", shipping_notes="Verificación de prueba")
        return market.update_order_by_pharmacy_admin(order.id,data,self.db,self.user)

    def test_return_only_owner_can_continue(self):
        from types import SimpleNamespace
        from http.cookies import SimpleCookie
        self.enable_handoff()
        self.reconcile(30,self.sale())
        cookie = SimpleCookie(self.start_response.headers["set-cookie"])["mayu_return"]
        self.assertTrue(cookie["httponly"] and cookie["secure"])
        self.assertEqual(cookie["path"],f"/payphone/response/{self.id}/whatsapp")
        for cookies in ({},{"mayu_return":"unrelated"}):
            response = api.continue_after_return(self.id,SimpleNamespace(cookies=cookies),self.db)
            self.assertNotIn(b"Producto de prueba",response.body)
            self.assertEqual(self.db.query(models.MarketplaceOrder).count(),0)
        owned = SimpleNamespace(cookies={"mayu_return":cookie.value})
        self.assertEqual(api.continue_after_return(self.id,owned,self.db).status_code,303)
        self.assertEqual(self.transfer().status_code,303)
        self.assertEqual(self.db.query(models.MarketplaceOrder).count(),1)
        self.assertEqual(self.balances(),(4,80))

    def test_transfer_same_reference_once_and_confirm_manually(self):
        import marketplace as market
        self.enable_handoff()
        with self.assertRaises(HTTPException):
            api.continue_via_whatsapp(self.id, "otra", self.db)
        self.assertEqual(self.transfer().status_code,409)
        self.assertEqual(self.db.query(models.MarketplaceOrder).count(),0)
        self.reconcile(30,self.sale())
        self.assertTrue(api.pharmacy_reservation_status(self.id,self.key,self.db)["can_transfer"])
        for _ in range(2):
            response = self.transfer()
            self.assertEqual(response.status_code,303)
            location = urlsplit(response.headers['location'])
            self.assertEqual((location.scheme,location.netloc,location.path),("https","wa.me","/593960245139"))
            message = parse_qs(location.query)['text'][0]
            for expected in (self.ref, "USD 17.00", "2 × Aceite de prueba","3 × Producto de prueba"):
                self.assertIn(expected,message)
            self.assertNotIn(self.key,message)
            self.assertNotIn('demo@example.invalid',message)
        self.assertEqual(self.balances(), (4,80))
        order = self.db.query(models.MarketplaceOrder).one()
        self.assertEqual((order.order_code,order.payment_status,order.payment_method,order.admin_verified),(self.ref,"pending","whatsapp",False))
        self.assertEqual(api.list_pending_pharmacy_payphone_payments(self.db,self.user)['items'],[])
        staff=SimpleNamespace(id=7,role="pharmacy_logistics",is_active=True,
                              pharmacy_modules=frozenset({"pharmacy_logistics"}))
        self.assertFalse(market.get_admin_orders(self.db,staff)['items'])
        self.assertTrue(market.get_admin_orders(self.db,self.user)['items'][0]['continued_from_payphone'])
        for f in [api.admin_confirm_pharmacy_payphone_payment,api.admin_decline_pharmacy_payphone_payment]:
            with self.assertRaises(HTTPException):
                f(self.id,self.db,self.user)
        self.assertTrue(api.pharmacy_reservation_status(self.id,self.key,self.db)["whatsapp_pending"])
        self.assertNotIn("example.invalid/pay",api.start_pharmacy_reservation(self.id,self.key,self.db).headers["location"])
        self.reconcile(4300,self.sale())
        self.assertEqual(self.balances(),(4,80))
        self.mail.assert_not_called()
        self.approve(order)
        self.approve(order)
        self.mail.assert_called_once()
        self.assertEqual(self.transfer().status_code,409)
        self.assertEqual(api.pharmacy_reservation_status(self.id,self.key,self.db)['outcome'],"paid")
        self.assertEqual(len(market.get_admin_orders(self.db,staff)['items']),1)
        self.assertEqual(self.balances(),(4,80))

    def test_released_then_requested_rechecks_inventory_and_cancel_restores_once(self):
        self.enable_handoff()
        self.reconcile(4300,self.sale())
        self.assertEqual(self.balances(),(7,100))
        product=self.db.get(models.MarketplaceProduct,2)
        product.stock=1
        self.db.commit()
        self.assertEqual(self.transfer().status_code,409)
        self.assertEqual(self.db.query(models.MarketplaceOrder).count(),0)
        product.stock=7
        self.db.commit()
        self.assertEqual(self.transfer().status_code,303)
        self.assertEqual(self.balances(),(4,80))
        order=self.db.query(models.MarketplaceOrder).one()
        self.approve(order,cancel=True)
        self.approve(order,cancel=True)
        self.assertEqual(self.balances(),(7,100))
        self.assertEqual(self.transfer().status_code,409)
        self.assertFalse(api.pharmacy_reservation_status(self.id,self.key,self.db)['whatsapp_pending'])
        self.mail.assert_not_called()

    def test_late_approval_blocks_whatsapp_and_never_duplicates_order(self):
        self.enable_handoff()
        self.reconcile(20,self.sale())
        self.assertEqual(self.transfer().status_code,303)
        order=self.db.query(models.MarketplaceOrder).one()
        self.lookup.return_value=None
        with self.assertRaises(HTTPException): self.approve(order)
        self.lookup.return_value=("provider_review",["123","456"])
        with self.assertRaises(HTTPException): self.approve(order)
        self.mail.assert_not_called()
        self.assertEqual((order.payment_status,order.payment_method),("provider_review","payphone"))
        self.assertEqual(self.transfer().status_code,409)
        api.admin_confirm_pharmacy_payphone_payment(self.id,self.db,self.user)
        self.assertEqual((order.payment_status,order.payment_method),("paid","payphone"))
        self.assertEqual(self.db.query(models.MarketplaceOrder).count(),1)
        self.assertEqual(self.balances(),(4,80))

    def test_network_outage_does_not_authorize_a_transfer_or_a_manual_payment(self):
        self.enable_handoff()
        self.reconcile(30,self.sale())
        self.lookup.return_value = None
        self.assertEqual(self.transfer().status_code,409)
        self.assertEqual(self.db.query(models.MarketplaceOrder).count(),0)
        self.lookup.return_value = ("provider_failed", ["123"])
        self.assertEqual(self.transfer().status_code,303)
        order=self.db.query(models.MarketplaceOrder).one()
        self.lookup.return_value = None
        with self.assertRaises(HTTPException):
            self.approve(order)
        self.assertFalse(order.admin_verified)
        self.assertEqual(self.balances(),(4,80))
        self.mail.assert_not_called()

    def test_no_transfer_for_unverified_or_approved(self):
        self.enable_handoff()
        self.reconcile(1,self.sale())
        for outcome in (None,("provider_review",["123","456"])):
            self.lookup.return_value=outcome
            self.assertEqual(self.transfer().status_code,409)
        self.assertFalse(api.pharmacy_reservation_status(self.id,self.key,self.db)['can_transfer'])
        self.assertEqual(self.db.query(models.MarketplaceOrder).count(),0)
        self.assertEqual(self.balances(),(4,80))

    def test_confirmed_decline_releases_once_after_last_possible_retry(self):
        self.start_link()
        self.reconcile(1, self.sale())
        self.assertEqual(api.pharmacy_reservation_status(self.id, self.key, self.db)["outcome"], "declined")
        self.assertEqual(self.balances(), (4,80))
        self.assertIn("Error de compra", api.payphone_response(123, self.ref, db=self.db).body.decode())
        self.reconcile(4261, self.sale())
        self.assertEqual(self.p.status, "not_confirmed")
        self.assertEqual(self.balances(), (7,100))
        self.assertFalse(self.reconcile(4800, self.sale()))
        self.assertTrue(api.admin_decline_pharmacy_payphone_payment(self.id,self.db,self.user)["already_declined"])
        self.assertEqual(self.balances(), (7,100))

    def test_advisor_handoff_does_not_create_orders_or_repeat_stock_debit(self):
        def status():
            return api.pharmacy_reservation_status(self.id, self.key, self.db)

        def message(result):
            url = urlsplit(result["advisor_url"])
            self.assertEqual((url.scheme, url.netloc, url.path), ("https", "wa.me", "/593960245139"))
            body = parse_qs(url.query)["text"][0]
            self.assertIn(self.ref, body)
            self.assertIn("USD 17.00", body)
            for private in [self.key, "demo@example.invalid", "/reservas/", "example.invalid/pay"]:
                self.assertNotIn(private, body)
            return body

        with self.assertRaises(HTTPException):
            api.pharmacy_reservation_status(self.id, "invalid", self.db)
        self.assertIsNone(status()["advisor_url"])
        self.start_link()
        self.assertIsNone(status()["advisor_url"])
        pending = api.payphone_response(123, self.ref, db=self.db).body.decode()
        self.assertNotIn("wa.me", pending)
        self.assertNotIn("QR", pending)
        self.reconcile(1, self.sale())
        self.assertTrue(status()["retryable_decline"])
        self.assertIn("QR", message(status()))
        self.assertIn("WhatsApp", message(status()))
        public = api.payphone_response(123, self.ref, db=self.db).body.decode()
        self.assertIn("Continuar por WhatsApp", public)
        self.assertNotIn(self.key, public)
        self.assertNotIn("17.00", public)
        self.assertEqual(self.balances(), (4,80))
        self.assertEqual(self.db.query(models.MarketplaceOrder).count(), 0)
        self.reconcile(4261, self.sale())
        self.assertFalse(status()["retryable_decline"])
        self.assertIn("disponibilidad", message(status()))
        self.assertEqual(self.balances(), (7,100))
        api.record_late_payment(self.db, self.p, 321)
        self.assertIsNone(status()["advisor_url"])
        self.assertNotIn("Continuar por WhatsApp", api.payphone_response(123, self.ref, db=self.db).body.decode())

    def test_no_payment_offer_after_debit_or_review(self):
        self.start_link()
        self.reconcile(1, self.sale())
        self.reconcile(40, self.sale(statusCode=3, transactionStatus="Approved", transactionId=456))
        self.assertEqual(self.p.status, "provider_review")
        self.assertIsNone(api.pharmacy_reservation_status(self.id,self.key,self.db)["advisor_url"])
        self.assertNotIn("wa.me", api.payphone_response(123, self.ref, db=self.db).body.decode())

    def test_ambiguous_or_mismatched_receipt_preserves_reservation(self):
        self.start_link()
        for i, response in enumerate(({}, self.sale(clientTransactionId="another"),
                self.sale(amount=1800), self.sale(currency="EUR"), self.sale(storeId="different"),
                self.sale(transactionId=None), self.sale(statusCode=1), self.sale(transactionStatus="Approved"),
                [self.sale(), self.sale(statusCode=1, transactionStatus="Pending")])):
            self.reconcile(4300 + i * 310, response)
            self.assertEqual(self.p.status, "pending")
        self.assertEqual(self.balances(), (4,80))

    def test_retry_approved_before_link_closes_stays_for_manual_confirmation(self):
        self.start_link()
        self.reconcile(1, self.sale())
        self.reconcile(4261, [self.sale(), self.sale(statusCode=3, transactionStatus="Approved", transactionId=456)])
        self.assertEqual(self.p.status, "provider_review")
        self.assertEqual(self.db.query(models.MarketplaceOrder).count(), 0)
        self.assertEqual(self.balances(), (4,80))

    def test_manual_release_during_provider_lookup_cannot_double_credit(self):
        self.start_link()
        def already_declined(*args):
            api.admin_decline_pharmacy_payphone_payment(self.id, self.db, self.user)
            return "provider_failed", ["123"]
        with patch.object(api, "provider_sale_outcome", side_effect=already_declined):
            api.reconcile_due_pharmacy_payment(self.sessions, self.at + timedelta(minutes=80))
        self.assertEqual(self.balances(), (7,100))
        self.assertEqual(self.p.status, "not_confirmed")

    def test_expired_test_reservation_adds_nothing_after_launch(self):
        from sqlalchemy import text
        from pharmacy_stock_launch import initialize_real_inventory
        self.db.execute(text("CREATE TABLE app_cleanup_log (cleanup_key VARCHAR PRIMARY KEY, details TEXT)"))
        initialize_real_inventory(self.db); self.db.commit()
        self.assertEqual(self.sweep(900),1)
        self.assertEqual(self.balances(),(0,0))
        self.db.refresh(self.p)
        self.assertFalse(json.loads(self.p.raw_payload)["pharmacy_expiry"]["inventory_released"])

    def test_abandon_then_expire_once_without_browser_or_admin(self):
        self.assertEqual(self.balances(), (4,80))
        self.assertTrue(self.key)
        self.provider.assert_not_called()
        self.assertNotIn('example.invalid/pay',json.dumps(self.cart))
        self.assertNotIn(self.key,self.p.raw_payload)
        self.assertEqual(self.sweep(899),0)
        self.assertEqual(self.sweep(900),1)
        self.assertEqual(self.sweep(1800),0)
        self.assertEqual(self.balances(),(7,100))
        self.assertEqual(self.p.status,window.EXPIRED)
        self.assertEqual(self.db.query(models.MarketplaceOrder).count(),0)
        queue=api.list_pending_pharmacy_payphone_payments(self.db,self.user)
        self.assertEqual(queue["items"],[])
        self.assertEqual(queue["expired"][0]["reference"],self.ref)
        self.assertEqual(api.pharmacy_reservation_status(self.id,self.key,self.db)["title"],"Orden rechazada")
        with self.assertRaises(HTTPException):
            api.admin_confirm_pharmacy_payphone_payment(self.id,self.db,self.user)
        self.assertTrue(api.admin_decline_pharmacy_payphone_payment(self.id,self.db,self.user)["already_declined"])

    def test_reading_is_not_an_attempt_and_keys_are_checked(self):
        api.pharmacy_reservation_page(self.id)
        with self.assertRaises(HTTPException): api.start_pharmacy_reservation(self.id,"bad",self.db)
        self.assertTrue(api.pharmacy_reservation_status(self.id,self.key,self.db)["can_start"])
        self.assertEqual(self.p.status,window.WAITING)
        self.provider.assert_not_called()

    def test_return_guidance_stays_in_mayu_and_payphone_gets_original_request(self):
        html = api.pharmacy_reservation_page(self.id).body.decode()
        self.assertLess(html.index("vuelve a la pestaña de Mayu"), html.index("<button"))
        self.assertNotIn("WhatsApp", html)
        self.provider.assert_not_called()
        self.provider.side_effect = create_payphone_link
        with patch.object(api.requests, "post") as post:
            post.return_value.status_code = 200
            post.return_value.json.return_value = "https://example.invalid/pay"
            result = api.start_pharmacy_reservation(self.id, self.key, self.db)
            self.assertEqual(result.headers["location"], "https://example.invalid/pay")
            post.assert_called_once()
            self.assertTrue(post.call_args.args[0].endswith("/Links"))
            body = post.call_args.kwargs["json"]
        self.assertEqual(body, {
            "amount": 1700, "amountWithoutTax": 1700, "amountWithTax": 0,
            "tax": 0, "service": 0, "tip": 0, "currency": "USD",
            "reference": "Mayu Marketplace Farmacia - 2 productos",
            "clientTransactionId": self.ref, "storeId": "fake",
            "additionalData": "Mayu Marketplace Farmacia - 2 productos",
            "oneTime": True, "expireIn": 1, "isAmountEditable": False,
        })
        self.assertEqual(self.balances(), (4, 80))

    def test_waiting_reservation_with_long_description_uses_original_reference_on_retry(self):
        payload = json.loads(self.p.raw_payload)
        payload["checkout_window"]["description"] = (
            "Farmacia Mayu - 2 productos. Al terminar o si falla el pago, vuelve a la pestaña de Mayu."
        )
        self.p.raw_payload = json.dumps(payload)
        self.db.commit()
        self.provider.side_effect = create_payphone_link
        with patch.object(api.requests, "post") as post:
            post.return_value.status_code = 400
            post.return_value.text = "private provider response"
            with self.assertLogs(api.__name__, level="WARNING") as logs:
                failed = api.start_pharmacy_reservation(self.id, self.key, self.db)
            self.assertIn("HTTP 400", str(logs.output))
            self.assertNotIn("private provider response", str(logs.output))
            self.assertNotIn(self.key, str(logs.output))
            self.assertEqual(failed.status_code, 503)
            self.assertIn("Continuar por WhatsApp con una asesora", failed.body.decode())
            self.assertEqual(self.p.status, window.WAITING)
            post.assert_called_once()
            request = post.call_args.kwargs["json"]
            self.assertEqual(request["reference"], "Mayu Marketplace Farmacia - 2 productos")
            self.assertEqual(request["additionalData"], request["reference"])
            self.assertEqual(request["clientTransactionId"], self.ref)
            post.return_value.status_code = 200
            post.return_value.json.return_value = "https://example.invalid/original"
            for _ in range(2):
                result = api.start_pharmacy_reservation(self.id, self.key, self.db)
                self.assertEqual(result.status_code, 303)
                self.assertEqual(result.headers["location"], "https://example.invalid/original")
            self.assertEqual(post.call_count, 2)
            self.assertEqual(post.call_args.kwargs["json"], request)
        self.assertEqual(self.balances(), (4, 80))
        self.assertEqual(self.db.query(models.MarketplaceOrder).count(), 0)

    def test_no_link_or_timeout_shows_help_without_creating_another_request(self):
        self.provider.side_effect = create_payphone_link
        with patch.object(api.requests, "post") as post:
            post.return_value.status_code = 200
            post.return_value.json.return_value = {}
            for error in (None, api.requests.Timeout()):
                post.reset_mock()
                post.side_effect = error
                with self.assertLogs(api.__name__, level="WARNING"):
                    result = api.start_pharmacy_reservation(self.id, self.key, self.db)
                post.assert_called_once()
                self.assertEqual(result.status_code, 503)
                self.assertIn("https://wa.me/593960245139?text=", result.body.decode())
                self.assertEqual(self.p.status, window.WAITING)
                self.assertEqual(self.balances(), (4, 80))

    def test_attempt_before_deadline_survives_worker_and_is_idempotent(self):
        with patch.object(window,"utcnow",return_value=self.at+timedelta(seconds=899)):
            for _ in range(2):
                r=api.start_pharmacy_reservation(self.id,self.key,self.db)
                self.assertEqual((r.status_code,r.headers["location"]),(303,"https://example.invalid/pay"))
        self.assertEqual(self.provider.call_count,1)
        self.assertEqual(self.sweep(3600),0)
        self.assertEqual(self.balances(),(4,80))
        self.assertTrue(api.pharmacy_reservation_status(self.id,self.key,self.db)["started"])

    def test_click_at_deadline_before_worker_cannot_issue_link(self):
        with patch.object(window,"utcnow",return_value=self.at+timedelta(minutes=15)):
            r=api.start_pharmacy_reservation(self.id,self.key,self.db)
        self.assertEqual(r.headers["location"],self.cart["payment_url"])
        self.assertEqual(self.balances(),(7,100))
        self.assertEqual(self.sweep(901),0)
        self.provider.assert_not_called()

    def test_provider_unavailable_no_link_delivered(self):
        self.provider.side_effect=HTTPException(503)
        response = api.start_pharmacy_reservation(self.id,self.key,self.db)
        self.assertEqual(response.status_code,503)
        self.assertIn("Continuar por WhatsApp", response.body.decode())
        self.assertEqual(response.headers["referrer-policy"], "no-referrer")
        self.assertEqual(self.p.status,window.WAITING)
        self.assertEqual(self.sweep(910),1)

    def test_legacy_paid_and_manual_decline_are_not_released_by_worker(self):
        for status in ("created","pending","paid","verified","not_confirmed"):
            self.p.status=status
            self.db.commit()
            self.assertEqual(self.sweep(100000),0)
            self.assertEqual(self.balances(),(4,80))

    def test_callbacks_before_handoff_and_after_expiry(self):
        event={"clientTransactionId":self.ref,"status":"pending"}
        asyncio.run(api.payphone_webhook(event,self.db))
        self.assertEqual(self.p.status,window.WAITING)
        self.assertEqual(self.sweep(900),1)
        asyncio.run(api.payphone_webhook(dict(event,status="approved"),self.db))
        self.assertEqual(self.balances(),(7,100))
        self.assertEqual(self.p.status,window.EXPIRED)
        self.assertEqual(self.db.query(models.MarketplaceOrder).count(),0)
