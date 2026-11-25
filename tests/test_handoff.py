import json
import tempfile
import unittest
from pathlib import Path

from eda_agent.document_review import RequirementsDraft
from eda_agent.spec import DesignError
from eda_agent.workflow import (RunInputs, load_reviewed_draft, next_output_path, resume_output_directory,
                                summarize)
from eda_agent.web import handoff_from_summary, parse_run_request
from eda_agent.word_template import REQUIREMENTS_DOCX


def state_for(output: Path, *, status: str, stage: str, artifacts: dict | None = None, **extra) -> dict:
    output.mkdir(parents=True, exist_ok=True)
    return {
        "inputs": RunInputs(project="demo", output=output), "project_initialized": True,
        "status": status, "failed_stage": stage, "reason": "boom", "artifacts": artifacts or {}, **extra,
    }


def write(path: Path, text: str = "{}") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


class HandoffTests(unittest.TestCase):
    def test_document_handoff_links_review_draft_and_rerun(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "run"
            review = "reports/设计需求/review.json"
            draft = "reports/设计需求/round-03/设计需求.docx"
            write(output / review, json.dumps({"rounds": [{"round": 3, "draft": draft}]}))
            write(output / draft, "docx")
            state = state_for(output, status="needs_human_review", stage="write_design_requirements",
                              artifacts={"requirements_review": review})
            result = summarize(state)
            summary = json.loads((output / "summary.json").read_text(encoding="utf-8"))
            handoff = summary["handoff"]
            self.assertEqual(handoff["title"], "设计需求需要人工介入")
            self.assertTrue(handoff["steps"])
            opened = {action["path"] for action in handoff["actions"] if action["kind"] == "open"}
            self.assertEqual(opened, {review, draft})
            rerun = next(action for action in handoff["actions"] if action["kind"] == "rerun")
            self.assertTrue(rerun["output"].endswith("-rerun"))
            self.assertFalse(any(action["kind"] == "continue" for action in handoff["actions"]))
            self.assertEqual(result["handoff"]["stage"], "write_design_requirements")
            self.assertEqual(summary["request"]["mode"], "new")

    def test_schematic_review_handoff_continues_from_project(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "run"
            write(output / "demo.kicad_pro")
            write(output / "reports/schematic-review.json")
            state = state_for(output, status="failed", stage="review_schematic",
                              artifacts={"project": "demo.kicad_pro",
                                         "schematic_review": "reports/schematic-review.json"})
            summarize(state)
            handoff = json.loads((output / "summary.json").read_text(encoding="utf-8"))["handoff"]
            follow = next(action for action in handoff["actions"] if action["kind"] == "continue")
            self.assertEqual(follow["source"], "demo.kicad_pro")
            self.assertTrue(follow["review"])
            self.assertTrue(follow["output"].endswith("-continue"))
            self.assertFalse(follow["schematic_only"])

    def test_board_failure_links_drc_report(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "run"
            write(output / "demo.kicad_pro")
            write(output / "reports/drc-1.json")
            state = state_for(output, status="failed", stage="verify_board",
                              artifacts={"project": "demo.kicad_pro"},
                              attempts=[{"number": 1, "drc": {"report": "reports/drc-1.json"}}])
            summarize(state)
            handoff = json.loads((output / "summary.json").read_text(encoding="utf-8"))["handoff"]
            self.assertIn("reports/drc-1.json",
                          [action["path"] for action in handoff["actions"] if action["kind"] == "open"])
            follow = next(action for action in handoff["actions"] if action["kind"] == "continue")
            self.assertFalse(follow["review"])

    def test_tool_error_prepends_environment_step(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "run"
            state = state_for(output, status="error", stage="verify_schematic")
            summarize(state)
            handoff = json.loads((output / "summary.json").read_text(encoding="utf-8"))["handoff"]
            self.assertIn("工具或后端错误", handoff["steps"][0])
            self.assertFalse(any(action["kind"] == "continue" for action in handoff["actions"]))

    def test_passed_run_has_no_handoff(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "run"
            state = state_for(output, status="passed", stage="")
            self.assertEqual(summarize(state), {})
            self.assertIsNone(json.loads((output / "summary.json").read_text(encoding="utf-8"))["handoff"])

    def test_legacy_summary_gets_stage_specific_guidance(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "run"
            review = "reports/设计需求/review.json"
            draft = "reports/设计需求/round-03/设计需求.docx"
            write(output / review, json.dumps({"rounds": [{"round": 3, "draft": draft}]}))
            write(output / draft, "docx")
            summary = {"status": "needs_human_review", "failed_stage": "write_design_requirements",
                       "design": "demo", "schematic_only": False,
                       "artifacts": {"requirements_review": review}}
            handoff = handoff_from_summary(summary, output)
            self.assertEqual(handoff["title"], "设计需求需要人工介入")
            self.assertEqual({action["path"] for action in handoff["actions"] if action["kind"] == "open"},
                             {review, draft})

    def test_next_output_path_avoids_existing_names(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "demo"
            (Path(folder) / "demo-run").mkdir()
            self.assertEqual(next_output_path(output, "run"), (Path(folder) / "demo-run-2").as_posix())
            first = Path(folder) / "demo-retry"
            first.mkdir()
            self.assertEqual(next_output_path(first, "retry"), (Path(folder) / "demo-retry-2").as_posix())
            legacy = Path(folder) / "demo-retry-retry-retry"
            legacy.mkdir()
            self.assertEqual(next_output_path(legacy, "retry"), (Path(folder) / "demo-retry-2").as_posix())

    def test_resume_output_directory_requires_matching_handoff(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "run"
            write(output / "summary.json", json.dumps({"failed_stage": "write_design_requirements"}))
            self.assertEqual(resume_output_directory(output, "requirements"), output.resolve())
            with self.assertRaises(DesignError):
                resume_output_directory(output, "proposal")

    def test_load_reviewed_draft_selects_approved_or_last_round(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "run"
            base = output / "reports" / Path(REQUIREMENTS_DOCX).stem
            draft = {"purpose": "p", "overview": "o", "open_questions": [],
                     "items": [{"category": "功能需求", "name": "n", "target": "t", "verification": "v"}]}
            first = f"{base.relative_to(output).as_posix()}/round-01/draft.json"
            last = f"{base.relative_to(output).as_posix()}/round-03/draft.json"
            write(output / first, json.dumps({**draft, "purpose": "first"}))
            write(output / last, json.dumps({**draft, "purpose": "last"}))
            write(output / base / "review.json", json.dumps({
                "approved_round": 1,
                "rounds": [{"round": 1, "structured_draft": first}, {"round": 3, "structured_draft": last}],
            }))
            approved = load_reviewed_draft(output, REQUIREMENTS_DOCX, RequirementsDraft, approved=True)
            latest = load_reviewed_draft(output, REQUIREMENTS_DOCX, RequirementsDraft, approved=False)
            self.assertEqual(approved.purpose, "first")
            self.assertEqual(latest.purpose, "last")

    def test_run_request_accepts_approve_only_with_task(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "run"
            request = parse_run_request({"mode": "new", "project": "demo", "task": "设计指示灯",
                                         "output": str(output), "approve": "requirements"})
            self.assertEqual(request.approve, "requirements")
            with self.assertRaises(DesignError):
                parse_run_request({"mode": "new", "project": "demo", "task": "t",
                                   "output": str(output), "approve": "unknown"})
            source = Path(folder) / "demo.kicad_sch"
            source.write_text("", encoding="utf-8")
            with self.assertRaises(DesignError):
                parse_run_request({"mode": "verify", "source": str(source),
                                   "output": str(output), "approve": "proposal"})


if __name__ == "__main__":
    unittest.main()
