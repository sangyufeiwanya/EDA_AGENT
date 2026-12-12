"""Reproduce a stale pair of supply pages through the authenticated Web checkpoint."""

import json
import subprocess
import threading
import time
import unittest
import urllib.error
import urllib.request
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import test_material_usage as fixture
from eda_agent import design_revision as repair, material_usage, power_profiles, workflow
from eda_agent.library import Library
from eda_agent.kicad import write_project
from eda_agent.materials import MaterialLibrary
from eda_agent.schematic_blocks import Block, BlockReply, commit_block, drawing_digest
from eda_agent.spec import DesignError
from eda_agent.web import Job, JobManager, create_server, parse_run_request


STAGE = "draw_function_block"
TVS, DIODE, U, FILTER, L, LOAD = "C70001", "C70002", "C70003", "C70004", "C70005", "C70006"
LMR, SMBJ = "C5219334", "C133664"
RAIL, RETURN, VOUT = "VIN_24V", "GND", "+5V"
SOURCE, BUCK, OTHER = "power_in", "buck_5v", "other"
TASK = "使用24V供电，保持其余功能块不变"
PARTS = {LMR: ("U", "LMR38020FSDDAR", list(power_profiles.PIN_NAMES.values())),
         SMBJ: ("D", "SMBJ28CA-TR", ["1","2"]), TVS: ("D", "TVS-BI", ["1", "2"]), DIODE: ("D", "SERIES", ["K", "A"]),
         U: ("U", "FIXTURE-BUCK", ["SW", "GND", "VIN"]), FILTER: ("C", "FILTER", ["1", "2"]),
         L: ("L", "COIL", ["1", "2"]), LOAD: ("R", "LOAD", ["1", "2"])}


def supplier(args, **kwargs):
    base = Path(args[args.index("--output") + 1])
    code = args[args.index("--lcsc_id") + 1]
    prefix, mpn, names = PARTS[code]
    pins = "".join(f'(pin passive line (at -5.08 {i*2.54} 0) (length 2.54) (name "{n}") (number "{i}"))'
                   for i, n in enumerate(names, 1))
    if code == LMR:
        pins = pins.replace("pin passive", "pin unspecified")
    base.with_suffix(".kicad_sym").write_text(
        f'(kicad_symbol_lib (version 20251024) (symbol "Part" (property "Reference" "{prefix}") (property "MPN" "{mpn}") '
        f'(property "LCSC Part" "{code}") (property "Footprint" "lcsc_{code}:Fixture") '
        f'(symbol "Part_0_1" {pins})))', encoding="utf-8")
    folder = base.with_suffix(".pretty")
    folder.mkdir(exist_ok=True)
    pads = "".join(f'(pad "{i}" smd rect (at 0 {i*2.54}) (size 2 2))' for i in range(1, len(names) + 1))
    (folder / "Fixture.kicad_mod").write_text(
        f'(footprint "Fixture" (property "LCSC Part" "{code}") {pads})', encoding="utf-8")
    return subprocess.CompletedProcess(args, 0, b"ok")


def evidence(code, refs):
    return dict(lcsc_part=code, mpn=PARTS[code][1], refs=refs, ratings="fixture",
                pin_mapping="fixture", package_and_pads="fixture", datasheet_url="https://example.org/fixture.pdf")


def draw(parts, nets):
    return dict(placements=[dict(ref=r, part=c, value=r, x=35+i*40, y=60, rotation=0)
                            for i, (r, c) in enumerate(parts.items())],
                nets=[dict(name=name, shared=name in {RAIL, RETURN, VOUT},
                           pins=[pin.split(".") for pin in pins.split()]) for name, pins in nets.items()],
                no_connects=[])


def review(backend, prompt, cls, **kwargs):
    payload = json.loads(prompt[prompt.index('{"task":'):])
    passed = {"verdict": "pass", "evidence": "fixture"}
    return cls(input_path=passed, surge_and_ratings=passed, buck_and_support=passed,
               prior_findings=[dict(id=k, **passed) for k in payload["prior_findings"]])


class ReviewScopeTests(unittest.TestCase):
    def test_fuse_description_is_part_specific_and_never_overrides_the_original_task(self):
        drawing = SimpleNamespace(placements=[SimpleNamespace(ref="F1", part="C44669")])
        parts = {"C44669": SimpleNamespace(mpn="0452001.MRL")}
        notes = power_profiles.scope_notes(drawing, parts, TASK)
        self.assertIn("慢断一次性保险丝", notes[1])
        self.assertIn("设计假设", notes[0])
        with self.assertRaises(DesignError):
            power_profiles.scope_notes(drawing, parts, TASK + "，必须使用自恢复保险丝")
        parts["C44669"].mpn = "other"
        self.assertEqual(len(power_profiles.scope_notes(drawing, parts, TASK)), 1)


class RevisionTests(unittest.TestCase):
    def setUp(self):
        base = fixture.UsageTests()
        self.addCleanup(base.doCleanups)
        base.setUp()
        self.root, self.out = base.root, base.out
        state, plan = base.state, base.plan
        state["inputs"] = workflow.replace(state["inputs"], task=TASK)
        state["agent_backends"]["schematic_review"] = state["agent_backends"]["schematic_design"]
        project = state["schematic_project"]
        write_project(self.out / "demo.kicad_pro", state["inputs"].rules, project.roots)
        seed = self.root / "seed"
        (seed / "reports").mkdir(parents=True)
        cache = MaterialLibrary(seed, Library(base.libpath, None), include_3d=False)
        with patch("eda_agent.materials.subprocess.run", side_effect=supplier):
            for code in PARTS:
                cache.import_part(code)
        for code in (U, L, LOAD):
            base.materials.register(base.materials.import_part(code))
            state["schematic_design"]["materials"][code] = evidence(code, [PARTS[code][0] + "1"])
        plan.blocks[1].id = BUCK
        plan.blocks[1].shared.append(VOUT)
        plan.blocks.append(Block.model_validate({**plan.blocks[1].model_dump(), "id": OTHER,
                                                 "title": "other", "shared": [VOUT, RETURN]}))
        state["block_plan"] = plan.model_dump()
        # Original buck repeats the terminal and feeds its regulator via a local rail.
        old_buck = draw({"J1": fixture.JACK, "F1": fixture.FUSE, "U1": U, "L1": L},
                        {RAIL: "J1.1 F1.1", RETURN: "J1.2 U1.2", "VIN_PROT": "F1.2 U1.3",
                         "SW": "U1.1 L1.1", VOUT: "L1.2"})
        other = draw({"R1": LOAD}, {VOUT: "R1.1", RETURN: "R1.2"})
        for b, data in zip(plan.blocks[1:], (old_buck, other), strict=True):
            reply = BlockReply.model_validate(dict(drawing=data, summary="fixture", missing_materials=[]))
            directory = self.out / "reports/blocks" / b.id
            directory.mkdir()
            (directory / "drawing-01.json").write_text(reply.model_dump_json(), encoding="utf-8")
            snap, refs = commit_block(project, state["snapshot"], plan, b, reply.drawing, base.materials)
            state["snapshot"] = snap
            file, = refs
            state["block_records"][b.id] = dict(status="saved", codes=[p.part for p in reply.drawing.placements],
                drawing_attempt=1, drawing_response=1, sheets=[file], references=refs,
                drawing_digest=drawing_digest(reply.drawing), requested=["prior " + b.id],
                sheet_digests={file: sha256(snap.files[Path(file)].source.encode()).hexdigest()})
        state["block_queue"] = [SOURCE, BUCK, OTHER]
        state.update(base.resolve(redraw=[], defer_design=[{**fixture.CHANGE, "owners": [SOURCE, BUCK],
                                                          "reason": "核验输入与下游耐压"}]))
        state.update(workflow.draw_function_block(state))
        self.state = state
        self.assertEqual(state["status"], "needs_human_review", state.get("reason"))
        records = state["block_records"]
        finding, = records[SOURCE]["pending_design_findings"]
        new_input = draw({"J1": fixture.JACK, "F1": fixture.FUSE, "D2": TVS, "D1": DIODE},
                         {"VIN_J1": "J1.1 F1.1", RETURN: "J1.2 D2.2", "FUSED": "F1.2 D2.1 D1.2", RAIL: "D1.1"})
        new_buck = draw({"U1": U, "L1": L, "C1": FILTER}, {RAIL: "U1.3 C1.1", "SW": "U1.1 L1.1",
                                                             RETURN: "U1.2 C1.2", VOUT: "L1.2"})
        self.proposal = dict(finding_sha256=repair.pending_digest(finding), rail=RAIL, producer=["D1", "1"],
            converter_vin=["U1", "3"], limits=dict(vin_max_v=26.4, tvs_standoff_v=28, tvs_clamp_v=59,
            pulse_a=68, waveform_us="8/20", converter_max_v=80, converter_abs_v=85), owners={
                SOURCE: dict(drawing_digest=records[SOURCE]["drawing_digest"], drawing=new_input,
                             materials=[evidence(TVS, ["D2"]), evidence(DIODE, ["D1"])]),
                BUCK: dict(drawing_digest=records[BUCK]["drawing_digest"], drawing=new_buck,
                           materials=[evidence(FILTER, ["C1"])])})
        self.snapshot = {p: (self.out / p).read_bytes() for p in state["snapshot"].files}

    def run_revision(self, reviewer=review):
        repair.bind_revision(self.state, self.proposal, TASK)
        with patch.object(repair, "run_structured", side_effect=reviewer):
            return workflow.draw_function_block(self.state)

    def use_profile(self):
        owner = self.proposal["owners"][SOURCE]
        owner["drawing"]["placements"][2]["part"] = SMBJ
        owner["materials"][0] = evidence(SMBJ, ["D2"])
        parts = {"U1": LMR, "L1": L, "C1": FILTER, "C2": FILTER, "C3": FILTER,
                 "R1": LOAD, "R2": LOAD, "R3": LOAD}
        buck = draw(parts, {RAIL: "U1.3 C1.1 U1.2", "SW": "U1.8 L1.1 C2.2",
                           RETURN: "U1.1 U1.9 C1.2 R1.2 R2.2 C3.2", VOUT: "L1.2 C3.1 R3.1",
                           "FB": "U1.5 R3.2 R2.1", "RT": "U1.4 R1.1", "BOOT": "U1.7 C2.1"})
        buck["no_connects"] = [["U1", "6"]]
        for i, p in enumerate(buck["placements"]):
            p.update(x=35+(i%4)*55, y=60+(i//4)*55)
        self.proposal["owners"][BUCK].update(
            drawing=buck, materials=[evidence(LMR, ["U1"]), evidence(FILTER, ["C1", "C2", "C3"])])

    def test_verified_pin_profile_with_native_unspecified_erc_warnings(self):
        self.use_profile()
        result = self.run_revision()
        self.assertFalse(result.get("status"), result.get("reason"))
        audit = json.loads((self.out / result["artifacts"]["power_revision"]).read_text(encoding="utf-8"))
        self.assertGreater(len(audit["profiled_pin_warnings"]), 0)
        self.assertEqual(len(audit["profiled_pin_warnings"]), audit["erc"]["warnings"])

    def test_stage(self):
        result = self.run_revision()
        self.assertFalse(result.get("status"), result.get("reason"))
        self.assertEqual(result["block_queue"], [OTHER])
        self.assertEqual(result["block_action"], "materials")
        for key in (SOURCE, BUCK):
            record = result["block_records"][key]
            self.assertFalse(record.get("pending_design_findings"))
            self.assertEqual(record["design_revision"]["status"], "reviewed")
            file = Path(record["sheets"][0])
            self.assertNotEqual((self.out / file).read_bytes(), self.snapshot[file])
        self.assertEqual(result["block_records"][OTHER], self.state["block_records"][OTHER])
        for path, data in self.snapshot.items():
            if path.name.startswith(("demo", OTHER)):
                self.assertEqual((self.out / path).read_bytes(), data)

        saved = {**self.state, **result}
        self.assertEqual(repair.verify_seal(saved, "verify_schematic"), {})
        self.assertEqual(workflow.draw_function_block({**saved, "block_queue": [BUCK]})["status"], "needs_human_review")
        self.assertEqual(workflow.edit_schematic_with_ai(saved)["status"], "needs_human_review")
        (self.out / result["block_records"][SOURCE]["sheets"][0]).write_text("edited", encoding="utf-8")
        self.assertEqual(workflow.verify_schematic(saved)["status"], "needs_human_review")

    def test_wrong_profile_or_pulse_rejected_before_review(self):
        self.use_profile()
        self.proposal["limits"]["pulse_a"] = 13.8
        result = self.run_revision(AssertionError("must not invoke engineering review"))
        self.assertIn("钳位组合", result["reason"])
        self.state.update(result)
        self.proposal["limits"]["pulse_a"] = 68
        drawing = self.proposal["owners"][BUCK]["drawing"]
        drawing["nets"][2]["pins"].remove(["U1", "9"])
        drawing["no_connects"].append(["U1", "9"])
        result = self.run_revision(AssertionError("must not invoke engineering review"))
        self.assertIn("GND/EP", result["reason"])
        self.assertEqual(self.snapshot, {p: (self.out / p).read_bytes() for p in self.snapshot})

    def test_original_issue_digests_topology_and_rating_locks(self):
        def rejected(edit):
            claim = deepcopy(self.proposal)
            edit(claim)
            with self.assertRaises(DesignError):
                repair.bind_revision(self.state, claim, TASK)
        for change in [lambda c: c.update(finding_sha256="0"*64), lambda c: c.update(approved=True),
                       lambda c: c.update(converter_vin=["U1", "1"]),
                       lambda c: c["owners"][BUCK].update(drawing_digest="0"*64),
                       lambda c: c["owners"][SOURCE]["drawing"]["nets"][0].update(name="UNAUTHORIZED"),
                       lambda c: c["owners"][BUCK]["drawing"]["nets"][3].update(shared=False),
                       lambda c: c["owners"][BUCK]["drawing"]["placements"][2].update(ref="J2"),
                       lambda c: c["owners"][BUCK]["drawing"]["nets"][0].update(pins=[["U1", "3"]]),
                       lambda c: c["owners"][BUCK]["materials"][0].update(refs=["C2"]),
                       lambda c: c["owners"].update({OTHER: c["owners"][SOURCE]}),
                       lambda c: c["limits"].update(converter_max_v=28, converter_abs_v=30),
                       lambda c: c["limits"].update(vin_max_v=31),
                       lambda c: c["limits"].update(waveform_us="n/a"),
                       lambda c: c["limits"].update(tvs_clamp_v=float("inf"))]:
            rejected(change)
        for changed in ({"status": "failed"}, {"failed_stage": "resolve_block_materials"}, {"block_queue": [BUCK]}):
            with self.assertRaises(DesignError):
                repair.bind_revision({**self.state, **changed}, self.proposal, TASK)
        with self.assertRaises(DesignError):
            repair.bind_revision(self.state, self.proposal, "12V")
        self.assertNotIn("pending_design_revision", self.state["block_records"][SOURCE])

    def test_unauthorized_material_and_stale_physical_sheet_cannot_reach_reviewer(self):
        before = deepcopy(self.proposal)
        for reason, task, change in [
             ("指定", TASK + "，固定使用 " + fixture.OLD, lambda c: None),
             ("订货型号", TASK, lambda c: c["owners"][BUCK]["materials"][0].update(mpn="incorrect")),
             ("已核验", TASK, lambda c: c["owners"][BUCK]["materials"].append(evidence(U, ["U1"]))),
             ("已更改", TASK, lambda c: (self.out / self.state["block_records"][BUCK]["sheets"][0]).write_text("stale"))]:
            self.proposal = deepcopy(before)
            self.state["inputs"] = workflow.replace(self.state["inputs"], task=task)
            change(self.proposal)
            with self.subTest(reason=reason):
                result = self.run_revision(AssertionError("unexpected review"))
                self.assertEqual(result["status"], "needs_human_review")
                self.assertIn(reason, result["reason"])
                self.state.update(result)
        self.assertNotIn(TVS, self.state["materials"].parts)

    def test_reviewer_cannot_waive_pending_power_decision(self):
        def unresolved(*args, **kwargs):
            answer = review(*args, **kwargs)
            answer.surge_and_ratings.verdict = "unresolved"
            answer.surge_and_ratings.evidence = "component rating unknown"
            return answer

        def incomplete(*args, **kwargs):
            answer = review(*args, **kwargs)
            answer.prior_findings.pop()
            return answer
        for reviewer, reason in [(unresolved, "rating unknown"), (incomplete, "原发现")]:
            with self.subTest(reason=reason):
                result = self.run_revision(reviewer)
                self.assertEqual(result["status"], "needs_human_review")
                self.assertIn(reason, result["reason"])
                self.state.update(result)
                self.assertEqual(workflow.draw_function_block(self.state)["status"], "needs_human_review")
                self.assertTrue(result["block_records"][SOURCE]["pending_design_findings"])
                self.assertEqual(result["block_records"][BUCK]["requested"], ["prior " + BUCK])
                self.assertEqual(self.snapshot, {p: (self.out/p).read_bytes() for p in self.snapshot})
                self.assertFalse(list(self.out.glob("reports/blocks/*/drawing-02.json")))

    def test_failed_second_publish_rolls_back_first_sheet(self):
        original = Path.replace
        target = self.out / self.state["block_records"][BUCK]["sheets"][0]

        def replace(path, dst):
            if dst == target:
                raise OSError("fixture: locked file")
            return original(path, dst)
        with patch.object(Path, "replace", replace):
            result = self.run_revision()
        self.assertEqual(result["status"], "needs_human_review")
        self.assertIn("locked file", result["reason"])
        self.assertEqual(self.snapshot, {p: (self.out/p).read_bytes() for p in self.snapshot})
        self.assertFalse(list(self.out.glob("reports/blocks/*/drawing-02.json")))

    def test_erc_only_exact_original_issues_on_unrelated_pages_can_remain(self):
        snap = self.state["snapshot"]
        paths = [{"uuid_path": p.instance_path, "violations": []} for p in snap.pages]
        old, new = self.root / "before.json", self.root / "after.json"
        issue = {"type": "power_pin_not_driven", "severity": "error",
                 "items": [{"description": "U17.9", "uuid": "external"}]}
        paths[-1]["violations"].append(issue)
        old.write_text(json.dumps({"sheets": paths}))
        new.write_bytes(old.read_bytes())
        owned = {snap.pages[i].file.as_posix() for i in (1, 2)}
        self.assertEqual(repair._check_erc(old, new, snap, snap, owned), 1)
        for edit in (lambda p: p[-1]["violations"].append(issue),
                     lambda p: p[-1]["violations"][0]["items"][0].update(uuid="other"),
                     lambda p: p[2]["violations"].append(issue)):
            after = deepcopy(paths)
            edit(after)
            new.write_text(json.dumps({"sheets": after}))
            with self.assertRaisesRegex(DesignError, "ERC"):
                repair._check_erc(old, new, snap, snap, owned)

    def test_web_retry_after_restart_scoped_to_current_hold_and_original_queue(self):
        path = self.root / "history.sqlite3"
        m = JobManager(history_path=path)
        parent = Job(parse_run_request({"project": "demo", "output": str(self.out), "task": TASK, "autonomy": 3,
                                         "schematic_only": True}), store=m.store)
        parent.enter_stage(STAGE, self.state)
        parent.enter_stage("summarize", self.state)
        parent.status, parent.failed_stage, parent.finished = "needs_human_review", STAGE, time.time()
        parent.persist()
        m.close()
        manager = JobManager(history_path=path)
        self.addCleanup(manager.close)
        seen = []

        def resolve_block_materials(state):
            self.assertEqual(state["block_queue"], [OTHER])
            self.assertEqual(state["block_records"][OTHER], self.state["block_records"][OTHER])
            self.assertEqual(state["block_plan"], self.state["block_plan"])
            self.assertEqual(state["inputs"].task, TASK)
            self.assertIn(FILTER, state["schematic_design"]["materials"])
            self.assertEqual(material_usage.owner_evidence(state, [SOURCE, BUCK]),
                             state["block_records"][SOURCE]["design_revision"]["owner_evidence"])
            seen.append(state)
            return {"status": "needs_human_review", "failed_stage": "resolve_block_materials",
                    "reason": "next stage received original work"}

        with (create_server("127.0.0.1", 0, manager, "test") as server,
              patch("eda_agent.workflow_checkpoints.configured_agents", return_value={
                  "agent_backends": self.state["agent_backends"], "max_schematic_rounds": 5}),
              patch.object(workflow, "resolve_block_materials", resolve_block_materials),
              patch.object(workflow, "draw_block", side_effect=AssertionError("unexpected redraw")),
              patch.object(repair, "run_structured", side_effect=review)):
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()

            def post(token="test", **updates):
                body = {"stage": STAGE, "design_revision": self.proposal, **updates}
                req = urllib.request.Request(f"http://127.0.0.1:{server.server_port}/api/runs/{parent.id}/retry",
                    data=json.dumps(body).encode(), headers={"X-EDA-Token": token, "Content-Type": "application/json"})
                with urllib.request.urlopen(req, timeout=5) as response:
                    return manager.get(json.load(response)["id"])
            try:
                for args in [{"token": "wrong"}, {"material_usage": {}}, {"stage": "summarize"},
                             {"design_revision": {**self.proposal, "finding_sha256": "0"*64}}]:
                    with self.assertRaises(urllib.error.HTTPError) as err:
                        post(**args)
                    err.exception.close()
                child = post()
                self.assertTrue(child.completed.wait(30))
            finally:
                server.shutdown()
                thread.join(timeout=3)
        self.assertEqual(child.reason, "next stage received original work")
        self.assertEqual(len(seen), 1)
        restored = manager.store.restore(parent.id, "summarize", self.root / "original")
        self.assertEqual(restored["block_records"], self.state["block_records"])
        self.assertEqual(self.snapshot, {p: (self.out/p).read_bytes() for p in self.snapshot})
        for p, data in self.snapshot.items():
            self.assertEqual(data == (child.output / p).read_bytes(), p.name.startswith(("demo", OTHER)))
