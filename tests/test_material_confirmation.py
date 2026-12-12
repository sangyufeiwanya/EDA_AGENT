"""Web retry from a material checkpoint containing repeated, unrelated AI echoes."""
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

from eda_agent import sourcing, workflow
from eda_agent.agent_backends import QoderCLI
from eda_agent.materials import MaterialLibrary
from eda_agent.schematic_blocks import BlockPlan, BlockReply, MaterialReply
from eda_agent.schematic_project import stage_schematic_project
from eda_agent.web import Job, JobManager, create_server, parse_run_request
from test_native_library import supplier_export
from test_portable_symbols import CODE, MPN, PACKAGE, export_header
from test_sourcing import candidate


STAGE, BLOCK, OTHER = "resolve_block_materials", "input_conn", "C4749199"
PART = dict(refs=["J1"], lcsc_part=CODE, mpn=MPN, ratings="fixture: 2×10, 2.54 mm", pin_mapping="1–20",
            package_and_pads=PACKAGE,
            datasheet_url=f"https://datasheet.lcsc.com/datasheet/pdf/6f7e608bd17a4827e341e2a187e0b894.pdf?productCode={CODE}")
CONFIRM = dict(block=BLOCK, part=PART)


class ConfirmationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {"EDA_KICAD_PARTS_DIR": str(self.root / "shared"), "EDA_LCSC_CACHE": ""}))
        out = self.root / "project"
        project = stage_schematic_project("demo", out, None)
        (out / "reports").mkdir()
        library = workflow.Library(self.root, None)
        materials = MaterialLibrary(out, library, include_3d=False)
        with patch("eda_agent.materials.subprocess.run", side_effect=supplier_export(mpn="OTHER-123")):
            materials.register(materials.import_part(OTHER))
        gap = dict(mpn=MPN, kind="other", already_accepted=[],
                   requirement=f"J1 · {CODE} 导入验证失败：invalid KiCad library identifier: lcsc_{CODE}:{MPN}")
        self.record = dict(codes=[OTHER], materials_attempt=10, materials_revision_start=5, pending_materials=[gap],
                           materials_findings=[f"缺件 1 未收到对应的新增或修正物料证据：{MPN}"])
        plan = BlockPlan.model_validate({"interface": "fixture", "decisions": [], "blocks": [
            dict(id=BLOCK, title="input", scope="connector", shared=[], copies=1, first_channel=1, channels_per_copy=1)]})
        self.previous = candidate(OTHER, "OTHER-123", "https://example.org/document.pdf").model_dump()
        self.state = dict(inputs=workflow.RunInputs("demo", out, task=MPN, autonomy=3, schematic_only=True),
                          block_plan=plan.model_dump(), block_queue=[BLOCK], block_records={BLOCK: self.record},
                          materials=materials, library=library, schematic_project=project, snapshot=project.snapshot(),
                          schematic_design={"materials": {OTHER: self.previous}}, artifacts={}, max_schematic_rounds=5,
                          agent_backends={"schematic_design": QoderCLI(("fake",), None)}, project_initialized=True,
                          human_approvals=[], status="failed", failed_stage=STAGE, reason=self.record["materials_findings"][0])

    def test_http_exact_confirmation_bypasses_echo_not_import_or_physical_checks(self):
        history = self.root / "history.sqlite3"
        manager = JobManager(history_path=history)
        old = Job(parse_run_request({"project": "demo", "output": str(self.state["inputs"].output), "task": MPN,
                                     "autonomy": 3, "schematic_only": True}), store=manager.store)
        old.enter_stage(STAGE, self.state)
        old.enter_stage("summarize", self.state)
        old.status, old.failed_stage, old.finished = "failed", STAGE, time.time()
        old.persist()
        manager.close()

        # Warm the native library after the old failed checkpoint, as in the Windows recovery.
        seed = self.root / "seed"
        (seed / "reports").mkdir(parents=True)
        def supplier(args, **kwargs):
            export_header(Path(args[args.index("--output") + 1]))
            return subprocess.CompletedProcess(args, 0, b"ok")
        with patch("eda_agent.materials.subprocess.run", side_effect=supplier):
            MaterialLibrary(seed, workflow.Library(self.root, None), include_3d=False).import_part(CODE)

        def draw(_backend, context, _folder, _output, attempt):
            self.assertEqual(context["part_evidence"][CODE], PART)
            self.assertEqual(context["part_evidence"][OTHER], self.previous)
            self.assertEqual(context["material_confirmations"][0]["attempt"], 11)
            if attempt == 2:
                self.assertIn("未使用已补证", context["findings"][0])
            # Demonstrate that the earlier alternative alone cannot be drawn instead.
            return BlockReply.model_validate({"drawing": {
                "placements": [dict(ref="J1", part=OTHER if attempt == 1 else CODE, value=MPN, x=80, y=70, rotation=0)],
                "nets": [], "no_connects": [["J1", str(n)] for n in range(1, 21)]},
                "missing_materials": [], "summary": "fixture"})

        def review_schematic(state):
            self.assertEqual(state["human_approvals"], [])
            return {"status": "passed"}

        manager = JobManager(history_path=history)
        self.addCleanup(manager.close)
        with (create_server("127.0.0.1", 0, manager, "test") as server,
              patch("eda_agent.workflow_checkpoints.find_tools", return_value=(Path(sys.executable), self.root)),
              patch("eda_agent.workflow_checkpoints.configured_agents", return_value={
                  "agent_backends": self.state["agent_backends"], "max_schematic_rounds": 5}),
              patch.object(workflow, "source_block", return_value=MaterialReply(
                  reuse=[OTHER], materials=[], missing=[])) as echo,
              patch.object(workflow, "draw_block", side_effect=draw) as drawing,
              patch.object(MaterialLibrary, "_upgrade_symbol_library", return_value=False),
              patch("eda_agent.materials.subprocess.run", side_effect=AssertionError("offline")),
              patch.object(workflow, "review_schematic", review_schematic)):
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            def post(part, **extra):
                body = dict(stage=STAGE, material_confirmation={"block": BLOCK, "part": part}, **extra)
                request = urllib.request.Request(f"http://127.0.0.1:{server.server_port}/api/runs/{old.id}/retry",
                    data=json.dumps(body).encode(), headers={"X-EDA-Token": "test", "Content-Type": "application/json"})
                with urllib.request.urlopen(request, timeout=5) as response:
                    self.assertEqual(response.status, 201)
                    return manager.get(json.load(response)["id"])
            try:
                for patch_data in ({"lcsc_part": "C1234", "datasheet_url": "https://example.org/a.pdf"},
                                   {"mpn": MPN + "P"}, {"refs": ["J2"]}, {"ratings": ""}):
                    with self.subTest(patch_data=patch_data), self.assertRaises(urllib.error.HTTPError) as error:
                        post({**PART, **patch_data})
                    self.assertEqual(error.exception.code, 400)
                with self.assertRaises(urllib.error.HTTPError):
                    post(PART, material_substitution={})
                self.assertEqual([job.id for job in manager.list()], [old.id])
                child = post(PART)
                self.assertTrue(child.completed.wait(12))
            finally:
                server.shutdown()
                thread.join(timeout=2)
        self.assertEqual(child.status, "passed", child.reason)
        echo.assert_not_called()
        self.assertEqual(drawing.call_count, 2)
        self.assertEqual(child.request.task, old.request.task)
        report = json.loads((child.output / "reports/schematic-blocks.json").read_text(encoding="utf-8"))
        self.assertEqual(report["blocks"][BLOCK]["pending_materials"], [])
        self.assertEqual(report["blocks"][BLOCK]["material_confirmations"][0]["part"], PART)
        self.assertIn(CODE, (child.output / "demo.kicad_sch").read_text(encoding="utf-8"))
        parent = manager.store.restore(old.id, "summarize", self.root / "parent-copy")
        self.assertEqual(parent["block_records"][BLOCK], self.record)

    def test_wrong_actual_mpn_preserves_gap_and_does_not_register(self):
        sourcing.bind_confirmation(self.state, CONFIRM)
        with patch("eda_agent.materials.subprocess.run", side_effect=supplier_export(mpn=MPN + "P")):
            result = workflow.resolve_block_materials(self.state)
        self.assertEqual(result["status"], "failed")
        self.assertNotIn(CODE, result["schematic_design"]["materials"])
        self.assertEqual(result["block_records"][BLOCK]["pending_materials"], self.record["pending_materials"])
        self.assertNotIn("lcsc_" + CODE, self.state["library"].symbol_paths)

    def test_confirmation_never_resolves_another_gap_or_unrelated_finding(self):
        unrelated = dict(mpn="OTHER-123", kind="other", requirement="different role", already_accepted=[])
        self.record["pending_materials"].append(unrelated)
        self.record["materials_findings"].append("另有资料未核实")
        sourcing.bind_confirmation(self.state, CONFIRM)
        with patch("eda_agent.materials.subprocess.run", side_effect=supplier_export(mpn=MPN)):
            result = workflow.resolve_block_materials(self.state)
        record = result["block_records"][BLOCK]
        self.assertEqual(result["block_action"], "materials")
        self.assertEqual(record["pending_materials"], [unrelated])
        self.assertEqual(record["materials_findings"], ["另有资料未核实"])
        self.assertEqual(record["codes"], [OTHER, CODE])
