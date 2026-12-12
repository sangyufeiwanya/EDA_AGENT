"""TPS63700 fixture and private-library regression tests. No network or shared cache required."""
import json
import os
import subprocess
import tempfile
import unittest
from copy import copy, deepcopy
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

from eda_agent import inverter_symbol as inv, sexp, workflow
from eda_agent.kicad import KiCad, find_tools
from eda_agent.library import Library
from eda_agent.materials import MaterialLibrary
from eda_agent.schematic_blocks import BlockPlan, commit_block
from eda_agent.schematic_drawing import CompactDrawing, symbol_pins
from eda_agent.schematic_project import stage_schematic_project
from eda_agent.spec import DesignError
from eda_agent.workflow_checkpoints import capture_state, restore_state


def supplier(args, **kwargs):
    base = Path(args[args.index("--output") + 1])
    assert args[args.index("--lcsc_id") + 1] == "C54792"
    names = ("COMP", "GND", "VIN", "EN", "IN", "SW", "PS_GND", "OUT", "FB", "VREF", "PP")
    roles = ("unspecified", "power_in", "power_in", "unspecified", "power_in", "power_in",
             "power_in", "unspecified", "unspecified", "output", "power_in")
    pins, pads = [], []
    for i, (name, role) in enumerate(zip(names, roles, strict=True), 1):
        left = i <= 5 or i == 11
        y = -3 if i == 11 else (3-i if left else i-8)
        pins.append(f'(pin {role} line (at {-7.62 if left else 7.62} {y*2.54:.2f} {0 if left else 180}) '
                    f'(length 2.54) (name "{name}") (number "{i}"))')
        if i == 11:
            # Real export uses a tiny anchor and a custom copper polygon, not a rectangular EP.
            pads.append('(pad "11" smd custom (at 0 0.01) (size 0.005 0.005) (layers "F.Cu" "F.Paste" "F.Mask") '
                        '(options (clearance outline) (anchor rect)) (primitives (gr_poly (pts (xy -0.8 -1.2) '
                        '(xy 0.8 -1.2) (xy 0.8 1.2) (xy -0.8 1.2)) (width 0) (fill yes))))')
        else:
            pads.append(f'(pad "{i}" smd rect (at {-1.45 if left else 1.45} {-y*.5}) (size .6 .24))')
    footprint = "VSON-10_L3.0-W3.0-P0.50-TL-EP"
    base.with_suffix(".kicad_sym").write_text(
        f'(kicad_symbol_lib (version 20251024) (symbol "TPS63700" (property "Reference" "U") '
        f'(property "MPN" "TPS63700DRCR") (property "LCSC Part" "C54792") '
        f'(property "Footprint" "lcsc_C54792:{footprint}") (symbol "TPS63700_0_1" {"".join(pins)})))',
        encoding="utf-8")
    folder = base.with_suffix(".pretty")
    folder.mkdir(exist_ok=True)
    (folder / f"{footprint}.kicad_mod").write_text(
        f'(footprint "{footprint}" (property "LCSC Part" "C54792") {"".join(pads)})', encoding="utf-8")
    return subprocess.CompletedProcess(args, 0, b"ok")


class SwitchSymbolTests(unittest.TestCase):
    def setUp(self):
        self.out = out = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {"EDA_KICAD_PARTS_DIR": str(out / "public"), "EDA_LCSC_CACHE": ""}))
        self.folder = out / "reports/rail-revision-01"
        self.folder.mkdir(parents=True)
        self.parent = MaterialLibrary(out, Library(out, None), include_3d=False)
        with patch("eda_agent.materials.subprocess.run", side_effect=supplier):
            self.part = self.parent.import_part(inv.CODE)
            self.parent.register(self.part)
        self.materials = copy(self.parent)
        self.materials.library = copy(self.parent.library)

    def test_private_path_only_source_and_all_unrelated_metadata_frozen(self):
        raw = self.part.symbol_path
        files = {p: p.read_bytes() for p in self.out.rglob("*") if p.is_file()}
        audit = {}
        revised = inv.reviewed_switch(self.materials, self.folder, audit)
        detail = audit["switch_symbol"]
        self.assertEqual(detail["original_sha256"], sha256(files[raw]).hexdigest())
        self.assertEqual(detail["reviewed_sha256"], sha256(revised.symbol_path.read_bytes()).hexdigest())
        self.assertIs(self.parent.parts[inv.CODE], self.part)
        self.assertEqual(self.parent.library.symbol_paths["lcsc_C54792"], raw)
        self.assertEqual(self.materials.library.symbol_paths["lcsc_C54792"], revised.symbol_path)
        self.assertEqual(revised.symbol_path.parent, self.folder)
        self.assertEqual(revised.revision_report, "reports/rail-revision-01/audit.json")
        self.assertEqual(self.part.footprint_geometry, revised.footprint_geometry)
        self.assertEqual(self.part.footprint_path, revised.footprint_path)
        original = sexp.read(raw)
        symbol = sexp.child(original, "symbol")
        self.assertEqual(symbol, self.part.symbol)
        sw = next(p for p in sexp.children(sexp.child(symbol, "symbol"), "pin") if sexp.child(p, "number")[1] == "6")
        self.assertEqual(str(sw[1]), "power_in")
        sw[1] = sexp.Symbol("power_out")
        self.assertEqual(sexp.read(revised.symbol_path), original)
        self.assertEqual(revised.symbol, symbol)
        for path, source in files.items():
            self.assertEqual(path.read_bytes(), source)
        (self.folder / "audit.json").write_text(json.dumps(audit), encoding="utf-8")
        self.materials.verify_part(revised, revised.symbol_id, revised.footprint_id, revised.symbol, {"MPN": inv.MPN})

    def test_no_alias_overwrite_wrong_export_or_unknown_pins(self):
        raw = self.part.symbol_path
        backup = raw.read_bytes()
        for fault in ("device", "footprint", "pads", "symbol_name", "extra_pin", "pin_number", "pin_name", "pp",
                      "unrelated_type", "already_output", "stale", "alias"):
            with self.subTest(fault=fault):
                lib = sexp.parse(backup.decode())
                sym = sexp.child(lib, "symbol")
                pins = sexp.children(sexp.child(sym, "symbol"), "pin")
                part = replace(self.part, symbol=sym)
                if fault == "device":
                    part = replace(part, mpn="TPS63700DRCT")
                elif fault == "footprint":
                    part = replace(part, footprint_id="lcsc_C54792:VSON-10")
                elif fault == "pads":
                    part = replace(part, footprint_geometry={})
                elif fault == "symbol_name":
                    sym[1] = "TPS63700DRCR"
                    part = replace(part, symbol_id="lcsc_C54792:TPS63700DRCR")
                elif fault == "extra_pin":
                    sexp.child(sym, "symbol").append(deepcopy(pins[0]))
                elif fault == "pin_number":
                    sexp.child(pins[5], "number")[1] = "8"
                elif fault == "pin_name":
                    sexp.child(pins[5], "name")[1] = "OUT"
                elif fault == "pp":
                    sexp.child(pins[10], "name")[1] = "EP"
                elif fault == "unrelated_type":
                    pins[7][1] = sexp.Symbol("output")
                elif fault == "already_output":
                    pins[5][1] = sexp.Symbol("power_out")
                elif fault == "stale":
                    part = replace(part, symbol=[])
                elif fault == "alias":
                    next(f for f in sexp.children(sym, "property") if f[1] == "LCSC Part")[2] = "C999"
                sexp.write(raw, lib)
                self.materials.parts = {inv.CODE: part}
                audit = {}
                with self.assertRaises(DesignError):
                    inv.reviewed_switch(self.materials, self.folder, audit)
                self.assertFalse(audit)
                self.assertIs(self.materials.parts[inv.CODE], part)
                self.assertFalse(list(self.folder.iterdir()))

    def test_duplicate_thermal_pad_rejected_even_when_import_signature_matches(self):
        from eda_agent.materials import footprint_signature
        footprint = sexp.read(self.part.footprint_path)
        footprint.append(deepcopy(sexp.children(footprint, "pad")[-1]))
        sexp.write(self.part.footprint_path, footprint)
        self.materials.parts = {inv.CODE: replace(self.part, footprint_geometry=footprint_signature(footprint))}
        with self.assertRaisesRegex(DesignError, "焊盘"):
            inv.reviewed_switch(self.materials, self.folder, {})
        self.assertFalse(list(self.folder.iterdir()))

    def test_private_scope_and_existing_content_protected(self):
        for path in [self.out / "libraries", self.out / "public/rail-revision-01", self.out / "reports/other"]:
            with self.assertRaises(DesignError):
                inv.reviewed_switch(self.materials, path, {})
        child = self.folder / self.part.symbol_path.name
        child.write_bytes(b"retained")
        with self.assertRaises(DesignError):
            inv.reviewed_switch(self.materials, self.folder, {})
        self.assertEqual(child.read_bytes(), b"retained")

    def test_native_kicad_switch_drive_and_checkpoint_without_switch_flag(self):
        from eda_agent.board import load_netlist_xml
        from test_material_usage import fixture_export
        try:
            exe, libpath = find_tools(None, None)
        except DesignError as error:
            self.skipTest(str(error))
        tool = KiCad(exe, self.out, libpath)
        lib = self.materials.library
        lib.root = libpath
        passive = "C709901"
        with patch("eda_agent.materials.subprocess.run", side_effect=fixture_export(passive, "fixture")):
            self.materials.register(self.materials.import_part(passive))
        project = stage_schematic_project("demo", self.out, None)
        plan = BlockPlan.model_validate(dict(interface="fixture", decisions=[], blocks=[
            dict(id="power", title="fixture", scope="switch node", shared=[], copies=1,
                 first_channel=1, channels_per_copy=1)]))
        # Deliberately reduced fixture, not a complete regulator design.
        drawing = CompactDrawing(placements=[dict(ref=r, part=c, value=r, x=x, y=80, rotation=0)
            for r, c, x in [("U1", inv.CODE, 65), ("L1", passive, 140), ("D1", passive, 200)]],
            nets=[dict(name=label, pins=[tuple(v.split(".")) for v in endpoints.split()]) for label, endpoints in [
                ("SW", "U1.6 L1.1 D1.1"), ("GND", "U1.2 U1.7 U1.11 L1.2"), ("VIN", "U1.3 U1.4 U1.5"),
                ("NEG", "U1.8 D1.2")]], power_flags=["VIN", "GND"],
            no_connects=[("U1", p) for p in ("1", "9", "10")])
        inputs = workflow.RunInputs("demo", self.out, schematic_only=True)
        state = dict(inputs=inputs, project_initialized=True, library=lib, materials=self.materials,
                     schematic_project=project, artifacts={})
        start = project.snapshot()

        def render(name):
            snapshot, _ = commit_block(project, start, plan, plan.blocks[0], drawing, self.materials)
            state["snapshot"] = snapshot
            workflow.write_library_tables(state, snapshot)
            path = self.out / project.primary
            result = tool.check("erc", path)
            xml = load_netlist_xml(tool.export_netlist(path, name=name))
            nets = {n.get("name"): {(p.get("ref"), p.get("pin")) for p in n.findall("node")}
                    for n in xml.findall("./nets/net")}
            return result, nets

        before, previous = render("before")
        self.assertEqual(before.types.get("power_pin_not_driven"), 1, before)
        audit = {}
        reviewed = inv.reviewed_switch(self.materials, self.folder, audit)
        (self.folder / "audit.json").write_text(json.dumps(audit), encoding="utf-8")
        after, current = render("after")
        self.assertEqual(after.errors, 0, after)
        self.assertEqual(previous, current)
        self.assertIn({("U1", "6"), ("L1", "1"), ("D1", "1")}, current.values())
        restored = restore_state(capture_state(state), inputs)
        part = restored["materials"].parts[inv.CODE]
        self.assertEqual(part.symbol_path, reviewed.symbol_path)
        self.assertEqual([p["number"] for p in symbol_pins(part) if p["type"] == "power_out"], ["6"])
