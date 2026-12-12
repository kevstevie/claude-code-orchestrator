import unittest

from durations import format_duration, parse_duration


class Parse(unittest.TestCase):
    def test_valid(self):
        self.assertEqual(parse_duration("1H30M"), 5400)
        self.assertEqual(parse_duration(" 1h 30m "), 5400)
        self.assertEqual(parse_duration("90m"), 5400)
        self.assertEqual(parse_duration("0s"), 0)
        self.assertEqual(parse_duration("10S"), 10)

    def test_invalid(self):
        for bad in ("", "  ", "abc", "1h foo", "1x", "1m1h", "1h1h", "1s1m", "h", "1h30", "-5s", "1.5h"):
            with self.assertRaises(ValueError, msg=bad):
                parse_duration(bad)


class Format(unittest.TestCase):
    def test_zero_and_round_trip(self):
        self.assertEqual(format_duration(0), "0s")
        self.assertEqual(format_duration(3600), "1h")
        self.assertEqual(format_duration(parse_duration("90m")), "1h30m")
        self.assertEqual(format_duration(parse_duration("3661s")), "1h1m1s")

    def test_invalid(self):
        for bad in (-5, 1.5, "10", True):
            with self.assertRaises(ValueError, msg=bad):
                format_duration(bad)


if __name__ == "__main__":
    unittest.main()
