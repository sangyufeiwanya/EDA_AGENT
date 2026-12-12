"""The profile never accepts an LT1931A, silently moves a retained load, or trusts a receipt alone."""

import os
import tempfile
import unittest
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree as ET

import test_design_revision as supply
import test_erc_reconcile as native
from eda_agent import erc_reconcile as erc, negative_lt1931 as p, sexp, workflow
from eda_agent.library import Library
from eda_agent.materials import MaterialLibrary
from eda_agent.schematic_blocks import commit_block
from eda_agent.schematic_drawing import CompactDrawing
from eda_agent.spec import DesignError


def supplier(args, **kwargs):
    code = args[args.index("--lcsc_id") + 1]
    if code not in p.MODELS:
        return native.supplier(args, **kwargs)
    prefix = {p.NEW: "U", p.COIL: "L", p.DIODE: "D", p.R1: "R", p.R2: "R", p.RSS: "R"}.get(code, "C")
    names = {p.NEW: ["SW", "GND", "NFB", "~{SHDN}", "VIN"], p.DIODE: ["C", "A"]}.get(code, ["1", "2"])
    with patch.dict(supply.PARTS, {code: (prefix, p.MODELS[code], names)}):
        result = supply.supplier(args, **kwargs)
    if code == p.NEW:
        path = Path(args[args.index("--output") + 1]).with_suffix(".kicad_sym")
        path.write_text(path.read_text(encoding="utf-8").replace("pin passive", "pin unspecified"), encoding="utf-8")
    return result


def original():
    before = native.draw({"U3": erc.PUMP, "FB1": erc.BEAD, "U4": erc.REF, "C14": "C559769",
                          "C15": "C45783", "C24": "C559769"},
                         {"+5V": "FB1.1", "+VA5": "FB1.2 U3.2 U4.2", "GND": "U3.4 U4.4 C15.2 C24.2",
                          "CFLY_P": "U3.5 C14.1", "CFLY_N": "U3.3 C14.2", "-VA5": "U3.1 C15.1",
                          "REF25": "U4.6 C24.1"}, ["+5V", "GND", "-VA5", "+VA5"])
    next(n for n in before.nets if n.name == "-VA5").shared = True
    return before


def candidate(before):
    rows = [("U3", p.NEW), ("C14", p.COUPLING), ("C15", p.BULK), ("L1", p.COIL), ("L2", p.COIL),
            ("D1", p.DIODE), ("R4", p.R1), ("R5", p.R2), ("R6", p.RSS),
            ("C30", p.CIN), ("C31", p.CFF), ("C32", p.CSS)]
    kept = {"U3", "C14", "C15"}
    nets = {n.name: [e for e in n.pins if e[0] not in kept] for n in before.nets
            if n.name not in {"CFLY_P", "CFLY_N"}}
    for name, pins in {"+5V": "U3.5 L1.1 C30.1 R6.1", "-VA5": "L2.2 R4.1 C31.1 C15.1 C32.2",
                       "GND": "U3.2 D1.1 R5.2 C30.2 C15.2", "NEG_SW": "U3.1 L1.2 C14.1",
                       "NEG_X": "C14.2 L2.1 D1.2", "NEG_FB": "U3.3 R4.2 C31.2 R5.1",
                       "NEG_SS": "U3.4 R6.2 C32.1"}.items():
        nets.setdefault(name, []).extend(tuple(e.split(".")) for e in pins.split())
    return CompactDrawing(
        placements=[*[q for q in before.placements if q.ref not in kept],
                    *(dict(ref=r, part=c, value=p.MODELS[c], x=37+i%6*37, y=40+i//6*35, rotation=0)
                      for i, (r, c) in enumerate(rows))],
        nets=[dict(name=k, pins=v, shared=k in p.SHARED) for k, v in nets.items()],
        no_connects=before.no_connects, power_flags=["+5V", "GND", "-VA5", "+VA5"])


def move(drawing, ref, pin, target):
    next(n for n in drawing.nets if (ref, pin) in n.pins).pins.remove((ref, pin))
    next(n for n in drawing.nets if n.name == target).pins.append((ref, pin))


class LT1931Tests(unittest.TestCase):
    def setUp(self):
        self.old = original()
        self.drawing = candidate(self.old)
        self.refs = p.compare(self.old, self.drawing, "U3")

    def test_no_edits_and_renaming_only_new_local_nets(self):
        self.assertEqual(len(self.refs), 12)
        self.assertNotIn("FB1", self.refs)
        after = candidate(self.old)
        next(n for n in after.nets if n.name == "NEG_X").name = "Rectifier"
        for net in after.nets:
            net.pins = [(r, {"1": "2", "2": "1"}[pin] if r in {"L1", "R4", "C14"} else pin)
                        for r, pin in net.pins]
        prior = deepcopy((self.old, after))
        self.assertEqual(p.compare(self.old, after, "U3")["C14"], "C559769")
        self.assertEqual((self.old, after), prior)

    def test_single_faults_fail_closed(self):
        for ref, pin, name in [("U3","5","+VA5"), ("U3","2","NEG_X"), ("U3","4","+5V"), ("D1","1","NEG_SW"),
                               ("D1","2","GND"), ("L2","1","NEG_SW"), ("L1","1","+VA5"), ("R4","1","GND"),
                               ("R5","2","-VA5"), ("C31","1","GND"), ("R6","1","+VA5"), ("C32","2","GND"),
                               ("C14","2","GND"), ("C30","1","+VA5"), ("C15","2","NEG_X"), ("FB1","1","GND")]:
            after = deepcopy(self.drawing)
            move(after, ref, pin, name)
            with self.subTest(ref=ref, pin=pin), self.assertRaises(DesignError):
                p.compare(self.old, after, "U3")
        for fault in ("wrong-part", "other-page-edit", "flag", "duplicate", "nc", "old-fly", "hidden-extra"):
            after = deepcopy(self.drawing)
            if fault == "wrong-part":
                next(x for x in after.placements if x.ref == "R5").part = "C861418"  # 464 k, not 4.7 k
            elif fault == "other-page-edit":
                next(x for x in after.placements if x.ref == "U4").x += 1.27
            elif fault == "flag":
                after.power_flags.append("NEG_SW")
            elif fault == "duplicate":
                after.placements.append(after.placements[-1])
            elif fault == "nc":
                after.no_connects.append(("U3", "1"))
            elif fault == "old-fly":
                next(n for n in after.nets if n.name == "NEG_X").name = "CFLY_N"
            else:
                next(n for n in after.nets if n.name == "NEG_X").pins.append(("D1", "3"))
            with self.subTest(fault=fault), self.assertRaises(DesignError):
                p.compare(self.old, after, "U3")

    def test_startup_schematic_witness_distinguishes_css_and_output_cap_return(self):
        proof = p.startup_figure()
        self.assertTrue(proof["document"].endswith("#page=7"))
        self.assertEqual(proof["figure_endpoints"]["CSS"], ["SHDN", "VOUT (negative output)"])
        self.assertEqual(proof["figure_endpoints"]["C3"], ["VOUT (negative output)", "GND"])
        self.assertNotIn("GND", proof["figure_endpoints"]["CSS"])

    def test_datasheet_bias_and_scope(self):
        calc = p.envelope()
        self.assertEqual(calc["profile"], "lt1931-4v")
        self.assertAlmostEqual(calc["nominal_v"], -3.965212766)
        self.assertEqual(calc["magnitude_v"], [3.837, 4.094])
        self.assertGreater(calc["swing_margin_v"], 0.126)
        self.assertGreater(calc["hct_static_margin_v"], 0.705)
        self.assertAlmostEqual(calc["phase_lead_zero_hz"], 33862.75, places=1)
        self.assertAlmostEqual(calc["estimated_5v_ma"], 82.44861, places=4)
        self.assertAlmostEqual(calc["sizing_5v_ma"], 113.72222, places=4)
        self.assertLess(calc["sizing_5v_ma"], calc["allocation_5v_ma"])
        self.assertIn("非实测", calc["scope"])

    def test_native_import_and_false_identity(self):
        out = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {"EDA_KICAD_PARTS_DIR": str(out / "public"), "EDA_LCSC_CACHE": ""}))
        mat = MaterialLibrary(out, Library(out, None), include_3d=False)
        (out / "reports").mkdir()
        with patch("eda_agent.materials.subprocess.run", side_effect=supplier):
            for c in set(self.refs.values()):
                mat.register(mat.import_part(c))
        p.imported(mat, self.refs, self.drawing, "U3")
        for code, fault in [(p.NEW, "version"), (p.NEW, "name"), (p.NEW, "type"), (p.R2, "mpn"),
                            (p.DIODE, "polarity"), (p.COIL, "role"), (p.COIL, "duplicate")]:
            prior = mat.parts[code]
            part = replace(prior, symbol=deepcopy(prior.symbol))
            pins = sexp.children(sexp.child(part.symbol, "symbol"), "pin")
            if fault in {"version", "mpn"}:
                part = replace(part, mpn="LT1931AES5#TRPBF" if fault == "version" else "RT0603BRD07464KL")
            elif fault == "name":
                sexp.child(pins[0], "name")[1] = "OUT"
            elif fault == "type":
                pins[0][1] = sexp.Symbol("power_out")
            elif fault == "polarity":
                sexp.child(pins[0], "name")[1] = "A"
            elif fault == "role":
                pins[0][1] = sexp.Symbol("unspecified")
            else:
                tree = sexp.read(part.footprint_path)
                tree.append(deepcopy(sexp.children(tree, "pad")[0]))
                sexp.write(part.footprint_path, tree)
            with self.subTest(fault=fault), patch.dict(mat.parts, {code: part}), self.assertRaises(DesignError):
                p.imported(mat, self.refs, self.drawing, "U3")

    def test_kicad_export_with_physical_refs_and_short(self):
        base = native.ERCReconciliationTests()
        self.addCleanup(base.doCleanups)
        base.setUp()
        s = base.state
        before = base.drawings["quiet"]
        next(q for q in before.placements if q.ref == "C15").part = "C45783"
        next(n for n in before.nets if n.name == p.OUTPUT).shared = True
        block = next(b for b in base.plan.blocks if b.id == "quiet")
        block.shared.append(p.OUTPUT)
        drawing = candidate(before)
        refs = p.compare(before, drawing, "U3")
        with patch("eda_agent.materials.subprocess.run", side_effect=supplier):
            for c in set(refs.values()) - base.mat.parts.keys():
                base.mat.register(base.mat.import_part(c))
        p.imported(base.mat, refs, drawing, "U3")
        snap, maps = commit_block(base.project, s["snapshot"], base.plan, block, drawing, base.mat)
        references, = maps.values()
        workflow.write_library_tables(s, snap)
        xml = s["kicad"].export_netlist(base.out / base.project.primary)
        proof = p.verify_export(xml, refs, drawing, "U3", references)
        self.assertIn(references["U3"] + ".5", proof["+5V"])
        self.assertNotIn(references["U3"] + ".5", proof.get("+VA5", []))
        tree = ET.parse(xml)
        net = next(n for n in tree.findall("./nets/net") if n.get("name").endswith("/NEG_SW"))
        ET.SubElement(net, "node", ref="U6", pin="50")
        tree.write(xml)
        with self.assertRaises(DesignError):
            p.verify_export(xml, refs, drawing, "U3", references)
