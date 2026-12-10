import os
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

os.environ.setdefault("DATABASE_URL", "sqlite://")
from fastapi import HTTPException
import marketplace
from routers import payphone
import notification_service as mail


class CheckoutPrivacyAndAlertTests(unittest.TestCase):
    @patch.object(mail, "safe_send_email", return_value=True)
    def test_initial_notice_envelope_content_and_idempotency(self, send):
        date = datetime(2026, 12, 10, 14, 5, tzinfo=timezone.utc)
        for channel in ("PayPhone", "WhatsApp"):
            args = dict(reference="TEST-1", channel=channel, total=9.07, created_at=date)
            for _ in range(2):
                self.assertTrue(mail.notify_pharmacy_new_order(**args))
            a, b = send.call_args_list[-2:]
            self.assertEqual(a, b)
            self.assertEqual(a.args[:2], ("liderfarmaciacuenca@gmail.com", "Nuevo pedido"))
            self.assertIn("TEST-1", a.args[2])
            self.assertIn(channel, a.args[2])
            self.assertIn("10/12/2026 09:05", a.args[2])
            self.assertIn("$9.07 USD", a.args[2])
            self.assertIn("pendiente de verificación", a.args[2])
            self.assertIn("TEST-1", a.kwargs["idempotency_key"])

    @patch.dict(os.environ, {"PHARMACY_ORDER_ALERT_EMAILS":
                            " LiderFarmaciaCuenca@gmail.com ,other@example.invalid"})
    @patch.object(payphone, "safe_send_email", return_value=True)
    def test_existing_operational_alert_does_not_duplicate_team_notice(self, send):
        payphone.send_pharmacy_payphone_request_alert("TEST-1", "Demo", "", "", 1, [], None)
        self.assertEqual(send.call_count, 1)
        self.assertEqual(send.call_args.args[0], "other@example.invalid")
