import unittest

from roman import from_roman, to_roman
from slugify import slugify
from wrap import wrap


class Slugify(unittest.TestCase):
    def test_cases(self):
        self.assertEqual(slugify("  Café au lait!  "), "cafe-au-lait")
        self.assertEqual(slugify("C++ & Python 3"), "c-python-3")
        self.assertEqual(slugify("--a---b--"), "a-b")
        self.assertEqual(slugify("!!!"), "")
        self.assertEqual(slugify(""), "")
        self.assertEqual(slugify("Ünïcödé"), "unicode")


class Wrap(unittest.TestCase):
    def test_greedy(self):
        self.assertEqual(wrap("a bb ccc dddd", 6), ["a bb", "ccc", "dddd"])
        self.assertEqual(wrap("one  two\n\tthree", 9), ["one two", "three"])

    def test_long_word(self):
        self.assertEqual(wrap("abcdefghij xy", 4), ["abcd", "efgh", "ij", "xy"])
        self.assertEqual(wrap("abcdefgh", 4), ["abcd", "efgh"])

    def test_edges(self):
        self.assertEqual(wrap("", 5), [])
        self.assertEqual(wrap("   ", 5), [])
        self.assertEqual(wrap("word", 4), ["word"])
        with self.assertRaises(ValueError):
            wrap("x", 0)


class Roman(unittest.TestCase):
    def test_known(self):
        for n, text in [(1, "I"), (4, "IV"), (9, "IX"), (40, "XL"), (90, "XC"), (400, "CD"),
                        (1994, "MCMXCIV"), (3999, "MMMCMXCIX")]:
            self.assertEqual(to_roman(n), text)
            self.assertEqual(from_roman(text), n)

    def test_round_trip(self):
        for n in range(1, 4000):
            self.assertEqual(from_roman(to_roman(n)), n)

    def test_bad(self):
        for bad in (0, 4000, -1):
            with self.assertRaises(ValueError):
                to_roman(bad)
        for bad in (1.0, "5", True):
            with self.assertRaises(TypeError):
                to_roman(bad)
        for bad in ("", "IIII", "iv", "IC", "VX", "MMMM", "XIIV", "ABC"):
            with self.assertRaises(ValueError):
                from_roman(bad)


if __name__ == "__main__":
    unittest.main()
