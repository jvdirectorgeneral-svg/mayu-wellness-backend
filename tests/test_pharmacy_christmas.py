from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
import unittest
from pharmacy_offers import active_offers, price_line, quantities
from pharmacy_billing import pharmacy_amounts

class ChristmasOffers(unittest.TestCase):
    def setUp(self):
        self.offer = active_offers(datetime(2026, 12, 20, tzinfo=timezone.utc))

    def test_ecuador_midnight_boundaries(self):
        def active(date):
            return bool(active_offers(datetime.fromisoformat(date)))
        self.assertFalse(active("2026-12-01T04:59:59+00:00"))
        self.assertTrue(active("2026-12-01T05:00:00+00:00"))
        self.assertTrue(active("2027-01-01T04:59:59+00:00"))
        self.assertFalse(active("2027-01-01T05:00:00+00:00"))

    def test_each_variety_and_every_complete_trio(self):
        for sku, base in [(284, Decimal("4.57")), (285, Decimal("4.50"))]:
            product = SimpleNamespace(id=sku, price=base)
            for count in [1, 2, 3, 4, 5, 6, 7]:
                _, total, protected = price_line(product, count, self.offer)
                self.assertEqual(total, float(count // 3 * 10 + count % 3 * base))
                self.assertEqual(protected, 1000 * (count // 3))
            self.assertEqual(price_line(product, 3, {})[1], float(3 * base))
        items = [SimpleNamespace(product_id=id, quantity=q) for id,q in [(284,2),(285,2),(284,1)]]
        self.assertEqual(dict(quantities(items)), {284:3,285:2})

    def test_member_price_protects_only_units_on_offer(self):
        classic = SimpleNamespace(id=284, price=4.57)
        oil = SimpleNamespace(id=282, price=37.01)
        other = SimpleNamespace(id=20, price=5)
        self.assertEqual(price_line(oil,2,self.offer), (25,50,5000))
        self.assertEqual(price_line(oil,1,{}), (37.01,37.01,0))
        lines = [price_line(p,n,self.offer) for p,n in [(classic,4),(oil,1),(other,1)]]
        discount, total = pharmacy_amounts(sum(x[1] for x in lines),10,locked_cents=sum(x[2] for x in lines))
        self.assertEqual((discount,total), (0.96,43.61))
        self.assertEqual(pharmacy_amounts(35,10,locked_cents=3500), (0,35))
