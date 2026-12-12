"""Actual KiCad exports: an independently failed inverter is not a pulse test or a schematic pass."""

import json
import unittest
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

import test_design_revision as revision
import test_erc_reconcile as fixture
from eda_agent import design_revision, power_boundary as checks, workflow
from eda_agent.material_usage import owner_evidence
from eda_agent.schematic_blocks import Block, BlockPlan, BlockReply, commit_block, drawing_digest
from eda_agent.spec import DesignError


def independent(backend, prompt, cls, **kwargs):
    data = json.loads(prompt[prompt.index('{"task":'):])
    assert data["tvs_datasheet_test_only"]["pulse_a"] == 68
    assert "pulse_a" not in data["assumed_limits"]
    passed = {"verdict": "pass", "evidence": "fixture only"}
    return cls(normal_input=passed, clamp_voltage_screen=passed, buck_and_support=passed,
               upstream_capacity=passed, prior_findings=[dict(id=k, **passed) for k in data["prior_findings"]],
               branches=[dict(id="U2", **passed), dict(id="U3", verdict="unresolved", evidence="insufficient swing")],
               validation_items=[dict(id=k, measurement="fixture: " + k, acceptance="fixture only",
                                      failure_action="block release") for k in checks.VALIDATION])


class BoundaryTests(unittest.TestCase):
    def setUp(self):
        t = self.base = revision.RevisionTests()
        self.addCleanup(t.doCleanups)
        t.setUp()
        t.use_profile()
        self.s = state = t.state
        self.case = case = t.proposal["schematic_assumptions"]
        data = dict(basis="fixture", sources=["https://example.org/test.pdf"])
        case["prototype"] = dict(vout_min_v=4.8, ambient_max_c=30, clamp_reference=data, branches=[
            dict(kind="linear_regulator", ref="U2", output_rail="+3V3", group=1, input_budget_ma=410, load_ma=391,
                 iq_ma=12, theta_ja_c_per_w=90, **data),
            dict(kind="inverting_pump", ref="U3", output_rail="-VA5", group=1, input_budget_ma=75, load_ma=58,
                 source_min_v=4.75, source_max_v=5.2, running_light_ma=2, effective_r_ohm=15,
                 required_magnitude_v=4.19, **data)])
        parts, other = state["materials"], revision.OTHER
        with patch("eda_agent.materials.subprocess.run", side_effect=fixture.supplier):
            for code in (checks.LDO, checks.PUMP, checks.BEAD, checks.AMP, checks.MUX, fixture.CAP):
                parts.register(parts.import_part(code))
        plan = BlockPlan.model_validate(state["block_plan"])
        shared = ["+VA5", "-VA5", "GND", "+3V3"]
        plan.blocks[-1].shared = ["+5V", *shared]
        plan.blocks.append(Block.model_validate({**plan.blocks[-1].model_dump(), "id": "loads",
                                                  "title": "loads", "shared": shared}))
        state["block_plan"] = plan.model_dump()
        power = fixture.draw({"U2": checks.LDO, "U3": checks.PUMP, "FB1": checks.BEAD, "C23": fixture.CAP},
            {"+5V": "U2.3 FB1.1", "GND": "U2.1 U3.4", "+3V3": "U2.2 U2.4", "+VA5": "FB1.2 U3.2",
             "-VA5": "U3.1", "CFLY_P": "U3.5 C23.1", "CFLY_N": "U3.3 C23.2"}, [])
        load = fixture.draw({"U9": checks.AMP, "U10": checks.MUX, "C24": fixture.CAP},
            {"+VA5": "U9.8 U10.16", "-VA5": "U9.4 U10.7", "GND": "U10.8 C24.2", "+3V3": "C24.1"}, [])
        for block, drawing in zip(plan.blocks[-2:], [power, load], strict=True):
            for net in drawing.nets:
                net.shared = net.name in block.shared
            name = "blocks/" + block.id + "-01.kicad_sch"
            state["snapshot"], refs = commit_block(state["schematic_project"], state["snapshot"], plan, block,
                drawing, parts, previous_refs={name: {p.ref: p.ref for p in drawing.placements}})
            folder = t.out / "reports/blocks" / block.id
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "drawing-01.json").write_text(BlockReply(drawing=drawing, missing_materials=[],
                    summary="fixture").model_dump_json(), encoding="utf-8")
            page = state["snapshot"].files[Path(name)]
            state["block_records"][block.id] = dict(status="saved", codes=[p.part for p in drawing.placements],
                drawing_attempt=1, drawing_response=1, sheets=[name], references=refs, requested=["prior " + block.id],
                drawing_digest=drawing_digest(drawing), sheet_digests={name: sha256(page.source.encode()).hexdigest()})
        state["block_queue"] = [revision.SOURCE, revision.BUCK, "loads", other]
        self.before = {p: (t.out/p).read_bytes() for p in state["snapshot"].files}

    def test_only_upstream_published_and_branch_remains_a_design_hold(self):
        result = self.base.run_revision(independent)
        self.assertEqual(result["status"], "needs_human_review")
        self.assertEqual(result.get("block_queue"), [revision.OTHER, "loads"], result.get("reason"))
        self.assertEqual((result["block_action"], result["failed_stage"]), ("drawing", "draw_function_block"))
        state = {**self.s, **result}
        row = result["block_records"][revision.OTHER]
        self.assertEqual(row["status"], "branch_pending")
        self.assertEqual(row["requested"], ["prior other"])
        issue, = row["pending_branch_findings"]
        self.assertEqual(owner_evidence(state, issue["owners"]), issue["owner_evidence"])
        self.assertAlmostEqual(issue["calculation"]["room_model_magnitude_v"], 3.88)
        self.assertEqual(issue["review"]["verdict"], "unresolved")
        for p, before in self.before.items():
            self.assertEqual(before != (self.base.out/p).read_bytes(), p.name.startswith((revision.SOURCE, revision.BUCK)))
        for stage in (workflow.draw_function_block, workflow.resolve_block_materials,
                      workflow.review_schematic, workflow.verify_schematic, workflow.gate_schematic):
            self.assertEqual(stage(state)["status"], "needs_human_review")
        workflow.summarize(state)
        summary = json.loads((self.base.out/"summary.json").read_text(encoding="utf-8"))
        self.assertEqual(summary["release_status"], "blocked")
        self.assertEqual(len(summary["power_validation"]["validation_items"]), 5)

    def test_bad_diode_decision_unapproved_thermal_or_false_pass_cannot_transfer(self):
        def refuse(edit):
            def changed(*args, **kwargs):
                review = independent(*args, **kwargs)
                edit(review)
                return review
            result = self.base.run_revision(changed)
            self.assertEqual(result["status"], "needs_human_review")
            self.assertNotIn("snapshot", result)
            self.assertEqual(self.before, {p: (self.base.out/p).read_bytes() for p in self.before})
            self.s.update(result)
            return result["reason"]
        self.assertIn("未决项", refuse(lambda x: setattr(x.clamp_voltage_screen, "verdict", "unresolved")))
        self.assertIn("未决电源", refuse(lambda x: setattr(x.branches[0], "verdict", "unresolved")))
        self.assertIn("计算不成立", refuse(lambda x: setattr(x.branches[1], "verdict", "pass")))
        self.assertIn("实板", refuse(lambda x: x.validation_items.pop()))
        self.case["prototype"]["ambient_max_c"] = 70
        self.assertIn("结温", refuse(lambda _: None))

    def test_no_relaxation_of_task_or_overallocated_group(self):
        for task in [revision.TASK + "，需抗浪涌", revision.TASK + "，须在 85℃ 工作"]:
            with self.assertRaises(DesignError):
                design_revision.bind_revision(self.s, self.base.proposal, task)
        claim = deepcopy(self.base.proposal)
        claim["schematic_assumptions"]["prototype"]["branches"][0]["input_budget_ma"] = 660
        with self.assertRaisesRegex(DesignError, "分组预算"):
            design_revision.bind_revision(self.s, claim, revision.TASK)
