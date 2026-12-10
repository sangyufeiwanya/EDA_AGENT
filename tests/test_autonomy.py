import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from eda_agent import workflow
from eda_agent.spec import DesignError
from eda_agent.web import Job, parse_run_request
from eda_agent.workflow import RunInputs, _human_gate, build_workflow, summarize


def gate_state(output: Path, autonomy: int, approval=None, **extra) -> dict:
    return {
        "inputs": RunInputs(project="demo", output=output, task="设计指示灯", autonomy=autonomy,
                            approval=approval),
        "status": None, "human_approvals": [], "artifacts": {}, "schematic_draft": 1,
        "max_schematic_rounds": 5, **extra,
    }


class HumanGateTests(unittest.TestCase):
    def test_level_two_skips_the_gate(self):
        with tempfile.TemporaryDirectory() as folder:
            self.assertEqual(_human_gate(gate_state(Path(folder), 2), "schematic", "确认", {}), {})

    def test_level_one_requires_a_callback(self):
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaises(DesignError):
                _human_gate(gate_state(Path(folder), 1), "schematic", "确认", {})

    def test_approval_is_audited(self):
        with tempfile.TemporaryDirectory() as folder:
            state = gate_state(Path(folder), 1, approval=lambda payload: {"approved": True})
            result = _human_gate(state, "schematic", "确认", {})
            self.assertEqual(result["human_approvals"],
                             [{"stage": "schematic", "decision": "approved"}])
            self.assertIsNone(result["human_stage"])

    def test_rejection_requests_a_redo_with_feedback(self):
        with tempfile.TemporaryDirectory() as folder:
            state = gate_state(Path(folder), 1,
                               approval=lambda payload: {"approved": False, "feedback": "补充供电路径"})
            result = _human_gate(state, "schematic", "确认", {})
            self.assertEqual(result["human_stage"], "schematic")
            self.assertEqual(result["human_feedback"], "补充供电路径")
            self.assertEqual(result["schematic_feedback"], ["补充供电路径"])
            self.assertIsNone(result["status"])
            self.assertIn("feedback", result["human_approvals"][-1])

    def test_rejection_requires_feedback(self):
        with tempfile.TemporaryDirectory() as folder:
            state = gate_state(Path(folder), 1, approval=lambda payload: {"approved": False})
            with self.assertRaises(DesignError):
                _human_gate(state, "schematic", "确认", {})


    def test_schematic_rejection_feeds_redraw_and_caps(self):
        with tempfile.TemporaryDirectory() as folder:
            state = gate_state(Path(folder), 1,
                               approval=lambda payload: {"approved": False, "feedback": "标注重叠"})
            result = _human_gate(state, "schematic", "确认", {})
            self.assertEqual(result["schematic_feedback"], ["标注重叠"])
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
                result.update(job.wait_for_approval({"stage": "schematic", "title": "确认需求",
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

    def test_graph_contains_only_delivery_gates(self):
        nodes = set(build_workflow().get_graph().nodes)
        self.assertEqual({name for name in nodes if name.startswith("gate_")}, {"gate_schematic", "gate_board"})


class SummaryAutonomyTests(unittest.TestCase):
    def test_summary_records_autonomy_and_feedback(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder)
            state = {
                "inputs": RunInputs(project="demo", output=output, autonomy=3),
                "project_initialized": True, "status": "passed", "artifacts": {},
                "schematic_draft": 2, "schematic_feedback": ["检查 U1.2"],
                "human_approvals": [],
            }
            summarize(state)
            summary = json.loads((output / "summary.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["autonomy"], 3)
            self.assertEqual(summary["schematic_drafts"], 2)
            self.assertEqual(summary["schematic_feedback"], ["检查 U1.2"])


class FullyAutonomousTests(unittest.TestCase):


    def test_verify_only_cannot_skip_a_material_source_failure(self):
        state = {"inputs": RunInputs("demo", Path("."), schematic=Path("demo.kicad_pro"), autonomy=3),
                 "artifacts": {}, "schematic_project": None, "snapshot": None, "materials": None}
        report = {"counts": {"unresolved": 1, "error": 0}, "results": [
            {"number": "1", "check_title": "物料来源", "verdict": "unresolved", "finding": "U1 缺少立创料号"},
        ]}
        with patch.object(workflow, "review_project", return_value=report):
            result = workflow.review_schematic(state)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["failed_stage"], "review_schematic")

    def test_level_one_schematic_only_requires_gate_schematic_before_passing(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder)
            preview_dir = output / "preview/attempt-01"
            (preview_dir / "svg").mkdir(parents=True)
            pdf = preview_dir / "schematic.pdf"
            pdf.write_bytes(b"%PDF-1.7")
            report = preview_dir / "visual-review.json"
            report.write_text("{}", encoding="utf-8")
            preview = SimpleNamespace(
                pdf=pdf, report=report, findings=(),
                pages=(SimpleNamespace(svg=preview_dir / "svg" / "p1.svg"),),
            )
            inputs = RunInputs("demo", output, task="设计指示灯", schematic_only=True, autonomy=1,
                               approval=lambda _payload: {"approved": True})
            state = {
                "inputs": inputs, "schematic_draft": 1, "kicad": None,
                "schematic_project": None, "snapshot": None, "artifacts": {},
            }
            with patch.object(workflow, "render_and_inspect", return_value=preview):
                after_preview = workflow.preview_schematic(state)
            self.assertNotIn("status", after_preview)
            gated = workflow.gate_schematic({**state, **after_preview})
            self.assertEqual(gated["status"], "passed")
            edges = {(edge.source, edge.target) for edge in build_workflow().get_graph().edges}
            self.assertIn(("gate_schematic", "edit_schematic_with_ai"), edges)


if __name__ == "__main__":
    unittest.main()
