"""Recover a specific three-fault ADS8588S template through the authenticated child retry path."""
import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from collections import Counter
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

from eda_agent import sexp, strap_repair as strap, workflow
from eda_agent.agent_backends import QoderCLI
from eda_agent.kicad import KiCad, find_tools
from eda_agent.materials import MaterialLibrary
from eda_agent.schematic_blocks import BlockPlan, BlockReply, accepted_drawing, commit_block, drawing_digest
from eda_agent.schematic_drawing import CompactDrawing
from eda_agent.schematic_project import stage_schematic_project
from eda_agent.spec import DesignError
from eda_agent.web import Job, JobManager, create_server, parse_run_request
from test_ads8588s_contract import SCOPE
from test_pin_contracts import fixture_part


STAGE = "draw_function_block"
PARTS = {"C575544": ("ADS8588SIPMR", "U", 64), "C116808": ("1210B106K500NT", "C", 2),
         "C559769": ("CC0603KRX7R9BB105", "C", 2), "C14663": ("fixture_cap", "C", 2),
         "C98220": ("fixture_R", "R", 2)}


def fixture():
    # #6 Windows endpoint graph, including the separate REFCAP branches and C9's old safe location.
    rows = [("U1", "C575544", 60, 95), ("C1", "C116808", 35, 140), ("C2", "C14663", 52, 140),
            ("C3", "C14663", 69, 140), ("C4", "C559769", 86, 140), ("C5", "C14663", 103, 140),
            ("C6", "C116808", 35, 160), ("C7", "C116808", 55, 160), ("C8", "C559769", 60, 120),
            ("C9", "C559769", 100, 120), ("R1", "C98220", 120, 45)]
    pins = {"+VA5": [1, 37, 38, 48], "+3V3": [6, 7, 8, 23, 34], "ADC_CONVST": [9, 10],
            "ADC_RST": [11], "ADC_SCLK": [12], "ADC{copy}_CS": [13], "BUSY{copy}": [14],
            "ADC{copy}_DOUTA": [24], "REF25": [42], "GND": [2, 3, 4, 5, 26, 35, 40, 41, 43, 46, 47, *range(50, 65, 2)],
            **{f"IN{{ch{i+1}}}": [49 + 2*i] for i in range(8)}}
    shared = list(pins)
    pins.update(REFCAPA=[44], REFCAPB=[45], REGCAP1=[36], REGCAP2=[39])
    nets = {name: [("U1", str(p)) for p in numbers] for name, numbers in pins.items()}
    for i, name in enumerate(("+VA5", "+VA5", "+3V3", "REF25", "REF25", "REFCAPA", "REFCAPB",
                              "REGCAP1", "REGCAP2"), 1):
        nets[name].append((f"C{i}", "1"))
        nets["GND"].append((f"C{i}", "2"))
    nets["+3V3"].append(("R1", "1"))
    nets["ADC_RST"].append(("R1", "2"))
    drawing = CompactDrawing(placements=[dict(ref=r, part=c, value=PARTS[c][0], x=x, y=y, rotation=0)
                                         for r, c, x, y in rows],
                             nets=[dict(name=name, shared=name in shared, pins=p) for name, p in nets.items()],
                             no_connects=[("U1", str(n)) for n in (15, *range(16, 23), 25, *range(27, 34))])
    peers = sorted({s.replace("{copy}", str(i)) for s in shared if "{ch" not in s for i in [1, 2]}
                   | {f"IN{i}" for i in range(1, 17)})
    plan = BlockPlan.model_validate(dict(interface="serial", decisions=[], blocks=[
        dict(id="source", scope="external REF25", shared=peers, title="source", first_channel=1, copies=1,
             channels_per_copy=1),
        dict(id="adc", title="bank", scope=SCOPE, shared=shared, first_channel=1, copies=2, channels_per_copy=8)]))
    return plan, drawing


def net(drawing, name):
    return next(n for n in drawing.nets if n.name == name)


class StrapTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.out = self.root/"old"
        project = stage_schematic_project("demo", self.out, None)
        self.plan, self.raw = fixture()
        self.block = self.plan.blocks[-1]
        library = workflow.Library(self.root, None)
        self.materials = MaterialLibrary(self.out, library, include_3d=False)
        for code, (mpn, prefix, count) in PARTS.items():
            part = fixture_part(self.out, code, mpn, prefix, count)
            if count == 64:
                for i, pin in enumerate(sexp.children(sexp.child(part.symbol, "symbol"), "pin")):
                    sexp.child(pin, "at")[1:3] = [-27.94 + 45.72*(i//32), 2.54*(i%32-16)]
            part.symbol.insert(3, sexp.parse(f'(property "LCSC Part" "{code}" (at 0 0 0) (effects (font (size 1 1))))'))
            part.symbol_path.write_text(sexp.dumps(sexp.node("kicad_symbol_lib", part.symbol)))
            pads = "".join(f'(pad "{i}" smd rect (at 0 {i}) (size 1 1))' for i in range(1, count+1))
            part.footprint_path.write_text(f'(footprint "item" (property "LCSC Part" "{code}") {pads})')
            self.materials.parts[code] = part
            self.materials.register(part)
        self.path = self.out/"reports/blocks/adc/drawing-06.json"
        self.path.parent.mkdir(parents=True)
        self.data = BlockReply(drawing=self.raw, missing_materials=[], summary="untrusted").model_dump_json().encode()
        self.path.write_bytes(self.data)
        self.request = strap.StrapRepair(block="adc", attempt=6, sha256=sha256(self.data).hexdigest(),
                      ref="U1", profile="ads8588s-5v-external-serial", supply="+3V3", ground="GND", reference="REF25",
                      serial_data="ADC{copy}_DOUTA", join_refcaps=True)
        self.record = dict(codes=list(PARTS), drawing_attempt=10, drawing_response=10, drawing_revision_start=5)
        self.state = dict(inputs=workflow.RunInputs("demo", self.out, task="16路采集", autonomy=3, schematic_only=True),
                          schematic_design={"materials": {k: {"mpn": v[0]} for k, v in PARTS.items()}}, artifacts={},
                          project_initialized=True, library=library, materials=self.materials, max_schematic_rounds=5,
                          schematic_project=project, snapshot=project.snapshot(), block_plan=self.plan.model_dump(),
                          block_records={"adc": self.record}, block_queue=["adc"], human_approvals=[],
                          agent_backends={"schematic_design": QoderCLI(("fake",), None)}, status="failed",
                          failed_stage=STAGE, reason="expanded template")

    def test_strict_scope_identity_ground_caps_and_unapproved_changes(self):
        for scope in ("仅固定参考电压", "量程设 ±10V", SCOPE + "；内部基准", SCOPE + "；量程动态切换"):
            with self.assertRaises(DesignError):
                strap._scope(self.plan, self.block.model_copy(update={"scope": scope}), self.request, "")
        for src, dst, pin in (("+3V3", "ADC_RST", "8"), ("+3V3", "GND", "7"),
                              ("+3V3", "GND", "6"), ("GND", "+VA5", "26"),
                              ("+3V3", "ADC_SCLK", "34"), ("GND", "+3V3", "50")):
            d = self.raw.model_copy(deep=True)
            net(d, src).pins.remove(("U1", pin))
            net(d, dst).pins.append(("U1", pin))
            with self.assertRaises(DesignError):
                strap._checked_profile(d, self.block, self.request, self.materials, apply=True)
        for failure in ("shared", "extra_load", "wrong_return", "alternate_cap", "no_join", "db_driver", "db_short",
                        "missing_pin", "other_output", "wrong_identity", "missing_pad"):
            d, proposal = self.raw.model_copy(deep=True), self.request
            if failure == "shared":
                net(d, "REFCAPA").shared = True
            if failure == "extra_load":
                net(d, "REFCAPA").pins.append(("R9", "2"))
            if failure == "wrong_return":
                net(d, "GND").pins.remove(("C6", "2"))
                net(d, "+3V3").pins.append(("C6", "2"))
            if failure == "alternate_cap":
                d.placements[6].part = "C559769"
            if failure == "no_join":
                proposal = proposal.model_copy(update={"join_refcaps": False})
            if failure in ("db_driver", "db_short"):
                d.no_connects.remove(("U1", "33"))
                net(d, "+3V3" if failure == "db_short" else "ADC_SCLK").pins.append(("U1", "33"))
            if failure == "missing_pin":
                d.no_connects.pop()
            if failure == "other_output":
                d.no_connects.remove(("U1", "25"))
                net(d, "ADC{copy}_DOUTA").pins.append(("U1", "25"))
            adc = self.materials.parts["C575544"]
            if failure == "wrong_identity":
                self.materials.parts["C575544"] = replace(adc, mpn="ADS8588SIPMR-X")
            if failure == "missing_pad":
                self.materials.parts["C575544"] = replace(adc, footprint_geometry=Counter())
            with self.subTest(failure=failure), self.assertRaises(DesignError):
                strap._checked_profile(d, self.block, proposal, self.materials, apply=True)
            self.materials.parts["C575544"] = adc

    def test_distinct_single_bank_with_different_labels_and_existing_ties(self):
        d = self.raw.model_copy(deep=True)
        block = self.block.model_copy(update={"id": "meter", "copies": 1})
        net(d, "REFCAPA").pins.extend(net(d, "REFCAPB").pins)
        d.nets.remove(net(d, "REFCAPB"))
        net(d, "+3V3").name = "DVDD"
        net(d, "GND").name = "AGND"
        block.shared = [n.name for n in d.nets if n.shared]
        d.placements[0].ref = "A9"
        for n in d.nets:
            n.pins = [("A9" if r == "U1" else r, p) for r, p in n.pins]
        net(d, "AGND").pins.extend(("A9", p) for _, p in d.no_connects if p not in ("15", "25"))
        d.no_connects = [("A9", p) for p in ("15", "25")]
        req = self.request.model_copy(update=dict(block="meter", ref="A9", supply="DVDD", ground="AGND", join_refcaps=False))
        changes = strap._checked_profile(d, block, req, self.materials, apply=True)
        self.assertEqual([row["pin"] for row in changes], ["8", "34"])
        self.assertFalse(strap._checked_profile(d, block, req, self.materials, apply=False))

    def saved(self):
        try:
            exe, root = find_tools(None, None)
        except DesignError as error:
            self.skipTest(str(error))
        self.state["kicad"] = KiCad(exe, self.out, root)
        snap, refs = commit_block(self.state["schematic_project"], self.state["snapshot"], self.plan, self.block,
                                  self.raw, self.materials)
        self.state["snapshot"] = snap
        self.record.update(sheets=list(refs), references=refs, drawing_digest=drawing_digest(self.raw),
                           sheet_digests={s: sha256(snap.files[Path(s)].source.encode()).hexdigest() for s in refs})

    def test_reject_stale_pages_draft_or_bad_physical_export_without_agent_or_writes(self):
        self.saved()
        strap.bind_repair(self.state, self.request, "")
        before = {s: (self.out/s).read_bytes() for s in self.record["sheets"]}
        with patch.object(workflow, "draw_block") as draw:
            for mode in ("digest", "sheet", "xml"):
                original = dict(self.record["sheet_digests"])
                if mode == "digest":
                    self.path.write_bytes(self.data+b" ")
                if mode == "sheet":
                    self.record["sheet_digests"][self.record["sheets"][1]] = "wrong"
                with patch.object(strap, "verify_candidate_pages", side_effect=DesignError("xml")) as check:
                    result = workflow.draw_function_block(self.state)
                self.assertEqual(check.call_count, int(mode == "xml"))
                self.assertEqual(result["status"], "failed")
                self.assertEqual(before, {s: (self.out/s).read_bytes() for s in self.record["sheets"]})
                self.assertNotIn("pending_strap_repair", result["block_records"]["adc"])
                self.path.write_bytes(self.data)
                self.record["sheet_digests"] = original
        draw.assert_not_called()

    def test_changed_physical_page_is_not_overwritten_after_preflight(self):
        self.saved()
        strap.bind_repair(self.state, self.request, "")
        path = self.out/self.record["sheets"][1]
        path.write_bytes(b"manual change")
        other = self.out/self.record["sheets"][0]
        before = other.read_bytes()
        result = workflow.draw_function_block(self.state)
        self.assertEqual(result["status"], "failed")
        self.assertIn("拒绝覆盖", result["reason"])
        self.assertEqual(path.read_bytes(), b"manual change")
        self.assertEqual(before, other.read_bytes())
        self.assertFalse((self.path.parent/"drawing-11.json").exists())

    def test_authenticated_http_recovery_preserves_raw_and_verifies_both_native_sheets(self):
        self.saved()
        history = self.root/"history.sqlite3"
        manager = JobManager(history_path=history)
        old = Job(parse_run_request(dict(project="demo", output=str(self.out), task="16路采集", autonomy=3,
                                         schematic_only=True)), store=manager.store)
        old.enter_stage(STAGE, self.state)
        old.enter_stage("summarize", self.state)
        old.status, old.failed_stage, old.finished = "failed", STAGE, time.time()
        old.persist()
        manager.close()
        manager = JobManager(history_path=history)
        self.addCleanup(manager.close)

        def review_schematic(state):
            self.assertEqual(state["human_approvals"], [])
            return {"status": "passed"}

        with (create_server("127.0.0.1", 0, manager, "test") as server,
              patch("eda_agent.workflow_checkpoints.configured_agents", return_value={
                  "agent_backends": self.state["agent_backends"], "max_schematic_rounds": 5}),
              patch.object(workflow, "draw_block", side_effect=AssertionError("No redraw")) as draw,
              patch.object(workflow, "review_schematic", review_schematic)):
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()

            def post(payload, **fields):
                body = dict(stage=STAGE, strap_repair=payload, **fields)
                request = urllib.request.Request(f"http://127.0.0.1:{server.server_port}/api/runs/{old.id}/retry",
                    data=json.dumps(body).encode(), headers={"X-EDA-Token": "test", "Content-Type": "application/json"})
                with urllib.request.urlopen(request, timeout=5) as response:
                    self.assertEqual(response.status, 201)
                    return manager.get(json.load(response)["id"])
            try:
                proposal = self.request.model_dump()
                for data in ({"sha256": "0"*64}, {"attempt": 0}, {"block": "other"}, {"pin": "8"}, {"attempt": 10}):
                    with self.assertRaises(urllib.error.HTTPError) as error:
                        post({**proposal, **data})
                    self.assertEqual(error.exception.code, 400)
                with self.assertRaises(urllib.error.HTTPError):
                    post(proposal, material_confirmation={})
                child = post(proposal)
                self.assertTrue(child.completed.wait(15))
            finally:
                server.shutdown()
                thread.join(timeout=2)
        self.assertEqual(child.status, "passed", child.reason)
        draw.assert_not_called()
        self.assertEqual(child.request.task, old.request.task)
        self.assertEqual((child.output/"reports/blocks/adc/drawing-06.json").read_bytes(), self.data)
        row = json.loads((child.output/"reports/schematic-blocks.json").read_text(encoding="utf-8"))["blocks"]["adc"]
        self.assertEqual((row["drawing_attempt"], row["drawing_revision_start"]), (11, 10))
        self.assertEqual(row["references"], self.record["references"])
        self.assertEqual(row["strap_repairs"][0]["verified_sheets"], self.record["sheets"])
        drawing = accepted_drawing(child.output, self.block, row)
        self.assertEqual(row["drawing_digest"], row["strap_repairs"][0]["candidate_digest"])
        self.assertEqual(drawing.placements, self.raw.placements)
        strap.validate_retained_profile(row, self.block, drawing, self.materials)
        with self.assertRaisesRegex(DesignError, "U1.8"):
            strap.validate_retained_profile(row, self.block, self.raw, self.materials)
        self.assertEqual(drawing.no_connects, [("U1","15"), ("U1","25")])
        old_pins = {p: n.name for n in self.raw.nets for p in n.pins}
        new_pins = {p: n.name for n in drawing.nets for p in n.pins}
        changes = {p for p in old_pins.keys() | new_pins.keys() if old_pins.get(p) != new_pins.get(p)}
        self.assertEqual(changes, {("U1", str(i)) for i in [8, 34, *range(16, 23), *range(27, 34), 45]} | {("C7", "1")})
        self.assertEqual(set(net(drawing, "REFCAPA").pins), {("U1","44"), ("U1","45"), ("C6","1"), ("C7","1")})
        parent = manager.store.restore(old.id, "summarize", self.root/"parent-copy")
        self.assertEqual(parent["block_records"]["adc"], self.record)
