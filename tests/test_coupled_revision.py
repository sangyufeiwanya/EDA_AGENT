"""Check coupled review: unresolved tests are not unresolved drawings or hardware passes."""

from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import test_power_boundary as baseline
from eda_agent import design_revision as pair, power_boundary
from eda_agent.spec import DesignError


def paired_review(finding="pending", verdict="unresolved", validation="pulse_coordination"):
    passed = {"verdict": "pass", "evidence": "fixture only"}
    return pair.CoupledPrototypeReview(
        normal_input=passed, clamp_voltage_screen=passed, buck_and_support=passed,
        upstream_capacity=passed, branches=[],
        prior_findings=[dict(id=finding, verdict=verdict, evidence="not tested", pending_validation=validation)],
        validation_items=[dict(id=k, measurement="measure " + k, acceptance="fixture only",
                               failure_action="block release") for k in power_boundary.VALIDATION],
    )


class CoupledGateTests(unittest.TestCase):
    def test_voltage_witness_does_not_infer_the_assembly_stimulus_or_mask_bad_margin(self):
        for clamp, operating, absolute, margins in [(59, 80, 85, (21, 26)), (42.4, 36, 45, (-6.4, 2.6))]:
            limits = pair.Limits(vin_max_v=26.4, tvs_standoff_v=28, tvs_clamp_v=clamp,
                                 pulse_a=68, waveform_us="8/20", converter_max_v=operating,
                                 converter_abs_v=absolute)
            separated = pair._clamp_review_scopes(limits)
            screen = separated["clamp_voltage_screen"]
            self.assertEqual(tuple(screen["converter_headroom_v_at_test_point_only"].values()), margins)
            self.assertTrue(screen["not_a_board_prediction"])
            self.assertNotIn("board_current_a", separated["pulse_coordination"])
        failed = paired_review()
        failed.clamp_voltage_screen.verdict = "unresolved"
        failed.clamp_voltage_screen.evidence = "test clamp exceeds the converter operating rating"
        with self.assertRaisesRegex(DesignError, "test clamp exceeds"):
            pair._coupled_dispositions(failed, {})

    def test_separate_physical_validation_is_unresolved_and_audited(self):
        audit = {}
        self.assertEqual(pair._coupled_dispositions(paired_review(), audit), [])
        self.assertEqual(audit["unqualified_prior_findings"][0]["verdict"], "unresolved")
        self.assertEqual(audit["unqualified_prior_findings"][0]["pending_validation"], "pulse_coordination")

    def test_wrong_scope_failed_electrical_check_and_missing_validation_are_rejected(self):
        failed = paired_review()
        failed.clamp_voltage_screen.verdict = "unresolved"
        no_measure = paired_review()
        no_measure.validation_items = [v for v in no_measure.validation_items if v.id != "pulse_coordination"]
        wrong_bench = paired_review()
        wrong_bench.prior_findings[0] = wrong_bench.prior_findings[0].model_copy(
            update={"pending_validation": "thermal"})
        for report in (paired_review(finding="buck.rating"), paired_review(verdict="pass"),
                       wrong_bench, no_measure, failed):
            with self.subTest(report=report), self.assertRaises(DesignError):
                pair._coupled_dispositions(report, {})
        unresolved = paired_review(finding="thermal_shortfall", validation=None)
        self.assertEqual(pair._coupled_dispositions(unresolved, {})[0].verdict, "unresolved")


class CoupledBindingTests(unittest.TestCase):
    def test_new_branch_must_bind_existing_scope_and_exact_drawings(self):
        fixture = baseline.BoundaryTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        state, proposal = fixture.s, deepcopy(fixture.base.proposal)
        key = baseline.revision.OTHER
        accepted = pair.accepted_drawing(fixture.base.out, pair.BlockPlan.model_validate(
            state["block_plan"]).blocks[-2], state["block_records"][key])
        proposal["regulated_branch"] = dict(
            block=key, profile="tps63700-4529", prototype_only=True,
            drawing_digest=pair.drawing_digest(accepted), candidate_digest=pair.drawing_digest(accepted),
            finding_sha256=proposal["finding_sha256"], drawing=accepted.model_dump(mode="json"), materials=[])
        pair._scope(state, pair.Revision.model_validate(proposal), baseline.revision.TASK)
        variants = [dict(block=baseline.revision.SOURCE), dict(finding_sha256="0"*64),
                    dict(candidate_digest="0"*64), dict(drawing_digest="1"*64), dict(prototype_only=False)]
        for edit in variants:
            claim = deepcopy(proposal)
            claim["regulated_branch"].update(edit)
            with self.subTest(edit=edit), self.assertRaises(DesignError):
                pair._scope(state, pair.Revision.model_validate(claim), baseline.revision.TASK)
        with self.assertRaises(DesignError):
            pair._scope(state, pair.Revision.model_validate(proposal), baseline.revision.TASK + "，需指定 IEC 浪涌")

    def test_third_page_write_failure_keeps_entire_previous_project(self):
        fixture = baseline.BoundaryTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        state, out = fixture.s, fixture.base.out
        plan = pair.BlockPlan.model_validate(state["block_plan"])
        owners = tuple(b.id for b in plan.blocks if b.id != "loads")
        next_records = deepcopy(state["block_records"])
        original_replace = Path.replace
        target = out / next_records[owners[-1]]["sheets"][0]
        replaced = []

        def replace(path, destination):
            if Path(destination) == target:
                raise OSError("fixture: coupled sheet is locked")
            replaced.append(Path(destination))
            return original_replace(path, destination)

        with TemporaryDirectory(dir=out) as d:
            stage = Path(d)
            for block in plan.blocks:
                if block.id not in owners:
                    continue
                row = next_records[block.id]
                child, = row["sheets"]
                new = stage / child
                new.parent.mkdir(parents=True, exist_ok=True)
                new.write_text("candidate", encoding="utf-8")
                row.update(drawing_attempt=2, drawing_response=2)
                receipt = pair.drawing_report(stage, block, row)
                receipt.parent.mkdir(parents=True, exist_ok=True)
                receipt.write_text("candidate receipt", encoding="utf-8")
            candidate = {**state, "block_records": next_records,
                         "schematic_project": SimpleNamespace(output=stage)}
            with patch.object(Path, "replace", replace), self.assertRaisesRegex(OSError, "coupled sheet is locked"):
                pair._publish(state, candidate, SimpleNamespace(owners=owners), plan)
        self.assertEqual(len(replaced), 4)  # two replacements and both rolls back
        self.assertEqual(fixture.before, {p: (out / p).read_bytes() for p in fixture.before})
        self.assertFalse(list(out.glob("reports/blocks/*/drawing-02.json")))


class NativeCoupledReviewTests(unittest.TestCase):
    def test_both_reviews_use_the_final_supply_and_publish_only_three_pages(self):
        import json
        import subprocess
        from eda_agent import agent_backends, rail_revision
        from test_joint_rail import combined_fixture
        from test_rail_revision import review as rail_review

        fixture, _, branch = combined_fixture(self)
        fixture.proposal["regulated_branch"] = branch.model_dump(mode="json")

        def reviewer(backend, prompt, response, **kwargs):
            self.assertIs(response, pair.CoupledPrototypeReview)
            data = json.loads(prompt[prompt.index('{"task":'):])
            self.assertEqual(data["prototype_review"]["branches"]["U3"]["lcsc_part"], "C54792")
            self.assertIn("C54792", data["schematic_budget"]["downstream"]["quiet"]["packages_in_all_copies"])
            self.assertNotIn("C11338", data["schematic_budget"]["downstream"]["quiet"]["packages_in_all_copies"])
            self.assertTrue(data["coupled_branch"]["netlist_sha256"])
            self.assertIn("C54792", data["coupled_branch"]["circuit"]["part_evidence"])
            self.assertIn("project_usage", data["coupled_branch"]["circuit"])
            self.assertIn("three-page design", prompt)
            self.assertEqual(fixture.snapshot, {p: (fixture.out/p).read_bytes() for p in fixture.snapshot})
            passed = {"verdict": "pass", "evidence": "recomputed fixture"}
            r = paired_review()
            r.prior_findings += [pair.CoupledDisposition(id=k, **passed)
                                 for k in data["prior_findings"] if k != "pending"]
            r.branches = [pair.Disposition(id=k, **passed) for k in data["prototype_review"]["branches"]]
            return r

        def exercise_transport(backend, prompt, response, **kwargs):
            expected = rail_review(backend, prompt, response, **kwargs)
            self.assertEqual(kwargs["cwd"], fixture.out)
            for field in ("schema", "response_file", "log"):
                self.assertTrue(kwargs[field].is_relative_to(kwargs["cwd"]))
            # Use the real Qoder transport for schema, relative event paths and
            # JSON envelope parsing, substituting only the external executable.
            envelope = json.dumps({"type": "result", "subtype": "success",
                                   "result": expected.model_dump(mode="json")}).encode()
            qoder = agent_backends.QoderCLI(("fixture-qoder",), None, 5, 0, read_workspace=False)
            invalid = {**kwargs, "cwd": fixture.out / ".temporary-candidate"}
            with self.assertRaises(ValueError):
                agent_backends.run_structured(qoder, prompt, response, **invalid)
            with patch.object(agent_backends.subprocess, "run", return_value=subprocess.CompletedProcess(
                    ["fixture-qoder"], 0, envelope, b"")) as invoked:
                actual = agent_backends.run_structured(qoder, prompt, response, **kwargs)
            self.assertEqual(invoked.call_args.kwargs["cwd"], fixture.out)
            return actual

        with patch.object(rail_revision, "run_structured", side_effect=exercise_transport):
            result = fixture.run_revision(reviewer)
        self.assertFalse(result.get("status"), result.get("reason"))
        changed = {p.name for p, value in fixture.snapshot.items() if value != (fixture.out/p).read_bytes()}
        self.assertEqual(changed, {"power_in-01.kicad_sch", "buck_5v-01.kicad_sch", "quiet-01.kicad_sch"})
        combined = {**fixture.state, **result}
        self.assertFalse(pair.verify_seal(combined, "draw_function_block"))
        self.assertFalse(rail_revision.verify_seal(combined, "draw_function_block"))
        validation = result["schematic_design"]["power_validation"]
        self.assertEqual(validation["release_status"], "blocked")
        self.assertEqual(validation["unqualified_prior_findings"][0]["id"], "pending")
        self.assertEqual(json.loads((fixture.out/validation["rail_revision"]).read_text(
            encoding="utf-8"))["status"], "prototype_reviewed")
