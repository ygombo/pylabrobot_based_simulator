import math
import unittest

from labsim.twin.geometry import (
  Box,
  collides,
  footprint_distance,
  footprint_penetration,
  measure,
  outside_workspace,
  point_in_polygon,
  rests_on,
)


def box(cx, cy, w=100.0, d=100.0, rot=0.0, z0=0.0, h=100.0) -> Box:
  return Box(cx, cy, w, d, rot, z0, z0 + h)


class TestBox(unittest.TestCase):
  def test_corners_unrotated_are_ccw_from_front_left(self):
    self.assertEqual(box(50, 50).corners, [(0, 0), (100, 0), (100, 100), (0, 100)])

  def test_rotation_turns_width_into_depth(self):
    b = box(0, 0, w=200, d=100, rot=90)
    x0, y0, x1, y1 = b.bounds()
    self.assertAlmostEqual(x1 - x0, 100)
    self.assertAlmostEqual(y1 - y0, 200)

  def test_local_point_to_world(self):
    b = box(1000, 500, rot=90, z0=900)
    x, y, z = b.to_world(0, -50, 10)  # front centre, 10 mm up
    self.assertAlmostEqual(x, 1050)
    self.assertAlmostEqual(y, 500)
    self.assertEqual(z, 910)


class TestOverlapAndDistance(unittest.TestCase):
  def test_overlapping_squares(self):
    self.assertAlmostEqual(footprint_penetration(box(0, 0).corners, box(60, 0).corners), 40)

  def test_touching_squares_do_not_overlap(self):
    self.assertLessEqual(footprint_penetration(box(0, 0).corners, box(100, 0).corners), 0)

  def test_rotated_square_near_corner(self):
    # A 45-degree square diagonally off the other's corner, its edge 10 mm from that corner.
    c = 50 + 30 * math.sqrt(2)
    diamond = box(c, c, rot=45)
    self.assertLess(footprint_penetration(box(0, 0).corners, diamond.corners), 0)
    distance, _, _ = footprint_distance(box(0, 0).corners, diamond.corners)
    self.assertAlmostEqual(distance, 10, places=6)
    self.assertFalse(collides(box(0, 0), diamond))
    # Axis-aligned bounding boxes would wrongly report an overlap here.
    x0, y0, _, _ = diamond.bounds()
    self.assertLess(max(x0, y0), 50)

  def test_distance_and_closest_points(self):
    distance, pa, pb = footprint_distance(box(0, 0).corners, box(300, 0).corners)
    self.assertAlmostEqual(distance, 200)
    self.assertAlmostEqual(pa[0], 50)
    self.assertAlmostEqual(pb[0], 250)

  def test_distance_is_zero_when_overlapping(self):
    self.assertEqual(footprint_distance(box(0, 0).corners, box(10, 10).corners)[0], 0)

  def test_point_in_polygon(self):
    corners = box(0, 0, rot=30).corners
    self.assertTrue(point_in_polygon((0, 0), corners))
    self.assertFalse(point_in_polygon((80, 80), corners))


class TestCollisionsAndSupport(unittest.TestCase):
  def test_side_by_side_overlap_collides(self):
    self.assertTrue(collides(box(0, 0), box(50, 0)))

  def test_stacked_boxes_touching_do_not_collide(self):
    bench = box(0, 0, w=1000, d=500, h=900)
    instrument = box(0, 0, z0=900)
    self.assertFalse(collides(bench, instrument))
    self.assertTrue(rests_on(instrument, bench))

  def test_sunk_into_bench_collides(self):
    self.assertTrue(collides(box(0, 0, w=1000, d=500, h=900), box(0, 0, z0=850)))

  def test_rests_on_needs_centre_over_support(self):
    bench = box(0, 0, w=1000, d=500, h=900)
    self.assertFalse(rests_on(box(560, 0, z0=900), bench))  # centre past the edge
    self.assertFalse(rests_on(box(0, 0, z0=950), bench))  # floating

  def test_measure_side_by_side(self):
    m = measure(box(0, 0), box(250, 0, z0=50))
    self.assertAlmostEqual(m.horizontal_clearance_mm, 150)
    self.assertEqual(m.vertical_gap_mm, 0)
    self.assertAlmostEqual(m.clearance_mm, 150)
    self.assertAlmostEqual(m.center_distance_mm, 250)
    self.assertEqual(m.closest_a[2], m.closest_b[2])

  def test_measure_diagonal_gap(self):
    m = measure(box(0, 0), box(130, 0, z0=140))  # 30 mm across, 40 mm up
    self.assertAlmostEqual(m.clearance_mm, 50)

  def test_outside_workspace(self):
    self.assertIsNone(outside_workspace(box(50, 50), 1000, 1000, 1000))
    self.assertIn("x = 0", outside_workspace(box(40, 50), 1000, 1000, 1000))
    self.assertIn("ceiling", outside_workspace(box(500, 500, h=1200), 1000, 1000, 1000))


if __name__ == "__main__":
  unittest.main()
