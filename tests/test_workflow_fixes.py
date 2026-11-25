import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from threading import Barrier
from unittest.mock import MagicMock, patch

from eda_agent import workflow
from eda_agent.agent_backends import AgentBackend
from eda_agent.design_plan import DesignProposal
from eda_agent.document_review import RequirementsDraft, draft_and_review
from eda_agent.schematic import blank_schematic
from eda_agent.schematic_analysis import CircuitAnalysis, CircuitComponent, CircuitNet, CircuitPin, FunctionalBlock, FunctionalPartition
from eda_agent.schematic_layout import make_paged_layout, validate_layout
from eda_agent.schematic_layout_check import check_layout
from eda_agent.schematic_native import SupplyMarkers, plan_supply_markers, render_native_schematic
from eda_agent.schematic_preview import PreviewFinding, PreviewPage, PreviewResult
from eda_agent.schematic_project import SchematicProject, TopSheet, stage_schematic_project
from eda_agent.schematic_review import ChecklistItem, review_project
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


class SchematicReviewTests(unittest.TestCase):
    def test_autonomous_planned_review_checks_independent_pages_in_parallel(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder).resolve()
            (output / "reports").mkdir()
            schematics = {Path(f"{name}.kicad_sch"): blank_schematic(name) for name in ("main", "adc")}
            project = SchematicProject("test", output, Path("main.kicad_sch"), tuple(
                TopSheet(path, path.stem, sheet.root_id) for path, sheet in schematics.items()))
            for path, sheet in schematics.items():
                project.write_schematic(path, sheet)
            snapshot = project.snapshot()
            checks = [ChecklistItem(id=key, title=key, instruction="核对")
                      for key in ("requirements", "connectivity", "component_sources")]
            materials = MagicMock()
            materials.audit.return_value = []
            concurrently = Barrier(2)

            def respond(_backend, prompt, model, **kwargs):
                payload = json.loads(prompt.rsplit("\n\n", 1)[1])
                self.assertTrue((output / payload["page_file"]).is_file())
                self.assertEqual(len(payload["design_documents"]), 2)
                concurrently.wait(timeout=5)
                outcomes = [{"check_id": item["id"], "verdict": "pass", "finding": "已核对"}
                            for item in payload["checks"]]
                if payload["page_file"] == "adc.kicad_sch":
                    outcomes[1].update(verdict="unresolved", finding="方案缺少通道触发网络", repair_scope="proposal")
                return model(checks=outcomes)

            with (patch("eda_agent.schematic_review.load_checklist", return_value=checks),
                  patch("eda_agent.document_review.run_structured", side_effect=respond) as agent):
                updated, report = review_project(project, snapshot, "需求", "方案", materials=materials,
                                                 backend=FakeBackend(("fake",), None), layout_planned=True,
                                                 parallel_planned_review=2)
            self.assertIs(updated, snapshot)
            self.assertEqual(agent.call_count, 2)
            self.assertEqual(materials.audit.call_count, 2)
            self.assertEqual(report["completed"], 6)
            unresolved = next(item for item in report["results"] if item["verdict"] == "unresolved")
            self.assertEqual((unresolved["file"], unresolved["repair_scope"]), ("adc.kicad_sch", "proposal"))
            self.assertTrue((output / unresolved["response"]).is_file())


class NativeSchematicTests(unittest.TestCase):
    def test_power_annotations_require_a_physical_source_on_the_same_net(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder).resolve()
            project = stage_schematic_project("test", output, None)
            refs = ("J1", "U1")
            components = tuple(CircuitComponent(
                ref=ref, unit=1, symbol_id="lcsc_C101:Part", footprint_id="lcsc_C101:Package", value="part",
                lcsc_part="C101", pins=(CircuitPin(number="1", name="Supply", pin_type=role, x=0, y=0, angle=0,
                                                 existing_net=None, planned_net="VIN", no_connect=False),),
            ) for ref, role in zip(refs, ("passive", "power_in")))
            endpoints = [{"ref": ref, "pin": "1"} for ref in refs]
            analysis = CircuitAnalysis(sheets=(), components=components, source_components=(), existing_nets=(),
                                       source_no_connects=(), planned_nets=(CircuitNet(name="VIN", endpoints=endpoints),))
            proposal = DesignProposal(summary="电源", components=[
                {"ref": ref, "part": "part", "value": "part", "lcsc_part": "C101", "reason": "供电"} for ref in refs],
                modules=[{"name": "供电", "component_refs": refs, "circuit": "J1.1 接外部电源。"}],
                critical_connections=[{"name": "VIN", "endpoints": endpoints, "purpose": "输入电源"}])
            load = SupplyMarkers(markers=[{"net": "VIN", "ref": "U1", "pin": "1", "evidence": "负载"}])
            with patch("eda_agent.schematic_native.run_structured", return_value=load):
                with self.assertRaisesRegex(DesignError, r"VIN U1\.1"):
                    plan_supply_markers(analysis, proposal, FakeBackend(("fake",), None), project, output / "flags.json")

    def test_paged_drawing_preserves_exact_planned_pins_and_global_nets(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder).resolve()
            project = stage_schematic_project("test", output, None)
            original = project.snapshot()
            pins = tuple(CircuitPin(number=str(i), name=str(i), pin_type="passive", x=x, y=0, angle=angle,
                                    existing_net=None, planned_net=f"NET_{i}", no_connect=False)
                         for i, x, angle in ((1, -5.08, 0), (2, 5.08, 180)))
            refs = ("R1", "R2")
            components = tuple(CircuitComponent(ref=ref, unit=1, symbol_id="lcsc_C101:R", footprint_id="lcsc_C101:R0603",
                                                value="10k", lcsc_part="C101", pins=pins) for ref in refs)
            analysis = CircuitAnalysis(sheets=tuple(page.context() for page in original.pages), components=components,
                                       source_components=(), existing_nets=(), source_no_connects=(),
                                       planned_nets=tuple(CircuitNet(name=f"NET_{i}", endpoints=[{"ref": ref, "pin": str(i)}
                                                                                               for ref in refs])
                                                          for i in (1, 2)))
            partition = FunctionalPartition(blocks=tuple(FunctionalBlock(name=ref, component_refs=(ref,), circuit="fixture")
                                                         for ref in refs), connections=(), shared_memberships={})
            plan = make_paged_layout(project, analysis, partition)
            self.assertEqual(len(validate_layout(plan, project, analysis, partition, layout_only=False)), 4)
            materials = MagicMock()
            materials.embed.side_effect = lambda page: page
            reports = output / "native.json"
            result, _ = render_native_schematic(project, original, plan.model_dump(mode="json"), analysis, materials, reports)
            self.assertEqual(len(result.pages), 3)
            self.assertEqual(result.files[project.primary].root_id, original.files[project.primary].root_id)
            self.assertEqual(check_layout(plan, project, result), [])
            for sheet in plan.sheets[1:]:
                self.assertEqual({(label.kind, label.name) for label in sheet.labels},
                                 {("global_label", "NET_1"), ("global_label", "NET_2")})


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
