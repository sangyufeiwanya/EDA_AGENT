"""No supplier or AI needed: exercise a real Web retry with imported KiCad fixture files."""
import os
import subprocess
import sys
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from eda_agent import sexp, workflow
from eda_agent.agent_backends import QoderCLI
from eda_agent.materials import MaterialLibrary
from eda_agent.schematic_blocks import BlockPlan, BlockReply, MaterialReply
from eda_agent.schematic_project import stage_schematic_project
from eda_agent.web import Job, JobManager, parse_run_request
from test_native_library import EXAMPLE, supplier_export


CODE, MPN = "C559769", "CC0603KRX7R9BB105"
REQUEST = ("4x 1uF 0603 MLCC (e.g. C559769) for REGCAP1/REGCAP2 internal-regulator decoupling of U1/U2 "
           "(pins 36/39, tied to GND per ADS8588S datasheet) - no capacitor in the supplied materials "
           "is available for these pins")
CODES = ["C575544", "C14663", CODE, "C116808", "C98220"]


def capacitor_export(args, **kwargs):
    base = Path(args[args.index("--output") + 1])
    parts = sexp.child(sexp.read(EXAMPLE / "stm32f103_minimal.kicad_sch"), "lib_symbols")
    symbol = next(item for item in sexp.children(parts, "symbol") if item[1] == "Device:C")
    symbol[1] = "C"
    package = "C_0603_1608Metric"
    for field in sexp.children(symbol, "property"):
        if field[1] == "Footprint":
            field[2] = f"lcsc_{CODE}:{package}"
    symbol.extend([sexp.node("property", "LCSC Part", CODE), sexp.node("property", "MPN", MPN)])
    sexp.write(base.with_suffix(".kicad_sym"), sexp.node("kicad_symbol_lib", sexp.node("version", 20251024), symbol))
    fp = sexp.read(EXAMPLE / "libraries/Capacitor_SMD.pretty" / f"{package}.kicad_mod")
    fp.append(sexp.node("property", "LCSC Part", CODE))
    folder = base.with_suffix(".pretty")
    folder.mkdir()
    sexp.write(folder / f"{package}.kicad_mod", fp)
    return subprocess.CompletedProcess(args, 0, b"fixture")


class DrawingReuseTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {"EDA_KICAD_PARTS_DIR": str(self.root / "shared"), "EDA_LCSC_CACHE": ""}))
        self.out = self.root / "project"
        project = stage_schematic_project("demo", self.out, None)
        (self.out / "reports").mkdir()
        library = workflow.Library(self.root, None)
        materials = MaterialLibrary(self.out, library, include_3d=False)
        evidence = {}
        for code in CODES:
            model = MPN if code == CODE else "fixture-" + code
            with patch("eda_agent.materials.subprocess.run", side_effect=(
                    capacitor_export if code == CODE else supplier_export(mpn=model))):
                materials.register(materials.import_part(code))
            evidence[code] = dict(refs=["R1"], lcsc_part=code, mpn=model, ratings="10 kΩ 1%",
                                  datasheet_url="https://example.org/test.pdf", package_and_pads="0603",
                                  pin_mapping="1 and 2")
        evidence[CODE].update(refs=["C13", "C14", "C20"], package_and_pads="0603 (1608 metric) SMD MLCC, 2 pads",
                              ratings="YAGEO CC series MLCC: 1 uF +/-10%, 50 V DC rating, X7R dielectric, 0603 (1608 metric)")
        plan = BlockPlan.model_validate(dict(interface="fixture", decisions=[], blocks=[
            dict(id="adc", title="ADC", scope="fixture", shared=[], copies=2, first_channel=1, channels_per_copy=8)]))
        self.record = dict(codes=CODES, drawing_attempt=1, materials_attempt=1, awaiting_drawing_materials=True,
                           pending_materials=[], requested=[REQUEST])
        self.state = dict(inputs=workflow.RunInputs("demo", self.out, task="16 channels", autonomy=3, schematic_only=True),
                          block_records={"adc": self.record}, block_plan=plan.model_dump(), block_queue=["adc"],
                          materials=materials, library=library, schematic_project=project, snapshot=project.snapshot(),
                          schematic_design={"materials": evidence}, artifacts={}, max_schematic_rounds=5,
                          agent_backends={"schematic_design": QoderCLI(("fake",), None)}, project_initialized=True)
        self.echo = MaterialReply(reuse=CODES, materials=[], missing=[])

    def resolve(self):
        with patch.object(workflow, "source_block", return_value=self.echo):
            return workflow.resolve_block_materials(self.state)

    def test_web_retry_unblocks_known_type_and_places_two_independent_caps_per_template(self):
        stage = "resolve_block_materials"
        history = self.root / "history.sqlite3"
        manager = JobManager(history_path=history)
        old = Job(parse_run_request({"project": "demo", "output": str(self.out), "task": "16 channels",
                                     "autonomy": 3, "schematic_only": True}), store=manager.store)
        try:
            old.enter_stage(stage, self.state)
            self.record.update(materials_attempt=5, materials_findings=["补查回执未提供新增或修正的物料证据：" + REQUEST])
            old.enter_stage("summarize", {**self.state, "status": "failed", "failed_stage": stage, "reason": REQUEST})
            old.status, old.failed_stage, old.finished = "failed", stage, time.time()
            old.persist()
        finally:
            manager.close()

        def draw(_backend, context, _folder, _output, attempt):
            self.assertEqual(attempt, 2)
            self.assertEqual(context["part_evidence"][CODE]["refs"], ["C13", "C14", "C20"])
            self.assertIn(MPN, context["findings"][0])
            self.assertIn("独立位号", context["findings"][0])
            self.assertIn("展开 2 份", context["findings"][0])
            return BlockReply.model_validate(dict(summary="fixture", missing_materials=[], drawing=dict(
                placements=[dict(ref=f"C{i}", part=CODE, value="1uF", x=50+i*25, y=70, rotation=0) for i in (1, 2)],
                nets=[dict(name="TEST", pins=[["C1", "1"], ["C2", "1"]])],
                no_connects=[["C1", "2"], ["C2", "2"]])))

        def review_schematic(state):
            record = state["block_records"]["adc"]
            self.assertEqual((record["materials_attempt"], record["materials_revision_start"]), (6, 5))
            self.assertNotIn("drawing_revision_start", record)
            self.assertFalse(record.get("awaiting_drawing_materials"))
            self.assertEqual(record["codes"], CODES)
            self.assertEqual([len(refs) for refs in record["references"].values()], [2, 2])
            self.assertEqual(len({ref for refs in record["references"].values() for ref in refs.values()}), 4)
            return {"status": "passed"}

        manager = JobManager(history_path=history)
        self.addCleanup(manager.close)
        with (patch("eda_agent.workflow_checkpoints.find_tools", return_value=(Path(sys.executable), self.root)),
              patch("eda_agent.workflow_checkpoints.configured_agents", return_value={
                  "agent_backends": self.state["agent_backends"], "max_schematic_rounds": 5}),
              patch.object(workflow, "source_block", return_value=self.echo) as source,
              patch.object(workflow, "draw_block", side_effect=draw) as drawing,
              patch("eda_agent.materials.subprocess.run", side_effect=AssertionError("offline")),
              patch.object(workflow, "review_schematic", review_schematic)):
            child = manager.control(old.id, "resume")
            self.assertTrue(child.completed.wait(12))
        self.assertEqual(child.status, "passed", child.reason)
        source.assert_called_once()
        drawing.assert_called_once()
        self.assertEqual(len(list((child.output / "blocks").glob("adc-*.kicad_sch"))), 2)

    def test_different_order_code_and_unchanged_repeat_stop_without_renewing_the_budget(self):
        self.record["requested"] = ["2x 10kΩ 0603 (C98220)"]
        self.state["inputs"] = replace(self.state["inputs"], autonomy=2)
        again = BlockReply(drawing=None, missing_materials=self.record["requested"], summary="fixture")
        with (patch.object(workflow, "source_block", return_value=self.echo) as source,
              patch.object(workflow, "draw_block", return_value=again) as drawing):
            result = workflow.build_workflow("resolve_block_materials").invoke(self.state)
        source.assert_called_once()
        drawing.assert_called_once()
        self.assertEqual(result["status"], "needs_human_review", result.get("reason"))
        self.assertEqual(result["failed_stage"], "draw_function_block")
        self.assertIn("C98220", result["reason"])

    def test_no_implicit_budget_refresh(self):
        self.record["drawing_attempt"] = 5
        result = self.resolve()
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["failed_stage"], "draw_function_block")
        self.assertNotIn("drawing_revision_start", result["block_records"]["adc"])

    def test_mixed_unrelated_conflicting_and_non_exact_requests_stay_open(self):
        for requests in [[REQUEST, "another filter"], [REQUEST + " and an op amp"], ["C559769 or C98220"],
                         ["C559769-X"], ["ABC559769"], ["C5597690"], ["C559769 4.7uF"], ["C559769 0805"],
                         ["C559769 100V"], ["C559769 X5R"], ["1uF 0603"], ["换型不符 C559769"]]:
            with self.subTest(requests=requests):
                self.record["requested"] = requests
                result = self.resolve()
                self.assertEqual(result["block_action"], "materials")
                self.assertTrue(result["block_records"]["adc"]["awaiting_drawing_materials"])

    def test_explicit_reuse_and_current_evidence_are_both_required(self):
        self.echo = self.echo.model_copy(update={"reuse": ["C98220"]})
        self.assertEqual(self.resolve()["block_action"], "materials")
        self.echo = self.echo.model_copy(update={"reuse": CODES})
        evidence = self.state["schematic_design"]["materials"][CODE]
        for key, value in (("mpn", "WRONG"), ("lcsc_part", "C98220"), ("datasheet_url", "bad")):
            with self.subTest(key=key), patch.dict(evidence, {key: value}):
                self.assertEqual(self.resolve()["block_action"], "materials")
        part = self.state["materials"].parts[CODE]
        part.footprint_path.write_text('(footprint "changed")', encoding="utf-8")
        self.assertEqual(self.resolve()["block_action"], "materials")


    def test_newly_reused_unrelated_project_code_cannot_cover_a_missing_explicit_order_code(self):
        self.record["codes"] = CODES[:-1]
        self.record["requested"] = [CODE, "C900000"]
        result = self.resolve()
        self.assertEqual(result["block_action"], "materials")
        self.assertIn("C900000", result["block_records"]["adc"]["materials_findings"][0])
