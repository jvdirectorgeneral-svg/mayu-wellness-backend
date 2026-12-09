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
    def test_whatsapp_card_and_logistics(self):
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        for model in (models.MarketplaceOrder, models.MarketplaceOrderItem,
                      models.MarketplaceOrderTrackingHistory):
            model.__table__.create(engine)
        db = self.enterContext(Session(engine))
        sent = self.enterContext(patch.object(mail, 'safe_send_email', return_value=True))
        self.enterContext(patch.object(market, 'safe_send_push_to_roles'))
        self.enterContext(patch.object(mail, 'safe_send_push_to_user'))
        admin = SimpleNamespace(id=1, role='pharmacy_admin')
        stockroom = SimpleNamespace(id=2, role='pharmacy_logistics')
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
        self.assertIn('GUIA-9', sent.call_args.args[2])
        self.assertIn(shipping.tracking_url, sent.call_args.args[2])
