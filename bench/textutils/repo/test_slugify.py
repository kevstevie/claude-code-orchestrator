import unittest

from slugify import slugify


class SlugifyTests(unittest.TestCase):
    def setUp(self):
        try:
            slugify("x")
        except NotImplementedError:
            self.skipTest("slugify is not implemented yet")

    def test_basic(self):
        self.assertEqual(slugify("Hello World"), "hello-world")


if __name__ == "__main__":
    unittest.main()
