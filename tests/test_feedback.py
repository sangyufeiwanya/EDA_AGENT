"""Reproduce the failed three-gain circuit, including the supplier's U-prefix 649 kΩ."""
import tempfile
import unittest
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

from eda_agent import feedback, sexp, workflow
from eda_agent.agent_backends import QoderCLI
from eda_agent.kicad import KiCad, find_tools
from eda_agent.materials import MaterialLibrary
from eda_agent.net_partition import exported_partition_findings
from eda_agent.schematic_blocks import BlockPlan, BlockReply, commit_block, drawing_digest
from eda_agent.schematic_drawing import CompactDrawing
from eda_agent.schematic_project import stage_schematic_project
from eda_agent.spec import DesignError
from test_pin_contracts import fixture_part


def circuit(closed=False):
    placements = [("U1", "C110074"), ("U5", "C3656802"), ("R1", "C95204"), ("R2", "C861568"),
                  ("R3", "C861508"), ("R9", "C95204")]
    nets = {
        "PGA_SUM": [("U1", "6"), ("U5", "3"), ("R9", "2")],
        "IN1": [("U1", "7"), ("R1", "2"), ("R2", "2"), ("R3", "2")],
        "TIA": [("U1", "1"), ("R9", "1")],
        "RET": [("U1", "5"), ("U5", "6"), ("U5", "8"), ("U5", "9")],
        "P": [("U1", "8"), ("U5", "16")], "N": [("U1", "4"), ("U5", "7")],
        "GAIN_S0": [("U5", "11")], "GAIN_S1": [("U5", "10")],
        "LOW": [("U5", "13"), ("R1", "1")], "MED": [("U5", "14"), ("R2", "1")],
        "HIGH": [("U5", "15"), ("R3", "1")]}
    if closed:
        nets["LOW"].append(("U5", "12"))
    return CompactDrawing.model_validate(dict(
        placements=[dict(ref=r, part=c, value="fixture", x=40+37*i, y=100, rotation=0)
                    for i, (r, c) in enumerate(placements)],
        nets=[dict(name=n, pins=p, shared=n.startswith("GAIN")) for n, p in nets.items()],
        no_connects=[("U1", "2"), ("U1", "3")] + [("U5", p) for p in ("1", "2", "4", "5")]
                    + ([] if closed else [("U5", "12")])))


def net(d, name):
    return next(n for n in d.nets if n.name == name)


class FeedbackTests(unittest.TestCase):
    def setUp(self):
        self.out = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (self.out/"reports").mkdir()
        self.lib = workflow.Library(self.out, None)
        self.materials = MaterialLibrary(self.out, self.lib)
        for args in [("C110074", "OPA2192IDR", "U", 8), ("C3656802", "74HCT4051PW-Q100118", "U", 16),
                     ("C95204", "RT0603BRD0710KL", "R", 2), ("C861568", "RT0603BRD0780K6L", "R", 2),
                     ("C861508", "RT0603BRD07649KL", "U", 2), ("C559769", "fixture_cap", "C", 2),
                     ("C28730", "STM32F407VET6", "U", 100)]:
            part = fixture_part(self.out, *args)
            if part.code == "C28730":
                for i, pin in enumerate(sexp.children(sexp.child(part.symbol, "symbol"), "pin")):
                    sexp.child(pin, "at")[1:3] = [25.4*(i//25), 2.54*(i%25)]
            self.materials.parts[part.code] = part
            self.materials.register(part)

    def test_reachable_open_nc_uses_actual_resistors_and_numeric_pins(self):
        with self.assertRaisesRegex(DesignError, r"U1.7 OUT.*U1.6.*U5.3 Z.*011→Y3\(U5.12\).*10 kΩ"):
            feedback.validate_drawing({}, circuit(), self.materials)
        d = circuit(True)
        feedback.validate_drawing({}, d, self.materials)
        loop, = feedback._drawing_loops(d, self.materials)
        self.assertEqual(loop["states"], [0, 1, 2, 3])
        # Two authenticated direct branches still identify the bank, but
        # neither a capacitor nor an arbitrary U-prefix part closes Y2.
        for code in ("C559769", "C861508"):
            d.placements[4].part = code
            self.materials.parts["C861508"] = replace(self.materials.parts["C861508"], mpn="unrelated")
            with self.assertRaisesRegex(DesignError, "010→Y2"):
                feedback.validate_drawing({}, d, self.materials)

    def test_enable_and_shared_selector_correlation_or_permanent_path(self):
        d = circuit(True)
        net(d, "RET").pins.remove(("U5", "6"))
        net(d, "GAIN_S0").pins.append(("U5", "6"))
        with self.assertRaisesRegex(DesignError, "E=1"):
            feedback.validate_drawing({}, d, self.materials)
        d.placements.append(d.placements[2].model_copy(update={"ref": "R99"}))
        net(d, "PGA_SUM").pins.append(("R99", "1"))
        net(d, "IN1").pins.append(("R99", "2"))
        feedback.validate_drawing({}, d, self.materials)
        d = circuit()
        net(d, "RET").pins.append(("U5", "10"))
        d.nets.remove(net(d, "GAIN_S1"))
        feedback.validate_drawing({}, d, self.materials)  # Only Y0/Y1 reachable.
        # S2 tied to S1, not independent: only 000,001,110,111.
        net(d, "RET").pins.remove(("U5", "9"))
        net(d, "RET").pins.remove(("U5", "10"))
        d.nets.append(net(circuit(), "GAIN_S1").model_copy(update={"pins": [("U5", "9"), ("U5", "10")]}))
        loop, = feedback._drawing_loops(d, self.materials)
        self.assertEqual(loop["missing"], [6, 7])

    def test_unrelated_mux_or_unreviewed_package_not_inferred_from_labels(self):
        d = circuit()
        net(d, "PGA_SUM").pins.remove(("U5", "3"))
        net(d, "TIA").pins.append(("U5", "3"))
        self.assertFalse(feedback._drawing_loops(d, self.materials))
        d = circuit()
        for r in ("R2", "R3"):
            net(d, "IN1").pins.remove((r, "2"))
            net(d, "TIA").pins.append((r, "2"))
        self.assertFalse(feedback._drawing_loops(d, self.materials))
        self.materials.parts["C3656802"] = replace(self.materials.parts["C3656802"], mpn="74HC4051")
        self.assertFalse(feedback._drawing_loops(circuit(), self.materials))

    def checkpoint(self, closed=False):
        project = stage_schematic_project("fixture", self.out, None)
        plan = BlockPlan.model_validate(dict(interface="control", decisions=[], blocks=[
            dict(id=k, title=k, scope="fixture", shared=["GAIN_S0", "GAIN_S1"], copies=n,
                 channels_per_copy=1, first_channel=1) for k, n in (("logic", 1), ("filter", 4))]))
        mcu = CompactDrawing.model_validate(dict(
            placements=[dict(ref="U1", part="C28730", value="STM32", x=80, y=110, rotation=0)],
            nets=[dict(name=f"GAIN_S{i}", shared=True, pins=[("U1", str(i+2))]) for i in range(2)],
            no_connects=[("U1", str(i)) for i in range(1, 101) if i not in (2, 3)]))
        records, snap = {}, project.snapshot()
        for block, drawing in zip(plan.blocks, (mcu, circuit(closed))):
            snap, refs = commit_block(project, snap, plan, block, drawing, self.materials)
            folder = self.out/"reports"/"blocks"/block.id
            folder.mkdir(parents=True, exist_ok=True)
            reply = BlockReply(drawing=drawing, summary="fixture", missing_materials=[])
            (folder/"drawing-01.json").write_text(reply.model_dump_json(), encoding="utf-8")
            records[block.id] = dict(sheets=list(refs), references=refs, status="saved",
                                     codes=sorted({p.part for p in drawing.placements}), drawing_attempt=1,
                                     drawing_response=1, drawing_digest=drawing_digest(drawing),
                                     sheet_digests={f: sha256(snap.files[Path(f)].source.encode()).hexdigest() for f in refs})
        return dict(inputs=workflow.RunInputs("fixture", self.out, task="fixture", autonomy=3),
                    artifacts={}, schematic_project=project, snapshot=snap, library=self.lib,
                    materials=self.materials, agent_backends={"schematic_design": QoderCLI(("fake",), None)},
                    max_schematic_rounds=5, block_plan=plan.model_dump(), block_queue=[], block_records=records,
                    schematic_design={"materials": {code: {} for code in self.materials.parts}})

    def test_targeted_bounded_repair_guards_other_pins_and_keeps_correct_pages(self):
        state = self.checkpoint()
        files = state["block_records"]["filter"]["sheets"]
        before = {f: (self.out/f).read_bytes() for f in files}
        self.assertEqual(workflow.review_schematic(state)["block_queue"], ["filter"])
        repair = workflow.verify_schematic(state)
        self.assertEqual(repair["block_queue"], ["filter"])
        self.assertEqual(repair["block_action"], "drawing")
        self.assertNotIn("feedback_guard", state["block_records"]["filter"])
        record = repair["block_records"]["filter"]
        self.assertIn("U5.12", record["drawing_findings"][0])
        self.assertEqual(before, {f: (self.out/f).read_bytes() for f in files})
        altered = circuit(True)
        net(altered, "RET").pins.append(net(altered, "GAIN_S1").pins.pop())
        with self.assertRaisesRegex(DesignError, "保留原位号"):
            feedback.validate_drawing(record, altered, self.materials)
        fb = circuit(True)
        fb.placements[2].x += 2.54
        feedback.validate_drawing(record, fb, self.materials)
        with patch.object(workflow, "saved_ads8588s_findings", return_value=[
                (state["block_records"]["logic"]["sheets"][0], "另一个已核实问题", False)]):
            self.assertEqual(workflow.review_schematic(state)["block_queue"], ["logic", "filter"])
        self.assertEqual(workflow.review_schematic({**state, "max_schematic_rounds": 1})["status"], "failed")
        state["block_records"]["filter"]["sheet_digests"][files[-1]] = "edited"
        self.assertEqual(workflow._template_repairs(state, "review_schematic"), {})

    def test_agent_cannot_edit_the_interface_or_drop_loop_then_can_repair_in_place(self):
        state = self.checkpoint()
        controller = self.out/state["block_records"]["logic"]["sheets"][0]
        before = controller.read_bytes()
        state.update(workflow.review_schematic(state))
        old_refs = state["block_records"]["filter"]["references"]

        def draw(_backend, context, folder, _output, attempt):
            self.assertIn("U5.12", context["findings"][0])
            self.assertIn(["U5", "12"], context["previous_drawing"]["no_connects"])
            if attempt == 2:
                return BlockReply(drawing=None, missing_materials=["不要请求新料"], summary="fixture")
            draft = circuit(True)
            if attempt == 3:
                draft.placements.pop(1)
            result = BlockReply(drawing=draft, summary="fixture", missing_materials=[])
            (folder/f"drawing-{attempt:02d}.json").write_text(result.model_dump_json(), encoding="utf-8")
            return result

        with (patch.object(workflow, "draw_block", side_effect=draw),
              patch.object(MaterialLibrary, "audit", return_value=[])):
            for _ in range(2):
                state.update(workflow.draw_function_block(state))
                self.assertEqual(state["block_action"], "drawing")
                self.assertEqual(state["block_queue"], ["filter"])
            state.update(workflow.draw_function_block(state))
        self.assertEqual(state["block_queue"], [])
        self.assertNotIn("feedback_guard", state["block_records"]["filter"])
        self.assertEqual(state["block_records"]["filter"]["references"], old_refs)
        self.assertEqual(before, controller.read_bytes())
        self.assertEqual(workflow._template_repairs(state, "review_schematic"), {})

    def test_actual_kicad_xml_reset_risk_requires_complete_evidence(self):
        try:
            executable, root = find_tools(None, None)
        except DesignError as error:
            self.skipTest(str(error))
        self.lib.kicad = KiCad(executable, self.out, root)
        state = self.checkpoint(True)
        workflow.write_library_tables(state, state["snapshot"])
        xml = self.lib.kicad.export_netlist(self.out/state["schematic_project"].primary)
        self.assertEqual(exported_partition_findings(state, xml), [])
        report = feedback.export_report(state, xml)
        self.assertEqual(len(report["loops"]), 4)
        self.assertFalse(report["errors"])
        self.assertIn("先断后通", report["advisories"][0])
        self.assertEqual(sum("复位" in n for n in report["advisories"]), 2)
        self.assertFalse(any("复位" in n for n in feedback.export_report(
            {**state, "block_queue": ["logic"]}, xml)["advisories"]))
        self.assertNotIn("feedback_review", workflow.unverified_artifacts({"feedback_review": "old.json"}))
