"""Tests for tilting about the plate's X and Y axes and for changing
one size (width, depth or height) on its own - both asked for by a
blind user in December 2026 ("tilt a part 45 degrees to print it with
supports"; "scale only the height, in millimetres or percent").

The committed test project's Benchy (object 2) sits unrotated at
(165, 160) with its bottom on the plate, which makes the expectations
exact.
"""

import shutil
import unittest

import support
import edit_bambu_3mf as engine
import geometry
import webui
from slicer_project import ProjectError, ProjectSession


def raw_nums(path, objectid="2"):
    entries = engine.load_entries(path)
    model = entries[engine.MODEL_ENTRY].decode("utf-8")
    for oid, nums in engine.find_items(model):
        if oid == objectid:
            return nums
    return None


def world_box(session, objectid="2"):
    verts, _tris = session.object_shape(objectid)
    nums = session.effective_item_nums(objectid)
    return geometry.bbox([geometry.transform_point(nums, v) for v in verts])


class Case(unittest.TestCase):

    def setUp(self):
        self.sandbox = support.make_sandbox()
        self.addCleanup(shutil.rmtree, self.sandbox, ignore_errors=True)
        self.project = support.copy_test_project(self.sandbox)

    def session(self):
        return ProjectSession(self.project)


class AxisRotationTests(unittest.TestCase):

    def test_positive_x_tips_the_top_toward_the_front(self):
        q = geometry.axis_rotation("x", 90)
        top = geometry.rotate_point(q, (0.0, 0.0, 1.0))
        self.assertAlmostEqual(top[1], -1.0)
        self.assertAlmostEqual(top[2], 0.0)

    def test_positive_y_tips_the_top_toward_the_right(self):
        q = geometry.axis_rotation("y", 90)
        top = geometry.rotate_point(q, (0.0, 0.0, 1.0))
        self.assertAlmostEqual(top[0], 1.0)
        self.assertAlmostEqual(top[2], 0.0)

    def test_z_matches_the_existing_vertical_rotation(self):
        q = geometry.axis_rotation("z", 90)
        front = geometry.rotate_point(q, (1.0, 0.0, 0.0))
        self.assertAlmostEqual(front[0], 0.0)
        self.assertAlmostEqual(front[1], 1.0)

    def test_unknown_axis_is_refused(self):
        with self.assertRaises(ValueError):
            geometry.axis_rotation("w", 10)


class TiltTests(Case):

    def test_zero_is_a_noop(self):
        s = self.session()
        self.assertFalse(s.stage_tilt("2", "x", "0"))
        self.assertFalse(s.stage_tilt("2", "y", "360"))
        self.assertEqual(s.pending, [])

    def test_bad_values_are_friendly_errors(self):
        s = self.session()
        with self.assertRaises(ProjectError):
            s.stage_tilt("2", "x", "forty")
        with self.assertRaises(ProjectError):
            s.stage_tilt("2", "x", "nan")
        with self.assertRaises(ProjectError):
            s.stage_tilt("99", "x", "45")

    def test_tilt_keeps_the_centre_and_rests_on_the_plate(self):
        s = self.session()
        before = world_box(s)
        self.assertTrue(s.stage_tilt("2", "x", "45"))
        after = world_box(s)
        self.assertAlmostEqual(after[2], before[2], places=4)
        # Rotating about the centre keeps the centre's spot; the box of
        # the turned shape is centred within a few millimetres of it.
        cx0, cy0 = (before[0] + before[3]) / 2, (before[1] + before[4]) / 2
        cx1, cy1 = (after[0] + after[3]) / 2, (after[1] + after[4]) / 2
        self.assertAlmostEqual(cx1, cx0, delta=0.01)
        self.assertLess(abs(cy1 - cy0), 20.0)

    def test_tilt_90_about_y_swaps_width_and_height(self):
        s = self.session()
        w, _d, h = s.object_size("2")
        s.stage_tilt("2", "y", "90")
        w2, _d2, h2 = s.object_size("2")
        self.assertAlmostEqual(w2, h, places=3)
        self.assertAlmostEqual(h2, w, places=3)

    def test_restaging_one_axis_replaces_but_axes_stay_separate(self):
        s = self.session()
        s.stage_tilt("2", "x", "30")
        s.stage_tilt("2", "x", "45")
        s.stage_tilt("2", "y", "10")
        tilts = [(c["axis"], c["degrees"]) for c in s.pending
                 if c["kind"] == "tilt"]
        self.assertEqual(tilts, [("x", 45.0), ("y", 10.0)])

    def test_saved_tilt_writes_the_rotation_and_reads_back_3d(self):
        s = self.session()
        s.stage_tilt("2", "x", "90")
        s.save()
        nums = raw_nums(self.project)
        q = geometry.axis_rotation("x", 90)
        for got, want in zip(nums[0:9], q):
            self.assertAlmostEqual(got, want, places=6)
        facts = ProjectSession(self.project).object_transform_facts("2")
        self.assertFalse(facts["simple"])
        self.assertAlmostEqual(facts["scale_percent"], 100.0, places=3)
        fresh = ProjectSession(self.project)
        self.assertAlmostEqual(world_box(fresh)[2], 0.0, places=3)

    def test_a_move_staged_after_a_tilt_still_lands_exactly(self):
        s = self.session()
        s.stage_tilt("2", "y", "45")
        s.stage_move("2", 100.0, 120.0)
        s.save()
        nums = raw_nums(self.project)
        self.assertAlmostEqual(nums[9], 100.0, places=4)
        self.assertAlmostEqual(nums[10], 120.0, places=4)


class StretchTests(Case):

    def test_only_the_height_changes(self):
        s = self.session()
        w, d, h = s.object_size("2")
        self.assertTrue(s.stage_stretch("2", (None, None, h * 2)))
        w2, d2, h2 = s.object_size("2")
        self.assertAlmostEqual(w2, w, places=4)
        self.assertAlmostEqual(d2, d, places=4)
        self.assertAlmostEqual(h2, h * 2, places=4)

    def test_bottom_and_centre_stay(self):
        s = self.session()
        before = world_box(s)
        s.stage_stretch("2", (30.0, None, 10.0))
        after = world_box(s)
        self.assertAlmostEqual(after[2], before[2], places=4)
        self.assertAlmostEqual((after[0] + after[3]) / 2,
                               (before[0] + before[3]) / 2, places=4)
        self.assertAlmostEqual(after[3] - after[0], 30.0, places=4)
        self.assertAlmostEqual(after[5] - after[2], 10.0, places=4)

    def test_restaging_keeps_the_axes_not_given(self):
        s = self.session()
        s.stage_stretch("2", (20.0, None, None))
        s.stage_stretch("2", (None, None, 15.0))
        w, _d, h = s.object_size("2")
        self.assertAlmostEqual(w, 20.0, places=4)
        self.assertAlmostEqual(h, 15.0, places=4)
        self.assertEqual(
            len([c for c in s.pending if c["kind"] == "stretch"]), 1)

    def test_back_to_the_original_size_drops_the_stretch(self):
        s = self.session()
        w, d, h = s.object_size("2")
        s.stage_stretch("2", (None, None, 20.0))
        self.assertFalse(s.stage_stretch("2", (w, d, h)))
        self.assertEqual(s.pending, [])

    def test_bad_sizes_are_friendly_errors(self):
        s = self.session()
        for bad in ("0", "-3", "tall", "inf"):
            with self.assertRaises(ProjectError):
                s.stage_stretch("2", (None, None, bad))

    def test_saved_stretch_round_trips(self):
        s = self.session()
        s.stage_stretch("2", (None, None, 12.5))
        s.save()
        fresh = ProjectSession(self.project)
        self.assertAlmostEqual(fresh.object_size("2")[2], 12.5, places=3)
        self.assertAlmostEqual(world_box(fresh)[2], 0.0, places=3)

    def test_stretch_after_a_tilt_is_along_the_plate(self):
        s = self.session()
        s.stage_tilt("2", "x", "30")
        s.stage_stretch("2", (None, None, 25.0))
        self.assertAlmostEqual(s.object_size("2")[2], 25.0, places=3)


class PlacementPageTests(Case):

    def test_the_page_has_the_tilt_and_size_fields(self):
        html = webui.render_placement_tab(self.session())
        for name in ("rotx__2", "roty__2", "sizex__2", "sizey__2",
                     "sizez__2", "keepprop__2", "basesizez__2"):
            self.assertIn(f'name="{name}"', html)
        self.assertIn("tips the top toward the", html)
        self.assertIn("or a percentage such as 150%", html)

    def test_staged_tilt_and_stretch_are_announced(self):
        s = self.session()
        s.stage_tilt("2", "x", "45")
        s.stage_stretch("2", (None, None, 20.0))
        html = webui.render_placement_tab(s)
        self.assertIn("A tilt of 45 degrees around the X axis is staged",
                      html)
        self.assertIn("width, depth or height is staged, not saved", html)
        self.assertIn('name="sizez__2" value="20.00"', html)

    def test_shown_centre_stays_true_after_a_tilt(self):
        # The fields show the model's real centre even though the tilt
        # moved the item's anchor to keep that centre.
        s = self.session()
        s.stage_tilt("2", "y", "45")
        box = world_box(s)
        html = webui.render_placement_tab(s)
        origin = s.plate_origin(s.plates()[0]["id"]) or (0.0, 0.0)
        cx = (box[0] + box[3]) / 2 - origin[0]
        self.assertIn(f'name="x__2" value="{cx:g}"', html)


if __name__ == "__main__":
    unittest.main()
