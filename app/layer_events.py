"""layer_events.py - pauses and filament changes at a height.

Asked for by a blind user (2026-12-07): in Bambu Studio a pause (to
embed a magnet, a nut, an NFC tag or a coin) or a filament change at a
layer lives in the Preview's layer slider, which is purely visual. The
slicer keeps them in the project as Metadata/custom_gcode_per_layer.xml:

    <custom_gcodes_per_layer>
    <plate>
    <plate_info id="1"/>
    <layer top_z="4" type="1" extruder="6" color="" extra=""
           gcode="M400 U1"/>
    <mode value="MultiAsSingle"/>
    </plate>
    </custom_gcodes_per_layer>

(copied from a project Edis saved from Bambu Studio for the H2C). One
<plate> per plate that has events; plate_info id is the plate number.

Verified 2026-12-07 by slicing the test Benchy with Bambu Studio 2.8's
command line: an event at top_z runs at the START of the layer whose
top is top_z, before that layer prints. type 1 (pause) wrote
"; PAUSE_PRINTING" + the printer's machine_pause_gcode; type 2 (tool
change) with extruder="4" switched to T3 - extruder is the 1-based
project filament number.

So "pause after 10 mm" (everything up to 10 mm printed, then stop) is
stored on the NEXT layer: the one that starts at 10 mm.

Nothing in this module writes files. Pure stdlib, pure functions; the
session (slicer_project.py) stages and saves.
"""

import math
import re
from xml.sax.saxutils import quoteattr

ENTRY = "Metadata/custom_gcode_per_layer.xml"

# The slicers' CustomGCode::Type numbers.
COLOR_CHANGE = 0
PAUSE = 1
TOOL_CHANGE = 2
TEMPLATE = 3
CUSTOM = 4

TYPE_WORDS = {
    COLOR_CHANGE: "colour change (manual filament swap)",
    PAUSE: "pause",
    TOOL_CHANGE: "filament change",
    TEMPLATE: "template G-code",
    CUSTOM: "custom G-code",
}

# The gcode attribute Bambu Studio writes for a tool change (any value
# works; the slicer uses its own change_filament_gcode).
TOOL_CHANGE_CODE = "tool_change"

# Openings smaller than this (square millimetres) are not reported:
# mesh noise, text engraving and the like.
MIN_OPENING_MM2 = 1.0


# ------------------------------------------------------------ the file


def parse(xml_text):
    """{plate_id: {"mode": str or None, "events": [event]}} from the
    entry's text. An event: {"top_z": float, "type": int,
    "extruder": int, "gcode": str, "raw": the element's own text}.
    Unreadable text gives {}; unknown elements are dropped only when
    the plate is rewritten (written back verbatim otherwise)."""
    plates = {}
    for m in re.finditer(r"<plate>(.*?)</plate>", xml_text or "", re.S):
        block = m.group(1)
        pid = re.search(r'<plate_info id="(\d+)"', block)
        if not pid:
            continue
        mode = re.search(r'<mode value="([^"]*)"', block)
        events = []
        for e in re.finditer(r"<layer\s[^>]*?/>", block, re.S):
            raw = e.group(0)
            attrs = dict(re.findall(r'(\w+)="([^"]*)"', raw))
            try:
                ev = {"top_z": float(attrs.get("top_z", "")),
                      "type": int(attrs.get("type", "-1")),
                      "extruder": int(attrs.get("extruder", "1") or 1),
                      "gcode": _unescape(attrs.get("gcode", "")),
                      "raw": raw}
            except ValueError:
                continue
            events.append(ev)
        events.sort(key=lambda ev: ev["top_z"])
        plates[pid.group(1)] = {"mode": mode.group(1) if mode else None,
                                "events": events}
    return plates


def _unescape(s):
    return (s.replace("&quot;", '"').replace("&lt;", "<")
            .replace("&gt;", ">").replace("&#10;", "\n")
            .replace("&amp;", "&"))


def element(ev):
    """The <layer .../> text of one event (its raw text if it has one)."""
    if ev.get("raw"):
        return ev["raw"]
    return ('<layer top_z="{}" type="{}" extruder="{}" color="" extra="" '
            "gcode={}/>".format(_num(ev["top_z"]), ev["type"],
                                ev["extruder"],
                                quoteattr(ev.get("gcode", ""),
                                          {"\n": "&#10;"})))


def _num(z):
    """A height as the slicers write it: '4', '10.2', never '10.200001'."""
    return f"{round(z, 4):g}"


def write(plates):
    """The entry's text for {plate_id: {"mode", "events"}}; plates with
    no events are left out (as Bambu Studio leaves them, except that it
    sometimes keeps an empty plate block - harmless either way)."""
    out = ['<?xml version="1.0" encoding="utf-8"?>',
           "<custom_gcodes_per_layer>"]
    for pid in sorted(plates, key=lambda p: int(p)):
        info = plates[pid]
        if not info["events"]:
            continue
        out.append("<plate>")
        out.append(f'<plate_info id="{pid}"/>')
        for ev in sorted(info["events"], key=lambda e: e["top_z"]):
            out.append(element(ev))
        out.append(f'<mode value="{info.get("mode") or "SingleExtruder"}"/>')
        out.append("</plate>")
    out.append("</custom_gcodes_per_layer>")
    return "\n".join(out) + "\n"


def same(text_a, text_b):
    """Whether two entry texts hold the same events and modes (plates
    without events do not count)."""
    def norm(text):
        return {pid: (info["mode"],
                      [(round(e["top_z"], 4), e["type"], e["extruder"],
                        e["gcode"]) for e in info["events"]])
                for pid, info in parse(text).items() if info["events"]}
    return norm(text_a) == norm(text_b)


def renumber(xml_text, renumbering):
    """The entry's text with plate ids changed by {old: new}; plates
    missing from the map are dropped (removed plates)."""
    plates = parse(xml_text)
    return write({renumbering[pid]: info for pid, info in plates.items()
                  if pid in renumbering})


# ---------------------------------------------------------- the layers


def object_layer_tops(height, first, step):
    """The layer tops (mm from the plate) of one object printed with a
    first layer of `first` mm and then `step` mm layers - the slicer's
    uniform layering. The last layer ends at the object's top."""
    if height <= 0 or first <= 0 or step <= 0:
        return []
    tops = [round(min(first, height), 6)]
    k = 1
    while tops[-1] < height - 1e-4:
        nxt = first + k * step
        k += 1
        # A sliver thinner than half a layer joins the layer below
        # (the test Benchy: 384 layers, as Bambu Studio slices it).
        if height - nxt < step * 0.5:
            nxt = height
        tops.append(round(min(nxt, height), 6))
    return tops


def merge_tops(lists):
    """One sorted list of layer tops from several objects' lists (the
    slicer prints layers of all objects at each distinct height)."""
    merged = []
    for z in sorted(z for tops in lists for z in tops):
        if not merged or z - merged[-1] > 1e-3:
            merged.append(z)
    return merged


def layer_after(tops, height):
    """(index of the last layer printed before an event at `height`,
    index of the first layer after it) in tops, snapping the height to
    the nearest layer top. (-1, 0) means before the first layer;
    (len-1, len) means after the last one."""
    if not tops:
        return -1, 0
    best = min(range(len(tops)), key=lambda i: abs(tops[i] - height))
    if height < tops[0] / 2:
        return -1, 0
    return best, best + 1


# ----------------------------------------------------- cross-sections


def placed_vertices(verts, nums):
    """Vertices placed by a 12-number item transform."""
    a, b, c, d, e, f, g, h, i, tx, ty, tz = nums[0:12]
    return [(x * a + y * d + z * g + tx,
             x * b + y * e + z * h + ty,
             x * c + y * f + z * i + tz) for x, y, z in verts]


def section(verts, tris, z):
    """The outline of a placed mesh cut at height z.

    Returns (material_area, [opening areas], complete): material_area
    is the solid area of the cut in square millimetres (outer outlines
    minus their openings), the openings are the holes inside it (an
    empty pocket, a through hole), and complete says every outline
    closed (False on a damaged mesh: the numbers are then a guess).

    Each triangle that crosses the plane gives one segment between two
    of its edges; segments are joined edge to edge into loops, turned
    so that outer outlines run anticlockwise (outward normal on the
    right) - so an opening's loop has a negative area."""
    nxt = {}
    point = {}
    for ia, ib, ic in tris:
        pa, pb, pc = verts[ia], verts[ib], verts[ic]
        above = (pa[2] > z, pb[2] > z, pc[2] > z)
        if all(above) or not any(above):
            continue
        cuts = []
        for (i1, p1, u1), (i2, p2, u2) in (
                ((ia, pa, above[0]), (ib, pb, above[1])),
                ((ib, pb, above[1]), (ic, pc, above[2])),
                ((ic, pc, above[2]), (ia, pa, above[0]))):
            if u1 != u2:
                key = (i1, i2) if i1 < i2 else (i2, i1)
                if key not in point:
                    t = (z - p1[2]) / (p2[2] - p1[2])
                    point[key] = (p1[0] + t * (p2[0] - p1[0]),
                                  p1[1] + t * (p2[1] - p1[1]))
                cuts.append(key)
        if len(cuts) != 2:
            continue
        # Outward normal's horizontal part; the segment runs with the
        # outside on its right.
        ux, uy, uz = (pb[0] - pa[0], pb[1] - pa[1], pb[2] - pa[2])
        vx, vy, vz = (pc[0] - pa[0], pc[1] - pa[1], pc[2] - pa[2])
        nx, ny = uy * vz - uz * vy, uz * vx - ux * vz
        k1, k2 = cuts
        (x1, y1), (x2, y2) = point[k1], point[k2]
        dx, dy = x2 - x1, y2 - y1
        if dy * nx - dx * ny < 0:
            k1, k2 = k2, k1
        nxt[k1] = k2
    material = 0.0
    openings = []
    complete = True
    seen = set()
    for start in list(nxt):
        if start in seen:
            continue
        loop = []
        k = start
        while k is not None and k not in seen:
            seen.add(k)
            loop.append(point[k])
            k = nxt.get(k)
        if k != start:
            complete = False
            continue
        area = 0.0
        for (x1, y1), (x2, y2) in zip(loop, loop[1:] + loop[:1]):
            area += x1 * y2 - x2 * y1
        area /= 2.0
        material += area
        if area < 0:
            openings.append(-area)
    return material, sorted(openings, reverse=True), complete


def covered_words(below, above):
    """What changes between the cut just below an event and the cut
    just above it, in words - or "" when nothing of note changes.
    below / above: section() results."""
    open_below = [a for a in below[1] if a >= MIN_OPENING_MM2]
    open_above = [a for a in above[1] if a >= MIN_OPENING_MM2]
    lost = sum(open_below) - sum(open_above)
    closed = len(open_below) - len(open_above)
    if closed > 0 and lost >= MIN_OPENING_MM2:
        what = ("an opening" if closed == 1
                else f"{closed} openings")
        return (f"{what} that is open in the last layer before the "
                "pause gets covered by the next layer (about "
                f"{area_words(lost)}): anything placed in it is sealed "
                "in")
    if lost >= MIN_OPENING_MM2 and open_below:
        return (f"the openings narrow by about {area_words(lost)} in "
                "the next layer (a sloping roof or a dome is closing)")
    if open_below and len(open_below) == len(open_above):
        n = len(open_below)
        what = "an opening" if n == 1 else f"{n} openings"
        verb = "stays" if n == 1 else "stay"
        return (f"{what} ({area_words(sum(open_below))}) {verb} open in "
                "the next layer: nothing is covered here yet")
    return ""


def area_words(mm2):
    """'78 square mm, about the size of a 10 mm circle'."""
    d = 2 * math.sqrt(mm2 / math.pi)
    return f"{mm2:.0f} square mm, about the size of a {d:.0f} mm circle"


def covered_heights(verts, tris, tops):
    """The layer boundaries where an opening gets its roof: one
    (height, covered area) per boundary between layer i and i+1 where
    at least one opening of MIN_OPENING_MM2 or more closes. A pause
    there is the moment to drop something into the pocket. Meshes
    are cut at each layer's middle; triangles are sorted by height so
    each cut looks only at the triangles that cross it."""
    if len(tops) < 2:
        return []
    order = sorted(range(len(tris)),
                   key=lambda t: min(verts[v][2] for v in tris[t]))
    lows = [min(verts[v][2] for v in tris[t]) for t in order]
    highs = {t: max(verts[v][2] for v in tris[t]) for t in order}
    active = []
    pos = 0
    sections = []
    bottoms = [0.0] + tops[:-1]
    for bottom, top in zip(bottoms, tops):
        z = (bottom + top) / 2.0
        while pos < len(order) and lows[pos] <= z:
            active.append(order[pos])
            pos += 1
        active = [t for t in active if highs[t] > z]
        sections.append(section(verts, [tris[t] for t in active], z))
    found = []
    for i in range(len(tops) - 1):
        below = [a for a in sections[i][1] if a >= MIN_OPENING_MM2]
        above = [a for a in sections[i + 1][1] if a >= MIN_OPENING_MM2]
        lost = sum(below) - sum(above)
        if len(below) > len(above) and lost >= MIN_OPENING_MM2:
            found.append((tops[i], lost))
    return found
