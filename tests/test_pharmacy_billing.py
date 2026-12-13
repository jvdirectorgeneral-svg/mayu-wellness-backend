import os
import unittest
from pharmacy_checkout_privacy import VERSION
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("DATABASE_URL", "sqlite://")
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from database import Base
import models
import marketplace
import marketplace_paypal
from routers import payphone
from pharmacy_billing import FIELDS, pharmacy_amounts, pharmacy_shipping, validate_pharmacy_billing


class PharmacyBillingTests(unittest.TestCase):
    def test_shipping_uses_discounted_product_total(self):
        for gross, discount, cents, expected_fee in (
            (11.50, 0, 1550, 4), (19.99, 0, 2399, 4), (20, 0, 2400, 4), (20.01, 0, 2001, 0),
            (23, 0, 2300, 0), (20, 10, 2200, 4), (22.22, 10, 2400, 4), (22.23, 10, 2001, 0),
        ):
            net = pharmacy_amounts(gross, discount)[1]
            with self.subTest(gross=gross, discount=discount):
                self.assertEqual(pharmacy_shipping(net, cents, "Cayambe, Pichincha"), (expected_fee, cents / 100))
        for stale in (None, 1150, 1549):
            with self.assertRaises(HTTPException) as error:
                pharmacy_shipping(11.50, stale, "Cayambe, Pichincha")
            self.assertEqual(error.exception.status_code, 409)
        self.assertEqual(pharmacy_shipping(20.01, None, "Cayambe, Pichincha"), (0, 20.01))

    def test_coverage_precedes_the_free_shipping_rule(self):
        for city, fee in (("Quito, Pichincha", 3), ("Cumbaya, Pichincha", 3),
                          ("Puerto Quito, Pichincha", 4), ("Guayaquil, Guayas", 5)):
            for net, expected in ((19.99, fee), (20, fee), (20.01, 0)):
                cents = round((net + expected) * 100)
                self.assertEqual(pharmacy_shipping(net, cents, city), (expected, cents / 100))
        for city in ("Santa Cruz, Galápagos", "San Cristobal, Galápagos",
                     "Fuera de cobertura: Sector de prueba, Guayas"):
            for net in (10, 20, 100):
                self.assertEqual(pharmacy_shipping(net, net * 100, city), (None, net))
        for city in (None, "", "Localidad sin cobertura", "Quito, Guayas",
                     "Fuera de cobertura: , Loja", "Fuera de cobertura: Rural, Madrid", "Coordinar envío en Madrid", "Verificar cobertura en Quito, Guayas"):
            for net in (10, 20, 100):
                with self.assertRaises(HTTPException) as error:
                    pharmacy_shipping(net, int(net * 100), city)
                self.assertEqual(error.exception.status_code, 422)

    def test_cent_boundary_and_required_values(self):
        empty = SimpleNamespace()
        for total in (49.99, 50, pharmacy_amounts(55.56, 10)[1]):
            validate_pharmacy_billing(total, empty)
        self.assertEqual(pharmacy_amounts(55.57, 10), (5.56, 50.01))
        complete = {**dict.fromkeys(FIELDS, "test"), "billing_email": "test@example.invalid"}
        validate_pharmacy_billing(50.01, SimpleNamespace(**complete))
        for key in FIELDS:
            with self.subTest(key=key), self.assertRaises(HTTPException) as ctx:
                validate_pharmacy_billing(50.01, SimpleNamespace(**{**complete, key: "  "}))
            self.assertIn(FIELDS[key], ctx.exception.detail)

    def test_creating_orders_checks_before_stock_or_payment(self):
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine, tables=[cls.__table__ for cls in (
            models.MarketplaceCategory, models.MarketplaceProduct, models.MarketplaceStockPool,
            models.MarketplaceStockPresentation, models.MembershipPayment, models.MarketplaceOrder)])
        with Session(engine) as db:
            db.add(models.MarketplaceCategory(id=2, name="Alimentos funcionales"))
            product = models.MarketplaceProduct(id=1, name="Prueba", price=50.01, stock=2, category_id=2)
            db.add(product)
            db.commit()
            items = [dict(product_id=1, quantity=1)]
            calls = [
                (marketplace.create_marketplace_order,
                 marketplace.MarketplaceOrderCreate(checkout_privacy_version=VERSION, customer_name="Demo", customer_phone="099", items=items)),
                (payphone.build_marketplace_payphone_payment, payphone.PayphoneMarketplaceCartRequest(checkout_privacy_version=VERSION, items=items)),
                (marketplace_paypal.create_marketplace_paypal_cart_order,
                 marketplace_paypal.MarketplacePayPalCreateCartOrderRequest(items=items)),
            ]
            with patch.object(payphone,"create_payphone_link") as link, patch.object(marketplace_paypal,"get_token") as token:
                for call, payload in calls:
                    with self.subTest(handler=call.__name__), self.assertRaises(HTTPException) as ctx:
                        call(payload,db)
                    self.assertEqual(ctx.exception.status_code,422,(call.__name__, ctx.exception.detail))
                link.assert_not_called()
                token.assert_not_called()
            self.assertEqual(db.get(models.MarketplaceProduct,1).stock,2)
            for cls in (models.MembershipPayment, models.MarketplaceOrder):
                self.assertEqual(db.query(cls).count(),0)

    def test_confirmed_purchase_links_to_storefront(self):
        response = payphone.pharmacy_purchase_complete("DEMO-123")
        page = response.body.decode()
        self.assertIn("DEMO-123",page)
        self.assertIn('href="https://mayuecuador.com/marketplacemayu/">Seguir comprando',page)
        self.assertIn("Revisa tu correo",page)
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertNotIn("<script>",payphone.pharmacy_purchase_complete("<script>").body.decode())
