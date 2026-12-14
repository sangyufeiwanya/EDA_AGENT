"""Explicit Web retry grants another bounded phase budget; it is not a new design."""

import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from eda_agent import workflow
from eda_agent.agent_backends import QoderCLI
from eda_agent.kicad import DesignError
from eda_agent.materials import MaterialLibrary
from eda_agent.schematic_blocks import BlockPlan, InterfaceRepair
from eda_agent.schematic_project import stage_schematic_project
from eda_agent.web import Job, JobManager, bind_drawing_feedback, parse_run_request


class WebBlockBudgetTests(unittest.TestCase):
    def test_feedback_is_bound_to_only_the_failed_block_and_attempt(self):
        records = {"open": {"drawing_attempt": 7}, "saved": {"drawing_attempt": 7}}
        checkpoint = {"block_queue": ["open", "saved"], "block_records": records,
                      "status": "failed", "failed_stage": "draw_function_block"}
        valid = {"block": "open", "attempt": 7, "notes": " Verify pin A. "}
        for invalid in (dict(valid, block="saved"), dict(valid, attempt=6), dict(valid, attempt=True),
                        dict(valid, notes=" "), dict(valid, notes="a" * 2401)):
            with self.assertRaises(DesignError):
                bind_drawing_feedback(checkpoint, proposal=invalid)
        self.assertNotIn("retry_drawing_feedback", records["open"])
        bind_drawing_feedback(checkpoint, proposal=valid)
        self.assertEqual(records["open"]["retry_drawing_feedback"], {"attempt": 7, "notes": "Verify pin A."})
        self.assertEqual(records["saved"], {"drawing_attempt": 7})

    def test_exhausted_final_checkpoint_grants_full_manual_budget_once_only(self):
        self._exercise_exhausted_retry(had_candidate=True)

    def test_legacy_checkpoint_can_create_and_reuse_first_candidate_in_same_manual_retry(self):
        self._exercise_exhausted_retry(had_candidate=False)

    def _exercise_exhausted_retry(self, *, had_candidate):
        stage = "repair_block_interface"
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            history = root / "history.sqlite3"
            output = root / "original"
            manager = JobManager(history_path=history)
            old = Job(parse_run_request({"project": "demo", "output": str(output), "task": "test",
                                         "autonomy": 3}), store=manager.store)
            project = stage_schematic_project("demo", output, None)
            folder = output / "reports/blocks/gain_switch"
            folder.mkdir(parents=True)
            (folder / "interface-05.json").write_text("saved attempt", encoding="utf-8")
            plan = BlockPlan.model_validate({"interface": "BUS", "decisions": [], "blocks": [
                {"id": name, "title": name, "scope": name, "shared": ["BUS"], "copies": 1,
                 "first_channel": 1, "channels_per_copy": 1} for name in ("gain_switch", "controller")
            ]}).model_dump(mode="json")
            proposal = InterfaceRepair.model_validate({"kind": "change_plan", "interface": "BUS + G",
                "decisions": [], "blocks": [{"id": "gain_switch", "scope": "test",
                                             "shared": ["BUS", "G"], "missing_materials": []}]})
            candidate = {"proposal": proposal.model_dump(mode="json"), "unmatched_nets": {"G": {}}}
            record = {"interface_attempt": 4, "interface_issue": {"reason": "missing G", "networks": ["G"]},
                      "drawing_attempt": 7, "drawing_revision_start": 4}
            peer = {"sheets": ["blocks/controller-01.kicad_sch"], "drawing_attempt": 3}
            library = workflow.Library(root, None)
            state = {"inputs": old.request.to_inputs(old.add_event, old.set_stage), "project_initialized": True,
                     "schematic_project": project, "snapshot": project.snapshot(), "library": library,
                     "materials": MaterialLibrary(output, library), "block_plan": plan, "artifacts": {},
                     "block_queue": ["gain_switch"], "block_records": {"gain_switch": record, "controller": peer},
                     "schematic_design": {"materials": {}}, "max_schematic_rounds": 5}
            old.enter_stage(stage, state)
            record["interface_attempt"] = 5
            if had_candidate:
                record["rejected_candidate"] = candidate
            old.enter_stage("summarize", {**state, "status": "failed", "failed_stage": stage, "reason": "5/5"})
            old.status, old.failed_stage, old.finished = "failed", stage, time.time()
            old.persist()
            manager.close()

            calls = []

            def still_invalid(_backend, context, folder, _output, attempt):
                if not calls:
                    self.assertEqual(context.get("rejected_candidate"), candidate if had_candidate else None)
                else:
                    self.assertIn("G", context["rejected_candidate"]["unmatched_nets"])
                self.assertIn("controller", context["saved_blocks"])
                self.assertEqual(context["plan"], plan)
                path = folder / f"interface-{attempt:02}.json"
                self.assertFalse(path.exists(), "retry would overwrite an earlier attempt")
                path.write_text("new attempt", encoding="utf-8")
                calls.append(attempt)
                return proposal

            manager = JobManager(history_path=history)
            try:
                with (patch("eda_agent.workflow_checkpoints.find_tools", return_value=(Path(sys.executable), root)),
                      patch("eda_agent.workflow_checkpoints.configured_agents", return_value={
                          "agent_backends": {"schematic_design": QoderCLI(("qoder",), None)},
                          "max_schematic_rounds": 5}),
                      patch.object(workflow, "revise_interface", side_effect=still_invalid)):
                    child = manager.retry(old.id, stage)
                    self.assertTrue(child.completed.wait(12))
                self.assertEqual(child.status, "failed", child.reason)
                self.assertEqual(child.failed_stage, stage)
                self.assertIn("5/5", child.reason)
                self.assertEqual(calls, [6, 7, 8, 9, 10])
                messages = [event["message"] for event in manager.store.events(child.id, 0)[0]]
                self.assertTrue(any("本次第 1/5 轮（历史累计第 6 次）" in m for m in messages))
                self.assertTrue(any("本次第 5/5 轮（历史累计第 10 次）" in m for m in messages))
                self.assertEqual((child.output / folder.relative_to(output) / "interface-05.json").read_text(),
                                 "saved attempt")
                self.assertFalse((folder / "interface-06.json").exists())
                final = manager.store.restore(child.id, "summarize", root / "inspect")
                self.assertEqual(final["block_plan"], plan)
                self.assertEqual(final["block_records"]["controller"], peer)
                final_record = final["block_records"]["gain_switch"]
                self.assertEqual((final_record["drawing_attempt"], final_record["drawing_revision_start"]), (7, 4))
                self.assertEqual((final_record["interface_attempt"], final_record["interface_revision_start"]), (10, 5))
            finally:
                manager.close()
