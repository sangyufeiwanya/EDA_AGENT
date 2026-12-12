"""Page-local evidence withdrawal and a separate explicit, same-pad material change."""

import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

from eda_agent import material_usage as usage, sexp, workflow
from eda_agent.agent_backends import QoderCLI
from eda_agent.kicad import KiCad, find_tools
from eda_agent.library import Library
from eda_agent.materials import MaterialLibrary
from eda_agent.schematic_blocks import BlockPlan, BlockReply, accepted_drawing, commit_block, drawing_digest
from eda_agent.schematic_project import stage_schematic_project
from eda_agent.spec import DesignError
from eda_agent.web import Job, JobManager, create_server, parse_run_request


STAGE = "resolve_block_materials"
JACK, OLD, NEW, FUSE = "C395868", "C133666", "C96335", "C142747"
MODEL = "DB128L-5.08-2P-GN-S"
CHANGE = dict(ref="D2", from_lcsc=OLD, to_lcsc=NEW, mpn="SMBJ28A-TR")
REQUIREMENT = (
    "Finding 1 (J1 evidence contradiction) resolved without a part change: the verified terminal block C395868 "
    "(DB128L-5.08-2P-GN-S, 300V/16A, through-hole) is fully adequate for the 24V power input; only the "
    "manufacturer_evidence pin_mapping narrative is stale and is withdrawn for this page. Corrected mapping on "
    "power_in: J1 pin1 = VIN (24V field input feeding the F1 1812L 110/33MR PPTC and Q1 JSM60P50K reverse-protection "
    "MOSFET chain), J1 pin2 = GND, making J1 pins 1-2 the physical VIN_24V/GND endpoints of this single-copy block. "
    "The evidence descriptions of J2/J3 as CAN bus field terminals and of J3 as the 16-signal input connector "
    "belong to can_conn and input_conn respectively and do not apply here. No substitution of the selected MPN "
    "and no divider or interface change involved.")


def fixture_export(code, model):
    def generate(args, **kwargs):
        base = Path(args[args.index("--output") + 1])
        names = ("K", "A") if code == OLD else ("1", "2")
        pins = "".join(f'(pin passive line (at {x} 0 {angle}) (length 2.54) (name "{name}") (number "{i}"))'
                       for i, (x, angle, name) in enumerate([(-5.08, 0, names[0]), (5.08, 180, names[1])], 1))
        base.with_suffix(".kicad_sym").write_text(
            f'(kicad_symbol_lib (version 20251024) (symbol "Part" (property "Reference" "U") (property "MPN" "{model}") '
            f'(property "LCSC Part" "{code}") (property "Footprint" "lcsc_{code}:Fixture") '
            f'(symbol "Part_0_1" {pins})))', encoding="utf-8")
        folder = base.with_suffix(".pretty")
        folder.mkdir(exist_ok=True)
        pads = "".join(f'(pad "{i}" smd rect (at {x} 0) (size 2.047 2.192))' for i, x in enumerate((-2.36, 2.36), 1))
        if code == JACK:
            pads = "".join(f'(pad "{i}" thru_hole circle (at {x} 0) (size 2 2) (drill 1))'
                           for i, x in enumerate((-2.54, 2.54), 1))
        (folder / "Fixture.kicad_mod").write_text(
            f'(footprint "Fixture" (property "LCSC Part" "{code}") {pads})', encoding="utf-8")
        return subprocess.CompletedProcess(args, 0, b"ok")
    return generate


class UsageTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {"EDA_KICAD_PARTS_DIR": str(self.root / "shared"), "EDA_LCSC_CACHE": ""}))
        try:
            self.exe, self.libpath = find_tools(None, None)
        except DesignError as error:
            self.skipTest(str(error))
        self.setup_fixture()

    def setup_fixture(self, other=False):
        block = self.key = "service" if other else "power_in"
        ref, pin1, pin2 = ("CN4", "RX_IN", "RETURN") if other else ("J1", "VIN_J1", "GND")
        out = self.out = self.root / block
        project = stage_schematic_project("demo", out, None)
        folder = self.folder = out / "reports/blocks" / block
        folder.mkdir(parents=True)
        self.tool = KiCad(self.exe, out, self.libpath)
        lib = Library(self.root, None)
        materials = self.materials = MaterialLibrary(out, lib, include_3d=False)
        evidence = {}
        for code, model, refs in [(JACK, MODEL, ["J1", "J2", "J3"]), (FUSE, "FUSE", ["F1"]),
                                   (OLD, "SMBJ26A-TR", ["D2"]), (NEW, "SMBJ28A-TR", ["D2"])]:
            with patch("eda_agent.materials.subprocess.run", side_effect=fixture_export(code, model)):
                materials.register(materials.import_part(code))
            evidence[code] = dict(lcsc_part=code, mpn=model, refs=refs, ratings="300V/16A" if code == JACK else "fixture",
                                  pin_mapping="J1: pin1 = CAN1_H, pin2 = CAN1_L" if code == JACK else "fixture",
                                  package_and_pads="3 instances" if code == JACK else "fixture",
                                  datasheet_url="https://example.org/fixture.pdf")
        # Reduced signal chain, same physical references, pin numbers, accepted connector and TVSs.
        plan = self.plan = BlockPlan.model_validate({"interface": "fixture", "decisions": [], "blocks": [
            dict(id=key, title=key, scope=key, shared=["VIN_24V", pin2], copies=1, first_channel=1, channels_per_copy=1)
            for key in [block, "peer"]]})
        reply = BlockReply.model_validate(dict(summary="fixture", missing_materials=[], drawing=dict(
            placements=[dict(ref=r, part=c, value=evidence[c]["mpn"], x=x, y=65, rotation=0)
                        for r, c, x in [(ref, JACK, 35), ("F1", FUSE, 95), ("D2", OLD, 155)]],
            nets=[dict(name=pin1, pins=[(ref, "1"), ("F1", "1")]),
                  dict(name="VIN_24V", shared=True, pins=[("F1", "2"), ("D2", "1")]),
                  dict(name=pin2, shared=True, pins=[(ref, "2"), ("D2", "2")])],
            no_connects=[])))
        self.raw = reply.drawing
        (folder / "drawing-01.json").write_text(reply.model_dump_json(), encoding="utf-8")
        snap, refs = commit_block(project, project.snapshot(), plan, plan.blocks[0], self.raw, materials)
        self.filename = file = next(iter(refs))
        accepted = [JACK, FUSE, "C18191942", "C118579", OLD, "C2983393", "C116808", "C14663", "C14675", NEW]
        request = f"第 2 页 · 器件选型和参数 · (1) {ref} / {JACK}: manufacturer_evidence pin_mapping states CAN1_H/L."
        requirement = REQUIREMENT
        if other:
            requirement = (f"Finding 2 ({ref} evidence contradiction) resolved without a part change: {JACK} ({MODEL}), "
                           f"manufacturer_evidence pin_mapping is stale. Corrected mapping on {block}: {ref} pin1 = "
                           f"{pin1}, pin2 = {pin2}.")
        else:
            request += " (2) D2 / C133666 SMBJ26A-TR: insufficient VRWM, consider SMBJ28A."
        gap = dict(mpn="", kind="other", candidate_refs=[], already_accepted=accepted, requirement=requirement)
        self.record = dict(codes=list(evidence), materials_attempt=5, pending_materials=[gap],
                           materials_findings=[f"缺件 1 未收到对应的新增或修正物料证据：{requirement}"],
                           requested=[request], drawing_attempt=1, drawing_response=1, references=refs, sheets=[file],
                           drawing_digest=drawing_digest(self.raw), sheet_digests={file: sha256(
                               snap.files[Path(file)].source.encode()).hexdigest()})
        self.proposal = dict(block=block, ref=ref, lcsc_part=JACK, mpn=MODEL, pending_sha256=usage.pending_digest(gap),
                             drawing_digest=self.record["drawing_digest"], pins={"1": pin1, "2": pin2},
                             redraw=[] if other else [CHANGE])
        self.state = dict(inputs=workflow.RunInputs("demo", out, task="fixture", autonomy=3, schematic_only=True),
                          block_plan=plan.model_dump(), block_queue=[block], block_records={block: self.record},
                          materials=materials, library=lib, kicad=self.tool, schematic_project=project, snapshot=snap,
                          schematic_design={"materials": evidence}, artifacts={}, max_schematic_rounds=5,
                          agent_backends={"schematic_design": QoderCLI(("fake",), None)}, project_initialized=True,
                          human_approvals=[], status="failed", failed_stage=STAGE, reason=self.record["materials_findings"][0])

    def resolve(self, **edits):
        usage.bind_usage(self.state, {**self.proposal, **edits})
        with patch.object(workflow, "source_block", side_effect=AssertionError("must not ask for a new part")):
            return workflow.resolve_block_materials(self.state)

    def test_usage_only_separate_page_and_annotated_reference(self):
        self.setup_fixture(other=True)
        old = (self.out / self.filename).read_bytes()
        result = self.resolve()
        self.assertEqual(result["block_action"], "review", result.get("reason"))
        self.assertEqual((self.out / self.filename).read_bytes(), old)
        self.assertFalse((self.folder / "drawing-02.json").exists())
        self.assertFalse(result["block_queue"])
        per_page = usage.by_sheet(result["block_records"], self.plan)
        self.assertEqual(set(per_page), {self.filename})
        actual = self.record["references"][self.filename]["CN4"]
        self.assertNotEqual(actual, "CN4")
        source = self.state["schematic_design"]["materials"][JACK]
        current = {"manufacturer_evidence": {JACK: {**source, "refs": [actual]}}}
        usage.project_context(current, "manufacturer_evidence", per_page[self.filename])
        self.assertEqual(current["project_usage"][actual]["pins"], {"1": "RX_IN", "2": "RETURN"})
        updated = current["manufacturer_evidence"][JACK]
        self.assertNotIn("CAN1_H", updated["pin_mapping"])
        self.assertNotIn("instances", updated["package_and_pads"])
        self.assertEqual(updated["ratings"], source["ratings"])
        self.assertIn("CAN1_H", source["pin_mapping"])
        self.assertNotIn("peer", per_page)

    def test_web_checkpoint_original_gap_and_explicit_same_pad_change_then_review(self):
        self.assertEqual(self.proposal["pending_sha256"], "5d622ed940e5c4ec6fcbbf22c0d4e59838fb55e5092d4acb6b0ea001914794b1")
        manager = JobManager(history_path=self.root / "history.sqlite3")
        old = Job(parse_run_request({"project": "demo", "output": str(self.out), "task": "fixture", "autonomy": 3,
                                     "schematic_only": True}), store=manager.store)
        old.enter_stage(STAGE, self.state)
        old.enter_stage("summarize", self.state)
        old.status, old.failed_stage, old.finished = "failed", STAGE, time.time()
        old.persist()
        manager.close()
        manager = JobManager(history_path=self.root / "history.sqlite3")
        self.addCleanup(manager.close)
        expected = self.raw.model_copy(deep=True)
        expected.placements[2].part = NEW
        expected.placements[2].value = CHANGE["mpn"]
        seen = []

        def review_schematic(state):
            record = state["block_records"][self.key]
            self.assertEqual(accepted_drawing(state["inputs"].output, self.plan.blocks[0], record), expected)
            self.assertEqual(record["drawing_response"], 2)
            self.assertFalse(record["pending_materials"] or record["requested"] or record["materials_findings"])
            self.assertEqual(record["codes"], self.record["codes"])
            history, = record["material_usages"]
            self.assertEqual(history["requested"], self.record["requested"][0])
            self.assertEqual(history["verified_sheets"], [self.filename])
            self.assertEqual(history["redraw_verified"]["verified_sheets"], [self.filename])
            self.assertEqual(history["retained_pins"]["D2"], {"1": "VIN_24V", "2": "GND"})
            self.assertEqual(state["schematic_design"]["materials"], self.state["schematic_design"]["materials"])
            self.assertEqual(record["references"], self.record["references"])
            seen.append(record)
            return {"status": "passed"}

        with (create_server("127.0.0.1", 0, manager, "test") as server,
              patch("eda_agent.workflow_checkpoints.configured_agents", return_value={
                  "agent_backends": self.state["agent_backends"], "max_schematic_rounds": 5}),
              patch.object(workflow, "source_block", side_effect=AssertionError("unexpected source")),
              patch.object(workflow, "draw_block", side_effect=AssertionError("unexpected free redraw")),
              patch.object(workflow, "review_schematic", review_schematic)):
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()

            def post(**overrides):
                payload = {"stage": STAGE, "material_usage": self.proposal, **overrides}
                request = urllib.request.Request(f"http://127.0.0.1:{server.server_port}/api/runs/{old.id}/retry",
                    data=json.dumps(payload).encode(), headers={"X-EDA-Token": "test", "Content-Type": "application/json"})
                with urllib.request.urlopen(request, timeout=5) as response:
                    return manager.get(json.load(response)["id"])
            try:
                for invalid in [{"material_confirmation": {}}, {"material_usage": {**self.proposal, "ref": "J2"}}]:
                    with self.assertRaises(urllib.error.HTTPError) as error:
                        post(**invalid)
                    with error.exception:
                        self.assertEqual(error.exception.code, 400)
                child = post()
                self.assertTrue(child.completed.wait(15))
            finally:
                server.shutdown()
                thread.join(timeout=2)
        self.assertEqual(child.status, "passed", child.reason)
        self.assertEqual(len(seen), 1)
        parent = manager.store.restore(old.id, "summarize", self.root / "original")
        self.assertEqual(parent["block_records"][self.key], self.record)
        self.assertEqual((self.root / "original/reports/blocks/power_in/drawing-01.json").read_bytes(),
                         (child.output / "reports/blocks/power_in/drawing-01.json").read_bytes())

    def test_wrong_scope_hash_question_or_pinned_change_rejected(self):
        for edit in [dict(block="peer"), dict(ref="J2"), dict(ref="D2"), dict(lcsc_part=FUSE), dict(mpn=MODEL+"X"),
                     dict(pending_sha256="0"*64), dict(drawing_digest="1"*64), dict(foo="extra"),
                     dict(redraw=[{**CHANGE, "ref": "D1"}]), dict(redraw=[{**CHANGE, "mpn": "SMBJ30A-TR"}]),
                     dict(redraw=[CHANGE, CHANGE]), dict(redraw=[{**CHANGE, "from_lcsc": JACK}])]:
            with self.subTest(edit=edit), self.assertRaises(DesignError):
                usage.bind_usage(self.state, {**self.proposal, **edit})
        with self.assertRaises(DesignError):
            usage.bind_usage(self.state, self.proposal, task="must use SMBJ26A-TR")
        gap = self.record["pending_materials"][0]
        for field in [dict(requirement="J1 C395868 pin_mapping: still missing a different part"),
                      dict(mpn=MODEL), dict(candidate_refs=["J1"]), dict(candidate_code=JACK)]:
            updated = {**gap, **field}
            self.record["pending_materials"] = [updated]
            with self.subTest(field=field), self.assertRaises(DesignError):
                usage.bind_usage(self.state, {**self.proposal, "pending_sha256": usage.pending_digest(updated)})
        self.assertNotIn("pending_usage", self.record)

    def test_wrong_endpoints_missing_change_and_stale_drawing_fail_closed(self):
        for edit in [dict(pins={"1": "VIN_24V", "2": "GND"}), dict(pins={"2": "GND"}), dict(redraw=[]),
                     dict(pins={"2": "VIN_J1", "1": "GND"})]:
            result = self.resolve(**edit)
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["block_records"][self.key]["pending_materials"], self.record["pending_materials"])
            self.record.pop("pending_usage")
        (self.folder / "drawing-01.json").write_text("{}", encoding="utf-8")
        self.assertEqual(self.resolve()["status"], "failed")

    def test_separate_gap_and_diagnostics_survive(self):
        another = dict(mpn="OTHER", requirement="different order", kind="other", already_accepted=[])
        self.record["pending_materials"].append(another)
        self.record["requested"].append("独立补查")
        self.record["materials_findings"][0] += "；其他错误"
        result = self.resolve()
        self.assertEqual(result["block_action"], "materials", result.get("reason"))
        record = result["block_records"][self.key]
        self.assertEqual(record["pending_materials"], [another])
        self.assertEqual(record["requested"], ["独立补查"])
        self.assertEqual(record["materials_findings"], ["其他错误"])
        self.assertIn(NEW, record["codes"])
        self.assertFalse((self.folder / "drawing-02.json").exists())

    def test_real_export_catches_different_physical_connection_and_missing_pad(self):
        path = self.out / self.filename
        actual = path.read_text(encoding="utf-8")
        wrong = actual.replace('"VIN_J1"', '"WRONG"')
        self.assertNotEqual(wrong, actual)
        self.record["sheet_digests"][self.filename] = sha256(wrong.encode()).hexdigest()
        path.write_text(wrong, encoding="utf-8")
        self.state["snapshot"] = self.state["schematic_project"].snapshot()
        result = self.resolve()
        self.assertEqual(result["status"], "failed")
        self.assertIn("真实网表", result["reason"])
        self.record.pop("pending_usage")
        path = self.materials.parts[JACK].footprint_path
        footprint = sexp.read(path)
        footprint.remove(sexp.children(footprint, "pad")[0])
        sexp.write(path, footprint)
        result = self.resolve()
        self.assertEqual(result["status"], "failed")
        self.assertIn("焊盘", result["reason"])

    def test_redraw_verification_failure_preserves_saved_page_and_report(self):
        result = self.resolve()
        self.assertEqual(result["block_action"], "drawing", result.get("reason"))
        before = (self.out / self.filename).read_bytes()
        with patch.object(usage, "verify_candidate_pages", side_effect=DesignError("KiCad 检查失败")):
            stop = workflow.draw_function_block({**self.state, **result})
        self.assertEqual(stop["status"], "failed")
        self.assertIn("KiCad 检查失败", stop["reason"])
        self.assertEqual((self.out / self.filename).read_bytes(), before)
        self.assertFalse((self.folder / "drawing-02.json").exists())
        self.assertEqual(stop["block_records"][self.key]["drawing_response"], 1)

    def test_deferred_design_preserves_original_two_owners_and_cannot_be_retried_as_procurement(self):
        # A second sheet uses a different physical annotation for the same template D2.
        project = self.state["schematic_project"]
        peer = self.plan.blocks[1]
        peer.id = "buck_5v"
        self.state["block_plan"] = self.plan.model_dump()
        peer_folder = self.folder.parent / peer.id
        peer_folder.mkdir()
        (peer_folder / "drawing-02.json").write_bytes((self.folder / "drawing-01.json").read_bytes())
        snap, refs = commit_block(project, self.state["snapshot"], self.plan, peer, self.raw, self.materials)
        self.state["snapshot"] = snap
        page = next(iter(refs))
        self.state["block_records"][peer.id] = {
            "sheets": [page], "references": refs, "drawing_digest": drawing_digest(self.raw),
            "drawing_response": 2, "sheet_digests": {page: sha256(snap.files[Path(page)].source.encode()).hexdigest()}}
        before = {p: (self.out / p).read_bytes() for p in snap.files}
        owners = [self.key, peer.id]
        defer = {**CHANGE, "owners": owners, "reason": "保护电压必须与下游耐压联动复核"}
        for edit in [{"redraw": [CHANGE]}, {"defer_design": [{**defer, "owners": [peer.id]}]},
                     {"defer_design": [{**defer, "owners": [self.key, "absent"]}]},
                     {"defer_design": [{**defer, "ref": "D3"}]},
                     {"defer_design": [{**defer, "reason": " "}]}]:
            with self.subTest(edit=edit), self.assertRaises(DesignError):
                usage.bind_usage(self.state, {**self.proposal, "redraw": [], "defer_design": [defer], **edit})
        result = self.resolve(redraw=[], defer_design=[defer])
        self.assertEqual(result["block_action"], "drawing", result.get("reason"))
        record = result["block_records"][self.key]
        self.assertEqual(record["status"], "design_pending")
        self.assertFalse(record["pending_materials"] or record["materials_findings"] or record["requested"])
        self.assertNotIn("pending_usage_redraw", record)
        self.assertEqual(record["material_usages"][0]["pins"], {"1": "VIN_J1", "2": "GND"})
        finding, = record["pending_design_findings"]
        self.assertEqual(finding["owners"], owners)
        self.assertEqual(finding["requested"], self.record["requested"][0])
        self.assertEqual(finding["installed"], {"lcsc_part": OLD, "mpn": "SMBJ26A-TR",
                                                "pins": {"1": "VIN_24V", "2": "GND"}})
        self.assertEqual(finding["candidate"], {"lcsc_part": NEW, "mpn": CHANGE["mpn"], "approved": False})
        endpoints = finding["owner_evidence"][peer.id]["shared_endpoints"][page]["VIN_24V"]
        self.assertIn([refs[page]["D2"], "1"], endpoints)
        self.assertNotEqual(refs[page]["D2"], self.record["references"][self.filename]["D2"])
        state = {**self.state, **result, "status": None}
        with (patch.object(workflow, "source_block", side_effect=AssertionError("unexpected source")),
              patch.object(workflow, "draw_block", side_effect=AssertionError("unexpected draw"))):
            self.assertEqual(workflow.resolve_block_materials(state)["block_action"], "drawing")
            stop = workflow.draw_function_block(state)
        self.assertEqual(stop["status"], "needs_human_review")
        self.assertEqual(stop["failed_stage"], "draw_function_block")
        self.assertIn("D2.1=VIN_24V", stop["reason"])
        self.assertEqual(stop["block_records"][self.key]["drawing_attempt"], 1)
        self.assertEqual(before, {p: (self.out / p).read_bytes() for p in snap.files})
        self.assertFalse((self.folder / "drawing-02.json").exists())
        (self.out / page).write_text("changed", encoding="utf-8")
        with self.assertRaisesRegex(DesignError, "已更改"):
            usage.owner_evidence(state, owners)
