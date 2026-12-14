"""Replay the Windows charge-pump wiring fault using synthetic symbols and, when present, real KiCad."""
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree as ET

from eda_agent import pin_contracts as pc, sexp, workflow
from eda_agent.agent_backends import QoderCLI
from eda_agent.kicad import KiCad, find_tools
from eda_agent.materials import ImportedPart, MaterialLibrary, footprint_signature
from eda_agent.schematic_blocks import BlockPlan, BlockReply, commit_block
from eda_agent.schematic_drawing import CompactDrawing
from eda_agent.schematic_project import stage_schematic_project
from eda_agent.spec import DesignError


def drawing(wrong=False):
    """All pins are present and assigned once, including in the invalid legacy reply."""
    power, negative, ground, plus = ("5", "4", "2", "1") if wrong else ("2", "1", "4", "5")
    return CompactDrawing.model_validate({
        "placements": [dict(ref=ref, part=code, value=value, x=x, y=90, rotation=0)
                       for ref, code, value, x in [("U4", "C11338", "TPS60403DBVR", 40),
                           ("C13", "C559769", "1uF", 85), ("C14", "C559769", "1uF", 130),
                           ("C15", "C559769", "1uF", 175), ("U3", "C11341", "REF5025AIDR", 220),
                           ("C16", "C559769", "1uF", 255)]],
        "nets": [dict(name=name, pins=pins) for name, pins in (
            ("+VA5", [("U4", power), ("C13", "1"), ("U3", "2")]),
            ("-VA5", [("U4", negative), ("C15", "1")]),
            ("GND", [("U4", ground), ("C13", "2"), ("C15", "2"), ("U3", "4"), ("C16", "2")]),
            ("CFLY_P", [("U4", plus), ("C14", "1")]),
            ("CFLY_N", [("U4", "3"), ("C14", "2")]),
            ("VREF_RAW", [("U3", "6"), ("C16", "1")]))],
        "no_connects": [("U3", n) for n in "13578"]})


def fixture_part(output, code, mpn, prefix, count):
    pins = "".join(f'(pin passive line (at -5.08 {2.54*i:.2f} 0) (length 2.54) '
                   f'(name "P{i}" (effects (font (size 1 1)))) (number "{i}" (effects (font (size 1 1)))))'
                   for i in range(1, count+1))
    symbol = sexp.parse(f'(symbol "{mpn}" (property "Reference" "{prefix}" (at 0 0 0) '
                        f'(effects (font (size 1 1)))) (symbol "{mpn}_1_1" {pins}))')
    pads = "".join(f'(pad "{i}" smd rect (at 0 {i}) (size 1 1))' for i in range(1, count+1))
    return ImportedPart(code, mpn, f"lcsc_{code}:{mpn}", f"lcsc_{code}:item", symbol,
                        output/f"{code}.kicad_sym", output/f"{code}.kicad_mod",
                        footprint_signature(sexp.parse(f'(footprint "item" {pads})')))


class PinContractTests(unittest.TestCase):
    def setUp(self):
        self.output = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (self.output/"reports").mkdir()
        self.project = stage_schematic_project("fixture", self.output, None)
        self.lib = workflow.Library(self.output, None)
        self.materials = MaterialLibrary(self.output, self.lib)
        for args in [("C11338", "TPS60403DBVR", "U", 5), ("C11341", "REF5025AIDR", "U", 8),
                     ("C559769", "fixture_cap", "C", 2)]:
            part = fixture_part(self.output, *args)
            self.materials.parts[part.code] = part
            self.materials.register(part)
        self.plan = BlockPlan.model_validate({"interface": "independent", "decisions": [], "blocks": [
            dict(id=name, title=name, scope="fixture", shared=[], copies=1, channels_per_copy=1, first_channel=1)
            for name in ("other", "supplies")]})
        self.evidence = {c: dict(lcsc_part=c, mpn=p.mpn, pin_mapping="8 VIN; 2 NC", datasheet_url="https://old.invalid")
                         for c, p in self.materials.parts.items()}

    def test_exact_quad_power_table_and_no_rewire_for_wrong_review(self):
        from types import SimpleNamespace
        part = replace(fixture_part(self.output, "C2872557", "OPA4197ID", "U", 14),
                       footprint_id="lcsc_C2872557:SOIC-14_L8.7")
        self.materials.parts[part.code] = part
        def opamp(low="NEG5V", swap=False):
            return CompactDrawing.model_validate({"placements":[{"ref":"U7","part":part.code,"value":part.mpn,
                "x":80,"y":80,"rotation":0}], "nets":[{"name":"+5VA","pins":[["U7","11" if swap else "4"]]},
                {"name":low,"pins":[["U7","4" if swap else "11"]]}], "no_connects":[]})
        pc.validate_drawing(opamp(), self.materials)
        pc.validate_drawing(opamp("GND"), self.materials)
        for value in (opamp(swap=True),opamp("CLK")):
            with self.assertRaises(DesignError):
                pc.validate_drawing(value,self.materials)
        with patch.dict(self.materials.parts, {part.code:replace(part,footprint_id="lib:TSSOP-14")}):
            with self.assertRaises(DesignError):
                pc.validate_drawing(opamp(),self.materials)
        good = pc.check_drawing(opamp(), self.materials)
        good["U7"]["file"] = "front"
        witness = pc.supply_witnesses(good)["front"]
        self.assertEqual(witness[0]["actual_power_pins"],
                         {"4":{"function":"V+","net":"+5VA"}, "11":{"function":"V−","net":"NEG5V"}})
        row = SimpleNamespace(verdict="unresolved", check_id="power_ground",
            finding="U7 OPA4197ID TI datasheet says pin 4 = V− and pin 11 is V+. Also check decoupling.")
        self.assertEqual(len(pc.review_supply_conflicts([row], witness)),2)
        row.finding = "U7 OPA4197ID: pin 4 = V+ and pin 11 is V−; capacitor C2 missing."
        self.assertEqual(pc.review_supply_conflicts([row], witness),[])
        row.finding = "U77 pin 4 = V− and pin 11 is V+ for an unrelated device."
        self.assertEqual(pc.review_supply_conflicts([row], witness),[])

    def test_exact_windows_permutation_is_rejected_before_any_write(self):
        before = (self.output/self.project.primary).read_bytes()
        with self.assertRaisesRegex(DesignError, "OUT.*负电源.*IN.*正电源.*GND.*TI SLVS324C"):
            commit_block(self.project, self.project.snapshot(), self.plan, self.plan.blocks[1],
                         drawing(True), self.materials)
        self.assertEqual((self.output/self.project.primary).read_bytes(), before)
        self.assertFalse((self.output/"blocks").exists())
        pc.validate_drawing(drawing(), self.materials)
        original = {"materials": self.evidence}
        design = pc.reviewed_design(original, self.materials)
        self.assertIn("2 VIN", design["materials"]["C11341"]["pin_mapping"])
        self.assertIn("8 DNC", design["materials"]["C11341"]["pin_mapping"])
        self.assertIn("5 CFLY+", design["materials"]["C11338"]["pin_mapping"])
        self.assertEqual(original["materials"]["C11341"]["pin_mapping"], "8 VIN; 2 NC")
        self.assertEqual(len(design["pin_mapping_revisions"]), 2)
        self.assertIs(pc.reviewed_design(design, self.materials), design)

    def test_wrong_package_identity_ground_nc_and_fake_bridge_do_not_pass(self):
        for fault in ("wrong_mpn", "wrong_pads", "missing_pin", "nc", "dnc", "short",
                      "different_caps", "not_a_cap", "reverse_fly", "unknown_rail"):
            d = drawing()
            parts = dict(self.materials.parts)
            if fault == "wrong_mpn":
                parts["C11338"] = replace(parts["C11338"], mpn="TPS60400DBVT")
            if fault in {"wrong_pads", "missing_pin"}:
                broken = fixture_part(self.output, "C11338", "TPS60403DBVR", "U", 4)
                key = "footprint_geometry" if fault == "wrong_pads" else "symbol"
                parts["C11338"] = replace(parts["C11338"], **{key: getattr(broken, key)})
            if fault == "nc":
                d.no_connects.append(d.nets[1].pins.pop(0))
            if fault == "dnc":
                d.nets[0].pins.append(d.no_connects.pop())
            if fault == "short":
                d.nets[0].pins.append(d.nets[2].pins.pop(0))
            if fault == "different_caps":
                d.nets[3].pins[1], d.nets[0].pins[1] = d.nets[0].pins[1], d.nets[3].pins[1]
            if fault == "not_a_cap":
                parts["C559769"] = fixture_part(self.output, "C559769", "fixture_r", "R", 2)
            if fault == "reverse_fly":
                d.nets[3].name, d.nets[4].name = d.nets[4].name, d.nets[3].name
            if fault == "unknown_rail":
                d.nets[1].name = "CLK-"
            with self.subTest(fault=fault), patch.object(self.materials, "parts", parts), self.assertRaises(DesignError):
                pc.validate_drawing(d, self.materials)

    def test_rail_aliases_preserve_polarity_and_unknown_does_not_pass(self):
        for positive, negative in (("+5VA", "NEG5V"), ("POS_5V", "-5VD"),
                                   ("VDD", "VEE"), ("+VA5", "5V_NEG")):
            with self.subTest(positive=positive, negative=negative):
                d = drawing()
                d.nets[0].name, d.nets[1].name = positive, negative
                pc.validate_drawing(d, self.materials)
                d.nets[0].pins[0], d.nets[1].pins[0] = d.nets[1].pins[0], d.nets[0].pins[0]
                with self.assertRaises(pc.RecoverableStageError) as caught:
                    pc.validate_drawing(d, self.materials)
                self.assertTrue(all(f.kind == "candidate_defect" for f in caught.exception.findings))
        for ambiguous in ("VOUT", "VIN", "+VNEG", "+VEE", "-VDD"):
            with self.subTest(ambiguous=ambiguous):
                d = drawing()
                d.nets[0].name = ambiguous
                with self.assertRaises(pc.RecoverableStageError) as caught:
                    pc.validate_drawing(d, self.materials)
                self.assertTrue(all(f.kind == "evidence_gap" for f in caught.exception.findings))

    def test_workflow_routes_evidence_gap_and_stalled_redraw_without_budget_exhaustion(self):
        state = dict(inputs=workflow.RunInputs("fixture", self.output, task="fixture", autonomy=3),
                     artifacts={}, schematic_project=self.project, snapshot=self.project.snapshot(),
                     library=self.lib, materials=self.materials,
                     agent_backends={"schematic_design": QoderCLI(("fake",), None)},
                     max_schematic_rounds=5, block_plan=self.plan.model_dump(), block_queue=["supplies"],
                     block_records={"supplies": dict(codes=list(self.materials.parts))},
                     schematic_design={"materials": self.evidence})
        scenarios = [drawing(True), drawing(True), drawing()]
        scenarios[1].placements[0].x += 1
        scenarios[1].nets[0].name = "+5VA"
        scenarios[2].nets[0].name = "VOUT"

        def draw(_backend, _context, folder, _cwd, attempt):
            reply = BlockReply(drawing=scenarios[draw.calls], summary="fixture", missing_materials=[])
            draw.calls += 1
            folder.mkdir(parents=True, exist_ok=True)
            (folder/f"drawing-{attempt:02d}.json").write_text(reply.model_dump_json())
            return reply
        draw.calls = 0
        with (patch.object(workflow, "draw_block", side_effect=draw),
              patch.object(MaterialLibrary, "audit", return_value=[])):
            state.update(workflow.draw_function_block(state))
            self.assertEqual(state["block_records"]["supplies"]["drawing_recovery"]["route"], "repair_candidate")
            step = workflow.draw_function_block(state)
            self.assertEqual(step["status"], "failed")
            record = step["block_records"]["supplies"]
            self.assertEqual(record["drawing_recovery"]["route"], "check_stalled_repair")
            self.assertEqual(record["drawing_attempt"], 2)
            self.assertFalse((self.output/"blocks").exists())
            # An explicit retry starts a fresh budget and checkpoints are preserved.
            record["drawing_revision_start"] = record["drawing_attempt"]
            state.update(step)
            state.pop("status")
            step = workflow.draw_function_block(state)
            self.assertEqual(step["status"], "failed")
            record = step["block_records"]["supplies"]
            self.assertEqual(record["drawing_attempt"], 3)
            self.assertEqual(record["drawing_recovery"]["route"], "verify_evidence")
            self.assertIn("证据待核实", step["reason"])

    def test_other_contract_is_data_driven_and_uses_no_template_names(self):
        sensor = pc.PinContract("SYNTH", "https://example.invalid/synthetic", "fixture table",
                                {"1": ("RETURN", "地"), "2": ("SUPPLY", "正电源")})
        self.materials.parts["C33"] = fixture_part(self.output, "C33", "SYNTH", "X", 2)
        d = CompactDrawing.model_validate(dict(
            placements=[dict(ref="X75", part="C33", value="fixture", x=100, y=80, rotation=0)],
            nets=[dict(name="AGND", pins=[("X75", "1")]), dict(name="+3V3", pins=[("X75", "2")])],
            no_connects=[]))
        with patch.dict(pc.CONTRACTS, {"C33": sensor}):
            pc.validate_drawing(d, self.materials)
            d.nets[0].name, d.nets[1].name = d.nets[1].name, d.nets[0].name
            with self.assertRaisesRegex(DesignError, "X75.1 RETURN"):
                pc.validate_drawing(d, self.materials)
        self.assertFalse(pc.check_drawing(d, self.materials))

    def test_legacy_checkpoint_bad_draft_repairs_only_its_page_and_uses_actual_xml(self):
        try:
            executable, root = find_tools(None, None)
        except DesignError as error:
            self.skipTest(str(error))
        self.lib.kicad = KiCad(executable, self.output, root)
        other = CompactDrawing.model_validate(dict(
            placements=[dict(ref=f"C{i}", part="C559769", value="1uF", x=45*i, y=90, rotation=0) for i in (1, 2)],
            nets=[dict(name=f"N{i}", pins=[("C1", i), ("C2", i)]) for i in "12"], no_connects=[]))
        snap, refs = commit_block(self.project, self.project.snapshot(), self.plan, self.plan.blocks[0],
                                  other, self.materials)
        untouched = self.output/next(iter(refs))
        before = untouched.read_bytes()
        state = dict(inputs=workflow.RunInputs("fixture", self.output, task="fixture", autonomy=3),
                     artifacts={}, schematic_project=self.project, snapshot=snap, library=self.lib,
                     materials=self.materials, agent_backends={"schematic_design": QoderCLI(("fake",), None)},
                     max_schematic_rounds=5, block_plan=self.plan.model_dump(), block_queue=["supplies"],
                     block_records={"other": dict(sheets=list(refs), references=refs),
                                    "supplies": dict(codes=list(self.materials.parts), drawing_attempt=1)},
                     schematic_design={"materials": self.evidence})

        def draw(_backend, context, folder, _cwd, attempt):
            if attempt > 2:
                self.assertIn("TI SLVS324C", context["part_evidence"]["C11338"]["pin_mapping"])
                self.assertIn("2 VIN", context["parts"]["C11341"]["pin_contract"]["mapping"])
                self.assertIn("草稿位号", context["findings"][0])
            reply = BlockReply(drawing=drawing(attempt == 2), summary="fixture", missing_materials=[])
            folder.mkdir(parents=True, exist_ok=True)
            (folder/f"drawing-{attempt:02d}.json").write_text(reply.model_dump_json())
            return reply

        with (patch.object(workflow, "draw_block", side_effect=draw),
              patch.object(MaterialLibrary, "audit", return_value=[])):  # offline fixture only
            with patch("eda_agent.schematic_blocks.validate_drawing"):
                state.update(workflow.draw_function_block(state))  # generate the legacy checkpoint
            state["schematic_design"] = {"materials": self.evidence}
            legacy = state["block_records"]["supplies"]
            self.assertEqual(legacy["drawing_attempt"], 2)
            state.update(workflow.review_schematic(state))
            self.assertEqual(state["block_queue"], ["supplies"])
            self.assertEqual(state["block_action"], "drawing")
            report = json.loads((self.output/"reports/schematic-review.json").read_text())
            bad, = [r for r in report["results"] if r["verdict"] == "unresolved"]
            self.assertEqual(bad["pin_origin"], "drawing")
            self.assertIn("CFLY_P", bad["finding"])
            self.assertEqual(len(report["pin_mapping_revisions"]), 2)
            self.assertEqual(state["block_records"]["supplies"]["pin_repair_parts"], {"U4": "C11338", "U3": "C11341"})
            removed = drawing()
            removed.placements.pop(0)
            for net in removed.nets:
                net.pins = [e for e in net.pins if e[0] != "U4"]
            with patch.object(workflow, "draw_block", return_value=BlockReply(
                    drawing=removed, missing_materials=[], summary="fixture")):
                rejected = workflow.draw_function_block(state)
            self.assertIn("保留原器件 U4 C11338", rejected["block_records"]["supplies"]["drawing_findings"][0])
            state.update(workflow.draw_function_block(state))
            self.assertEqual(legacy["references"], state["block_records"]["supplies"]["references"])
            self.assertEqual(untouched.read_bytes(), before)
            state.update(workflow.review_schematic(state))
            self.assertEqual(state["schematic_review"]["counts"]["unresolved"], 0)
            self.assertFalse(state["block_queue"])
            path = self.output/"reports/pin-contracts-02.xml"
            xml = pc.load_netlist_xml(path)
            ref = next(iter(legacy["references"].values()))["U4"]
            # Emulate a geometric short in the real export, despite a valid saved draft.
            merged = xml.find("./nets/net")
            merged.set("name", "+3V3")
            for net in xml.findall("./nets/net"):
                if net is not merged:
                    for node in net.findall("node"):
                        if node.get("ref") == ref and node.get("pin") in {"2", "4", "5"}:
                            net.remove(node)
                            merged.append(node)
            ET.ElementTree(xml).write(path)
            checks = pc.check_export(self.project, state["snapshot"], self.materials, path)
            self.assertIn("不得短接", pc.finding(checks[ref]))
            with patch.object(self.lib.kicad, "export_netlist", return_value=path):
                result = workflow.review_schematic(state)
            self.assertEqual(result["status"], "failed")
            self.assertIn("实际引脚连接不符", result["reason"])
            self.assertNotIn("block_queue", result)
