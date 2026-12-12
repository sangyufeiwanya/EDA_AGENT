"""Real exported short-circuit regression, plus adversarial XML with surviving labels."""
import tempfile
import unittest
from collections import Counter
from hashlib import sha256
from pathlib import Path
from xml.etree import ElementTree as ET

from eda_agent import sexp
from eda_agent.board import load_netlist_xml
from eda_agent.kicad import KiCad, find_tools, write_project
from eda_agent.library import Library
from eda_agent.materials import ImportedPart, MaterialLibrary, instance_reference
from eda_agent.net_partition import exported_partition_findings, partition_findings
from eda_agent.schematic_blocks import BlockPlan, BlockReply, commit_block, drawing_digest
from eda_agent.schematic_drawing import CompactDrawing
from eda_agent.schematic_project import stage_schematic_project
from eda_agent.spec import BoardRules, DesignError


def page(first):
    return CompactDrawing.model_validate(dict(
        placements=[dict(ref=f"R{i+first}", part="C1", value="1k", x=50.8+35.56*i, y=76.2, rotation=90)
                    for i in range(4)],
        nets=[dict(name=rail, shared=True, pins=[[f"R{i//2+first}", str(i%2+1)]])
              for i, rail in enumerate(("+3V3", "GND", "+VA5", "-VA5"))] +
             [dict(name="FB", pins=[[f"R{first+2}", "1"], [f"R{first+3}", "2"]])],
        no_connects=[[f"R{first+2}", "2"], [f"R{first+3}", "1"]]))


def fixture():
    xml = ET.fromstring("<export><components/><nets/></export>")
    drawings = {"one": page(1), "two": page(5)}
    groups = {}
    for file, drawing in drawings.items():
        for placement in drawing.placements:
            comp = ET.SubElement(xml.find("components"), "comp", ref=placement.ref)
            ET.SubElement(comp, "sheetpath", names=f"/{file}/")
        for group in drawing.nets:
            name = group.name if group.shared else f"/{file}/{group.name}"
            if name not in groups:
                groups[name] = ET.SubElement(xml.find("nets"), "net", name=name)
            for ref, pin in group.pins:
                ET.SubElement(groups[name], "node", ref=ref, pin=pin, pintype="passive")
        for i, (ref, pin) in enumerate(drawing.no_connects):
            nc = ET.SubElement(xml.find("nets"), "net", name=f"unconnected-({ref}-Pad{pin})")
            ET.SubElement(nc, "node", ref=ref, pin=pin, pintype=("passive+no_connect", "no_connect")[i])
    return drawings, xml, groups


class PartitionTests(unittest.TestCase):
    def test_local_names_are_scoped_and_physical_groups_must_stay_separate(self):
        drawings, xml, nets = fixture()
        self.assertEqual(partition_findings(drawings, xml), [])
        for pin in list(nets["/two/FB"]):
            nets["/two/FB"].remove(pin)
            nets["/one/FB"].append(pin)
        failure = str(partition_findings(drawings, xml))
        for item in ("意外合并", "one:FB", "two:FB", "R7.1"):
            self.assertIn(item, failure)

    def test_identical_label_does_not_hide_split_missing_or_duplicate_pins(self):
        for kind, message in (("split", "被拆"), ("missing", "缺少"), ("duplicate", "重复")):
            with self.subTest(kind=kind):
                drawings, xml, nets = fixture()
                pin = nets["GND"].find("node")
                if kind != "duplicate":
                    nets["GND"].remove(pin)
                if kind != "missing":
                    ET.SubElement(xml.find("nets"), "net", name="GND").append(pin)
                failure = str(partition_findings(drawings, xml))
                self.assertIn(message, failure)
                self.assertIn("R1.2", failure)

    def test_wrong_pin_with_all_global_names_and_owners_still_present(self):
        drawings, xml, nets = fixture()
        nets["+3V3"].find("node").set("pin", "2")
        nets["GND"].find("node").set("pin", "1")
        failure = str(partition_findings(drawings, xml))
        self.assertIn("R1.1 应接 +3V3", failure)
        self.assertIn("R1.2 应接 GND", failure)

    def test_nc_must_be_explicit_and_isolated_and_cannot_replace_a_connected_pin(self):
        for kind in ("missing", "connected", "unmarked", "substituted"):
            with self.subTest(kind=kind):
                drawings, xml, nets = fixture()
                pin = xml.find("./nets/net/node[@ref='R3'][@pin='2']")
                nc = next(n for n in xml.find("nets") if pin in n)
                if kind == "missing":
                    nc.remove(pin)
                elif kind == "connected":
                    nc.remove(pin)
                    nets["GND"].append(pin)
                elif kind == "unmarked":
                    pin.set("pintype", "passive")
                else:
                    nets["+VA5"].find("node").set("pintype", "no_connect")
                self.assertIn("未连接", str(partition_findings(drawings, xml)))

    def test_real_kicad_opposed_stubs_short_two_rails_and_normal_copies_are_safe(self):
        try:
            exe, root = find_tools(None, None)
        except DesignError as error:
            self.skipTest(str(error))
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder).resolve()
            kicad = KiCad(exe, out, root)
            project = stage_schematic_project("fixture", out, None)
            write_project(out / "fixture.kicad_pro", BoardRules(), project.roots)
            source = Path(__file__).resolve().parents[1] / "examples/stm32/stm32f103_minimal.kicad_sch"
            lib = sexp.child(sexp.read(source), "lib_symbols")
            symbol = next(s for s in sexp.children(lib, "symbol") if s[1] == "Device:R")
            symbol[1] = "R"
            materials = MaterialLibrary(out, Library(root, None, kicad))
            materials.parts["C1"] = ImportedPart("C1", "fixture", "fixture_parts:R", "Resistor_SMD:R_0603_1608Metric",
                symbol, out / "fixture_parts.kicad_sym", root / "footprints/Resistor_SMD.pretty/R_0603_1608Metric.kicad_mod",
                Counter())
            drawing = page(1)
            plan = BlockPlan.model_validate({"interface": "fixture", "decisions": [], "blocks": [
                dict(id="rails", title="rails", scope="test", shared=[n.name for n in drawing.nets if n.shared],
                     copies=2, channels_per_copy=1, first_channel=1)]})
            snapshot, refs = commit_block(project, project.snapshot(), plan, plan.blocks[0], drawing, materials)
            record = dict(sheets=list(refs), references=refs, drawing_response=1, normalized_pin_edges=1,
                          drawing_digest=drawing_digest(drawing), sheet_digests={
                              file: sha256(snapshot.files[Path(file)].source.encode()).hexdigest() for file in refs})
            report = out / "reports/blocks/rails/drawing-01.canonical.json"
            report.parent.mkdir(parents=True)
            report.write_text(BlockReply(drawing=drawing, summary="fixture", missing_materials=[]).model_dump_json())
            state = dict(snapshot=snapshot, schematic_project=project, block_plan=plan.model_dump(),
                         block_records={"rails": record})
            netlist = kicad.export_netlist(out / project.primary)
            self.assertEqual(exported_partition_findings(state, netlist), [])
            xml = load_netlist_xml(netlist)
            xml.find("./components/comp[@ref='R5']/sheetpath").set("tstamps", "/wrong/")
            ET.ElementTree(xml).write(out / "wrong-instance.xml")
            self.assertIn("R5", str(exported_partition_findings(state, out / "wrong-instance.xml")))

            # Reconstruct the old 5.08 mm opposing stubs independently of the current renderer.
            # R1.2 and R2.1 are 10.16 mm apart; both stubs end at (59.69, 76.2).
            first = next(p for p in snapshot.pages if p.file.as_posix() == record["sheets"][0])
            sheet = snapshot.files[first.file]
            tree = sexp.parse(sheet.source)
            r2 = next(s for s in sexp.children(tree, "symbol") if instance_reference(s, first, project.name) == "R2")
            sexp.child(r2, "at")[1] = 68.58
            for ref, number, x, end in (("R1", "2", 54.61, 59.69), ("R2", "1", 64.77, 59.69), ("R2", "2", 72.39, 77.47)):
                for kind, suffix in (("wire", "wire"), ("global_label", "label")):
                    uid = sexp.uid(project.name, sheet.root_id, ref, number, suffix)
                    item = next(s for s in sexp.children(tree, kind) if sexp.child(s, "uuid")[1] == uid)
                    if kind == "wire":
                        a, b = sexp.children(sexp.child(item, "pts"), "xy")
                        a[1], b[1] = x, end
                    else:
                        sexp.child(item, "at")[1] = end
            sexp.write(out / first.file, tree)
            state["snapshot"] = project.snapshot()
            shorted = kicad.export_netlist(out / project.primary, name="shorted")
            failure = str(exported_partition_findings(state, shorted))
            self.assertIn("意外合并", failure)
            self.assertIn("R1.2=GND", failure)
            self.assertIn("R2.1=+VA5", failure)
            report.write_text("{}")
            self.assertIn("回执缺失或摘要不符", str(exported_partition_findings(state, shorted)))
