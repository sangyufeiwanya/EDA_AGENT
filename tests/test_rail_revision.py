"""Real in-process KiCad fixture: only the held pump and its dedicated components may change."""

import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from copy import deepcopy
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

import test_erc_reconcile as fixture
import test_design_revision as review_fixture
from eda_agent import erc_reconcile as erc, material_usage, rail_revision as rail, regulated_rail as p, workflow
from eda_agent.agent_backends import QoderCLI
from eda_agent.library import Library
from eda_agent.materials import MaterialLibrary
from eda_agent.schematic_blocks import Block, BlockReply, accepted_drawing, commit_block, drawing_digest
from eda_agent.schematic_drawing import CompactDrawing, symbol_pins
from eda_agent.spec import DesignError
from eda_agent.web import Job, JobManager, create_server, parse_run_request


PUMP = "U3"
SHEET = "blocks/quiet-01.kicad_sch"


def supplier(args, **kwargs):
    from test_inverter_symbol import supplier as tps_export
    code = args[args.index("--lcsc_id") + 1]
    if code == p.NEW:
        return tps_export(args, **kwargs)
    if code not in p.MODELS:
        return fixture.supplier(args, **kwargs)
    kinds = {"C780206": "U", p.DIODE: "D", **{c: "C" for c in [p.BULK, "C14663", "C115052", "C107083", "C342892"]}}
    part = (kinds.get(code, "R"), p.MODELS[code], ["K", "A"] if code == p.DIODE else ["1", "2"])
    with patch.dict(review_fixture.PARTS, {code: part}):
        return review_fixture.supplier(args, **kwargs)


def candidate(old):
    rows = [("U3", p.NEW, 60, 64), ("C14", p.BULK, 30, 33), ("C15", p.BULK, 181, 35),
            ("R4", "C109318", 63, 30), ("C21", "C14663", 104, 30),
            ("C22", "C115052", 34, 60), ("C23", "C107083", 130, 30),
            ("R5", "C326755", 106, 60), ("R6", "C719312", 135, 60),
            ("C25", "C342892", 162, 60), ("R7", "C855559", 187, 60),
            ("D1", p.DIODE, 220, 60), ("L1", "C780206", 218, 30)]
    nets = {n.name: [pin for pin in n.pins if pin[0] not in {PUMP, "C14", "C15"}]
            for n in old.nets if n.name not in {"CFLY_P", "CFLY_N"}}
    for name, pins in {"+5V": "U3.5 C14.1 R4.1", "-VA5": "U3.8 D1.2 C15.1 R6.2 R7.2",
            "GND": "C14.2 C15.2 C21.2 C22.2 C23.2 U3.2 U3.7 U3.11 L1.2",
            "NEG_VIN": "U3.3 U3.4 R4.2 C21.1", "NEG_COMP": "U3.1 C22.1", "NEG_REF": "U3.10 C23.1 R5.1",
            "NEG_FB": "U3.9 R5.2 R6.1 C25.1", "NEG_FF": "C25.2 R7.1", "NEG_SW": "U3.6 D1.1 L1.1"}.items():
        nets.setdefault(name, []).extend(tuple(pin.split(".")) for pin in pins.split())
    return CompactDrawing(
        placements=[*[q for q in old.placements if q.ref not in {PUMP, "C14", "C15"}],
                    *(dict(ref=r, part=c, value=p.MODELS[c], x=x, y=y, rotation=0) for r, c, x, y in rows)],
        nets=[dict(name=k, pins=v, shared=k in p.SHARED) for k, v in nets.items()],
        no_connects=old.no_connects, power_flags=["+5V", "GND", "-VA5", "+VA5", "NEG_VIN"])


def review(backend, prompt, cls, **kwargs):
    data = json.loads(prompt[prompt.index('{"task":'):])
    passed = {"verdict": "pass", "evidence": "fixture only"}
    return cls(**{k: passed for k in cls.model_fields if k != "prior_findings"},
               prior_findings=[dict(id=k, **passed) for k in data["prior_findings"]])


class RailTests(unittest.TestCase):
    def setUp(self):
        base = fixture.ERCReconciliationTests()
        self.addCleanup(base.doCleanups)
        base.setUp()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.s, self.out, self.plan = s, out, plan = base.state, base.out, base.plan
        old = base.drawings["quiet"]
        self.old = old
        next(q for q in old.placements if q.ref == "C15").part = "C45783"
        next(n for n in old.nets if n.name == p.OUTPUT).shared = True
        quiet = next(b for b in plan.blocks if b.id == "quiet")
        quiet.shared.append(p.OUTPUT)
        load = Block.model_validate({**quiet.model_dump(), "id": "load", "title": "load",
                                    "shared": ["+VA5", p.OUTPUT, "GND"]})
        plan.blocks.append(load)
        s["block_plan"] = plan.model_dump()
        amps = [f"U{r}" for r in range(60, 76)]
        packages = {**dict.fromkeys(amps, "C110074"), "U80": "C3656802"}
        pins = {"+VA5": [*( (r,"8") for r in amps), ("U80", "16")],
                p.OUTPUT: [*( (r,"4") for r in amps), ("U80", "7")], "GND": [("U80","8")]}
        used = {ep for ends in pins.values() for ep in ends}
        loads = CompactDrawing(placements=[dict(ref=r, part=c, value=erc.DEVICES[c][0], x=32+i%6*36,
                           y=52+i//6*52, rotation=0) for i, (r,c) in enumerate(packages.items())],
            nets=[dict(name=k, shared=True, pins=v) for k,v in pins.items()],
            no_connects=[(r,str(i)) for r,c in packages.items() for i in range(1,erc.DEVICES[c][1]+1)
                         if (r,str(i)) not in used])
        with patch("eda_agent.materials.subprocess.run", side_effect=supplier):
            for code in (*set(packages.values()), "C45783"):
                base.mat.register(base.mat.import_part(code))
            cache = MaterialLibrary(self.root, Library(self.root, None), include_3d=False)
            (self.root / "reports").mkdir()
            for code in p.MODELS:
                cache.import_part(code)
        records = s["block_records"]
        for b, drawing in [(quiet, old), (load, loads)]:
            file = f"blocks/{b.id}-01.kicad_sch"
            snap, refs = commit_block(base.project, s["snapshot"], plan, b, drawing, base.mat,
                                      previous_refs={file: {r.ref:r.ref for r in drawing.placements}})
            s["snapshot"] = snap
            folder = out / "reports/blocks" / b.id
            folder.mkdir(parents=True, exist_ok=True)
            (folder/"drawing-01.json").write_text(BlockReply(drawing=drawing, missing_materials=[],
                summary="fixture").model_dump_json(), encoding="utf-8")
            records[b.id] = dict(status="saved", drawing_response=1, drawing_attempt=1,
                codes=[q.part for q in drawing.placements], references=refs, sheets=[file],
                drawing_digest=drawing_digest(drawing), sheet_digests={file:sha256(snap.files[Path(file)].source.encode()).hexdigest()})
        workflow.write_library_tables(s, s["snapshot"])
        self.negative = candidate(old)
        s["inputs"] = replace(s["inputs"], task="24V，16通道采集")
        s.update(block_queue=["quiet"], status="needs_human_review", failed_stage=rail.STAGE, block_action="drawing",
                 max_schematic_rounds=5, human_approvals=[],
                 agent_backends={role: QoderCLI(("fake",), None) for role in ("schematic_design", "schematic_review")})
        def evidence(code, mpn, refs):
            return dict(lcsc_part=code, mpn=mpn, refs=refs, ratings="fixture", pin_mapping="fixture",
                        package_and_pads="fixture", datasheet_url="https://example.org/test.pdf")
        parts = {c: evidence(c, part.mpn, ["U1"]) for c,part in base.mat.parts.items()}
        additions = [evidence(c, mpn, [q.ref for q in self.negative.placements if q.part == c])
                     for c,mpn in p.MODELS.items() if c not in parts]
        history = out / "reports/power-revision-01"
        history.mkdir()
        path = "reports/power-revision-01/audit.json"
        xml = base.state["kicad"].export_netlist(out / base.project.primary)
        (history/"netlist.xml").write_bytes(xml.read_bytes())
        upstream = ["entry", "convert"]
        owners = [*upstream, "quiet", "load"]
        for key in upstream:
            records[key]["design_revision"] = dict(status="reviewed", audit=path,
                owner_evidence=material_usage.owner_evidence(s, upstream))
        branch = dict(kind="inverting_pump", required_magnitude_v=4.19, load_ma=58, group=1, input_budget_ma=90,
                      ref=PUMP, output_rail="-VA5")
        issue = dict(kind="inverting_pump", block="quiet", ref=PUMP, output_rail=p.OUTPUT, status="pending",
            lcsc_part=p.OLD, owners=owners, owner_evidence=material_usage.owner_evidence(s, owners),
            review=dict(id=PUMP,verdict="unresolved"), calculation=dict(deficit=True,op_amp_packages=amps,mux_packages=["U80"]),
            branch=branch, reason="保留负轨问题", audit=path, netlist_sha256=sha256(xml.read_bytes()).hexdigest())
        records["quiet"].update(status="branch_pending",pending_branch_findings=[issue])
        budget = dict(derived=dict(remaining_5v_ma=330),assumptions=dict(vout_max_v=5.2,
            prototype=dict(vout_min_v=4.8,ambient_max_c=30,branches=[branch]),
            load_budget=[dict(current_ma=170,blocks=["quiet","load"])]))
        previous = dict(status="upstream_reviewed_branch_pending",pending_branch_findings=[issue],schematic_budget=budget)
        (history/"audit.json").write_text(json.dumps(previous),encoding="utf-8")
        revision = dict(design_scope=["原始范围"],prototype_review=dict(branches={PUMP:issue},references={p.OLD:"fixture"}),
                        circuits={key:{} for key in upstream},schematic_budget=budget)
        s["schematic_design"] = dict(materials=parts,power_revision={records[k]["sheets"][0]:revision for k in upstream},
            power_validation=dict(release_status="blocked",audit=path,validation_items=["保留测试要求"]))
        self.proposal = dict(profile="tps63700-4529", block="quiet", prototype_only=True,
            finding_sha256=rail.pending_digest(issue), drawing_digest=drawing_digest(old),
            candidate_digest=drawing_digest(self.negative), drawing=self.negative.model_dump(mode="json"), materials=additions)
        self.original = {name:(out/name).read_bytes() for name in s["snapshot"].files}

    def run_revision(self, reviewer=review):
        rail.bind_rail_revision(self.s,self.proposal,self.s["inputs"].task)
        with patch.object(rail,"run_structured",side_effect=reviewer):
            return workflow.draw_function_block(self.s)

    def test_scope_and_retained_connections(self):
        for changes in (dict(block="load"), dict(prototype_only=False), dict(finding_sha256="0"*64),
                        dict(drawing_digest="0"*64),dict(candidate_digest="0"*64)):
            with self.subTest(changes=changes), self.assertRaises(DesignError):
                rail.bind_rail_revision(self.s,{**self.proposal,**changes},"24V")
        p.compare(self.old,self.negative,PUMP)
        for ref, pin, target in [("U3","11","NEG_SW"), ("D1","1","GND"), ("FB1","2","+5V"),
                                 ("U3","5","+VA5"), ("R6","2","GND"), ("R7","1","NEG_FB")]:
            drawing = deepcopy(self.negative)
            next(net for net in drawing.nets if (ref,pin) in net.pins).pins.remove((ref,pin))
            next(net for net in drawing.nets if net.name==target).pins.append((ref,pin))
            with self.subTest(ref=ref,pin=pin), self.assertRaises(DesignError):
                p.compare(self.old,drawing,PUMP)
        for ref in ["U4","U5","FB1"]:
            drawing = deepcopy(self.negative)
            next(component for component in drawing.placements if component.ref==ref).x += 1.27
            with self.assertRaises(DesignError):
                p.compare(self.old,drawing,PUMP)
        drawing = deepcopy(self.negative)
        drawing.power_flags.append("NEG_SW")
        with self.assertRaises(DesignError):
            p.compare(self.old,drawing,PUMP)

    def test_independent_rejection_leaves_all_original_files(self):
        def reject(*args,**kwargs):
            result = review(*args,**kwargs)
            result.analog_limits.verdict = "unresolved"
            result.analog_limits.evidence = "负轨未达标"
            return result
        result = self.run_revision(reject)
        self.assertEqual(result["status"],"needs_human_review")
        self.assertIn("负轨未达标",result["reason"])
        self.assertTrue(result["block_records"]["quiet"]["pending_branch_findings"])
        self.assertEqual(self.original,{name:(self.out/name).read_bytes() for name in self.original})
        self.assertFalse((self.out/"reports/blocks/quiet/drawing-02.json").exists())

    def test_replacement_xml_erc_review_and_seal(self):
        result = self.run_revision()
        self.assertNotIn("status",result,result.get("reason"))
        self.assertEqual(result["block_action"],"review")
        self.assertFalse(result["block_queue"])
        row = result["block_records"]["quiet"]
        self.assertEqual(row["rail_revision"]["status"],"prototype_reviewed")
        self.assertNotIn("pending_branch_findings",row)
        self.assertEqual(row["drawing_digest"],self.proposal["candidate_digest"])
        self.assertEqual({name.as_posix() for name in self.original if (self.out/name).read_bytes()!=self.original[name]}, {SHEET})
        self.assertEqual(result["block_records"]["convert"],self.s["block_records"]["convert"])
        revision=result["schematic_design"]["power_revision"][SHEET]
        self.assertEqual(revision["prototype_review"]["branches"][PUMP]["lcsc_part"],p.NEW)
        self.assertEqual(result["schematic_design"]["power_validation"]["release_status"],"blocked")
        self.assertEqual(result["schematic_design"]["power_validation"]["validation_items"],["保留测试要求"])
        audit = json.loads((self.out/result["artifacts"]["rail_revision"]).read_text(encoding="utf-8"))
        self.assertEqual(audit["verified_sheets"],[SHEET])
        self.assertEqual(audit["baseline_erc"]["errors"]-audit["erc"]["errors"],2)
        self.assertGreater(audit["calculation"]["hct_static_margin_v"],0)
        self.assertEqual(len(audit["calculation"]["op_amp_packages"]),16)
        state = {**self.s,**result}
        self.assertFalse(rail.verify_seal(state,"verify_schematic"))
        self.assertEqual(workflow.draw_function_block({**state,"block_queue":["quiet"]})["status"],"needs_human_review")
        (self.out/SHEET).write_text("changed",encoding="utf-8")
        self.assertEqual(rail.verify_seal(state,"verify_schematic")["status"],"needs_human_review")

    def test_authenticated_checkpoint_only_promotes_to_child(self):
        path = self.root / "history.sqlite3"
        store = JobManager(history_path=path)
        parent = Job(parse_run_request({"project": "fixture", "output": str(self.out), "task": self.s["inputs"].task,
                                        "autonomy": 3, "schematic_only": True}), store=store.store)
        parent.enter_stage(rail.STAGE, self.s)
        parent.enter_stage("summarize", self.s)
        parent.status, parent.failed_stage, parent.finished = "needs_human_review", rail.STAGE, time.time()
        parent.persist()
        store.close()
        manager = JobManager(history_path=path)
        self.addCleanup(manager.close)
        seen = []

        def review_schematic(state):
            self.assertFalse(rail.verify_seal(state, "review_schematic"))
            block = next(b for b in self.plan.blocks if b.id == "quiet")
            row = state["block_records"]["quiet"]
            drawing = accepted_drawing(state["inputs"].output, block, row)
            self.assertEqual(drawing_digest(drawing), self.proposal["candidate_digest"])
            pins = symbol_pins(state["materials"].parts[p.NEW])
            self.assertEqual([q["type"] for q in pins if q["number"] == "6"], ["power_out"])
            self.assertEqual(state["schematic_design"]["power_validation"]["release_status"], "blocked")
            seen.append(row)
            return {"status": "needs_human_review", "failed_stage": "review_schematic", "reason": "待全图复核"}

        with (create_server("127.0.0.1", 0, manager, "test") as server,
              patch("eda_agent.workflow_checkpoints.configured_agents", return_value={
                  "agent_backends": self.s["agent_backends"], "max_schematic_rounds": 5}),
              patch.object(workflow, "review_schematic", review_schematic),
              patch.object(workflow, "draw_block", side_effect=AssertionError("unexpected redraw")),
              patch.object(rail, "run_structured", side_effect=review)):
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()

            def post(token="test", **updates):
                body = {"stage": rail.STAGE, "rail_revision": self.proposal, **updates}
                req = urllib.request.Request(f"http://127.0.0.1:{server.server_port}/api/runs/{parent.id}/retry",
                    data=json.dumps(body).encode(), headers={"X-EDA-Token": token, "Content-Type": "application/json"})
                with urllib.request.urlopen(req, timeout=10) as response:
                    return manager.get(json.load(response)["id"])
            try:
                for args in [{"token": "wrong"}, {"design_revision": {}}, {"stage": "summarize"},
                             {"rail_revision": {**self.proposal, "candidate_digest": "0"*64}}]:
                    with self.assertRaises(urllib.error.HTTPError) as err:
                        post(**args)
                    err.exception.close()
                child = post()
                self.assertTrue(child.completed.wait(35))
            finally:
                server.shutdown()
                thread.join(timeout=3)
        self.assertEqual(child.reason, "待全图复核")
        self.assertEqual(len(seen), 1)
        restored = manager.store.restore(parent.id, "summarize", self.root / "parent")
        self.assertEqual(restored["block_records"], self.s["block_records"])
        self.assertEqual(self.original, {name: (self.out / name).read_bytes() for name in self.original})
        self.assertEqual({name.as_posix() for name in self.original
                          if (child.output / name).read_bytes() != self.original[name]}, {SHEET})
