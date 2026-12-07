"""Tests for slicing projects whose plate has a MANUAL filament-to-
nozzle map (H2C and other two-nozzle printers).

Found 2026-12-07 (docs/log.md): Bambu Studio 2.9.2's command line
crashes while loading any project whose plate has filament_map_mode
Manual - a user's phone case that sliced fine in Studio's window, and
the test Benchy once switched to Manual. AccessSlice's own Filaments
tab writes Manual when a nozzle is chosen. Given the map as
--filament-map-mode Manual --filament-map ..., the command line slices
and follows it, so the slice job passes the plate's map that way.
"""

import re
import shutil
import unittest
import zipfile

import support
import engine_driver
from slicer_project import ProjectSession


def set_plates(project, *plates):
    """Rewrite the plate blocks' map mode and maps: plates is one
    (mode, maps) per plate block, in file order."""
    with zipfile.ZipFile(project) as z:
        entries = {n: z.read(n) for n in z.namelist()}
    ms = entries["Metadata/model_settings.config"].decode("utf-8")
    blocks = list(re.finditer(r"<plate>.*?</plate>", ms, re.S))
    for m, (mode, maps) in reversed(list(zip(blocks, plates))):
        block = re.sub(r'(key="filament_map_mode" value=")[^"]*',
                       rf"\g<1>{mode}", m.group(0))
        block = re.sub(r'(key="filament_maps" value=")[^"]*',
                       rf"\g<1>{maps}", block)
        ms = ms[:m.start()] + block + ms[m.end():]
    entries["Metadata/model_settings.config"] = ms.encode("utf-8")
    with zipfile.ZipFile(project, "w", zipfile.ZIP_DEFLATED) as z:
        for n, data in entries.items():
            z.writestr(n, data)


class Case(unittest.TestCase):

    def setUp(self):
        self.sandbox = support.make_sandbox()
        self.addCleanup(shutil.rmtree, self.sandbox, ignore_errors=True)
        self.project = support.copy_test_project(self.sandbox)


class OptionTests(Case):

    def test_automatic_plates_need_no_options(self):
        self.assertEqual(
            engine_driver.manual_map_options(self.project, 1), [])
        self.assertEqual(
            engine_driver.manual_map_options(self.project, 0), [])

    def test_a_manual_plate_gives_its_map(self):
        set_plates(self.project, ("Manual", "1 1 2 2"))
        self.assertEqual(
            engine_driver.manual_map_options(self.project, 1),
            ["--filament-map-mode", "Manual", "--filament-map", "1,1,2,2"])

    def test_the_filaments_tab_choice_is_carried(self):
        s = ProjectSession(self.project)
        s.stage_filament_map(["2", "1", "1", "1"])
        s.save()
        self.assertEqual(
            engine_driver.manual_map_options(self.project, 1)[-1],
            "2,1,1,1")

    def test_mixed_plates_sliced_together_are_refused(self):
        s = ProjectSession(self.project)
        s.stage_new_plate(s.objects()[0]["id"])
        s.save()
        set_plates(self.project, ("Auto For Flush", "1 2 1 1"),
                   ("Manual", "1 1 1 1"))
        with self.assertRaises(ValueError) as cm:
            engine_driver.manual_map_options(self.project, 0)
        self.assertIn("one at a time", str(cm.exception))
        # One plate at a time is fine.
        self.assertEqual(
            engine_driver.manual_map_options(self.project, 2)[-1],
            "1,1,1,1")
        self.assertEqual(
            engine_driver.manual_map_options(self.project, 1), [])

    def test_an_unreadable_file_gives_no_options(self):
        bad = self.sandbox / "not-a-zip.3mf"
        bad.write_bytes(b"nothing")
        self.assertEqual(engine_driver.manual_map_options(bad, 1), [])


@unittest.skipUnless(support.real_studio_exe(),
                     "real Bambu Studio not installed")
class RealManualMapTests(Case):
    """The proof: a manual map that made the command line crash now
    slices, and the G-code follows it (about a minute)."""

    def test_a_manual_map_slices_and_is_followed(self):
        # The Benchy prints with filament 2; Studio's automatic choice
        # puts it on nozzle 2. By hand: nozzle 1.
        set_plates(self.project, ("Manual", "1 1 1 1"))
        job = engine_driver.SliceJob(support.real_studio_exe(),
                                     self.project, plate=1)
        job.wait(900)
        self.assertEqual(job.status, "done", msg=f"report: {job.report}")
        with zipfile.ZipFile(job.output_file()) as z:
            gcode = z.read("Metadata/plate_1.gcode").decode(
                "utf-8", "replace")
        self.assertIn("; filament_map = 1,1,1,1", gcode)
        self.assertIn("; filament_map_mode = Manual", gcode)


if __name__ == "__main__":
    unittest.main()
