"""Native KiCad 10: regenerated flag pin IDs and an unchanged victim with a moved passive witness."""

import json
import os
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

import test_design_revision as fixture
from eda_agent import sexp
from eda_agent.design_revision import _check_erc
from eda_agent.kicad import KiCad, find_tools, write_project
from eda_agent.library import Library
from eda_agent.materials import MaterialLibrary
from eda_agent.schematic_blocks import BlockPlan, commit_block
from eda_agent.schematic_drawing import CompactDrawing
from eda_agent.schematic_project import stage_schematic_project
from eda_agent.spec import BoardRules, DesignError


class WitnessTests(unittest.TestCase):
    def setUp(self):
        try:
            executable, lib = find_tools(None, None)
        except DesignError as error:
            self.skipTest(str(error))
        out = self.out = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {"EDA_KICAD_PARTS_DIR": str(out / "shared"), "EDA_LCSC_CACHE": ""}))
        project = stage_schematic_project("demo", out, None)
        write_project(out / "demo.kicad_pro", BoardRules(), project.roots)
        tool = KiCad(executable, out, lib)
        library = Library(lib, None, tool)
        m = MaterialLibrary(out, library, include_3d=False)
        with patch("eda_agent.materials.subprocess.run", side_effect=fixture.supplier):
            for code in (fixture.U, fixture.LOAD):
                m.register(m.import_part(code))
        part = m.parts[fixture.U]
        libtree = sexp.read(part.symbol_path)
        for sym in (part.symbol, sexp.children(libtree, "symbol")[0]):
            pins = sexp.children(sexp.children(sym, "symbol")[0], "pin")
            for pin, kind in zip(pins, ("output", "unspecified", "unspecified"), strict=True):
                pin[1] = sexp.Symbol(kind)
        sexp.write(part.symbol_path, libtree)

        plan = BlockPlan.model_validate(dict(interface="fixture", decisions=[], blocks=[
            dict(id=key, title=key, scope=key, shared=shared, copies=1, first_channel=1, channels_per_copy=1)
            for key, shared in (("fixed", ["REF25", "+3V3", "+5V"]), ("buck", ["+5V", "GND"]),
                                ("sink", ["REF25", "+3V3", "GND"]))]))
        def drawing(parts, nets, flags=()):
            data = fixture.draw(parts, nets)
            for net in data["nets"]:
                net["shared"] = True
            return CompactDrawing.model_validate({**data, "power_flags": list(flags)})
        fixed = drawing({"U1": fixture.U}, {"REF25": "U1.1", "+3V3": "U1.2", "+5V": "U1.3"}, ["REF25", "+3V3"])
        buck = drawing({"R1": fixture.LOAD}, {"+5V": "R1.1", "GND": "R1.2"})
        sink = drawing({"R1": fixture.LOAD, "R2": fixture.LOAD},
                       {"REF25": "R1.1", "+3V3": "R2.1", "GND": "R1.2 R2.2"})
        snap = project.snapshot()
        for block, draft in zip(plan.blocks, (fixed, buck, sink), strict=True):
            snap, mapping = commit_block(project, snap, plan, block, draft, m)
            if block.id == "buck":
                refs = mapping
        library.write_symbol_table(out, tuple({i for s in snap.files.values() for i in s.library_ids}))
        library.write_footprint_references(out, tuple({i for s in snap.files.values() for i in s.footprint_ids}))
        self.owned = set(refs)
        self.before = snap
        self.xml0 = tool.export_netlist(out / project.primary, name="old")
        tool.check("erc", out / project.primary)
        self.old = json.loads((out / "reports/erc.json").read_text())
        buck.placements[0].x += 50.8
        self.after, _ = commit_block(project, snap, plan, plan.blocks[1], buck, m, previous_refs=refs)
        self.xml1 = tool.export_netlist(out / project.primary, name="new")
        tool.check("erc", out / project.primary)
        self.new = json.loads((out / "reports/erc.json").read_text())

    def compare(self, before, after):
        files = self.out / "before.json", self.out / "after.json"
        for f, data in zip(files, (before, after), strict=True):
            f.write_text(json.dumps(data))
        return _check_erc(*files, self.before, self.after, self.owned, project="demo", exports=(self.xml0, self.xml1))

    def test_native_flag_uuid_and_moved_passive_are_not_new_violations(self):
        old, new = self.old["sheets"][1], self.new["sheets"][1]
        self.assertNotEqual(old["violations"], new["violations"])
        self.assertTrue(any(v["severity"] == "error" for v in old["violations"]))
        self.assertEqual(self.compare(self.old, self.new), len(old["violations"]))

    def test_not_a_blanket_exception_for_flags_or_moved_pins(self):
        for change in ("moved_flag", "new_error", "different_pin", "moved_victim", "wrong_flag", "duplicate"):
            proposed = deepcopy(self.new)
            entries = proposed["sheets"][1]["violations"]
            flag = next(v for v in entries if v["severity"] == "error")
            marker = next(i for i in flag["items"] if "#FLG" in i["description"])
            passive = next(v for v in entries if "Passive" in v["description"])
            if change == "moved_flag":
                marker["pos"]["x"] += 1
            elif change == "wrong_flag":
                marker["description"] = "Symbol #FLG1234567890 Pin 1 [Power output, Line]"
            elif change == "new_error":
                passive["severity"] = "error"
            elif change == "duplicate":
                entries.append(deepcopy(flag))
            else:
                for i in passive["items"]:
                    if "Passive" in i["description"] and change == "different_pin":
                        i["uuid"] = "8946fc20-cdc5-423b-b700-6e2b361cb0a2"
                    if "Unspecified" in i["description"] and change == "moved_victim":
                        i["pos"]["y"] += 1
            with self.subTest(change=change), self.assertRaisesRegex(DesignError, "ERC"):
                self.compare(self.old, proposed)

        prior = self.xml1.read_text()
        for old, new in (('name="+5V"', 'name="OTHER"'), ('pintype="passive"', 'pintype="power_out"'),
                         ('name="REF25"', 'name="VREF2"')):
            with self.subTest(xml=old), self.assertRaisesRegex(DesignError, "ERC"):
                self.xml1.write_text(prior.replace(old, new))
                self.compare(self.old, self.new)
