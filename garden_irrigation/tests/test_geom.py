"""Unit tests for the compressed integer geometry kernel."""

from __future__ import annotations

import time
import unittest

from garden import geom


class GeometryTests(unittest.TestCase):
    def test_half_open_edge_contact_is_not_overlap(self):
        a = (0, 0, 10, 10)
        b = (10, 0, 20, 10)  # shares the edge x=10 only
        self.assertIsNone(geom.intersection(a, b))
        self.assertFalse(geom.overlaps_area(a, b))
        # Corner contact likewise.
        c = (10, 10, 20, 20)
        self.assertIsNone(geom.intersection(a, c))

    def test_overlap_intersection_and_union_area(self):
        a = (0, 0, 10, 10)
        b = (5, 5, 15, 15)
        self.assertEqual(geom.intersection(a, b), (5, 5, 10, 10))
        # 100 + 100 - 25 = 175; overlapping work rectangles count once.
        self.assertEqual(geom.union_area([a, b]), 175)
        pieces = geom.decompose_union([a, b])
        self.assertEqual(geom.total_area(pieces), 175)
        # Decomposition pieces are disjoint and tile the union.
        self.assertEqual(len(pieces), len(geom.decompose_union(pieces)))

    def test_set_intersect_and_subtract(self):
        a = [(0, 0, 100, 100)]
        b = [(40, 0, 60, 100)]
        inter = geom.intersect_sets(a, b)
        self.assertEqual(geom.total_area(inter), 20 * 100)
        rest = geom.subtract_sets(a, b)
        self.assertEqual(geom.total_area(rest), 10_000 - 2_000)
        self.assertEqual(
            geom.total_area(geom.intersect_sets(rest, b)), 0
        )

    def test_exact_partition_accepts_adjacent_rects(self):
        garden = (0, 0, 120_000, 80_000)
        items = [
            ("team-a", (0, 0, 50_000, 80_000)),
            ("team-a", (100_000, 0, 120_000, 80_000)),
            ("team-c", (50_000, 0, 100_000, 40_000)),
            ("team-b", (50_000, 40_000, 100_000, 80_000)),
        ]
        geom.validate_exact_partition(garden, items)  # must not raise

    def test_exact_partition_rejects_gap_and_overlap(self):
        garden = (0, 0, 10, 10)
        with self.assertRaises(geom.GeometryError):
            geom.validate_exact_partition(
                garden, [("a", (0, 0, 4, 10)), ("b", (6, 0, 10, 10))]
            )
        with self.assertRaises(geom.GeometryError):
            geom.validate_exact_partition(
                garden,
                [("a", (0, 0, 7, 10)), ("b", (6, 0, 10, 10))],
            )

    def test_diff_partitions_tags_transitions(self):
        garden = (0, 0, 100, 100)
        old = [("a", (0, 0, 50, 100)), ("b", (50, 0, 100, 100))]
        new = [("a", (0, 0, 40, 100)), ("b", (40, 0, 100, 100))]
        fragments = geom.diff_partitions(old, new, garden)
        total = sum(geom.area(f.rect) for f in fragments)
        self.assertEqual(total, 10 * 100)  # strip [40,50)
        self.assertEqual(len(fragments), 1)
        f = fragments[0]
        self.assertEqual(f.rect, (40, 0, 50, 100))
        self.assertEqual((f.old_group, f.new_group), ("a", "b"))

    def test_results_independent_of_millimeter_scale(self):
        """Same topology at 1 mm and at 10^9 mm must cost similar and scale."""
        def scenario(scale: int):
            g = (0, 0, 120 * scale, 80 * scale)
            old = [("a", (0, 0, 60 * scale, 80 * scale)),
                   ("b", (60 * scale, 0, 120 * scale, 80 * scale))]
            new = [("a", (0, 0, 50 * scale, 80 * scale)),
                   ("b", (50 * scale, 0, 120 * scale, 80 * scale))]
            t0 = time.perf_counter()
            frags = geom.diff_partitions(old, new, g)
            elapsed = time.perf_counter() - t0
            changed = sum(geom.area(f.rect) for f in frags)
            w = (20 * scale, 20 * scale, 80 * scale, 80 * scale)
            covered_a = geom.intersect_sets([w], [new[0][1]])
            return changed, geom.total_area(covered_a), elapsed

        small_changed, small_a, small_t = scenario(1)
        big_changed, big_a, big_t = scenario(10**9)
        self.assertEqual(big_changed, small_changed * 10**18)
        self.assertEqual(big_a, small_a * 10**18)
        # Compression is edge-count driven; the huge-coordinate run must be
        # trivially fast (well below a second) instead of touching mm cells.
        self.assertLess(big_t, 1.0)
        self.assertLess(small_t, 1.0)

    def test_invalid_rectangles(self):
        with self.assertRaises(geom.GeometryError):
            geom.check_rect([1, 1, 1, 2])  # zero width
        with self.assertRaises(geom.GeometryError):
            geom.check_rect([0, 0, "10", 10])  # non-integer


if __name__ == "__main__":
    unittest.main(verbosity=2)
