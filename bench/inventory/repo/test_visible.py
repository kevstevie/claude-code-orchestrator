import unittest

from inventory import Inventory


class VisibleTests(unittest.TestCase):
    def test_add_and_quantity(self):
        inv = Inventory()
        inv.add("apple", 3, 0.5)
        self.assertEqual(inv.quantity("apple"), 3)

    def test_remove(self):
        inv = Inventory()
        inv.add("apple", 3, 0.5)
        inv.remove("apple", 1)
        self.assertEqual(inv.quantity("apple"), 2)

    def test_total_value(self):
        inv = Inventory()
        inv.add("apple", 4, 0.5)
        self.assertEqual(inv.total_value(), 2.0)


if __name__ == "__main__":
    unittest.main()
