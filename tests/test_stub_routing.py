"""Geometry regressions from facing supply caps and touching analog signal stubs."""
import tempfile
import unittest
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path

from eda_agent import sexp
from eda_agent.kicad import KiCad, find_tools
from eda_agent.library import Library
from eda_agent.materials import ImportedPart, MaterialLibrary
from eda_agent.schematic import blank_schematic, parse_schematic
from eda_agent.schematic_drawing import CompactDrawing, render_drawing
from eda_agent.spec import DesignError


def fixture(rows, flags=()):
    placements, pins, nc = [], {}, []
    for ref, x, y, rotation, left, right in rows:
        placements.append(dict(ref=ref, x=x, y=y, rotation=rotation, part="C1", value="fixture"))
        for number, name in (("1", left), ("2", right)):
            if name is None:
                nc.append((ref, number))
            else:
                pins.setdefault(name, []).append((ref, number))
    return CompactDrawing(placements=placements, no_connects=nc, power_flags=list(flags),
                          nets=[dict(name=name, pins=group, shared=name in {"GND", "+VA5", "-VA5"})
                                for name, group in pins.items()])


# Fixture pins at +/-5.08 mm, matching the imported two-terminal geometry.
SUPPLIES = [
    ("C14", 80.01, 129.54, 0, "+VA5", "GND"),  # Both label anchors used to land at x=90.17
    ("C15", 100.33, 129.54, 0, "+VA5", "GND"),
    ("C18", 148.59, 124.46, 0, "+VA5", "GND"),  # Collinear overlap of 1.27 mm
    ("C19", 167.64, 124.46, 0, "-VA5", "GND"),
    ("C20", 201.93, 54.61, 0, "-VA5", "GND"),
]
SIGNALS = [
    ("R10", 43.18, 59.69, 0, "TIA_OUT1", "IN1"),  # R11.1 label on R10.2 wire interior
    ("R11", 49.53, 49.53, 90, "TIA_OUT1", "IN1"),
    ("R17", 189.23, 80.01, 0, "TAP_G8_2", "IN2"),  # Opposing stubs fully coincident
    ("R18", 204.47, 80.01, 0, "TAP_G8_2", "IN2"),
]


class StubRoutingTests(unittest.TestCase):
    def setUp(self):
        self.source = blank_schematic("fixture")
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.output = Path(folder.name).resolve()
        self.materials = MaterialLibrary(self.output, Library(self.output, None))
        symbol = sexp.parse("""(symbol "TwoPin" (in_bom yes) (on_board yes)
            (symbol "TwoPin_1_1"
                (pin passive line (at -5.08 0 0) (length 2.54) (name "~") (number "1"))
                (pin passive line (at 5.08 0 180) (length 2.54) (name "~") (number "2"))))""")
        self.materials.parts["C1"] = ImportedPart("C1", "fixture", "fixture:TwoPin", "fixture:Test",
                                                 symbol, self.output, self.output, Counter())

    def geometry(self, drawing):
        tree = sexp.parse(render_drawing(self.source, "fixture", drawing, self.materials).source)
        by_id = {sexp.child(item, "uuid")[1]: item for kind in ("wire", "label", "global_label")
                 for item in sexp.children(tree, kind)}
        ends = {}
        for net in drawing.nets:
            for ref, pin in net.pins:
                args = ("fixture", self.source.root_id, ref, pin)
                wire = by_id[sexp.uid(*args, "wire")]
                label = by_id[sexp.uid(*args, "label")]
                self.assertEqual(label[1], net.name)
                self.assertEqual(str(label[0]), "global_label" if net.shared else "label")
                ends[ref, pin] = sexp.child(wire, "pts")[2][1:]
                self.assertEqual(ends[ref, pin], sexp.child(label, "at")[1:3])
        return ends

    def test_opposing_labels_and_collinear_overlap_shorten_only_conflicting_stubs(self):
        ends = self.geometry(fixture(SUPPLIES))
        self.assertEqual(ends["C14", "1"], [69.85, 129.54])  # Still 5.08 mm
        self.assertEqual(ends["C14", "2"], [88.9, 129.54])
        self.assertEqual(ends["C15", "1"], [91.44, 129.54])
        self.assertLess(ends["C18", "2"][0], ends["C19", "1"][0])
        self.assertEqual(ends, self.geometry(fixture(reversed(SUPPLIES))))

    def test_perpendicular_contact_and_coincident_segments(self):
        ends = self.geometry(fixture(SIGNALS))
        self.assertLess(ends["R11", "1"][1], 59.69)
        self.assertEqual(ends["R17", "2"], [195.58, 80.01])
        self.assertEqual(ends["R18", "1"], [198.12, 80.01])

    def test_no_connect_reserves_its_own_pin_but_does_not_emit_a_wire(self):
        drawing = fixture([("C1", 50.8, 50.8, 0, None, "GND"), ("C2", 66.04, 50.8, 0, None, "GND")])
        self.assertEqual(self.geometry(drawing)["C1", "2"], [59.69, 50.8])
        tree = sexp.parse(render_drawing(self.source, "fixture", drawing, self.materials).source)
        self.assertEqual(len(sexp.children(tree, "wire")), 2)
        self.assertIn([60.96, 50.8], [sexp.child(nc, "at")[1:] for nc in sexp.children(tree, "no_connect")])
        stacked = fixture([("C1", 50.8, 50.8, 0, None, None), ("C2", 60.96, 50.8, 0, None, None)])
        with self.assertRaisesRegex(DesignError, r"C1\.2.*未连接.*C2\.1.*未连接"):
            render_drawing(self.source, "fixture", stacked, self.materials)

    def test_too_close_to_route_reports_template_pins_nets_and_positions(self):
        drawing = fixture([("C1", 50.8, 50.8, 0, "+VA5", "GND"), ("C2", 63.5, 50.8, 0, "+VA5", "GND")])
        with self.assertRaisesRegex(DesignError, r"C14\.2.*GND.*55\.88.*C15\.1.*\+VA5.*58\.42.*移动"):
            render_drawing(self.source, "fixture", drawing, self.materials,
                           reference_labels={"C1": "C14", "C2": "C15"})

    def test_untracked_electrical_anchors_are_not_treated_as_a_blank_page(self):
        for item in ('(no_connect (at 88.9 129.54))', '(hierarchical_label "VIN" (at 88.9 129.54 0))'):
            with self.subTest(item=item), self.assertRaisesRegex(DesignError, "结构化绘图"):
                tree = sexp.parse(self.source.source)
                tree.append(sexp.parse(item))
                render_drawing(parse_schematic(sexp.dumps(tree)), "fixture", fixture(SUPPLIES), self.materials)

    def assert_native_endpoints(self, drawing):
        try:
            executable, root = find_tools(None, None)
        except DesignError as error:
            self.skipTest(str(error))
        self.materials.library = Library(root, None)
        page = self.materials.embed(render_drawing(self.source, "fixture", drawing, self.materials))
        path = self.output / "fixture.kicad_sch"
        path.write_text(page.source, encoding="utf-8")
        cli = KiCad(executable, self.output, root)
        nets = ET.parse(cli.export_netlist(path)).findall("./nets/net")
        self.assertEqual(len(nets), len(drawing.nets))
        self.assertEqual({net.get("name"): sorted((n.get("ref"), n.get("pin")) for n in net.findall("node"))
                          for net in nets},
                         {net.name if net.shared else "/" + net.name: sorted(net.pins) for net in drawing.nets})
        return sexp.parse(page.source)

    def test_native_export_preserves_exact_shared_and_local_endpoints_and_flag(self):
        tree = self.assert_native_endpoints(fixture(SUPPLIES + SIGNALS, flags=["GND"]))
        flag, = [sym for sym in sexp.children(tree, "symbol") if sexp.child(sym, "lib_id")[1] == "power:PWR_FLAG"]
        self.assertEqual(sexp.child(flag, "at")[1:3], [88.9, 129.54])

    def test_native_subgrid_pin_offsets_are_rounded_before_rotation_and_contact_check(self):
        pin = sexp.child(sexp.child(self.materials.parts["C1"].symbol, "symbol"), "pin")
        sexp.child(pin, "at")[2] = 0.00005
        drawing = fixture(SUPPLIES + SIGNALS)
        ends = self.geometry(drawing)
        self.assertEqual(ends["C15", "1"], [91.44, 129.5399])
        self.assertEqual(ends["R11", "1"][0], 49.5299)
        self.assert_native_endpoints(drawing)
