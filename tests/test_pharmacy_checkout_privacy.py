import os
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

os.environ.setdefault("DATABASE_URL", "sqlite://")
from fastapi import HTTPException
import marketplace
from routers import payphone
import notification_service as mail
from pharmacy_checkout_privacy import VERSION, checkout_consent


class CheckoutPrivacyAndAlertTests(unittest.TestCase):
    def test_reject_missing_or_old_version_before_side_effects_on_either_channel(self):
        for version in (None, "", "false", "another-version"):
            params = dict(checkout_privacy_version=version, items=[dict(product_id=1, quantity=1)])
            for call, payload in [
                (marketplace.create_marketplace_order, marketplace.MarketplaceOrderCreate(
                    customer_name="Demo", customer_phone="000", **params)),
                (payphone.build_marketplace_payphone_payment, payphone.PayphoneMarketplaceCartRequest(**params)),
            ]:
                with self.subTest(version=version, handler=call.__name__), self.assertRaises(HTTPException) as exc:
                    call(payload, None)
                self.assertEqual(exc.exception.status_code, 422)
        record = checkout_consent(VERSION)
        self.assertEqual(record["version"], VERSION)
        self.assertIsNotNone(datetime.fromisoformat(record["accepted_at"]).tzinfo)
