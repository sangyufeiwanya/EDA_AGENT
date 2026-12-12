"""Removable accessories are BOM lines, never guessed KiCad symbols or solder pads."""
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
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from eda_agent import assembly, sexp, workflow
from eda_agent.agent_backends import QoderCLI
from eda_agent.materials import MaterialLibrary
from eda_agent.schematic_blocks import BlockPlan, BlockReply
from eda_agent.schematic_project import stage_schematic_project
from eda_agent.spec import DesignError
from eda_agent.web import Job, JobManager, create_server, parse_run_request
from test_native_library import supplier_export


STAGE = "resolve_block_materials"
BLOCK, CODE, HEADER, RES = "can_conn", "C5305", "C49257", "C114640"
MOUNTS = [dict(ref=f"SH{i}", header=f"JP{i}", resistor=f"RT{i}", line1=f"CAN{i}_H", line3=f"CAN{i}_L")
          for i in (1, 2)]
CLAIM = dict(block=BLOCK, lcsc_part=CODE, mpn="2.54", mounts=MOUNTS)
LABELS = """(fp_text user 非PCB焊接件 (at -4.95 2.79 0.00) (layer F.SilkS))
            (fp_text user Non-soldered components (at -4.70 5.72 0.00) (layer F.SilkS))"""


def raw_accessory(base, code=CODE, model="2.54短路帽开口", labels=LABELS):
    base.with_suffix(".kicad_sym").write_text(
        f'(kicad_symbol_lib (symbol "Cap" (property "LCSC Part" "{code}") (property "MPN" "{model}") '
        f'(property "Footprint" "lcsc_{code}:FL_001")))', encoding="utf-8")
    folder = base.with_suffix(".pretty")
    folder.mkdir(exist_ok=True)
    (folder/"FL_001.kicad_mod").write_text(
        f'(module easyeda2kicad:FL_001 (layer F.Cu) (tedit 5DC5F6A4) (property "LCSC Part" "{code}") (pad 1 smd rect (at 0 0)) {labels})', encoding="utf-8")


def header_export(args, **kwargs):
    base = Path(args[args.index("--output") + 1])
    pins = "".join(f'(pin passive line (at -5.08 {i * 2.54} 0) (length 2.54) (name "P{i}") (number "{i}"))'
                   for i in range(1, 4))
    base.with_suffix(".kicad_sym").write_text(
        f'(kicad_symbol_lib (version 20251024) (symbol "H" (property "Reference" "J") (property "MPN" "2.54-1*3P针") '
        f'(property "LCSC Part" "{HEADER}") (property "Footprint" "lcsc_{HEADER}:HDR") (symbol "H_1_1" {pins})))',
        encoding="utf-8")
    folder = base.with_suffix(".pretty")
    folder.mkdir(exist_ok=True)
    pads = "".join(f'(pad "{i}" thru_hole circle (at {i * 2.54} 0) (drill 1))' for i in range(1, 4))
    (folder/"HDR.kicad_mod").write_text(f'(footprint "HDR" (property "LCSC Part" "{HEADER}") {pads})', encoding="utf-8")
    return subprocess.CompletedProcess(args, 0, b"ok")


def drawing():
    placements, nets = [], []
    for i, m in enumerate(MOUNTS):
        h, r = m["header"], m["resistor"]
        placements.extend([dict(ref=h, part=HEADER, value="1x3", x=50, y=50+i*65, rotation=0),
                           dict(ref=r, part=RES, value="120R", x=120, y=50+i*65, rotation=0)])
        nets.extend([dict(name=m["line1"], shared=True, pins=[(h, "1")]),
                     dict(name=f"TERM{i}", pins=[(h, "2"), (r, "2")]),
                     dict(name=m["line3"], shared=True, pins=[(h, "3"), (r, "1")])])
    return BlockReply.model_validate(dict(drawing=dict(placements=placements, nets=nets, no_connects=[]),
                                          missing_materials=[], summary="fixture"))


class AssemblyTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {"EDA_KICAD_PARTS_DIR": str(self.root/"shared"), "EDA_LCSC_CACHE": ""}))
        out = self.root/"project"
        project = stage_schematic_project("demo", out, None)
        (out/"reports").mkdir()
        lib = workflow.Library(self.root, None)
        self.materials = MaterialLibrary(out, lib, include_3d=False)
        evidence = {}
        for code, refs, export in [(HEADER, ["JP1", "JP2"], header_export),
                                   (RES, ["RT1", "RT2"], supplier_export(mpn="RC0603FR-07120RL"))]:
            with patch("eda_agent.materials.subprocess.run", side_effect=export):
                part = self.materials.import_part(code)
                self.materials.register(part)
            evidence[code] = dict(lcsc_part=code, mpn=part.mpn, refs=refs, ratings="fixture", pin_mapping="fixture",
                                  package_and_pads="fixture", datasheet_url="https://example.org/fixture.pdf")
        self.base = out / "libraries" / "lcsc_C5305"
        raw_accessory(self.base)
        gap = dict(mpn="2.54", kind="other", candidate_code=CODE, candidate_refs=["SH1", "SH2"],
                   already_accepted=[HEADER, RES],
                   requirement="SH1, SH2 · C5305 导入验证失败（见 reports/easyeda2kicad-C5305.log）："
                               "KiCad footprint-upgrade-123 exited with code 2")
        self.record = dict(codes=[HEADER, RES], materials_attempt=5, pending_materials=[gap],
                           materials_findings=["缺件 1 未收到对应的新增或修正物料证据：2.54"])
        shared = [n.name for n in drawing().drawing.nets if n.shared]
        plan = BlockPlan.model_validate(dict(interface="fixture", decisions=[], blocks=[
            dict(id=key, title=key, scope="fixture", shared=shared, copies=1, first_channel=1, channels_per_copy=2)
            for key in ["peer", BLOCK]]))
        self.state = dict(inputs=workflow.RunInputs("demo", out, task="双 CAN", autonomy=3, schematic_only=True),
                          block_plan=plan.model_dump(), block_queue=[BLOCK], block_records={BLOCK: self.record},
                          materials=self.materials, library=lib, schematic_project=project, snapshot=project.snapshot(),
                          schematic_design={"materials": evidence}, artifacts={}, max_schematic_rounds=5,
                          agent_backends={"schematic_design": QoderCLI(("fake",), None)}, project_initialized=True,
                          human_approvals=[], status="failed", failed_stage=STAGE, reason="fixture")

    def resolve(self, claim=CLAIM):
        assembly.bind_accessory(self.state, claim)
        with patch.object(workflow, "source_block", side_effect=AssertionError("no AI echo")):
            return workflow.resolve_block_materials(self.state)

    def test_restored_http_retry_adds_only_a_loose_bom_item_and_keeps_board_parts(self):
        manager = JobManager(history_path=self.root/"history.sqlite3")
        job = Job(parse_run_request({"project": "demo", "output": str(self.state["inputs"].output), "task": "双 CAN",
                                     "autonomy": 3, "schematic_only": True}), store=manager.store)
        job.enter_stage(STAGE, self.state)
        job.enter_stage("summarize", self.state)
        job.status, job.failed_stage, job.finished = "failed", STAGE, time.time()
        job.persist()
        manager.close()
        manager = JobManager(history_path=self.root/"history.sqlite3")
        self.addCleanup(manager.close)

        def draw(backend, context, folder, output, attempt):
            self.assertEqual(set(context["parts"]), {HEADER, RES})
            self.assertEqual(context["material_accessories"][0]["mounts"], MOUNTS)
            reply = drawing()
            if attempt == 1:
                reply.drawing.placements.pop()
            return reply

        def review_schematic(state):
            return {"status": "passed"}

        with (create_server("127.0.0.1", 0, manager, "test") as server,
              patch("eda_agent.workflow_checkpoints.find_tools", return_value=(Path(sys.executable), self.root)),
              patch("eda_agent.workflow_checkpoints.configured_agents", return_value={
                  "agent_backends": self.state["agent_backends"], "max_schematic_rounds": 5}),
              patch.object(workflow, "source_block", side_effect=AssertionError("unexpected research")),
              patch.object(workflow, "draw_block", side_effect=draw) as drawing_call,
              patch("eda_agent.materials.subprocess.run", side_effect=AssertionError("offline")),
              patch.object(workflow, "review_schematic", review_schematic)):
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            def post(token="test", **extra):
                body = dict(stage=STAGE, material_accessory=CLAIM, **extra)
                req = urllib.request.Request(f"http://127.0.0.1:{server.server_port}/api/runs/{job.id}/retry",
                    data=json.dumps(body).encode(), headers={"X-EDA-Token": token, "Content-Type": "application/json"})
                with urllib.request.urlopen(req, timeout=5) as response:
                    return manager.get(json.load(response)["id"])
            try:
                with self.assertRaises(urllib.error.HTTPError):
                    post(token="wrong")
                with self.assertRaises(urllib.error.HTTPError):
                    post(material_confirmation={})
                child = post()
                self.assertTrue(child.completed.wait(12))
            finally:
                server.shutdown()
                thread.join(2)
        self.assertEqual(child.status, "passed", child.reason)
        self.assertEqual(drawing_call.call_count, 2)
        output = child.output
        page = "blocks/can_conn-01.kicad_sch"
        source = (output/page).read_text(encoding="utf-8")
        self.assertIn(HEADER, source)
        self.assertIn(RES, source)
        for name in [page, "sym-lib-table", "fp-lib-table"]:
            self.assertNotIn(CODE, (output/name).read_text(encoding="utf-8"))
        record = json.loads((output/"reports/schematic-blocks.json").read_text(encoding="utf-8"))["blocks"][BLOCK]
        self.assertEqual(record["pending_materials"], [])
        self.assertEqual(record["codes"], [HEADER, RES])
        bom, = json.loads((output/assembly.REPORT).read_text(encoding="utf-8"))[page]
        self.assertEqual((bom["lcsc_part"], bom["quantity"], bom["mounts"]), (CODE, 2, MOUNTS))
        self.assertIn("1–2", bom["assembly"])
        self.assertIn("2–3", bom["assembly"])
        self.assertEqual(len(bom["source_sha256"]), 2)
        self.assertEqual(manager.store.restore(job.id, "summarize", self.root/"old")["block_records"][BLOCK], self.record)

    def test_exact_supplier_pair_and_marker_required_never_promote_placeholder(self):
        with (patch("eda_agent.materials.subprocess.run", return_value=subprocess.CompletedProcess([], 0, b"ok")),
              self.assertRaisesRegex(DesignError, "非焊接附件")):
            self.materials.import_part(CODE)
        self.assertNotIn(CODE, self.materials.parts)
        self.assertNotIn(CODE, self.materials.catalog())
        for labels, model in [(LABELS.replace("components", "components only?"), "2.54短路帽开口"),
                              ("", "2.54短路帽开口"), (LABELS, "other")]:
            raw_accessory(self.base, model=model, labels=labels)
            self.record.pop("pending_accessory", None)
            result = self.resolve()
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["block_records"][BLOCK]["pending_materials"], self.record["pending_materials"])

    def test_only_the_exporter_namespace_or_unqualified_identity_is_accepted(self):
        path = self.base.with_suffix(".pretty")/"FL_001.kicad_mod"
        legacy = path.read_text(encoding="utf-8")
        check = assembly._supplier_evidence
        for prefix in ("easyeda2kicad:", ""):
            path.write_text(legacy.replace("easyeda2kicad:", prefix), encoding="utf-8")
            self.assertEqual(len(check(self.materials, CODE, assembly.SHUNTS[CODE])), 2)
        path.write_text(legacy.replace("easyeda2kicad:", "other:"), encoding="utf-8")
        with self.assertRaises(DesignError):
            check(self.materials, CODE, assembly.SHUNTS[CODE])

    def test_mounted_wrong_ref_code_scope_or_alias_cannot_remove_a_gap(self):
        for values in [dict(lcsc_part=RES), dict(mpn="2.54短路帽开口"), dict(mounts=MOUNTS[:1]), dict(block="peer"),
                       dict(mounts=[MOUNTS[0]]*2), dict(mounts=[MOUNTS[0], dict(MOUNTS[1], header="JP7")]),
                       dict(mounts=[MOUNTS[0], dict(MOUNTS[1], line3="BAD")]), dict(reason="non-soldered")]:
            with self.subTest(values=values), self.assertRaises(DesignError):
                assembly.bind_accessory(self.state, {**CLAIM, **values})
        for key, value in [("sheets", ["already_saved"]), ("codes", [HEADER]), ("codes", [RES])]:
            with patch.dict(self.record, {key: value}), self.assertRaises(DesignError):
                assembly.bind_accessory(self.state, CLAIM)

    def test_changed_geometry_missing_pad_or_wrong_physical_parent_remains_blocked(self):
        part = self.materials.parts[HEADER]
        fp = sexp.read(part.footprint_path)
        sexp.child(sexp.children(fp, "pad")[0], "at")[1] = 0.7
        sexp.write(part.footprint_path, fp)
        result = self.resolve()
        self.assertEqual(result["status"], "failed")
        self.assertNotIn("material_accessories", result["block_records"][BLOCK])

    def test_reusable_profile_preserves_independent_gap_and_annotates_renumbered_header(self):
        # A second reviewed profile is injected only as a fixture; no implicit production allowlist.
        code, mpn = "C555123", "FIXTURE-SHUNT-2P"
        profile = replace(assembly.SHUNTS[CODE], mpn=mpn, source_mpn=mpn, datasheet="https://example.org/shunt.pdf")
        raw_accessory(self.base.with_name("lcsc_" + code), code, mpn)
        self.record["pending_materials"][0].update(mpn=mpn, candidate_code=code, requirement="different supplier")
        other = dict(mpn="IC123", kind="other", requirement="independent", already_accepted=[])
        self.record["pending_materials"].append(other)
        self.record["materials_findings"] = ["different supplier；independent"]
        with patch.dict(assembly.SHUNTS, {code: profile}):
            result = self.resolve(dict(CLAIM, lcsc_part=code, mpn=mpn))
        record = result["block_records"][BLOCK]
        self.assertEqual(result["block_action"], "materials")
        self.assertEqual(record["pending_materials"], [other])
        self.assertEqual(record["materials_findings"], ["independent"])
        record.update(sheets=["abc"], references={"abc": dict(JP1="JP5", JP2="JP6", RT1="RT5", RT2="RT6")})
        first = assembly.assembly_bom({BLOCK: record})["abc"][0]["mounts"][0]
        self.assertEqual((first["header"], first["resistor"]), ("JP5", "RT5"))

    def test_permanent_short_fake_contact_or_missing_support_never_drawn(self):
        record = self.resolve()["block_records"][BLOCK]
        for fault in ["jumper", "bypass", "open", "swapped", "wrong"]:
            draft = drawing().drawing
            if fault == "jumper":
                draft.placements.append(draft.placements[0].model_copy(update={"ref": "SH1"}))
            elif fault == "bypass":
                draft.nets[0].pins.extend(draft.nets.pop(1).pins)
            elif fault == "open":
                draft.nets.pop(1)
            elif fault == "swapped":
                draft.nets[0].name, draft.nets[2].name = draft.nets[2].name, draft.nets[0].name
            else:
                draft.placements[0].part = RES
            with self.subTest(fault=fault), self.assertRaises(DesignError):
                assembly.validate_drawing(record, draft)
