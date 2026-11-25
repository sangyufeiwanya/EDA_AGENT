import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock, patch

from eda_agent import workflow
from eda_agent.agent_backends import AgentBackend
from eda_agent.document_review import RequirementsDraft, draft_and_review
from eda_agent.schematic_preview import PreviewFinding, PreviewPage, PreviewResult
from eda_agent.spec import AgentError, DesignError, TemplateError


class FakeBackend(AgentBackend):
    name = "fake"
    executable_env = "EDA_FAKE_CLI"
    windows_executables = ()
    unix_executables = ()
    npm_entry = Path("fake.js")

    def invocation(self, prompt: str, schema: Path, response_file: Path) -> tuple[list[str], str]:
        return [], ""

    def response(self, stdout: bytes, response_file: Path) -> str:
        return ""


def preview_result(output: Path, findings: tuple[PreviewFinding, ...]) -> PreviewResult:
    attempt = output / "preview" / "attempt-01"
    (attempt / "svg").mkdir(parents=True)
    pdf = attempt / "schematic.pdf"
    pdf.write_bytes(b"%PDF-1.7")
    report = attempt / "visual-review.json"
    report.write_text("{}", encoding="utf-8")
    page = PreviewPage(page={}, svg=attempt / "svg" / "demo.svg", size_mm=(297.0, 210.0))
    return PreviewResult(pdf=pdf, pages=(page,), findings=findings, report=report)


class OutputDirectoryTests(unittest.TestCase):
    def test_new_directory_is_reserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "demo"
            self.assertEqual(workflow.reserve_output_directory(output), output.resolve())
            self.assertTrue((output / "reports").is_dir())

    def test_previous_preflight_artifacts_can_be_reused(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "demo"
            (output / "reports").mkdir(parents=True)
            (output / ".kicad-config").mkdir()
            (output / "summary.json").write_text("{}", encoding="utf-8")
            self.assertEqual(workflow.reserve_output_directory(output), output.resolve())

    def test_design_files_are_not_overwritten(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "demo"
            output.mkdir()
            (output / "demo.kicad_pro").write_text("{}", encoding="utf-8")
            with self.assertRaises(DesignError):
                workflow.reserve_output_directory(output)


class DocumentReviewTests(unittest.TestCase):
    def run_review(self, output: Path, patch_kwargs: dict) -> None:
        (output / "reports").mkdir()
        backend = FakeBackend(command=(), model=None)
        with patch("eda_agent.document_review.run_structured", **patch_kwargs):
            with self.assertRaises((AgentError, TemplateError)):
                draft_and_review(output, "design_requirements.docx", RequirementsDraft, author=backend,
                                 reviewer=backend, draft_instructions="draft", review_criteria="review",
                                 context={}, render=lambda draft, path: "text")

    def test_backend_failure_stops_after_first_round(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp)
            self.run_review(output, {"side_effect": AgentError("backend down")})
            report = json.loads((output / "reports/design_requirements/review.json").read_text(encoding="utf-8"))
            self.assertEqual(report["status"], "error")
            self.assertEqual(report["error"], "backend down")
            self.assertEqual(len(report["rounds"]), 1)
            self.assertEqual(len(list((output / "reports/design_requirements").glob("round-*"))), 1)

    def test_template_failure_stops_after_first_round(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp)
            (output / "reports").mkdir()

            def fail_render(draft, path):
                raise TemplateError("Word 模板渲染失败")

            backend = FakeBackend(command=(), model=None)
            with patch("eda_agent.document_review.run_structured", return_value=MagicMock()):
                with self.assertRaises(TemplateError):
                    draft_and_review(output, "design_requirements.docx", RequirementsDraft, author=backend,
                                     reviewer=backend, draft_instructions="draft", review_criteria="review",
                                     context={}, render=fail_render)
            report = json.loads((output / "reports/design_requirements/review.json").read_text(encoding="utf-8"))
            self.assertEqual(report["status"], "error")
            self.assertEqual(len(report["rounds"]), 1)


class PreviewTests(unittest.TestCase):
    def state(self, output: Path, schematic_only: bool = True) -> dict:
        return {
            "inputs": workflow.RunInputs(project="demo", output=output, schematic_only=schematic_only),
            "schematic_draft": 1, "kicad": None, "schematic_project": None, "snapshot": None, "artifacts": {},
        }

    def test_visual_errors_block_without_a_layout_plan(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp)
            finding = PreviewFinding("demo.kicad_sch", "text_overlap", "overlap", "error", (10.0, 20.0))
            preview = preview_result(output, (finding,))
            with patch.object(workflow, "render_and_inspect", return_value=preview):
                result = workflow.preview_schematic(self.state(output))
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["failed_stage"], "preview_schematic")

    def test_schematic_only_passes_without_visual_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp)
            preview = preview_result(output, ())
            with patch.object(workflow, "render_and_inspect", return_value=preview):
                result = workflow.preview_schematic(self.state(output))
            self.assertEqual(result["status"], "passed")

    def test_visual_warnings_do_not_block_delivery(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp)
            warning = PreviewFinding("demo.kicad_sch", "long_wire", "long", "warning", (1.0, 1.0))
            preview = replace(preview_result(output, ()), findings=(warning,))
            with patch.object(workflow, "render_and_inspect", return_value=preview):
                result = workflow.preview_schematic(self.state(output))
            self.assertEqual(result["status"], "passed")


class GuardTests(unittest.TestCase):
    def test_unexpected_exception_becomes_error_status(self):
        def broken(state):
            raise IndexError("unexpected")

        result = workflow.guard(broken)({})
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["failed_stage"], "broken")
        self.assertIn("IndexError", result["reason"])


if __name__ == "__main__":
    unittest.main()
