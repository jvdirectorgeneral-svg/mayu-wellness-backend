import os
import unittest
from unittest.mock import patch

os.environ.setdefault("DATABASE_URL", "sqlite://")
from fastapi import FastAPI
from fastapi.testclient import TestClient
import marketplace
import pharmacy_loyalty
from marketplace_email_style import marketplace_email


class MarketplaceEmailStyleTest(unittest.TestCase):
    def test_font_responses(self):
        app = FastAPI()
        app.include_router(marketplace.router)
        with TestClient(app) as client:
            for weight in ("Regular", "Bold"):
                filename = f"MontserratAlternates-{weight}.woff2"
                self.assertIn(f"/marketplace/email-fonts/{filename}", marketplace_email("prueba"))
                response = client.get("/marketplace/email-fonts/" + filename)
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.content.startswith(b"wOF2"))
                self.assertEqual(response.headers["content-type"], "font/woff2")
                self.assertEqual(response.headers["access-control-allow-origin"], "*")
            self.assertNotEqual(client.get("/marketplace/email-fonts/unknown").status_code, 200)

    def test_pharmacy_card_uses_same_fonts_without_delivery_callout(self):
        with patch.dict(os.environ, {"RESEND_API_KEY": "example"}), patch.object(pharmacy_loyalty.resend.Emails, "send") as send:
            pharmacy_loyalty.safe_send_pharmacy_email("demo@example.invalid", "Tarjeta", "Hola")
            body = send.call_args.args[0]["html"]
        self.assertIn("MontserratAlternates-Regular.woff2", body)
        self.assertNotIn('bgcolor="#E1F2EF"', body)
