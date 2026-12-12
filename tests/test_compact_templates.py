"""A drawing is one template, even when the requested board has many physical copies."""
import json
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import patch

from eda_agent import sexp, workflow
from eda_agent.agent_backends import QoderCLI
from eda_agent.compact_templates import expanded_template_error
from eda_agent.library import Library
from eda_agent.materials import ImportedPart, MaterialLibrary
from eda_agent.schematic_blocks import (Block, BlockPlan, BlockReply, accepted_drawing, block_port_contract,
                                       concrete_net, instantiated_drawing)
from eda_agent.schematic_drawing import CompactDrawing, Net
from eda_agent.schematic_project import stage_schematic_project


def repeated(shared, *, first=1, copies=2, channels=8):
    block = Block(id="bank", title="bank", scope="量程设 ±5 V", shared=shared, copies=copies,
                  channels_per_copy=channels, first_channel=first)
    names = dict.fromkeys(concrete_net(n, block, copy) for n in shared for copy in range(copies))
    peer = Block(id="peer", title="peer", scope="peer", shared=list(names), copies=1,
                 channels_per_copy=1, first_channel=1)
    return BlockPlan(blocks=[block, peer], interface="fixture", decisions=[])


def adc():
    # Reduced geometry. Use the actual repeated ADC signal grammar and RANGE conflict.
    pins = {"ADC{copy}_CS": "15", "ADC{copy}_DOUTA": "24", "BUSY{copy}": "14",
            **{f"IN{{ch{i}}}": str(47 + 2*i) for i in range(1, 9)},
            "+VA5": "1", "REF25": "42", "ADC_CONVST": "9", "ADC_SCLK": "12", "ADC_RST": "11"}
    plan = repeated([*pins, "GND", "+3V3"])
    draft = CompactDrawing(
        placements=[dict(ref=r, part=p, x=x, y=100, rotation=0, value=v) for r, p, x, v in
                    [("U1", "C575544", 50, "ADC"), ("C8", "C559769", 120, "1uF"), ("C9", "C559769", 180, "1uF")]],
        nets=[Net(name=name, shared=True, pins=[("U1", pin)]) for name, pin in pins.items()] + [
            Net(name="GND", shared=True, pins=[("U1", "2"), ("C8", "2"), ("C9", "2")]),
            Net(name="+3V3", shared=True, pins=[("U1", "23"), ("U1", "8")]),
            Net(name="REGCAP1", pins=[("U1", "36"), ("C8", "1")]),
            Net(name="REGCAP2", pins=[("U1", "39"), ("C9", "1")])], no_connects=[])
    placements, nets = [], {}
    for copy in range(2):
        refs = {"U1": f"U{copy+1}", "C8": f"C{8+2*copy}", "C9": f"C{9+2*copy}"}
        page = instantiated_drawing(draft, plan.blocks[0], copy, refs)
        placements.extend(page.placements)
        for net in page.nets:
            key = net.name if net.shared else f"{net.name}_{copy+1}"
            if key in nets:
                nets[key].pins.extend(net.pins)
            else:
                nets[key] = net.model_copy(deep=True, update={"name": key})
    return plan, draft, CompactDrawing(placements=placements, nets=list(nets.values()), no_connects=[])


class CompactTemplateTests(unittest.TestCase):
    def setUp(self):
        self.plan, self.compact, self.expanded = adc()
        self.block = self.plan.blocks[0]
        out = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.folder = out / "reports/blocks/bank"
        self.folder.mkdir(parents=True)
        project, lib = stage_schematic_project("demo", out, None), Library(out, None)
        materials = MaterialLibrary(out, lib)
        for ref, code, mpn in (("U1", "C575544", "ADS8588SIPMR"), ("C8", "C559769", "CC0603KRX7R9BB105")):
            numbers = [n for net in self.compact.nets for r, n in net.pins if r == ref]
            pins = "".join(f'(pin passive line (at 0 {i*2.54} 0) (length 2.54) (name "~") (number "{n}"))'
                           for i, n in enumerate(numbers))
            sym = sexp.parse(f'(symbol "pin" (symbol "pin_1_1" {pins}))')
            part = ImportedPart(code, mpn, f"lcsc_{code}:pin", f"lcsc_{code}:item", sym,
                                out/f"{code}.kicad_sym", out/f"{code}.kicad_mod", Counter())
            materials.parts[code] = part
            materials.register(part)
        self.state = dict(inputs=workflow.RunInputs("demo", out, task="fixture", autonomy=3),
                          schematic_project=project, snapshot=project.snapshot(), library=lib, materials=materials,
                          agent_backends={"schematic_design": QoderCLI(("fake",), None)}, max_schematic_rounds=5,
                          block_plan=self.plan.model_dump(), block_queue=["bank"], artifacts={},
                          block_records={"bank": dict(codes=list(materials.parts), drawing_attempt=10, drawing_response=10,
                              drawing_revision_start=10, interface_attempt=2, drawing_findings=["BUSY1 U2.14 旧短接"])},
                          schematic_design={"materials": {code: {"mpn": part.mpn} for code, part in materials.parts.items()}})

    def save(self, number, draft, **changes):
        reply = BlockReply(drawing=draft, summary="fixture", missing_materials=[]).model_copy(update=changes)
        (self.folder / f"drawing-{number:02d}.json").write_text(reply.model_dump_json(), encoding="utf-8")
        return reply

    def test_drafts_7_to_10_do_not_displace_compact_6_or_trigger_interface_repair(self):
        fixed = {"+VA5", "+3V3", "REF25", "GND", "ADC_CONVST", "ADC_SCLK", "ADC_RST"}
        self.assertEqual({net.name for net in self.expanded.nets if net.shared},
                         fixed | {"ADC1_CS", "ADC2_CS", "ADC1_DOUTA", "ADC2_DOUTA", "BUSY1", "BUSY2"}
                         | {f"IN{i}" for i in range(1, 17)})
        self.save(6, self.compact)
        for i in range(7, 11):
            self.save(i, self.expanded)
        raw = (self.folder/"drawing-06.json").read_bytes()

        def fake_agent(_backend, prompt, _type, **kw):
            self.assertIn("literal KEYS", prompt)
            context = json.loads(prompt.rsplit("\n", 1)[1])
            self.assertEqual(context["previous_drawing"], self.compact.model_dump(mode="json"))
            self.assertEqual(context["template_repair"]["base_attempt"], 6)
            self.assertIn("U1.8 RANGE", " ".join(context["findings"]))
            self.assertNotIn("旧短接", str(context["findings"]))
            return self.save(11, self.expanded)

        with patch("eda_agent.schematic_blocks.run_structured", side_effect=fake_agent):
            result = workflow.draw_function_block(self.state)
        record = result["block_records"]["bank"]
        self.assertEqual((result["block_action"], record["drawing_attempt"], record["interface_attempt"]),
                         ("drawing", 11, 2))
        self.assertFalse(record.get("interface_issue"))
        self.assertNotIn("drawing_digest", record)
        message, = record["drawing_findings"]
        for text in ("只画 1 份 8 通道", "ADC{copy}_CS → ADC1_CS, ADC2_CS", "BUSY{copy} → BUSY1, BUSY2",
                     "IN{ch1} → IN1, IN9", "IN{ch8} → IN8, IN16"):
            self.assertIn(text, message)
        self.assertNotIn("短接多个独立输出", message)
        # A compact base is only context, never an authorization to bypass electrical checks.
        with patch.object(workflow, "draw_block", return_value=self.save(12, self.compact)) as draw:
            retry = workflow.draw_function_block({**self.state, **result})
        self.assertEqual(draw.call_args.args[1]["template_repair"]["base_attempt"], 6)
        self.assertIn("RANGE", retry["block_records"]["bank"]["drawing_findings"][0])
        corrected = self.compact.model_copy(deep=True)
        rail = next(n for n in corrected.nets if n.name == "+3V3")
        next(n for n in corrected.nets if n.name == "GND").pins.append(rail.pins.pop())
        with patch.object(workflow, "draw_block", return_value=self.save(13, corrected)):
            saved = workflow.draw_function_block({**self.state, **retry})
        record = saved["block_records"]["bank"]
        self.assertEqual(record["status"], "saved")
        self.assertEqual(len(record["sheets"]), 2)
        self.assertEqual(accepted_drawing(self.state["inputs"].output, self.block, record), corrected)
        self.assertEqual((self.folder/"drawing-06.json").read_bytes(), raw)

    def test_only_verified_physical_endpoints_and_current_port_set_are_context(self):
        self.save(10, self.expanded)
        wrong_pin = self.compact.model_copy(deep=True)
        wrong_pin.nets[0].pins = [("U1", "999")]
        self.save(9, wrong_pin)
        self.save(8, self.compact, missing_materials=["unresolved"])
        unnamed = self.compact.model_copy(deep=True)
        unnamed.nets[0].name = "OLD_CS"
        self.save(7, unnamed)
        unverified = self.compact.model_copy(deep=True)
        unverified.placements[1].part = "C999999"
        self.save(6, unverified)
        (self.folder/"drawing-05.json").write_text("broken")
        with patch.object(workflow, "draw_block", return_value=self.save(11, self.expanded)) as draw:
            workflow.draw_function_block(self.state)
        context = draw.call_args.args[1]
        self.assertNotIn("previous_drawing", context)
        self.assertIsNone(context["template_repair"]["base_attempt"])

    def test_new_confirmations_locked_parts_and_required_endpoints_filter_prior_candidates(self):
        self.save(6, self.compact)
        self.save(10, self.expanded)
        for rule in (dict(material_confirmations=[dict(part=dict(lcsc_part="C559769", mpn="fixture"),
                                                      minimum_placements=3)]),
                     dict(material_substitutions=[dict(lcsc_part="C999", mpn="fixture")]),
                     dict(pin_repair_parts={"U9": "C575544"}), dict(redraw_ports=[["GND", "U1", "8"]])):
            with self.subTest(rule=rule), patch.dict(self.state["block_records"]["bank"], rule), \
                    patch.object(workflow, "draw_block", return_value=self.save(11, self.expanded)) as draw:
                workflow.draw_function_block(self.state)
                self.assertNotIn("previous_drawing", draw.call_args.args[1])

    def test_explicit_physical_dispute_still_reaches_interface_review(self):
        from eda_agent.schematic_blocks import InterfaceIssue
        issue = InterfaceIssue(reason="fixture: physical pin contradiction", networks=["ADC{copy}_CS"])
        with patch.object(workflow, "draw_block", return_value=self.save(11, self.expanded, interface_issue=issue)):
            outcome = workflow.draw_function_block(self.state)
        self.assertEqual(outcome["block_action"], "interface")
        self.assertEqual(outcome["block_records"]["bank"]["interface_issue"], issue.model_dump())

    def test_alternate_grammar_offsets_and_true_interface_disputes(self):
        plan = repeated(["TAP{ch1}", "~{SEL{copy}}", "TAP{ch2}", "GA1"], first=5, copies=3, channels=2)
        block = plan.blocks[0]
        contract = block_port_contract(plan, block)
        def issue(*names):
            draft = self.compact.model_copy(update={"nets": [
                Net(name=n, shared=True, pins=[("U1", str(i))]) for i, n in enumerate(names)]})
            return expanded_template_error(block, contract, draft)
        self.assertIn("TAP{ch1} → TAP5, TAP7, TAP9", issue("TAP7", "~{SEL2}", "TAP8", "GA1"))
        self.assertIn("~{SEL{copy}} → ~{SEL1}, ~{SEL2}, ~{SEL3}", issue("TAP{ch1}", "~{SEL2}", "TAP{ch2}", "GA1"))
        self.assertFalse(issue(*block.shared))
        self.assertFalse(issue("TAP7", "~{SEL2}", "TAP8"))  # real missing fixed GA1
        self.assertFalse(issue("TAP7", "~{SEL2}", "TAP8", "GA1", "NEW"))
        self.assertFalse(issue("TAP7", "~{SEL2}", "GA1"))  # missing slot with no expanded counterpart
        self.assertFalse(issue("TAP70", "~{SEL2}", "TAP8", "GA1"))
        self.assertFalse(expanded_template_error(block.model_copy(update={"copies": 1}), contract, self.expanded))
