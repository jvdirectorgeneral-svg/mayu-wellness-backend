import unittest

from inventory_quantities import InventoryUnit, Presentation, required_by_pool


class InventoryQuantitiesTest(unittest.TestCase):
    def test_shared_oil_balance_and_mixed_cart(self):
        small = Presentation(1, InventoryUnit.ML, 5)
        large = Presentation(1, InventoryUnit.ML, 30)
        self.assertEqual((small.available(300), large.available(300)), (60, 10))
        self.assertEqual(required_by_pool([(small, 2), (large, 1)]), {1: 40})

    def test_missing_balance_does_not_use_legacy_stock(self):
        self.assertEqual(Presentation(1, InventoryUnit.ML, 5).available(None), 0)

    def test_capsules_grams_and_units(self):
        self.assertEqual(Presentation(2, InventoryUnit.CAPSULE, 60).available(125), 2)
        self.assertEqual(Presentation(3, InventoryUnit.GRAM, 100).available(350), 3)
        self.assertEqual(Presentation(4, InventoryUnit.UNIT, 1).available(8), 8)

    def test_mixed_units_cannot_share_a_pool(self):
        with self.assertRaises(ValueError):
            required_by_pool([
                (Presentation(1, InventoryUnit.ML, 5), 1),
                (Presentation(1, InventoryUnit.GRAM, 5), 1),
            ])
