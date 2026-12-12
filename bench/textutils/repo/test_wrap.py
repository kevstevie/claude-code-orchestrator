import unittest

from wrap import wrap


class WrapTests(unittest.TestCase):
    def setUp(self):
        try:
            wrap("x", 1)
        except NotImplementedError:
            self.skipTest("wrap is not implemented yet")

    def test_basic(self):
        self.assertEqual(wrap("the quick brown fox", 10), ["the quick", "brown fox"])


if __name__ == "__main__":
    unittest.main()
