import unittest

from inventory import Inventory


def needs(*methods):
    """Skip a test until the methods it uses exist, so each task's step can pass on its own."""
    missing = [m for m in methods if not hasattr(Inventory, m)]
    return unittest.skipIf(missing, f"not implemented yet: {', '.join(missing)}")


class VisibleTests(unittest.TestCase):
    @needs("add", "quantity")
    def test_add_and_quantity(self):
        inv = Inventory()
        inv.add("apple", 3, 0.5)
        self.assertEqual(inv.quantity("apple"), 3)

    @needs("add", "quantity", "remove")
    def test_remove(self):
        inv = Inventory()
        inv.add("apple", 3, 0.5)
        inv.remove("apple", 1)
        self.assertEqual(inv.quantity("apple"), 2)

    @needs("add", "total_value")
    def test_total_value(self):
        inv = Inventory()
        inv.add("apple", 4, 0.5)
        self.assertEqual(inv.total_value(), 2.0)


if __name__ == "__main__":
    unittest.main()
