import unittest

from roman import from_roman, to_roman
from slugify import slugify
from wrap import wrap


class VisibleTests(unittest.TestCase):
    def test_slugify(self):
        self.assertEqual(slugify("Hello World"), "hello-world")

    def test_wrap(self):
        self.assertEqual(wrap("the quick brown fox", 10), ["the quick", "brown fox"])

    def test_roman(self):
        self.assertEqual(to_roman(14), "XIV")
        self.assertEqual(from_roman("XIV"), 14)


if __name__ == "__main__":
    unittest.main()
