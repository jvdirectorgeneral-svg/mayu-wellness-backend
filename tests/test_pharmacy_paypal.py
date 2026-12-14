"""Offline only. All provider calls and notifications replaced before checkout."""
from datetime import datetime, timedelta
import os
import re
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException
from pharmacy_checkout_privacy import VERSION
import pharmacy_paypal as pp
import models
import test_pharmacy_manual_flow as fixtures


class PharmacyPayPal(unittest.TestCase):
    setUpMarket = fixtures.ManualPayments.setUp
    act = fixtures.ManualPayments.act
    stock = fixtures.ManualPayments.stock

    def setUp(self):
        self.setUpMarket()
        pp.Checkout.__table__.create(self.db.get_bind())
        self.enabled = self.enterContext(patch.object(pp, "configured", return_value=True))
        self.oauth = self.enterContext(patch.object(pp, "authorize", return_value={}))
        self.call = self.enterContext(patch.object(pp, "request", side_effect=self.gateway))
        self.payload = pp.Cart(buyer_name="Prueba", buyer_phone="000", buyer_email="test@example.invalid",
                               city="Cayambe, Pichincha", address="Calle A", checkout_total_cents=1000,
                               checkout_id=uuid4(), checkout_privacy_version=VERSION,
                               items=[{"product_id": 1, "quantity": 2}])
        self.stage = "PAYER_ACTION_REQUIRED"
        self.merchant = pp.RECEIVER
        self.captures = []
        self.lost = False

    def gateway(self, method, path, **kwargs):
        if path == "/v2/checkout/orders":
            self.unit = kwargs["json"]["purchase_units"][0]
            self.assertEqual(self.unit["amount"], {"value": "10.00", "currency_code": "USD"})
            return {"id": "FAKEORDER123", "links": [{"rel": "payer-action",
                                                      "href": "https://www.paypal.com/checkoutnow?token=FAKEORDER123"}]}
        if method == "POST":
            self.assertTrue(path.endswith("/capture"))
            self.stage = "COMPLETED"
            self.captures.append(kwargs["headers"]["PayPal-Request-Id"])
            self.unit["payments"] = {"captures": [{"status": "COMPLETED", "id": "FAKECAPTURE",
                                                  "amount": self.unit["amount"].copy()}]}
            if self.lost:
                raise pp.ProviderError()
        return {"id": "FAKEORDER123", "intent": "CAPTURE", "status": self.stage,
                "purchase_units": [{**self.unit, "payee": {"email_address": self.merchant, "merchant_id": "SELLER"}}]}

    def start(self):
        result = pp.create(self.payload, self.db)
        self.order = self.db.query(models.MarketplaceOrder).one()
        self.ref = self.order.id
        return result

    def check(self):
        pp.reconcile(self.db, self.ref)
        self.db.commit()
        return pp.status(self.ref, self.payload.checkout_id, self.db)["outcome"]

    def options(self):
        return pp.payment_options(self.payload.checkout_id, self.db)

    def test_both_buttons_use_one_verified_reservation(self):
        with patch.dict(os.environ, {"PHARMACY_PAYPAL_CLIENT_ID": "demo-public",
                                     "PHARMACY_PAYPAL_CLIENT_SECRET": "test-server-only"}):
            answer = self.start()
            self.assertEqual(answer["payment_url"], f"{pp.BACK}/pagar#{self.payload.checkout_id}")
            self.assertEqual(answer["status_url"], f"{pp.BACK}/reservas/{self.ref}#{self.payload.checkout_id}")
            calls = self.call.call_count
            with self.assertRaises(HTTPException) as missing:
                pp.payment_options(uuid4(), self.db)
            self.assertEqual(missing.exception.status_code, 404)
            for _ in range(3):
                view = self.options()
                self.assertEqual(view["state"], "pending")
                self.assertEqual(view["orderID"], "FAKEORDER123")
                self.assertEqual(view["clientID"], "demo-public")
                self.assertEqual(view["reference"], answer["clientTransactionId"])
                self.assertEqual(view["total"], "10.00")
                self.assertTrue(0 < view["seconds"] <= 900)
                self.assertNotIn("test-server-only", str(view))
                self.assertNotIn(self.payload.customer_email, str(view))
                self.assertNotIn(str(self.payload.checkout_id), str(view))
            self.assertEqual(self.call.call_count, calls)
            self.assertEqual(self.stock(), 13)
            self.assertEqual(self.team_wa.call_count, 1)
            self.assertFalse(self.captures)
            self.stage = "APPROVED"
            self.assertEqual(self.check(), "review")
            self.assertEqual(self.options(), {"state": "review"})
            self.act(self.ref, "admin_approved", payment_status="paid")
            self.assertEqual(self.options(), {"state": "paid"})
            self.assertEqual(len(self.captures), 1)

    def test_options_never_reopen_an_expired_cancelled_or_uncertain_payment(self):
        self.start()
        with patch.object(pp, "configured", return_value=False), self.assertRaises(HTTPException):
            self.options()
        checkout = self.db.get(pp.Checkout, self.ref)
        checkout.expires_at = datetime.utcnow() - timedelta(seconds=1)
        for status in ("capturing", "provider_pending"):
            self.order.payment_status = status
            self.assertEqual(self.options(), {"state": "processing"})
        self.order.payment_status = "pending"
        self.db.commit()
        self.assertEqual(self.options(), {"state": "expired"})
        self.assertEqual(self.stock(), 13)
        self.assertEqual(self.check(), "declined")
        self.assertEqual(self.options(), {"state": "declined"})
        self.assertEqual(self.stock(), 15)

    def test_checkout_page_is_private_and_has_a_fresh_nonce(self):
        page = pp.payment_page()
        self.assertEqual(page.headers["cache-control"], "no-store")
        self.assertEqual(page.headers["referrer-policy"], "no-referrer")
        policy = page.headers["content-security-policy"]
        nonce = re.search(r"'nonce-([^']+)'", policy).group(1)
        self.assertNotIn(nonce, pp.payment_page().headers["content-security-policy"])
        self.assertNotIn("unsafe-inline", policy)
        html = page.body.decode()
        self.assertIn(f'<script nonce="{nonce}">', html)
        self.assertIn('sdk.FUNDING.CARD', html)
        self.assertIn('sdk.FUNDING.PAYPAL', html)
        self.assertNotIn('<input', html)
        self.assertNotIn('PHARMACY_PAYPAL_CLIENT_SECRET', html)

    def test_only_manual_confirmation_and_no_duplicate(self):
        answer = self.start()
        self.assertEqual(answer, pp.create(self.payload, self.db))
        self.assertEqual(self.stock(), 13)
        self.assertEqual(self.team_wa.call_count, 1)
        self.assertEqual(self.team_wa.call_args.kwargs["channel"], "PayPal")
        with self.assertRaises(HTTPException):
            pp.status(self.ref, uuid4(), self.db)
        with self.assertRaises(HTTPException):
            pp.create(self.payload.model_copy(update={"address":"otro"}), self.db)
        pp.returned()
        pp.cancelled()
        self.assertEqual(self.check(), "pending")
        with self.assertRaises(HTTPException):
            self.act(self.ref, "admin_approved", payment_status="paid")
        self.stage = "APPROVED"
        self.assertEqual(self.check(), "review")
        self.assertFalse(self.order.admin_verified)
        self.mail_wa.assert_not_called()
        self.assertEqual(self.check(), "review")
        self.assertEqual(len(self.captures), 1)
        self.act(self.ref, "admin_approved", payment_status="paid")
        self.assertEqual(self.check(), "paid")
        self.assertTrue(self.order.admin_verified)
        self.mail_wa.assert_called_once()
        self.assertEqual(self.stock(), 13)

    def test_wrong_recipient_rolls_back(self):
        self.merchant = "other@example.invalid"
        with self.assertRaises(HTTPException):
            self.start()
        self.assertEqual(self.stock(), 15)
        self.assertEqual(self.db.query(models.MarketplaceOrder).count(), 0)
        self.team_wa.assert_not_called()

    def test_tampering_before_charge(self):
        self.start()
        self.stage = "APPROVED"
        for field, value in (("invoice_id", "OTHER"), ("amount", {"currency_code":"EUR","value":"10"}),
                             ("amount", {"currency_code":"USD","value":"1"})):
            with patch.dict(self.unit, {field:value}), self.assertRaises(pp.ProviderError):
                self.check()
        self.assertFalse(self.captures)

    def test_manual_cancel_blocks_late_provider(self):
        self.start()
        self.act(self.ref, "cancelled")
        self.stage = "APPROVED"
        self.assertEqual(self.check(), "declined")
        self.assertFalse(self.captures)
        self.assertEqual(self.stock(), 15)

    def test_expiry_once(self):
        self.start()
        self.db.get(pp.Checkout, self.ref).expires_at = datetime.utcnow() - timedelta(seconds=1)
        self.db.commit()
        self.assertEqual(self.check(), "declined")
        self.assertEqual(self.check(), "declined")
        self.assertEqual(self.stock(), 15)
        self.assertFalse(self.captures)

    def test_lost_response_and_refund(self):
        self.start()
        self.stage = "APPROVED"
        self.lost = True
        with self.assertRaises(pp.ProviderError):
            self.check()
        self.db.rollback()
        with self.assertRaises(HTTPException):
            self.act(self.ref, "cancelled")
        self.assertEqual(self.check(), "review")
        self.assertEqual(len(self.captures), 1)
        self.act(self.ref, "cancelled")
        self.assertEqual(self.order.payment_status, "refund_pending")
        self.assertEqual(self.stock(), 15)

    def test_decline_during_capture(self):
        self.start()
        self.stage = "APPROVED"
        def decline(method, path, **kwargs):
            if method == "POST":
                raise pp.CaptureDeclined()
            return self.gateway(method, path, **kwargs)
        self.call.side_effect = decline
        self.assertEqual(self.check(), "declined")
        self.assertEqual(self.check(), "declined")
        self.assertEqual(self.stock(), 15)

    def test_worker_captures_without_customer_return(self):
        self.start()
        self.stage = "APPROVED"
        self.db.get(pp.Checkout,self.ref).next_check = datetime.utcnow() - timedelta(seconds=1)
        self.db.commit()
        with patch.object(pp, "SessionLocal", lambda: pp.Session(self.db.get_bind())):
            self.assertTrue(pp.reconcile_due())
            self.assertFalse(pp.reconcile_due())
        self.db.expire_all()
        self.assertEqual(pp.outcome(self.order),"review")
        self.assertEqual(self.stock(),13)
        self.assertFalse(self.order.admin_verified)
        self.assertEqual(pp.market.order_to_dict(self.order)["paypal_capture_id"],"FAKECAPTURE")

    def test_pending_held_declined_released(self):
        self.start()
        self.stage = "COMPLETED"
        cap = {"status":"PENDING", "id":"ID", "amount": self.unit["amount"]}
        self.unit["payments"] = {"captures":[cap]}
        self.assertEqual(self.check(), "pending")
        self.assertEqual(self.stock(), 13)
        cap["status"] = "DECLINED"
        self.assertEqual(self.check(), "declined")
        self.assertEqual(self.stock(), 15)

    def test_no_config_or_invalid_cart(self):
        self.enabled.return_value = False
        self.assertEqual(pp.availability(), {"enabled":False})
        with self.assertRaises(HTTPException):
            self.start()
        self.oauth.assert_not_called()
        self.enabled.return_value = True
        for update in ({"city":"Santa Cruz, Galápagos"}, {"city":"Fuera de cobertura: X, Guayas"},
                       {"checkout_privacy_version": None}, {"checkout_total_cents":1}):
            with self.assertRaises(HTTPException):
                pp.create(self.payload.model_copy(update=update), self.db)
        self.call.assert_not_called()
        self.assertEqual(self.stock(), 15)
