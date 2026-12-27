"""Tests for the calculations behind the experiments and for the charts."""

import unittest
import xml.etree.ElementTree as ET

import benchmark
import charts


class Calculations(unittest.TestCase):
    def test_popularity(self):
        weights = benchmark.popularity(4, 1)
        self.assertAlmostEqual(sum(weights), 1)
        self.assertAlmostEqual(weights[0] / weights[3], 4)  # 1/1 against 1/4
        self.assertEqual(benchmark.popularity(4, 0), [0.25] * 4)

    def test_predicted_delay(self):
        self.assertEqual(benchmark.predicted_delay(0, 1, 50), 50)
        self.assertEqual(benchmark.predicted_delay(1, 1, 50), 1)
        self.assertAlmostEqual(benchmark.predicted_delay(0.4, 10, 100), 64)

    def test_summary(self):
        result = benchmark.summarise(range(1, 102))
        self.assertEqual((result["n"], result["mean"], result["median"], result["p95"]),
                         (101, 51, 51, 96))


class HitRate(unittest.TestCase):
    def rate(self, share, exponent):
        return benchmark.simulate_hit_rate(share, exponent, seed=1, requests=4000)

    def test_everything_fits(self):
        self.assertEqual(self.rate(1, 0), 1)

    def test_equal_popularity_matches_theory(self):
        # With LRU and equally popular pages, hit rate = share that fits.
        self.assertAlmostEqual(self.rate(0.4, 0), 0.4, delta=0.04)

    def test_popular_pages_help(self):
        self.assertGreater(self.rate(0.1, 0.8), self.rate(0.1, 0) + 0.1)


class Charts(unittest.TestCase):
    def test_svg_is_valid_and_escaped(self):
        bars = charts.bar_chart("A < B", "sub", [("one", 1.0), ("two", 50.0)], "ms")
        lines = charts.line_chart("T", "sub", [("s", "#257de0", [(0, 0), (100, 80)], True, True)],
                                  "x", "y", 100, 100)
        for svg in (bars, lines):
            self.assertTrue(ET.fromstring(svg).tag.endswith("svg"))


if __name__ == "__main__":
    unittest.main()
