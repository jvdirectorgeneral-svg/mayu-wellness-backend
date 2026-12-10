import os
import unittest
from types import SimpleNamespace

os.environ.setdefault("DATABASE_URL", "sqlite://")
from marketplace import build_marketplace_whatsapp_message


class WhatsAppPaymentRequestTest(unittest.TestCase):
    def test_request_instructions_before_confirming(self):
        order = SimpleNamespace(order_code="MP-DEMO", items=[SimpleNamespace(product_name_snapshot="Producto A", quantity=1, total_snapshot=4.5), SimpleNamespace(product_name_snapshot="Producto B", quantity=1, total_snapshot=4.57)],
            customer_name="Cliente de prueba", customer_phone="0990000000", customer_email="demo@example.test",
            city="Quito", address="Calle de prueba", delivery_notes=None, total=9.07, subtotal=9.07)
        text = build_marketplace_whatsapp_message(order)
        self.assertEqual(text.splitlines()[0], "Hola, Mayu. Necesito el código QR o los datos de la cuenta bancaria para pagar el siguiente pedido: MP-DEMO.")
        for line in ("- Producto A x1: $4.50 USD", "- Producto B x1: $4.57 USD", "DATOS DE ENTREGA:", "Email: demo@example.test", "Dirección: Calle de prueba", "Subtotal: $9.07 USD", "Total: $9.07 USD"):
            self.assertIn(line, text)
        self.assertNotIn("deseo confirmar mi pedido", text)
