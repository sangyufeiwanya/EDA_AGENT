import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from eda_agent import workflow
from eda_agent.document_review import DocumentVerdict, RequirementsDraft
from eda_agent.spec import DesignError
from eda_agent.web import Job, parse_run_request
from eda_agent.workflow import RunInputs, _human_gate, build_workflow, summarize


def gate_state(output: Path, autonomy: int, approval=None, **extra) -> dict:
    return {
        "inputs": RunInputs(project="demo", output=output, task="设计指示灯", autonomy=autonomy,
                            approval=approval),
        "status": None, "human_approvals": [], "artifacts": {}, **extra,
    }


class HumanGateTests(unittest.TestCase):
    def test_level_two_skips_the_gate(self):
        with tempfile.TemporaryDirectory() as folder:
            self.assertEqual(_human_gate(gate_state(Path(folder), 2), "requirements", "确认", {}), {})

    def test_level_one_requires_a_callback(self):
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaises(DesignError):
                _human_gate(gate_state(Path(folder), 1), "requirements", "确认", {})

    def test_approval_is_audited(self):
        with tempfile.TemporaryDirectory() as folder:
            state = gate_state(Path(folder), 1, approval=lambda payload: {"approved": True})
            result = _human_gate(state, "requirements", "确认", {})
            self.assertEqual(result["human_approvals"],
                             [{"stage": "requirements", "decision": "approved"}])
            self.assertIsNone(result["human_stage"])

    def test_rejection_requests_a_redo_with_feedback(self):
        with tempfile.TemporaryDirectory() as folder:
            state = gate_state(Path(folder), 1,
                               approval=lambda payload: {"approved": False, "feedback": "补充供电路径"})
            result = _human_gate(state, "requirements", "确认", {})
            self.assertEqual(result["human_stage"], "requirements")
            self.assertEqual(result["human_feedback"], "补充供电路径")
            self.assertEqual(result["document_attempts"], {"requirements": 2})
            self.assertIsNone(result["status"])
            self.assertIn("feedback", result["human_approvals"][-1])

    def test_rejection_requires_feedback(self):
        with tempfile.TemporaryDirectory() as folder:
            state = gate_state(Path(folder), 1, approval=lambda payload: {"approved": False})
            with self.assertRaises(DesignError):
                _human_gate(state, "proposal", "确认", {})

    def test_repeated_rejection_stops_for_manual_work(self):
        with tempfile.TemporaryDirectory() as folder:
            state = gate_state(Path(folder), 1,
                               approval=lambda payload: {"approved": False, "feedback": "继续修改"},
                               document_attempts={"requirements": 3})
            result = _human_gate(state, "requirements", "确认", {})
            self.assertEqual(result["status"], "needs_human_review")
            self.assertEqual(result["failed_stage"], "write_design_requirements")

    def test_schematic_rejection_feeds_redraw_and_caps(self):
        with tempfile.TemporaryDirectory() as folder:
            state = gate_state(Path(folder), 1,
                               approval=lambda payload: {"approved": False, "feedback": "标注重叠"})
            result = _human_gate(state, "schematic", "确认", {})
            self.assertEqual(result["layout_feedback"], ["标注重叠"])
            self.assertEqual(result["human_schematic_retries"], 1)
            state["human_schematic_retries"] = 3
            capped = _human_gate(state, "schematic", "确认", {})
            self.assertEqual(capped["status"], "needs_human_review")

    def test_board_rejection_requires_another_strategy(self):
        with tempfile.TemporaryDirectory() as folder:
            state = gate_state(Path(folder), 1,
                               approval=lambda payload: {"approved": False, "feedback": "走线拥挤"},
                               attempts=[{"number": 1}])
            self.assertEqual(_human_gate(state, "board", "确认", {})["human_stage"], "board")
            state["attempts"] = [{"number": n} for n in range(10)]
            self.assertEqual(_human_gate(state, "board", "确认", {})["status"], "needs_human_review")


class WebDecisionTests(unittest.TestCase):
    def test_job_waits_for_and_receives_a_decision(self):
        with tempfile.TemporaryDirectory() as folder:
            job = Job(None, output=Path(folder))
            result = {}

            def wait():
                result.update(job.wait_for_approval({"stage": "requirements", "title": "确认需求",
                                                     "artifacts": {}}))

            thread = threading.Thread(target=wait)
            thread.start()
            deadline = time.time() + 2
            while job.pending is None and time.time() < deadline:
                time.sleep(0.01)
            self.assertIsNotNone(job.pending)
            job.resolve(False, "补充说明")
            thread.join(2)
            self.assertFalse(thread.is_alive())
            self.assertEqual(result, {"approved": False, "feedback": "补充说明", "cancel": False})
            self.assertIsNone(job.pending)

    def test_run_request_validates_autonomy(self):
        with tempfile.TemporaryDirectory() as folder:
            request = parse_run_request({"mode": "new", "project": "demo", "task": "t",
                                         "output": str(Path(folder) / "run"), "autonomy": 3})
            self.assertEqual(request.autonomy, 3)
            with self.assertRaises(DesignError):
                parse_run_request({"mode": "new", "project": "demo", "task": "t",
                                   "output": str(Path(folder) / "run"), "autonomy": 4})

    def test_graph_contains_all_human_gates(self):
        nodes = set(build_workflow().get_graph().nodes)
        self.assertTrue({"gate_requirements", "gate_proposal", "gate_schematic", "gate_board"} <= nodes)


class SummaryAutonomyTests(unittest.TestCase):
    def test_summary_records_autonomy_and_notes(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder)
            state = {
                "inputs": RunInputs(project="demo", output=output, autonomy=3),
                "project_initialized": True, "status": "passed", "artifacts": {},
                "auto_approved": ["requirements"], "autonomy_notes": ["采用推荐方案"],
                "human_approvals": [],
            }
            summarize(state)
            summary = json.loads((output / "summary.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["autonomy"], 3)
            self.assertEqual(summary["auto_approved"], ["requirements"])
            self.assertIn("采用推荐方案", summary["autonomy_notes"])


class FullyAutonomousTests(unittest.TestCase):
    def test_current_and_power_bounds_are_required_before_independent_review(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder)
            backend = SimpleNamespace(name="fake", model=None, max_retries=1)
            payload = {"purpose": "采集", "overview": "低电流输入", "open_questions": [], "items": [
                {"category": "功能需求", "name": "REQ-01 采集", "target": "16 路", "verification": "检查"},
                {"category": "性能需求", "function": "采样", "name": "REQ-02 采样率", "target": "1 kSPS",
                 "verification": "核算读出"},
            ]}
            incomplete = RequirementsDraft.model_validate(payload)
            inconsistent = RequirementsDraft.model_validate({
                **payload, "low_current_input": {"max_burden_mv": 1, "min_source_resistance_mohm": 0.1,
                                                  "allocated_source_error_na": 1, "basis": "输入误差预算"},
                "dc_power": {"max_steady_input_ma": 200, "max_inrush_peak_ma": 500,
                             "max_inrush_duration_ms": 5, "basis": "输入功率及启动预算"},
            })
            ready = RequirementsDraft.model_validate({
                **inconsistent.model_dump(), "low_current_input": {**inconsistent.low_current_input.model_dump(),
                                                                     "min_source_resistance_megohms": 1},
            })
            approve = DocumentVerdict(verdict="approved", findings=[])
            state = {"inputs": RunInputs("demo", output, task="24V供电，采集100 nA信号", autonomy=3),
                     "artifacts": {},
                     "agent_backends": dict.fromkeys(("design_requirements", "requirements_review"), backend)}

            with (patch.object(workflow, "draft_requirements", side_effect=[incomplete, inconsistent, ready]) as drafts,
                  patch("eda_agent.document_review.run_structured", return_value=approve) as review):
                result = workflow.write_design_requirements(state)
            self.assertEqual(drafts.call_count, 3)
            self.assertEqual(drafts.call_args_list[0].args[3]["required_engineering_bounds"],
                             ["low_current_input", "dc_power"])
            self.assertIn("超过分配的", drafts.call_args_list[2].args[3]["revision_feedback"][-1]["issue"])
            review.assert_called_once()
            self.assertIn("整板稳态输入电流", review.call_args.args[1])
            self.assertEqual(len(result["requirements"].numbered_items()), 4)
            report = json.loads((output / result["artifacts"]["requirements_review"]).read_text(encoding="utf-8"))
            self.assertEqual([item["verdict"] for item in report["rounds"]], ["error", "error", "approved"])
            self.assertEqual(result["artifacts"]["design_requirements"], "design_requirements.md")
            final = output / "design_requirements.md"
            self.assertEqual(final.read_bytes(), (output / report["rounds"][-1]["draft"]).read_bytes())
            text = final.read_text(encoding="utf-8")
            self.assertEqual(text, result["reviewed_requirements_text"])
            for entry in ("REQ-01 采集", "| REQ-02 | 采样 | 采样率 |", "| REQ-03 | 精度 |", "| REQ-04 | 供电 |"):
                self.assertIn(entry, text)
            self.assertEqual(list(output.rglob("*.docx")), [])

    def test_unapproved_requirements_stop_before_a_project_is_drawn(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder)
            backend = SimpleNamespace(name="fake", model=None, max_retries=1)
            draft = RequirementsDraft.model_validate({
                "purpose": "indicator", "overview": "one LED", "open_questions": [],
                "items": [
                    {"category": "功能需求", "name": "indicate", "target": "red", "verification": "inspection"},
                    {"category": "性能需求", "name": "supply", "target": "5 V", "verification": "measurement"},
                ],
            })
            feedback = {"location": "验收", "issue": "缺少允许电流范围", "correction": "给出电流边界及测量条件"}
            reject = DocumentVerdict.model_validate({"verdict": "revise", "findings": [feedback]})
            initial = {"project_initialized": True, "artifacts": {}, "templates": {}, "max_document_rounds": 5,
                       "agent_backends": dict.fromkeys(("design_requirements", "requirements_review"), backend)}

            def prepare_project(_state):
                return initial

            with (patch.object(workflow, "prepare_project", prepare_project),
                  patch.object(workflow, "draft_requirements", return_value=draft) as drafts,
                  patch("eda_agent.document_review.run_structured", return_value=reject) as review):
                result = workflow.build_workflow().invoke({"inputs": RunInputs(
                    "demo", output, task="indicator", autonomy=3, approval=lambda _: self.fail("human approval"),
                )})
            self.assertEqual(drafts.call_args_list[1].args[3]["revision_feedback"], [feedback])
            self.assertEqual(drafts.call_count, 5)
            self.assertEqual(review.call_count, 5)
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["failed_stage"], "write_design_requirements")
            summary = json.loads((output / "summary.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["max_document_rounds"], 5)
            self.assertIn("经过 5 轮", summary["reason"])
            self.assertIsNone(summary["handoff"])
            self.assertEqual(summary["auto_approved"], [])
            self.assertNotIn("project", summary["artifacts"])
            self.assertNotIn("design_requirements", summary["artifacts"])
            draft_file = output / summary["artifacts"]["requirements_draft"]
            self.assertTrue(draft_file.is_file())
            self.assertEqual(draft_file.suffix, ".md")
            report = json.loads((output / summary["artifacts"]["requirements_review"]).read_text(encoding="utf-8"))
            self.assertEqual(report["max_rounds"], 5)
            self.assertEqual(len(report["rounds"]), 5)
            self.assertEqual(report["final_findings"], [feedback])
            self.assertNotIn("handoff", report)

    def test_review_can_revise_proposal_but_never_passes_a_remaining_blocker(self):
        output = Path(".")
        state = gate_state(output, 3, reviewed_requirements_text="requirements", reviewed_proposal_text="proposal",
                           schematic_project=None, snapshot=None, materials=None, schematic_draft=1,
                           max_document_rounds=5, proposal_rounds_used=4)
        finding = {"number": "1", "check_title": "供电", "verdict": "unresolved", "finding": "没有已选稳压器",
                   "repair_scope": "proposal"}
        report = {"counts": {"unresolved": 1, "error": 0}, "results": [finding]}
        with (patch.object(workflow, "review_project", return_value=(None, report)),
              patch.object(workflow, "latest_review_attempt", return_value=1)):
            revision = workflow.review_schematic(state)
            self.assertEqual(revision["layout_retry"], "revise_proposal")
            self.assertEqual(revision["document_attempts"]["proposal"], 2)
            self.assertIn(finding["finding"], revision["proposal_feedback"][0]["issue"])
            self.assertEqual(workflow.review_schematic({**state, **revision})["status"], "failed")
            exhausted = {**state, "proposal_rounds_used": 5}
            self.assertEqual(workflow.review_schematic(exhausted)["status"], "failed")

    def test_verify_only_cannot_skip_a_material_source_failure(self):
        state = {"inputs": RunInputs("demo", Path("."), schematic=Path("demo.kicad_pro"), autonomy=3),
                 "reviewed_requirements_text": "requirements", "reviewed_proposal_text": "proposal",
                 "artifacts": {}, "schematic_project": None, "snapshot": None, "materials": None}
        report = {"counts": {"unresolved": 1, "error": 0}, "results": [
            {"number": "1", "check_title": "物料来源", "verdict": "unresolved", "finding": "U1 缺少立创料号"},
        ]}
        with patch.object(workflow, "review_project", return_value=(None, report)):
            result = workflow.review_schematic(state)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["failed_stage"], "review_schematic")


if __name__ == "__main__":
    unittest.main()
