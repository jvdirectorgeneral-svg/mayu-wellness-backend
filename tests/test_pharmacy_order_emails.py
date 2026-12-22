import os
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("DATABASE_URL", "sqlite://")
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
import marketplace as market
import models
import notification_service as mail
from routers import payphone


class PharmacyOrderEmailsTest(unittest.TestCase):
    def test_delivered_message_varies_by_order_and_is_stable_on_resend(self):
        self.assertEqual(len(set(mail.DELIVERED_ORDER_MESSAGES)), 5)
        used = set()
        for n in range(100):
            code = f"MP-MAYU-EXAMPLE-{n}"
            closing = mail.delivered_order_closing(code)
            self.assertEqual(closing, mail.delivered_order_closing(code))
            matches = [m for m in mail.DELIVERED_ORDER_MESSAGES if m in closing]
            self.assertEqual(len(matches), 1)
            message = matches[0]
            personalized = f'<p style="margin:0">María-José, {message[0].lower()}{message[1:]}</p>'
            self.assertIn(personalized, mail.delivered_order_closing(code, "  María-José   Pérez "))
            used.update(matches)
        self.assertEqual(used, set(mail.DELIVERED_ORDER_MESSAGES))

    def test_delivered_closing_with_blank_name_or_html_characters(self):
        for name in (None, "", "   "):
            self.assertEqual(mail.delivered_order_closing("demo", name), mail.delivered_order_closing("demo"))
        self.assertIn('<p style="margin:0">Ana&lt;&amp;&gt;, ', mail.delivered_order_closing("demo", "Ana<&> Pérez"))

    def test_shipment_notes_include_notice_once_and_keep_extra_notes(self):
        for raw in (None, "", "Pedido preparado por logística", mail.SHIPPING_CALL_NOTICE):
            self.assertEqual(mail.shipment_notes(raw), mail.SHIPPING_CALL_NOTICE)
        extra = "Entregar por la puerta lateral"
        composed = mail.shipment_notes(extra)
        self.assertEqual(composed, mail.SHIPPING_CALL_NOTICE + "\n" + extra)
        self.assertEqual(mail.shipment_notes(composed), composed)

    def test_marketplace_credits_do_not_generate_customer_or_doctor_push(self):
        import pharmacy_loyalty as loyalty
        from unittest.mock import MagicMock
        db = MagicMock()
        db.query.return_value.filter.return_value.first.side_effect = [
            SimpleNamespace(points_balance=120), SimpleNamespace(id=8),
            SimpleNamespace(name="Prueba", email="demo@example.invalid",
                            doctor_code="demo", commission_balance_cents=1200),
        ]
        blocked = [self.enterContext(patch.object(module, name)) for module, name in (
            (loyalty, "safe_send_push_to_pharmacy_customer"),
            (loyalty, "safe_send_apple_wallet_update_pushes"),
            (loyalty, "safe_notify_google_wallet_points"),
            (market, "safe_send_doctor_apple_wallet_update_pushes"),
        )]
        self.enterContext(patch.object(loyalty, "safe_update_google_wallet_object", return_value={}))
        self.enterContext(patch.object(market, "safe_update_doctor_google_wallet_object", return_value={}))
        email = self.enterContext(patch.object(market, "safe_send_email", return_value=True))
        result = loyalty.sync_marketplace_loyalty_wallet_after_commit(db, {
            "credited": True, "points_earned": 10, "card_id": 1, "customer_id": 8,
        })
        self.assertEqual(result["points_balance"], 120)
        market.sync_marketplace_doctor_wallet_after_commit(db, {
            "credited": True, "doctor_id": 2, "commission_earned": 1.25,
        }, "MP-DEMO")
        self.assertEqual(email.call_args.args[0], "demo@example.invalid")
        for push in blocked:
            push.assert_not_called()

    def test_whatsapp_card_and_logistics(self):
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        for model in (models.MarketplaceOrder, models.MarketplaceOrderItem,
                      models.MarketplaceOrderTrackingHistory):
            model.__table__.create(engine)
        db = self.enterContext(Session(engine))
        sent = self.enterContext(patch.object(mail, 'safe_send_email', return_value=True))
        roles_push = self.enterContext(patch.object(market, 'safe_send_push_to_roles'))
        customer_push = self.enterContext(patch.object(mail, 'safe_send_push_to_user'))
        admin = SimpleNamespace(id=1, role='pharmacy_admin', is_active=True,
                                pharmacy_modules=frozenset({"pharmacy_admin"}))
        stockroom = SimpleNamespace(id=2, role='pharmacy_logistics', is_active=True,
                                    pharmacy_modules=frozenset({"pharmacy_logistics"}))
        instant = datetime(2026, 12, 9, 3, 30)
        order = models.MarketplaceOrder(order_code='DEMO-9', customer_name='Demo',
            customer_phone='000', customer_email='test@example.invalid', created_at=instant,
            total=12, subtotal=12)
        order.items.append(models.MarketplaceOrderItem(product_id=7, product_name_snapshot='Demo',
            quantity=2, unit_price_snapshot=6, total_snapshot=12))
        db.add(order)
        db.commit()
        date = market.order_to_dict(order)['order_date_display']
        self.assertEqual(date, '08/12/2026 22:30 (Ecuador continental)')
        market.send_marketplace_order_received_email(order)
        first = sent.call_args.args
        self.assertIn('Recibimos tu compra', first[1])
        self.assertIn('Pago en verificación', first[2])
        self.assertIn(date, first[2])
        payphone.send_pharmacy_order_received_email(order.order_code, 'Demo', order.customer_email,
            12, [{'title':'Demo','quantity':2,'total':12}], None, None, created_at=instant)
        self.assertEqual(first, sent.call_args.args)
        approval = market.MarketplaceOrderAdminUpdate(status='admin_approved', payment_status='paid')
        for _ in range(2):
            market.update_order_by_pharmacy_admin(order.id, approval, db, admin)
        self.assertEqual(sent.call_count, 3)
        confirmed = sent.call_args
        self.assertEqual(confirmed.args[1], 'Compra confirmada')
        body = confirmed.args[2]
        self.assertIn(date, body)
        self.assertLess(body.index('cuando tu pedido esté enviado'), body.index('Subtotal'))
        self.assertLess(body.index('wa.me/593960245139'), body.index('Gracias por confiar en Mayu.'))
        self.assertIn('$12.00', body)
        mail.notify_pharmacy_purchase_confirmed(db, order)
        self.assertEqual(confirmed, sent.call_args)
        sent.reset_mock()
        market.update_order_by_pharmacy_logistics(order.id,
            market.MarketplaceOrderLogisticsUpdate(status='prepared'), db, stockroom)
        sent.assert_not_called()
        self.assertEqual(order.status, 'prepared')
        shipping = market.MarketplaceOrderLogisticsUpdate(status='shipped',
            carrier='Demo', tracking_number='GUIA-9', tracking_url='https://example.invalid/guia')
        for _ in range(2):
            market.update_order_by_pharmacy_logistics(order.id, shipping, db, stockroom)
        sent.assert_called_once()
        self.assertEqual(sent.call_args.args[2].count(mail.SHIPPING_CALL_NOTICE), 1)
        self.assertEqual(order.shipping_notes, mail.SHIPPING_CALL_NOTICE)
        self.assertIn('GUIA-9', sent.call_args.args[2])
        self.assertIn(shipping.tracking_url, sent.call_args.args[2])
        for previous in (first[2], body, sent.call_args.args[2]):
            self.assertTrue(previous.lstrip().startswith("<!doctype html>"))
            self.assertIn("MontserratAlternates-Regular.woff2", previous)
            self.assertIn("MontserratAlternates-Bold.woff2", previous)
            self.assertNotIn('bgcolor="#E1F2EF"', previous)
            self.assertNotIn(mail.PHARMACY_CATALOG_URL, previous)
            self.assertFalse(any(message in previous for message in mail.DELIVERED_ORDER_MESSAGES))
            self.assertIn('Gracias por confiar en Mayu.', previous)

        sent.reset_mock()
        for _ in range(2):
            market.update_order_by_pharmacy_logistics(order.id,
                market.MarketplaceOrderLogisticsUpdate(status='delivered', shipping_notes='Pedido entregado'), db, stockroom)
        sent.assert_called_once()
        _, subject, delivered = sent.call_args.args
        self.assertEqual(order.shipping_notes, mail.SHIPPING_CALL_NOTICE)
        customer_push.assert_not_called()
        roles_push.assert_not_called()
        self.assertNotIn(mail.SHIPPING_CALL_NOTICE, delivered)
        self.assertEqual(subject, 'Mayu, pedido entregado')
        self.assertIn('bgcolor="#E1F2EF"', delivered)
        self.assertIn("MontserratAlternates-Bold.woff2", delivered)
        self.assertIn("Arial, Helvetica, sans-serif", delivered)
        self.assertEqual(sum(f'<p style="margin:0">Demo, {m[0].lower()}{m[1:]}</p>' in delivered
                             for m in mail.DELIVERED_ORDER_MESSAGES), 1)
        self.assertNotIn('Gracias por confiar en Mayu', delivered)
        self.assertIn('href="https://mayuecuador.com/marketplacemayu/"', delivered)
        self.assertIn('href="https://wa.me/593960245139"', delivered)
        self.assertIn('Total: $12.00', delivered)
