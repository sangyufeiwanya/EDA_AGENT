"""Replay legacy agent connection edges. Synthetic symbols test grammar, not part qualification."""
import json
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import patch

from eda_agent import sexp, workflow
from eda_agent.agent_backends import QoderCLI
from eda_agent.materials import ImportedPart, MaterialLibrary
from eda_agent.schematic_blocks import BlockPlan, BlockReply, block_library, review_block_drawings
from eda_agent.schematic_drawing import normalize_pin_edges
from eda_agent.schematic_project import stage_schematic_project
from eda_agent.spec import DesignError


SHARED = ["+5V", "+3V3", "GND"]
EXPECTED = [[["U2", "3"]], [["U2", "2"], ["U2", "4"], ["C9", "1"]], [["U2", "1"], ["C9", "2"]]]


def draft():
    return BlockReply.model_validate({"summary": "fixture", "missing_materials": [], "drawing": {
        "placements": [dict(ref="U2", part="C11", value="fixture", x=70, y=70, rotation=0),
                       dict(ref="C9", part="C12", value="fixture", x=110, y=70, rotation=0)],
        "nets": [dict(name="+5V", shared=True, pins=[["U2-3", "U2-3"]]),
                 dict(name="+3V3", shared=True, pins=[["U2-2", "U2-4"], ["U2-2", "C9-1"]]),
                 dict(name="GND", shared=True, pins=[["U2-1", "C9-2"]])], "no_connects": []}})


class PinEdgeTests(unittest.TestCase):
    def setUp(self):
        self.output = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.folder = self.output / "reports/blocks/ldo_3v3"
        self.folder.mkdir(parents=True)
        project = stage_schematic_project("demo", self.output, None)
        library = workflow.Library(self.output, None)
        materials = MaterialLibrary(self.output, library)
        for code, count in (("C11", 4), ("C12", 2)):
            pins = "".join(f'(pin passive line (at 0 {5*i} 0) (length 2.54) (name "~") (number "{i}"))'
                           for i in range(1, count + 1))
            symbol = sexp.parse(f'(symbol "pin" (symbol "pin_1_1" {pins}))')
            part = ImportedPart(code, "fixture", f"lcsc_{code}:pin", f"lcsc_{code}:item", symbol,
                                self.output / f"{code}.kicad_sym", self.output / f"{code}.kicad_mod", Counter())
            materials.parts[code] = part
            materials.register(part)
        self.parts = block_library(materials, list(materials.parts))
        self.plan = BlockPlan.model_validate({"interface": "power", "decisions": [], "blocks": [
            dict(id=name, title=name, scope=name, shared=SHARED, copies=1, channels_per_copy=1, first_channel=1)
            for name in ("ldo_3v3", "peer")
        ]})
        self.record = dict(codes=["C11", "C12"], drawing_attempt=3, drawing_response=3)
        self.state = dict(inputs=workflow.RunInputs("demo", self.output, task="fixture", autonomy=3),
                          artifacts={}, schematic_project=project, snapshot=project.snapshot(), library=library,
                          materials=materials, agent_backends={"schematic_design": QoderCLI(("fake",), None)},
                          max_schematic_rounds=5, block_plan=self.plan.model_dump(), block_queue=["ldo_3v3"],
                          block_records={"ldo_3v3": self.record},
                          schematic_design={"materials": {code: {"mpn": "fixture"} for code in materials.parts}})

    def test_windows_edge_reply_and_prior_draft_use_identical_physical_pins_through_review(self):
        (self.folder / "drawing-03.json").write_text(draft().model_dump_json(), encoding="utf-8")
        reply = draft()
        reply.drawing.nets[0].pins = [("U2-3", "+5V")]

        def fake_agent(_backend, prompt, _type, **kw):
            self.assertIn('["U1","3"]', prompt)
            context = json.loads(prompt.rsplit("\n", 1)[1])
            self.assertEqual([n["pins"] for n in context["previous_drawing"]["nets"]], EXPECTED)
            kw["response_file"].write_text(reply.model_dump_json(), encoding="utf-8")
            return reply

        with patch("eda_agent.schematic_blocks.run_structured", side_effect=fake_agent) as agent:
            result = workflow.draw_function_block(self.state)
        agent.assert_called_once()
        record = result["block_records"]["ldo_3v3"]
        self.assertEqual(record["status"], "saved")
        self.assertEqual(record["normalized_pin_edges"], 4)
        self.assertEqual((self.folder / "drawing-04.json").read_text(encoding="utf-8"), reply.model_dump_json())
        saved = json.loads((self.folder / "drawing-04.canonical.json").read_text(encoding="utf-8"))
        self.assertEqual([net["pins"] for net in saved["drawing"]["nets"]], EXPECTED)
        page, = record["sheets"]
        tree = sexp.read(self.output / page)
        self.assertEqual(Counter(n[1] for n in sexp.children(tree, "global_label")), {"+5V": 1, "+3V3": 3, "GND": 2})
        reviewed = review_block_drawings(self.output, self.plan, result["block_records"], result["snapshot"])
        refs = record["references"][page]
        self.assertEqual([n["pins"] for n in reviewed[page]["nets"]],
                         [[[refs[ref], pin] for ref, pin in pins] for pins in EXPECTED])

    def test_post_normalization_changes_bind_exact_receipt_without_replacing_raw_reply(self):
        from eda_agent.schematic_blocks import accepted_drawing
        raw = draft()
        # Start with canonical pins: the annotation alone must select the final receipt.
        raw = raw.model_copy(update={"drawing": normalize_pin_edges(raw.drawing, self.parts, SHARED)})
        raw = raw.model_copy(update={"drawing": raw.drawing.model_copy(
            update={"verified_pin_notes": {"U2": "unverified agent prose"}})})

        def fake_agent(_backend, prompt, _type, **kw):
            kw["response_file"].write_text(raw.model_dump_json(), encoding="utf-8")
            return raw

        def annotate(drawing, *_args, **_kwargs):
            return drawing.model_copy(update={"verified_pin_notes": {"U2": "PAD A=2 K=4"}})

        with (patch("eda_agent.schematic_blocks.run_structured", side_effect=fake_agent),
              patch("eda_agent.indicator_polarity.annotate", side_effect=annotate)):
            result = workflow.draw_function_block(self.state)
        record = result["block_records"]["ldo_3v3"]
        self.assertEqual(record["status"], "saved")
        self.assertNotIn("normalized_pin_edges", record)
        self.assertEqual(record["canonical_drawing_response"], 4)
        self.assertEqual((self.folder / "drawing-04.json").read_text(encoding="utf-8"), raw.model_dump_json())
        canonical = accepted_drawing(self.output, self.plan.blocks[0], record)
        self.assertEqual(canonical.verified_pin_notes, {"U2": "PAD A=2 K=4"})
        page, = record["sheets"]
        placed_ref = record["references"][page]["U2"]
        self.assertNotEqual(placed_ref, "U2")  # Exercises local-to-physical ref renumbering.
        tree = sexp.read(self.output / page)
        from eda_agent.materials import properties
        placed = next(s for s in sexp.children(tree, "symbol") if properties(s)["Reference"] == placed_ref)
        self.assertEqual(properties(placed)["Physical pads"], "PAD A=2 K=4")
        (self.folder / "drawing-04.canonical.json").write_text(raw.model_dump_json(), encoding="utf-8")
        self.assertIsNone(accepted_drawing(self.output, self.plan.blocks[0], record))

    def test_ambiguous_mixed_unknown_or_unplaced_edge_is_not_converted(self):
        for edges in [[("U2-9", "+5V")], [("C8-1", "U2-3")], [("U2-3", "GND")], [("+5V", "+5V")],
                      [("U2-3", "+5V"), ("U2", "3")], [("U2-3", "C9-01")], [("U2-3", "u2-3")]]:
            item = draft().drawing
            item.nets[0].pins = edges
            with self.subTest(edges=edges), self.assertRaises(DesignError):
                normalize_pin_edges(item, self.parts, SHARED)
        item = draft().drawing
        item.nets[0].pins = [("U2-3", "+5V")]
        with self.assertRaises(DesignError):
            normalize_pin_edges(item, self.parts, ["GND"])
        item.nets[0].shared = False
        with self.assertRaises(DesignError):
            normalize_pin_edges(item, self.parts, SHARED)
        item = draft().drawing
        item.placements[0].unit = 2
        with self.assertRaises(DesignError):
            normalize_pin_edges(item, self.parts, SHARED)

    def test_label_like_a_reference_is_accepted_only_when_unambiguous(self):
        item = draft().drawing
        item.nets[0].name = "GA1"
        item.nets[0].pins = [("GA1", "U2-3")]
        self.assertEqual(normalize_pin_edges(item, self.parts, ["GA1"]).nets[0].pins, [("U2", "3")])
        for conflict in ("C9", "C9-1"):
            item.nets[0].name = conflict
            item.nets[0].pins = [("U2-3", conflict)]
            with self.subTest(name=conflict), self.assertRaises(DesignError):
                normalize_pin_edges(item, self.parts, [conflict])

    def test_real_renderer_still_rejects_cross_net_nc_canonical_duplicates_and_missing_pin(self):
        for case in ("cross_net", "nc", "canonical", "missing"):
            reply = draft()
            drawing = reply.drawing
            if case == "cross_net":
                drawing.nets[2].pins.append(("U2-3", "C9-2"))
            elif case == "nc":
                drawing.no_connects.append(("U2", "3"))
            elif case == "canonical":
                drawing.nets[0].pins = [("U2", "3"), ("U2", "3")]
            else:
                drawing.nets[1].pins.pop()
            with self.subTest(case=case), patch.object(workflow, "draw_block", return_value=reply):
                result = workflow.draw_function_block(self.state)
                self.assertEqual(result["block_action"], "drawing")
                self.assertIn("每个引脚只能进入一个网络", result["block_records"]["ldo_3v3"]["drawing_findings"][0])
                self.assertFalse((self.output / "blocks/ldo_3v3-01.kicad_sch").exists())
