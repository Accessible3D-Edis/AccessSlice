"""creality_engine.py - runs Creality Print's engine headless.

Facts this driver is built on (probed 2026-09-01 with Creality Print
7.2.2.5483 on Edis's Dodecagon plant cover project, docs\\log.md):

- Same CLI shape as Bambu: `--slice N --export-3mf out.gcode.3mf
  project.3mf`, relative output name, working directory = the output
  folder. A ~130 g model sliced in ~57 s.
- UNLIKE Bambu, stdout is a live log (each line level-tagged, oddly
  always [error], even progress lines) and the EXIT CODE means
  something: 0 on success; a refused slice ends with the real reason
  ("plate 1: Nothing to be sliced, Either the print is empty or no
  object is fully inside the print volume before apply.") followed by
  "Slic3r::CLI::run found error, exit" and a non-zero code.
- There is NO result.json. The report's numbers live INSIDE the
  produced .gcode.3mf: Metadata/slice_info.config carries, per plate,
  prediction (seconds), weight (grams), one <filament> per slot with
  used_g, the object names, and an "outside" flag.
- No per-feature time breakdown exists in the output, so Creality
  reports have no "where the time goes" section - stated honestly by
  the report page simply omitting it.

The job runner itself (thread, cancel, timeout, run folders, pruning)
is engine_driver.SliceJob unchanged - only the command builder and
the outcome judgement differ.

Creality Print 7.3.3 (it updated itself on 2026-12-01) changed the
command line, probed 2026-12-05:

- Without --cli it starts its window whatever the arguments ("launch
  mode: GUI"), and --export-3mf is gone: "Invalid option
  --export-3mf".
- `--cli --slice N --outputdir DIR --need-gcode-file project.3mf`
  slices headless (exit code 0) and writes DIR/plate_N.gcode - only
  the G-code, no .gcode.3mf and no slice_info.config.
- The G-code's own comments carry what the report needs: "filament
  used [g] = a, b", "estimated printing time (normal mode) = 2h 46m
  2s", and one EXCLUDE_OBJECT_DEFINE NAME=... per object.

So for CrealityPrint.exe AccessSlice tries the 7.3 form first and
packs the result into the same .gcode.3mf an older Creality Print
wrote (the project, Metadata/plate_N.gcode and a slice_info.config
made from those comments) - the report, preview, network send and USB
copy read it unchanged. An older Creality Print answers "Invalid
option --cli"; then the run is repeated in the old form. OrcaSlicer
and Anycubic Slicer Next, which share this driver, keep the old form.
"""

import re
import shutil
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from xml.sax.saxutils import quoteattr

import engine_driver
from engine_driver import (CLI_LOG_NAME, KEEP_RUNS,  # noqa: F401
                           TIMEOUT_S, friendly_duration, prune_runs)


# The folder (inside the run folder) Creality Print 7.3 writes its
# plate_N.gcode files into.
PLATES_DIR = "plates"
CLI_REFUSED = "Invalid option --cli"


def build_command(exe, project_path, plate, out_name):
    """The CLI invocation (split out so tests can stand in a fake)."""
    return [str(exe), "--slice", str(plate),
            "--export-3mf", out_name, str(project_path)]


def build_cli_command(exe, project_path, plate, out_dir):
    """Creality Print 7.3's invocation: headless only with --cli, the
    G-code written as out_dir/plate_N.gcode."""
    return [str(exe), "--cli", "--slice", str(plate),
            "--outputdir", str(out_dir), "--need-gcode-file",
            str(project_path)]


def uses_cli_form(exe):
    """Creality Print itself (not Orca or Anycubic, which share this
    driver) is asked in the 7.3 form first."""
    return Path(str(exe)).name.lower() == "crealityprint.exe"


class SliceJob(engine_driver.SliceJob):
    """The proven job runner with Creality's outcome judgement."""

    # None until known: True = the 7.3 form, False = the old form.
    cli_form = None

    def _build_command(self):
        if self.cli_form is None:
            self.cli_form = uses_cli_form(self.exe)
        if self.cli_form:
            return build_cli_command(self.exe, self.engine_input,
                                     self.engine_plate,
                                     self.out_dir / PLATES_DIR)
        return build_command(self.exe, self.engine_input, self.engine_plate,
                             self.out_name)

    def _finish_from_result(self):
        """Judge the run by exit code + the produced file's own
        slice information (there is no result.json on Creality)."""
        rc = self._process.returncode if self._process else None
        if self.cli_form:
            if self._cli_refused():
                # An older Creality Print: the same run, the old way.
                self.cli_form = False
                self._run()
                return
            if rc == 0:
                try:
                    pack_plates(self.engine_input,
                                self.out_dir / PLATES_DIR,
                                self.out_dir / self.out_name)
                except Exception as e:  # noqa: BLE001 - told below
                    report = _failure_report(rc, (
                        "The engine finished but its G-code could not "
                        f"be collected ({e})."))
                    report["out_dir"] = str(self.out_dir)
                    self._finish("failed", report)
                    return
        out = self.output_file()
        if rc == 0 and out:
            try:
                report = parse_sliced_3mf(out)
            except Exception as e:
                report = _failure_report(rc, (
                    "The engine produced a file whose slice "
                    f"information could not be read ({e})."))
            report["out_dir"] = str(self.out_dir)
            self._finish("done" if report["ok"] else "failed", report)
            return
        problem = extract_error(self.out_dir / CLI_LOG_NAME, rc)
        report = _failure_report(rc, problem)
        report["out_dir"] = str(self.out_dir)
        self._finish("failed", report)


    def _cli_refused(self):
        try:
            text = (self.out_dir / CLI_LOG_NAME).read_text(
                encoding="utf-8", errors="replace")
        except OSError:
            return False
        return CLI_REFUSED in text


# ------------------------------------- Creality Print 7.3's plain G-code

_TIME_RE = re.compile(
    r"^; estimated printing time \(normal mode\) = (.+)$", re.M)
_GRAMS_RE = re.compile(r"^; filament used \[g\] = (.+)$", re.M)
_OBJECT_RE = re.compile(r"^EXCLUDE_OBJECT_DEFINE NAME=(\S+)", re.M)
_COPY_TAIL = re.compile(r"_id_\d+_copy_\d+$")


def parse_duration(text):
    """'2h 46m 2s' / '1d 2h 3m 4s' -> seconds (0.0 when unreadable)."""
    total = 0.0
    for amount, unit in re.findall(r"(\d+(?:\.\d+)?)\s*([dhms])", text):
        total += float(amount) * {"d": 86400, "h": 3600, "m": 60,
                                  "s": 1}[unit]
    return total


def gcode_facts(text):
    """(seconds, [grams per filament], [object names]) from the
    comments Creality Print 7.3 writes into its G-code."""
    m = _TIME_RE.search(text)
    seconds = parse_duration(m.group(1)) if m else 0.0
    grams = []
    m = _GRAMS_RE.search(text)
    if m:
        for part in m.group(1).split(","):
            try:
                grams.append(float(part.strip()))
            except ValueError:
                grams.append(0.0)
    names = []
    for raw in _OBJECT_RE.findall(text):
        name = _COPY_TAIL.sub("", raw)
        if name not in names:
            names.append(name)
    return seconds, grams, names


def slice_info_xml(plates):
    """A slice_info.config in the shape parse_sliced_3mf reads (and
    that Creality Print wrote itself before 7.3). plates: [(number,
    seconds, grams per filament, object names)]."""
    lines = ['<?xml version="1.0" encoding="UTF-8"?>', "<config>",
             "  <header>",
             '    <header_item key="X-BBL-Client-Type" value="slicer"/>',
             '    <header_item key="X-BBL-Client-Version" '
             'value="AccessSlice"/>',
             "  </header>"]
    for number, seconds, grams, names in plates:
        lines += ["  <plate>",
                  f'    <metadata key="index" value="{number}"/>',
                  f'    <metadata key="prediction" value="{int(seconds)}"/>',
                  f'    <metadata key="weight" value="{sum(grams):.2f}"/>',
                  '    <metadata key="outside" value="false"/>']
        for i, name in enumerate(names):
            lines.append(f'    <object identify_id="{i + 1}" '
                         f'name={quoteattr(name)} skipped="false"/>')
        for i, g in enumerate(grams):
            if g > 0:
                lines.append(f'    <filament id="{i + 1}" '
                             f'used_g="{g:.2f}"/>')
        lines.append("  </plate>")
    lines.append("</config>")
    return "\n".join(lines) + "\n"


def pack_plates(project, plates_dir, out_path):
    """Pack Creality Print 7.3's plate_N.gcode files into a .gcode.3mf
    like the one older versions wrote: the sliced project's own
    entries, Metadata/plate_N.gcode and a slice_info.config. The
    plates folder is removed afterwards. Raises when no G-code was
    written."""
    plates_dir = Path(plates_dir)
    found = []
    for path in plates_dir.glob("plate_*.gcode"):
        m = re.fullmatch(r"plate_(\d+)\.gcode", path.name)
        if m:
            found.append((int(m.group(1)), path))
    if not found:
        raise FileNotFoundError("no plate_N.gcode was written")
    found.sort()
    infos = []
    skip = {f"Metadata/plate_{n}.gcode" for n, _p in found}
    skip.add("Metadata/slice_info.config")
    part = Path(str(out_path) + ".part")
    with zipfile.ZipFile(project) as src, \
            zipfile.ZipFile(part, "w", zipfile.ZIP_DEFLATED) as dst:
        for item in src.infolist():
            if item.filename in skip or item.filename.endswith(".gcode.md5"):
                continue
            dst.writestr(item, src.read(item))
        for number, path in found:
            text = path.read_text(encoding="utf-8", errors="replace")
            seconds, grams, names = gcode_facts(text)
            infos.append((number, seconds, grams, names))
            dst.write(path, f"Metadata/plate_{number}.gcode")
        dst.writestr("Metadata/slice_info.config", slice_info_xml(infos))
    part.replace(out_path)
    shutil.rmtree(plates_dir, ignore_errors=True)
    return out_path


def _failure_report(rc, problem):
    return {
        "ok": False,
        "return_code": rc,
        "error_string": problem,
        "plates": [],
        "total_time_s": 0.0,
        "total_grams": 0.0,
        "warnings": [],
    }


def parse_sliced_3mf(path):
    """Metadata/slice_info.config of a produced .gcode.3mf -> the
    same report shape engine_driver.parse_result builds, so the one
    report page renders both engines' results."""
    with zipfile.ZipFile(path) as z:
        root = ET.fromstring(z.read("Metadata/slice_info.config"))
    report = {
        "ok": True,
        "return_code": 0,
        "error_string": "",
        "plates": [],
        "total_time_s": 0.0,
        "total_grams": 0.0,
        "warnings": [],
    }
    for plate in root.iter("plate"):
        meta = {m.get("key"): m.get("value")
                for m in plate.findall("metadata")}
        pid = meta.get("index") or "1"
        time_s = float(meta.get("prediction") or 0.0)
        filaments = []
        for f in plate.findall("filament"):
            try:
                slot = int(f.get("id"))
            except (TypeError, ValueError):
                slot = f.get("id")
            filaments.append(
                {"slot": slot, "grams": float(f.get("used_g") or 0.0)})
        objects = [{"name": o.get("name") or f"object {o.get('id')}",
                    "triangles": None}
                   for o in plate.findall("object")]
        warning = ""
        if str(meta.get("outside", "")).lower() == "true":
            warning = ("Something on this plate ends outside the "
                       "printable area.")
        report["plates"].append({
            "id": pid,
            "time_s": time_s,
            "filaments": filaments,
            "features": [],   # Creality's output has no breakdown
            "objects": objects,
            "warning": warning,
        })
        report["total_time_s"] += time_s
        report["total_grams"] += sum(f["grams"] for f in filaments)
        if warning:
            report["warnings"].append(f"Plate {pid}: {warning}")
    return report


# Lines in the CLI log that carry no information about what went wrong.
_NOISE = re.compile(
    r"OpenGL probe|Initializing StaticPrintConfigs|"
    r"crealityprint_main start|Function took|^\s*$|"
    r"Slic3r::CLI::run found error")
# The "[stamp] [thread] [level]" prefix in front of every logged line.
_PREFIX = re.compile(r"^\[[^\]]*\]\s*\[[^\]]*\]\s*\[\w+\]\s*")


def extract_error(log_path, rc):
    """The engine's own last meaningful words from the stdout log."""
    try:
        text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""
    meaningful = []
    # The log's first line is the echoed command, never engine output.
    for line in text.splitlines()[1:]:
        line = _PREFIX.sub("", line).strip()
        if line and not _NOISE.search(line):
            meaningful.append(line)
    # The reason is logged right before the CLI gives up, so the last
    # meaningful line is the one to quote - but a crash (the upstream
    # segfault) says nothing at all.
    if meaningful and "start memory info" not in meaningful[-1]:
        return meaningful[-1]
    return ("The engine stopped without an error message "
            + (f"(exit code {rc}). " if rc is not None else ". ")
            + "Its captured output is kept with the run.")
