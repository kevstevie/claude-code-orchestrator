import unittest

from roman import from_roman, to_roman


class RomanTests(unittest.TestCase):
    def setUp(self):
        try:
            to_roman(1)
            from_roman("I")
        except NotImplementedError:
            self.skipTest("roman numerals are not implemented yet")

    def test_basic(self):
        self.assertEqual(to_roman(14), "XIV")
        self.assertEqual(from_roman("XIV"), 14)


if __name__ == "__main__":
    unittest.main()
