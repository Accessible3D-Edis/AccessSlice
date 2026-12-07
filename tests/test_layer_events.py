"""Tests for pauses and filament changes at a height - asked for by a
blind user in December 2026: to embed a magnet, a nut, a coin or an
NFC tag he needs a pause at a layer, which Bambu Studio offers only in
the Preview's visual layer slider.

The slicer keeps them in Metadata/custom_gcode_per_layer.xml. What the
engine does with it was proven by slicing (2026-12-07, docs/log.md):
an event at top_z runs before the layer whose top is top_z; a filament
change is dropped unless the plate's mode matches the filaments its
objects print with. The real-engine test at the end checks the G-code.

The committed H2C test project has four filaments; its Benchy (76.85
mm tall, 0.2 mm layers) prints with filament 2.
"""

import shutil
import unittest
import zipfile

import support
import layer_events
import webui
import engine_driver
from slicer_project import ProjectError, ProjectSession, one_plate_copy

GENUINE = """<?xml version="1.0" encoding="utf-8"?>
<custom_gcodes_per_layer>
<plate>
<plate_info id="1"/>
<layer top_z="4" type="1" extruder="6" color="" extra="" gcode="M400 U1"/>
<mode value="MultiAsSingle"/>
</plate>
</custom_gcodes_per_layer>
"""


def box(x0, y0, z0, x1, y1, z1, base=0, inward=False):
    """A box mesh with outward normals (inward=True: a cavity)."""
    verts = [(x, y, z) for z in (z0, z1) for y in (y0, y1)
             for x in (x0, x1)]
    faces = [(0, 2, 1), (1, 2, 3), (4, 5, 6), (5, 7, 6), (0, 1, 4),
             (1, 5, 4), (2, 6, 3), (3, 6, 7), (0, 4, 2), (2, 4, 6),
             (1, 3, 5), (3, 7, 5)]
    if inward:
        faces = [(a, c, b) for a, b, c in faces]
    return verts, [(a + base, b + base, c + base) for a, b, c in faces]


def block_with_pocket():
    """20 x 20 x 10 mm with a hidden 6 x 6 mm pocket from 2 to 6 mm."""
    v1, t1 = box(0, 0, 0, 20, 20, 10)
    v2, t2 = box(7, 7, 2, 13, 13, 6, base=8, inward=True)
    return v1 + v2, t1 + t2


class FileFormatTests(unittest.TestCase):

    def test_the_genuine_studio_entry_is_read(self):
        plates = layer_events.parse(GENUINE)
        self.assertEqual(plates["1"]["mode"], "MultiAsSingle")
        ev = plates["1"]["events"][0]
        self.assertEqual((ev["top_z"], ev["type"], ev["extruder"],
                          ev["gcode"]), (4.0, 1, 6, "M400 U1"))

    def test_unchanged_events_are_written_back_verbatim(self):
        text = layer_events.write(layer_events.parse(GENUINE))
        self.assertIn('<layer top_z="4" type="1" extruder="6" color="" '
                      'extra="" gcode="M400 U1"/>', text)
        self.assertTrue(layer_events.same(GENUINE, text))

    def test_new_events_are_written_in_studios_shape(self):
        text = layer_events.write({"2": {"mode": "MultiAsSingle", "events": [
            {"top_z": 20.200001, "type": 2, "extruder": 4,
             "gcode": "tool_change"}]}})
        self.assertIn('<plate_info id="2"/>', text)
        self.assertIn('<layer top_z="20.2" type="2" extruder="4" color="" '
                      'extra="" gcode="tool_change"/>', text)

    def test_renumbering_drops_removed_plates(self):
        two = GENUINE.replace("</custom_gcodes_per_layer>",
                              GENUINE.split("<custom_gcodes_per_layer>")[1]
                              .replace('id="1"', 'id="3"'))
        out = layer_events.parse(layer_events.renumber(two, {"3": "1"}))
        self.assertEqual(list(out), ["1"])


class GeometryTests(unittest.TestCase):

    def test_a_cut_through_the_pocket_has_one_opening(self):
        verts, tris = block_with_pocket()
        material, openings, complete = layer_events.section(verts, tris, 4.1)
        self.assertTrue(complete)
        self.assertAlmostEqual(material, 364.0, places=3)
        self.assertEqual(len(openings), 1)
        self.assertAlmostEqual(openings[0], 36.0, places=3)

    def test_the_roof_of_the_pocket_is_found(self):
        verts, tris = block_with_pocket()
        tops = layer_events.object_layer_tops(10, 0.2, 0.2)
        found = layer_events.covered_heights(verts, tris, tops)
        self.assertEqual(len(found), 1)
        self.assertAlmostEqual(found[0][0], 6.0, places=4)
        self.assertAlmostEqual(found[0][1], 36.0, places=3)

    def test_the_words_say_it_is_sealed_in(self):
        verts, tris = block_with_pocket()
        words = layer_events.covered_words(
            layer_events.section(verts, tris, 5.9),
            layer_events.section(verts, tris, 6.1))
        self.assertIn("gets covered by the next layer", words)
        self.assertIn("36 square mm", words)
        self.assertEqual(layer_events.covered_words(
            layer_events.section(verts, tris, 7.9),
            layer_events.section(verts, tris, 8.1)), "")

    def test_layer_tops_follow_the_slicer(self):
        tops = layer_events.object_layer_tops(76.8463974, 0.2, 0.2)
        # Bambu Studio sliced the test Benchy into 384 layers.
        self.assertEqual(len(tops), 384)
        self.assertEqual(tops[49], 10.0)
        self.assertAlmostEqual(tops[-1], 76.8463974, places=5)
        self.assertEqual(layer_events.layer_after(tops, 10.04), (49, 50))


class Case(unittest.TestCase):

    def setUp(self):
        self.sandbox = support.make_sandbox()
        self.addCleanup(shutil.rmtree, self.sandbox, ignore_errors=True)
        self.project = support.copy_test_project(self.sandbox)

    def entry(self):
        with zipfile.ZipFile(self.project) as z:
            if layer_events.ENTRY not in z.namelist():
                return None
            return z.read(layer_events.ENTRY).decode("utf-8")


class SessionTests(Case):

    def test_a_pause_lands_after_the_nearest_layer(self):
        s = ProjectSession(self.project)
        lines = s.stage_layer_event("1", "pause", "10.04")
        self.assertIn("pauses after layer 50 of 384, which ends at "
                      "10.00 mm", lines[0])
        self.assertIn("layer 51, from 10.00 to 10.20 mm", lines[0])
        self.assertIn("blind-Benchy.stl is printed up to 10.00 of its "
                      "76.85 mm", lines[1])
        change = s.pending[0]
        self.assertEqual(change["kind"], "layer_event")
        self.assertAlmostEqual(change["top_z"], 10.2)
        self.assertEqual(change["event"]["gcode"], "M400 U1")
        self.assertEqual(change["event"]["extruder"], 2)
        self.assertEqual(change["label"],
                         "Plate 1: pause after layer 50 of 384 (10.00 mm)")

    def test_a_filament_change_names_both_filaments(self):
        s = ProjectSession(self.project)
        lines = s.stage_layer_event("1", "change", "20", 4)
        self.assertIn("Layers 1 to 100 (up to 20.00 mm) print with "
                      "filament 2", lines[0])
        self.assertIn("from layer 101 (20.00 mm) up, the plate prints "
                      "with filament 4", lines[0])
        self.assertEqual(s.pending[0]["event"]["type"],
                         layer_events.TOOL_CHANGE)

    def test_changing_to_the_filament_in_use_is_refused(self):
        s = ProjectSession(self.project)
        with self.assertRaises(ProjectError) as cm:
            s.stage_layer_event("1", "change", "20", 2)
        self.assertIn("already prints with filament 2", str(cm.exception))

    def test_a_change_on_a_two_filament_plate_is_refused(self):
        s = ProjectSession(self.project)
        s.stage_copy(s.objects()[0]["id"], 1)
        s.save()
        s.stage_extruder(s.objects()[1]["id"], "1")
        with self.assertRaises(ProjectError) as cm:
            s.stage_layer_event("1", "change", "20", 4)
        self.assertIn("more than one filament", str(cm.exception))
        # A pause still works there.
        s.stage_layer_event("1", "pause", "20")

    def test_heights_outside_the_print_are_refused(self):
        s = ProjectSession(self.project)
        for bad in ("0.05", "80", "-3", "ten", ""):
            with self.assertRaises(ProjectError, msg=bad):
                s.stage_layer_event("1", "pause", bad)
        with self.assertRaises(ProjectError):
            s.stage_layer_event("9", "pause", "10")

    def test_no_pause_without_pause_gcode(self):
        s = ProjectSession(self.project)
        s.settings["machine_pause_gcode"] = ""
        with self.assertRaises(ProjectError) as cm:
            s.stage_layer_event("1", "pause", "10")
        self.assertIn("no pause G-code", str(cm.exception))

    def test_a_second_event_on_the_same_layer_replaces_the_first(self):
        s = ProjectSession(self.project)
        s.stage_layer_event("1", "pause", "10")
        s.stage_layer_event("1", "change", "10", 3)
        self.assertEqual(len(s.pending), 1)
        self.assertEqual([e["type"] for e in s.layer_events("1")],
                         [layer_events.TOOL_CHANGE])

    def test_saving_writes_studios_entry_and_mode(self):
        s = ProjectSession(self.project)
        s.stage_layer_event("1", "pause", "10")
        s.stage_layer_event("1", "change", "20", 4)
        s.save()
        plates = layer_events.parse(self.entry())
        self.assertEqual(plates["1"]["mode"], "MultiAsSingle")
        self.assertEqual([(e["top_z"], e["type"], e["extruder"])
                          for e in plates["1"]["events"]],
                         [(10.2, 1, 2), (20.2, 2, 4)])
        events = ProjectSession(self.project).layer_events("1")
        self.assertEqual(len(events), 2)
        self.assertFalse(events[0]["staged"])

    def test_a_save_without_events_adds_no_entry(self):
        s = ProjectSession(self.project)
        s.stage_setting("wall_loops", "3")
        s.save()
        self.assertIsNone(self.entry())

    def test_removing_a_saved_event_is_staged_then_written(self):
        s = ProjectSession(self.project)
        s.stage_layer_event("1", "pause", "10")
        s.save()
        title = s.stage_layer_event_removal("1", "10.2")
        self.assertEqual(title, "pause after layer 50 of 384 (10.00 mm)")
        self.assertEqual(s.layer_events("1"), [])
        self.assertEqual(s.pending[0]["label"],
                         "Plate 1: remove pause after layer 50 of 384 "
                         "(10.00 mm)")
        s.save()
        self.assertEqual(layer_events.parse(self.entry()), {})

    def test_removing_a_staged_event_just_drops_it(self):
        s = ProjectSession(self.project)
        s.stage_layer_event("1", "pause", "10")
        s.stage_layer_event_removal("1", "10.2")
        self.assertEqual(s.pending, [])

    def test_a_studio_event_is_kept_untouched_by_other_saves(self):
        support_entries = dict(ProjectSession(self.project).entries)
        support_entries[layer_events.ENTRY] = GENUINE.encode("utf-8")
        import edit_bambu_3mf as engine
        engine.save_entries(self.project, support_entries)
        s = ProjectSession(self.project)
        s.stage_setting("wall_loops", "3")
        s.save()
        self.assertEqual(self.entry(), GENUINE)

    def test_the_mode_follows_the_plates_filaments(self):
        s = ProjectSession(self.project)
        s.stage_layer_event("1", "pause", "10")
        s.save()
        s.stage_copy(s.objects()[0]["id"], 1)
        s.save()
        s.stage_extruder(s.objects()[1]["id"], "1")
        s.save()
        self.assertEqual(layer_events.parse(self.entry())["1"]["mode"],
                         "MultiExtruder")

    def test_the_benchy_cabin_roof_is_described(self):
        s = ProjectSession(self.project)
        lines = s.stage_layer_event("1", "pause", "10")
        self.assertIn("gets covered by the next layer", lines[1])

    def test_a_one_plate_copy_keeps_its_plates_pauses(self):
        s = ProjectSession(self.project)
        oid = s.objects()[0]["id"]
        s.stage_new_plate(oid)
        s.save()
        self.assertEqual(s.plate_of_object(oid), "2")
        s.stage_layer_event("2", "pause", "10")
        s.save()
        copy = self.sandbox / "plate2.3mf"
        one_plate_copy(self.project, "2", copy)
        with zipfile.ZipFile(copy) as z:
            plates = layer_events.parse(
                z.read(layer_events.ENTRY).decode("utf-8"))
        self.assertEqual(list(plates), ["1"])

    def test_prusa_sessions_do_not_offer_it(self):
        import prusa_project
        self.assertFalse(prusa_project.PrusaProjectSession
                         .supports_layer_events)


class TabTests(Case):

    def test_the_tab_lists_events_and_the_form(self):
        s = ProjectSession(self.project)
        s.stage_layer_event("1", "pause", "10")
        html = webui.render_layers_tab(s)
        self.assertIn("Pause after layer 50 of 384 (10.00 mm)", html)
        self.assertIn("not saved yet", html)
        self.assertIn('name="remove" value="10.2"', html)
        self.assertIn('<label for="f-height-1">After this height (mm)',
                      html)
        self.assertIn('name="what" value="change"', html)
        self.assertIn("Filament 4 - ", html)
        self.assertIn("Find the heights where an opening gets covered",
                      html)

    def test_a_checked_height_is_described_without_staging(self):
        s = ProjectSession(self.project)
        check = {"plate": "1", "what": "pause", "height": "10",
                 "filament": "", "lines": ["The printer pauses here."]}
        html = webui.render_layers_tab(s, check=check)
        self.assertIn("What happens after 10 mm", html)
        self.assertIn("The printer pauses here.", html)

    def test_the_openings_list_offers_a_pause_each(self):
        s = ProjectSession(self.project)
        html = webui.render_layers_tab(
            s, openings={"plate": "1", "found": [(6.0, "Box", 36.0)]})
        self.assertIn("After 6.00 mm in Box", html)
        self.assertIn("Pause after 6.00 mm", html)

    def test_the_tab_is_in_the_tab_list(self):
        self.assertIn(("layers", "Pauses and filament changes"),
                      webui.EDITOR_TABS)
        self.assertIn("layers", webui.TOUR_TABS)


@unittest.skipUnless(support.real_studio_exe(),
                     "Bambu Studio not installed")
class RealSliceTests(Case):
    """The proof: the real engine pauses and changes filament where
    AccessSlice says (about a minute)."""

    def test_pause_and_change_are_in_the_gcode(self):
        s = ProjectSession(self.project)
        s.stage_layer_event("1", "pause", "10")
        s.stage_layer_event("1", "change", "20", 4)
        s.save()
        job = engine_driver.SliceJob(support.real_studio_exe(),
                                     self.project, plate=1)
        job.wait(900)
        self.assertEqual(job.status, "done", job.report)
        with zipfile.ZipFile(job.output_file()) as z:
            gcode = z.read("Metadata/plate_1.gcode").decode(
                "utf-8", "replace")
        body = gcode[gcode.index("; EXECUTABLE_BLOCK_START"):]
        pause = body.index("; PAUSE_PRINTING")
        self.assertIn("M400 U1", body[pause:pause + 40])
        # Right after the change to the layer that ends at 10.2 mm.
        self.assertLess(body.rindex("; Z_HEIGHT: 10.2\n", 0, pause),
                        pause)
        self.assertGreater(body.index("; Z_HEIGHT: 10.4\n"), pause)
        change = body.index("M620 S3A")
        self.assertLess(body.index("; Z_HEIGHT: 20.2\n"), change)
        self.assertGreater(body.index("; Z_HEIGHT: 20.4\n"), change)
        self.assertEqual(body.count("; PAUSE_PRINTING"), 1)


if __name__ == "__main__":
    unittest.main()
