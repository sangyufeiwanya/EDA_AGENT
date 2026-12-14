"""Fresh drafts may move one verified passive; replay and unverified exports may not."""
import tempfile
import unittest
from collections import Counter
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from eda_agent import frozen_geometry
from pydantic import ValidationError

from eda_agent import schematic_clearance as clearance, sexp, workflow
from eda_agent.agent_backends import QoderCLI
from eda_agent.kicad import KiCad, find_tools
from eda_agent.library import Library
from eda_agent.materials import ImportedPart, MaterialLibrary
from eda_agent.net_partition import exported_partition_findings
from eda_agent.schematic_blocks import BlockPlan, BlockReply, accepted_drawing, commit_block, drawing_digest
from eda_agent.schematic_drawing import CompactDrawing, StubConflict
from eda_agent.schematic_project import stage_schematic_project
from eda_agent.spec import DesignError


def adc_fixture():
    # Measured centres and REGCAP2 anchors; reduced pin vocabulary for isolated geometry testing.
    rows = [("U1", "C575544", 60, 95), ("C1", "C116808", 35, 140), ("C2", "C14663", 52, 140),
            ("C3", "C14663", 69, 140), ("C4", "C559769", 86, 140), ("C5", "C14663", 103, 140),
            ("C6", "C116808", 35, 160), ("C7", "C116808", 55, 160), ("C8", "C559769", 60, 120),
            ("C9", "C559769", 78, 120), ("R1", "C98220", 120, 45)]
    return CompactDrawing(placements=[dict(ref=r, part=p, x=x, y=y, rotation=0,
                                          value="1uF" if p == "C559769" else "fixture") for r, p, x, y in rows],
                          nets=[dict(name="GND", shared=True, pins=[("U1", "2"), *((r, "2") for r, *_ in rows[1:])]),
                                dict(name="+3V3", shared=True, pins=[(r, "1") for r, *_ in rows[1:] if r not in {"C8", "C9"}]),
                                dict(name="REGCAP1", pins=[("U1", "36"), ("C8", "1")]),
                                dict(name="REGCAP2", pins=[("U1", "39"), ("C9", "1")])],
                          no_connects=[("U1", "50")])


class ClearanceTests(unittest.TestCase):
    def setUp(self):
        out = self.out = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.project = stage_schematic_project("fixture", out, None)
        self.raw = adc_fixture()
        self.plan = BlockPlan.model_validate({"interface": "signals", "decisions": [], "blocks": [
            dict(id="adc", title="adc", scope="fixture", shared=["GND", "+3V3"], copies=2,
                 channels_per_copy=8, first_channel=1)]})
        self.block = self.plan.blocks[0]
        self.materials = MaterialLibrary(out, Library(out, None))
        for p in self.raw.placements:
            if p.part in self.materials.parts:
                continue
            prefix = p.ref[0]
            pins = [("1", -5.08, 0, 0), ("2", 5.08, 0, 180)]
            if prefix == "U":
                pins = [("39", 22.86, -24.13, 180), ("36", 22.86, -16.51, 180),
                        ("2", -22.86, 31.75, 0), ("50", 22.86, -39.37, 180)]
            kind = "unspecified" if prefix == "U" else "passive"
            body = "".join(f'(pin {kind} line (at {x} {y} {a}) (length 2.54) (name "~") (number "{n}"))'
                           for n, x, y, a in pins)
            sym = sexp.parse(f'(symbol "Part" (property "Reference" "{prefix}") (symbol "Part_0_1" {body}))')
            mpn = {"C575544": "ADS8588SIPMR", "C559769": "CC0603KRX7R9BB105"}.get(p.part, "fixture")
            part = ImportedPart(p.part, mpn, f"lcsc_{p.part}:Part", f"lcsc_{p.part}:Test", sym,
                                out / f"{p.part}.kicad_sym", out / f"{p.part}.kicad_mod", Counter())
            self.materials.parts[p.part] = part
            self.materials.register(part)
        self.paths = [f"blocks/adc-{n:02d}.kicad_sch" for n in (1, 2)]
        self.refs = {path: {"U1": f"U{i}", "C9": f"C{i}9"} for i, path in enumerate(self.paths, 3)}

    def conflict(self, drawing):
        with self.assertRaises(StubConflict) as caught:
            commit_block(self.project, self.project.snapshot(), self.plan, self.block, drawing,
                         self.materials, previous_refs=self.refs)
        return caught.exception

    def state(self):
        try:
            exe, root = find_tools(None, None)
        except DesignError as error:
            self.skipTest(str(error))
        return dict(inputs=workflow.RunInputs("fixture", self.out, task="fixture", autonomy=3),
                    kicad=KiCad(exe, self.out, root), schematic_project=self.project, snapshot=self.project.snapshot(),
                    library=self.materials.library, materials=self.materials, artifacts={}, block_plan=self.plan.model_dump(),
                    block_queue=["adc"], block_records={"adc": dict(codes=list(self.materials.parts),
                        drawing_attempt=5, drawing_revision_start=5, references=self.refs)},
                    agent_backends={"schematic_design": QoderCLI(("fake",), None)}, max_schematic_rounds=5,
                    schematic_design={"materials": {c: {"mpn": p.mpn} for c, p in self.materials.parts.items()}})

    def run_reply(self, state):
        reply = BlockReply(drawing=self.raw, summary="fixture", missing_materials=[])
        folder = self.out / "reports/blocks/adc"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / "drawing-06.json"
        raw = reply.model_dump_json()
        path.write_text(raw, encoding="utf-8")
        with patch.object(workflow, "draw_block", return_value=reply):
            result = workflow.draw_function_block(state)
        self.assertEqual(path.read_text(encoding="utf-8"), raw)
        return result, result["block_records"]["adc"]

    def test_adc_same_anchor_raw_preserved_actual_separated_both_copies_and_hashed(self):
        state = self.state()
        error = self.conflict(self.raw)
        self.assertRegex(str(error), r"U1\.39.*REGCAP2.*82\.55, 119\.38.*C9\.2.*GND.*82\.55, 119\.38")
        result, record = self.run_reply(state)
        self.assertEqual(record.get("status"), "saved", record.get("drawing_findings"))
        self.assertEqual(record["normalized_placements"], 6)
        self.assertNotIn("normalized_pin_edges", record)
        check = record["placement_preflight"]
        self.assertEqual(check["verified_sheets"], self.paths)
        self.assertEqual([m["ref"] for m in check["moves"]], ["C9"])
        self.assertEqual(check["status"], "passed")
        saved = accepted_drawing(self.out, self.block, record)
        self.assertEqual(record["drawing_digest"], drawing_digest(saved))
        self.assertNotEqual(saved, self.raw)
        restored = saved.model_copy(deep=True)
        moved = next(p for p in restored.placements if p.ref == "C9")
        self.assertEqual([moved.x, moved.y], check["moves"][0]["to_mm"])
        moved.x, moved.y = 78, 120
        self.assertEqual(restored, self.raw)
        for path in self.paths:
            for local, actual in self.refs[path].items():
                self.assertEqual(record["references"][path][local], actual)
        xml = state["kicad"].export_netlist(self.out / self.project.primary)
        self.assertEqual(exported_partition_findings({**state, **result}, xml), [])
        # A normal commit (the legacy geometry replay path) must not relocate anything.
        before = {f: (self.out/f).read_bytes() for f in self.paths}
        self.conflict(self.raw)
        self.assertEqual(before, {f: (self.out/f).read_bytes() for f in self.paths})

    def test_failed_second_export_does_not_publish_first_sheet_or_digest(self):
        state = self.state()
        before = (self.out/self.project.primary).read_bytes()
        with patch.object(clearance, "partition_findings", side_effect=[[], [("bad", "意外合并", False)]]):
            _, record = self.run_reply(state)
        self.assertEqual(record["placement_preflight"]["verified_sheets"], self.paths[:1])
        self.assertIn("意外合并", record["placement_preflight"]["reason"])
        self.assertNotIn("drawing_digest", record)
        self.assertFalse((self.out/"reports/blocks/adc/drawing-06.canonical.json").exists())
        self.assertFalse(any((self.out/f).exists() for f in self.paths))
        self.assertEqual(before, (self.out/self.project.primary).read_bytes())

    def test_blocked_or_immutable_or_not_demonstrably_passive_is_not_moved(self):
        conflict = self.conflict(self.raw)
        with self.assertRaisesRegex(DesignError, "没有允许移动"):
            clearance.move_passive(self.raw, self.materials, conflict, {"C9"})
        with patch.object(clearance, "_RADIUS", 1), self.assertRaisesRegex(DesignError, "无安全空位"):
            clearance.move_passive(self.raw, self.materials, conflict, set())
        pin = sexp.child(sexp.child(self.materials.parts["C559769"].symbol, "symbol"), "pin")
        pin[1] = sexp.Symbol("input")
        with self.assertRaisesRegex(DesignError, "没有允许移动"):
            clearance.move_passive(self.raw, self.materials, conflict, set())
        self.assertEqual(self.raw, adc_fixture())

    def test_bounded_expansion_requires_native_equality_and_preserves_raw_draft(self):
        state = self.state()
        with patch.object(clearance, "_RADIUS", 1), patch.object(clearance, "_EXPANDED_RADIUS", 48):
            result, record = self.run_reply(state)
        self.assertEqual(record.get("status"), "saved", record.get("drawing_findings"))
        moves = record["placement_preflight"]["moves"]
        self.assertTrue(moves)
        self.assertTrue(all(m["search"] == "expanded" for m in moves))
        self.assertEqual(record["placement_preflight"]["verified_sheets"], self.paths)
        xml = state["kicad"].export_netlist(self.out / self.project.primary)
        self.assertEqual(exported_partition_findings({**state, **result}, xml), [])

    def test_failed_geometry_checkpoint_replays_only_once_without_agent(self):
        state = self.state()
        record = state["block_records"]["adc"]
        record.update(drawing_response=5, placement_preflight=dict(attempt=5, status="failed",
            reason="无安全空位", conflicts=[{"pins": [["U1","39"],["C9","2"]]}], verified_sheets=[]))
        folder = self.out / "reports/blocks/adc"
        folder.mkdir(parents=True, exist_ok=True)
        raw = BlockReply(drawing=self.raw, summary="fixture", missing_materials=[]).model_dump_json()
        (folder / "drawing-05.json").write_text(raw, encoding="utf-8")
        self.assertIsNone(clearance.replay_clearance_reply(record, folder, 7))
        with patch.object(workflow, "draw_block", side_effect=AssertionError("no agent call")):
            result = workflow.draw_function_block(state)
        saved = result["block_records"]["adc"]
        self.assertEqual(saved.get("status"), "saved", saved.get("drawing_findings"))
        self.assertEqual((folder / "drawing-06.json").read_text(encoding="utf-8"), raw)
        self.assertEqual(saved["placement_preflight"]["verified_sheets"], self.paths)

    def test_other_rotated_passive_conflict_and_no_connect_are_deterministic(self):
        other = CompactDrawing(placements=[dict(ref=f"R{i}", part="C98220", value="10k", x=20.32, y=y, rotation=90)
                                           for i, y in enumerate((20.32, 30.48), 1)],
                               nets=[dict(name="GND", shared=True, pins=[("R1", "1")]),
                                     dict(name="+3V3", shared=True, pins=[("R2", "1")])],
                               no_connects=[("R1", "2"), ("R2", "2")])
        collision = self.conflict(other)
        adjusted, move = clearance.move_passive(other, self.materials, collision, {"R2"})
        self.assertEqual(move["ref"], "R1")
        self.assertEqual(adjusted.no_connects, other.no_connects)
        self.assertEqual(adjusted.nets, other.nets)
        self.assertEqual(move, clearance.move_passive(other, self.materials, collision, {"R2"})[1])
        self.assertTrue(all(20 <= n <= 175 and abs(n/1.27-round(n/1.27)) < 1e-8 for n in move["to_mm"]))
        commit_block(self.project, self.project.snapshot(), self.plan, self.block, adjusted, self.materials)

    def test_geometry_only_agent_retries_on_exact_circuit_then_revalidates_each_copy(self):
        state = self.state()
        with patch.object(workflow, "recover_clearance", side_effect=DesignError("geometry has no safe local space")):
            partial, row = self.run_reply(state)
        self.assertIn("frozen_geometry", row)
        self.assertNotIn("geometry_contract", row)
        self.assertFalse(any((self.out/f).exists() for f in self.paths))
        exact, movement = clearance.move_passive(self.raw, self.materials, self.conflict(self.raw), set())
        dx, dy = movement["to_mm"]
        official = frozen_geometry.GeometryReply(moves=[dict(ref="C9", unit=1, x=dx, y=dy, rotation=0)])
        with (patch.object(workflow, "draw_block", side_effect=AssertionError("must not call design agent")),
              patch.object(frozen_geometry, "block_call", return_value=official) as only_geometry):
            result = workflow.draw_function_block({**state, **partial})
        second = result["block_records"]["adc"]
        self.assertEqual(second.get("status"), "saved", result.get("reason"))
        self.assertNotIn("frozen_geometry", second)
        self.assertEqual(second["geometry_contract"]["electrical"], frozen_geometry.electrical_digest(self.raw))
        self.assertEqual(second["frozen_geometry_verified"], self.paths)
        self.assertEqual(accepted_drawing(self.out, self.block, second), exact)
        self.assertIs(only_geometry.call_args.args[2], frozen_geometry.GeometryReply)
        xml = state["kicad"].export_netlist(self.out/self.project.primary)
        self.assertEqual(exported_partition_findings({**state, **result}, xml), [])

    def test_frozen_geometry_schema_and_source_do_not_allow_electrical_mutations(self):
        state = self.state()
        with patch.object(workflow, "recover_clearance", side_effect=DesignError("geometry blocked")):
            partial, row = self.run_reply(state)
        with self.assertRaises(ValidationError):
            frozen_geometry.GeometryReply.model_validate({"moves": [{"ref":"C9","unit":1,"x":102,"y":110,
                     "rotation":0,"part":"C123","pins":[["C9","1"]]}]})
        with self.assertRaises(DesignError):
            frozen_geometry.apply_geometry(self.raw, frozen_geometry.GeometryReply(moves=[
                dict(ref="C9", unit=1, x=100,y=120,rotation=0)]), {"C9"})
        frozen_path = self.out/"reports/blocks/adc/frozen-design-06.json"
        frozen_path.write_text(frozen_path.read_text(encoding="utf-8") + " ", encoding="utf-8")
        with (patch.object(workflow, "draw_block", side_effect=AssertionError("must not call design agent")),
              patch.object(frozen_geometry, "block_call", side_effect=AssertionError("must not use corrupt draft"))):
            after = workflow.draw_function_block({**state, **partial})
        self.assertIn("拒绝自动重绘", after["block_records"]["adc"]["drawing_findings"][0])
        self.assertFalse(any((self.out/f).exists() for f in self.paths))

    def test_signature_distinguishes_real_pin_swap_but_not_order_or_rotation(self):
        first = frozen_geometry.electrical_digest(self.raw)
        permuted = self.raw.model_copy(deep=True)
        permuted.nets.reverse()
        permuted.nets[0].pins.reverse()
        permuted.no_connects.reverse()
        permuted.placements.reverse()
        permuted.placements[0].rotation = 90
        self.assertEqual(frozen_geometry.electrical_digest(permuted), first)
        permuted.nets[0].pins[0] = ("C9", "2")
        self.assertNotEqual(frozen_geometry.electrical_digest(permuted), first)
        geometry = frozen_geometry.GeometryReply(moves=[dict(ref="C9", unit=1, x=90, y=120, rotation=90)])
        moved = frozen_geometry.apply_geometry(self.raw, geometry)
        moved.nets[0].pins.clear()
        self.assertEqual(frozen_geometry.electrical_digest(self.raw), first)

    def test_existing_source_is_not_eligible_for_new_draft_adjustment(self):
        state = self.state()
        state["inputs"] = replace(state["inputs"], schematic=self.out/self.project.primary)
        _, record = self.run_reply(state)
        self.assertFalse(record["placement_preflight"]["moves"])
        self.assertIn("只允许", record["drawing_findings"][0])
        self.assertFalse(any((self.out/f).exists() for f in self.paths))
