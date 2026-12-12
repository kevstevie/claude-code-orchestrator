import unittest

from inventory import Inventory


def stocked():
    inv = Inventory()
    inv.add("pear", 2, 1.25)
    inv.add("apple", 10, 0.3)
    inv.add("fig", 1, 2)
    return inv


class Add(unittest.TestCase):
    def test_add_merges(self):
        inv = Inventory()
        inv.add("apple", 2, 0.5)
        inv.add("apple", 3, 0.75)
        self.assertEqual(inv.quantity("apple"), 5)
        self.assertEqual(inv.total_value(), 3.75)
        self.assertEqual(inv.quantity("nothing"), 0)
        self.assertEqual(stocked().names(), ["apple", "fig", "pear"])

    def test_bad_values(self):
        inv = Inventory()
        for args in (("a", 0, 1), ("a", -1, 1), ("a", 1.5, 1), ("a", True, 1), ("a", 1, -0.01), ("a", 1, "1"), ("a", 1, True)):
            with self.assertRaises(ValueError, msg=args):
                inv.add(*args)
        self.assertEqual(inv.names(), [])


class Remove(unittest.TestCase):
    def test_remove_to_zero(self):
        inv = stocked()
        inv.remove("fig", 1)
        self.assertEqual(inv.names(), ["apple", "pear"])
        self.assertEqual(inv.quantity("fig"), 0)

    def test_bad_removals_change_nothing(self):
        inv = stocked()
        for args in (("pear", 3), ("kiwi", 1), ("pear", 0), ("pear", 1.0)):
            with self.assertRaises(ValueError, msg=args):
                inv.remove(*args)
        self.assertEqual(inv.quantity("pear"), 2)


class Report(unittest.TestCase):
    def test_value_and_low_stock(self):
        inv = stocked()
        self.assertEqual(inv.total_value(), 7.5)
        self.assertEqual(Inventory().total_value(), 0)
        self.assertEqual(inv.low_stock(3), ["fig", "pear"])
        self.assertEqual(inv.low_stock(1), [])

    def test_rounding(self):
        inv = Inventory()
        inv.add("a", 3, 0.1)
        self.assertEqual(inv.total_value(), 0.3)

    def test_report(self):
        self.assertEqual(
            stocked().report(),
            "apple: 10 @ 0.30\nfig: 1 @ 2.00\npear: 2 @ 1.25\ntotal: 7.50",
        )
        self.assertEqual(Inventory().report(), "total: 0.00")


if __name__ == "__main__":
    unittest.main()
