"""Offline reproduction of a blocked buck converter, including the Web retry boundary."""
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

from pydantic import ValidationError

from eda_agent import public_parts, sourcing, workflow
from eda_agent.agent_backends import QoderCLI
from eda_agent.materials import MaterialLibrary
from eda_agent.schematic_ai import PartCandidate, PartEvidence
from eda_agent.schematic_blocks import BlockPlan, BlockReply, MaterialReply
from eda_agent.schematic_project import stage_schematic_project
from eda_agent.spec import AgentTimeout, DesignError
from eda_agent.web import Job, JobManager, create_server, parse_run_request
from test_native_library import supplier_export


MPN = "RC0603FR-0752K3L"
CODE = "C185323"
MISSING = ("反馈上分压电阻 52.3kOhm ±1% 0603 (YAGEO RC0603FR-0752K3L, RC_L 系列)；"
           "与 R3=C98220 10k 构成分压；目录返回 JS challenge，无法取得 LCSC 产品码；"
           "SS/TR 电容已由 C100042 (CC0603KRX7R9BB103) 覆盖，无需新增部件")


def candidate(code=CODE, mpn=MPN, url=None):
    return PartCandidate(refs=["R2"], lcsc_part=code, mpn=mpn,
                         datasheet_url=url or sourcing.CATALOG[CODE]["datasheet"],
                         ratings="52.3 kΩ ±1% 0.1 W", pin_mapping="1, 2", package_and_pads="0603")


def reply(*items, missing=(), reuse=(), resolutions=()):
    return MaterialReply(reuse=list(reuse), materials=list(items), missing=list(missing), resolutions=list(resolutions))


class SourcingTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.public = self.root / "shared"
        self.enterContext(patch.dict(os.environ, {"EDA_KICAD_PARTS_DIR": str(self.public), "EDA_LCSC_CACHE": ""}))
        self.output = self.root / "project"
        project = stage_schematic_project("demo", self.output, None)
        (self.output / "reports").mkdir()
        library = workflow.Library(self.root, None)
        self.materials = MaterialLibrary(self.output, library, include_3d=False)
        plan = BlockPlan.model_validate({"interface": "5V", "decisions": [], "blocks": [
            dict(id="buck_5v", title="Buck", scope="5V regulator", shared=[], copies=1,
                 first_channel=1, channels_per_copy=1)]})
        self.state = dict(inputs=workflow.RunInputs("demo", self.output, task="24V input", autonomy=3, schematic_only=True),
                          block_plan=plan.model_dump(), block_queue=["buck_5v"], block_records={"buck_5v": {}},
                          materials=self.materials, library=library, schematic_project=project, snapshot=project.snapshot(),
                          schematic_design={"materials": {}}, artifacts={}, max_schematic_rounds=5,
                          agent_backends={"schematic_design": QoderCLI(("fake",), None)}, project_initialized=True)

    def source(self, response):
        with patch.object(workflow, "source_block", side_effect=[response]):
            self.state.update(workflow.resolve_block_materials(self.state))
        return self.state["block_records"]["buck_5v"]

    def test_web_resume_old_fifth_failure_supplies_exact_hint_and_imports_before_drawing(self):
        self._retry()

    def test_http_substitution_retries_one_gap_without_mutating_parent(self):
        self._retry(dict(block="buck_5v", from_mpn="FIXTURE-RES-523", mpn=MPN, lcsc_part=CODE,
                         datasheet_url=sourcing.CATALOG[CODE]["datasheet"], basis="R2：52.3 kΩ ±1% 0603 0.1 W，分压不变"))

    def _retry(self, sub=None):
        history = self.root / "history.sqlite3"
        manager = JobManager(history_path=history)
        stage = "resolve_block_materials"
        old = Job(parse_run_request({"project": "demo", "output": str(self.output), "task": "24V input",
                                     "autonomy": 3, "schematic_only": True}), store=manager.store)
        try:
            old.enter_stage(stage, self.state)
            record = self.state["block_records"]["buck_5v"]
            reason = f"R2 · 缺件 {sub['from_mpn']}" if sub else MISSING
            record.update(materials_attempt=5, materials_findings=[reason])
            if sub:
                record["pending_materials"] = [dict(mpn=sub["from_mpn"], kind="resistor", requirement=reason,
                                                    already_accepted=[])]
            old.enter_stage("summarize", {**self.state, "status": "failed", "failed_stage": stage, "reason": reason})
            old.status, old.failed_stage, old.finished = "failed", stage, time.time()
            old.persist()
        finally:
            manager.close()

        calls = []
        def fake_agent(backend, prompt, response_type, **kw):
            context = json.loads(prompt.rsplit("\n", 1)[1])
            calls.append(kw["response_file"].name)
            if response_type is MaterialReply:
                self.assertEqual(context["pending_materials"][0]["exact_candidates"], [CODE])
                self.assertEqual(context["known_catalog_parts"][CODE]["mpn"], MPN)
                self.assertNotIn(CODE, context["verified_parts"])
                if sub:
                    self.assertEqual(context["pending_materials"][0]["substitution"]["original_requirement"], reason)
                    self.assertEqual(context["known_catalog_parts"][CODE]["origin"], "explicit retry proposal")
                    return reply(candidate())
                return reply(candidate(code=""))
            self.assertIs(response_type, BlockReply)
            self.assertEqual(context["part_evidence"][CODE]["mpn"], MPN)
            if sub:
                self.assertEqual(context["material_substitutions"][0]["from_mpn"], sub["from_mpn"])
            return BlockReply.model_validate({"drawing": {
                "placements": [dict(ref="R2", part=CODE, value="52.3k", x=80, y=70, rotation=0)],
                "nets": [], "no_connects": [["R2", "1"], ["R2", "2"]]}, "missing_materials": [], "summary": "fixture"})

        def review_schematic(state):
            self.assertEqual(state["block_records"]["buck_5v"]["pending_materials"], [])
            return {"status": "passed"}

        manager = JobManager(history_path=history)
        try:
            with (patch("eda_agent.workflow_checkpoints.find_tools", return_value=(Path(sys.executable), self.root)),
                  patch("eda_agent.workflow_checkpoints.configured_agents", return_value={
                      "agent_backends": self.state["agent_backends"], "max_schematic_rounds": 5}),
                  patch("eda_agent.schematic_blocks.run_structured", side_effect=fake_agent),
                  patch("eda_agent.materials.subprocess.run", side_effect=supplier_export(mpn=MPN)) as supplier,
                  patch.object(workflow, "review_schematic", review_schematic)):
                if sub:
                    with create_server("127.0.0.1", 0, manager, "test") as server:
                        thread = threading.Thread(target=server.serve_forever, daemon=True)
                        thread.start()

                        def post(proposal):
                            body = json.dumps({"stage": stage, "material_substitution": proposal}).encode()
                            request = urllib.request.Request(
                                f"http://127.0.0.1:{server.server_port}/api/runs/{old.id}/retry",
                                data=body, headers={"X-EDA-Token": "test", "Content-Type": "application/json"})
                            with urllib.request.urlopen(request, timeout=5) as response:
                                self.assertEqual(response.status, 201)
                                return manager.get(json.load(response)["id"])

                        try:
                            with self.assertRaises(urllib.error.HTTPError) as bad:
                                post({**sub, "block": "wrong_block"})
                            self.assertEqual(bad.exception.code, 400)
                            self.assertEqual([job.id for job in manager.list()], [old.id])
                            child = post(sub)
                        finally:
                            server.shutdown()
                            thread.join(timeout=2)
                else:
                    child = manager.control(old.id, "resume")
                self.assertTrue(child.completed.wait(12))
            self.assertEqual(child.status, "passed", child.reason)
            self.assertEqual(calls, ["materials-06.json", "drawing-01.json"])
            supplier.assert_called_once()
            self.assertIn(CODE, (child.output / "demo.kicad_sch").read_text())
            self.assertNotIn(CODE, (old.output / "demo.kicad_sch").read_text())
            if sub:
                self.assertEqual(child.request.task, old.request.task)
                report = json.loads((child.output / "reports/schematic-blocks.json").read_text(encoding="utf-8"))
                self.assertEqual(report["blocks"]["buck_5v"]["material_substitutions"],
                                 [{**sub, "original_requirement": reason}])
                parent = manager.store.restore(old.id, "summarize", self.root / "check-parent")
                self.assertEqual(parent["block_records"]["buck_5v"], record)
        finally:
            manager.close()

    def test_substitution_rejects_pinned_or_crossed_identities_and_preserves_accepted_materials(self):
        old, new, code = "TAJB226K006RNJ", "TAJB226K010RNJ", "C7198"
        url = "https://datasheets.kyocera-avx.com/TAJ.pdf"
        sub = dict(block="ldo_3v3", from_mpn=old, mpn=new, lcsc_part=code, datasheet_url=url,
                   basis="C9：22 µF ±10% 钽电容 B 型，6.3 V 改为 10 V，正极接 3V3，核查 ESR 与漏电流。")
        accepted = ["C45783", "C14663"]
        gap = dict(mpn=old, requirement=f"C9 · {old} 缺少立创料号", kind="other", already_accepted=accepted)
        record = dict(materials_attempt=5, pending_materials=[gap], codes=accepted)
        saved = dict(status="failed", failed_stage="resolve_block_materials", block_queue=["ldo_3v3"],
                     block_records={"ldo_3v3": record}, human_approvals=[])
        task = "使用 STM32 设计双 CAN 采集板"
        for patch, text in [({"mpn": old}, task), ({"from_mpn": old + "X"}, task), ({"basis": " "}, task),
                            ({"lcsc_part": accepted[0]}, task), ({"datasheet_url": "https://lcsc.com/C7198"}, task),
                            ({}, "指定：" + old.lower()), ({}, "指定 C1234")]:
            with self.subTest(patch=patch, text=text), self.assertRaises(DesignError):
                sourcing.bind_substitution(saved, {**sub, **patch}, text)
        sourcing.bind_substitution(saved, sub, task)
        self.assertEqual(saved["human_approvals"], [])
        self.assertEqual(record["codes"], ["C45783", "C14663"])
        self.assertEqual(gap["mpn"], new)
        context = dict(block={"scope": "LDO"}, task=task, findings=record["materials_findings"], requested=[],
                       verified_parts={})
        catalog = {}
        context.update(sourcing.recovery_context(record, context, catalog))
        self.assertEqual(catalog, {})
        self.assertEqual(context["catalog_candidates"][code]["mpn"], new)
        self.assertEqual(context["pending_materials"][0]["exact_candidates"], [code])
        for item in [candidate(code, old, url), candidate("C1234", new, url), candidate(code, new, url + "?other")]:
            with self.assertRaises(DesignError):
                sourcing.check_substitution_claim(record, item)
        self.assertTrue(sourcing.reconcile_gaps(record, context, reply(reuse=accepted), catalog, self.materials, [], set()))
        self.assertEqual(record["pending_materials"], [gap])

    def test_recheck_imported_candidate_only_at_its_exact_pending_slot(self):
        old, new, code = "OLD-60R4", "NEW-60R4", "C23090"
        url = "https://example.org/resistor.pdf"
        refs = ["R1", "R2", "R3", "R4"]
        sub = dict(block="comm_io", from_mpn=old, mpn=new, lcsc_part=code,
                   datasheet_url=url, basis="60.4 ohm 1% 0603, same split terminations", refs=refs)
        from copy import deepcopy
        gap = dict(mpn=old, requirement=f"R1, R2, R3, R4 · {old} 缺少立创料号",
                   kind="resistor", candidate_refs=refs, candidate_code="", already_accepted=["C111"])
        record = dict(codes=["C111", code], pending_materials=[gap],
                      material_resolution_rejections=[dict(original=old, candidate=code, refs=refs)])
        part = candidate(code, new, url).model_copy(update={"refs": refs})
        prior = dict(status="failed", failed_stage="resolve_block_materials", block_queue=["comm_io"],
                     block_records={"comm_io": record},
                     schematic_design={"materials": {code:part.model_dump()}})
        for mismatch in ("subset", "wrong_document", "older_companion", "no_prior_claim", "wrong_stored_slot", "locked"):
            with self.subTest(mismatch=mismatch), self.assertRaises(DesignError):
                state, spec = deepcopy(prior), deepcopy(sub)
                local = state["block_records"]["comm_io"]
                if mismatch == "subset": spec["refs"].pop()
                if mismatch == "wrong_document": spec["datasheet_url"] += "?other"
                if mismatch == "older_companion": local["pending_materials"][0]["already_accepted"].append(code)
                if mismatch == "no_prior_claim": local.pop("material_resolution_rejections")
                if mismatch == "wrong_stored_slot": state["schematic_design"]["materials"][code]["refs"] = ["R9"]
                sourcing.bind_substitution(state, spec, old if mismatch == "locked" else "双 CAN")
        sourcing.bind_substitution(prior, sub, "双 CAN")
        sourcing.check_substitution_claim(record, part)
        with self.assertRaisesRegex(DesignError,"完整位号"):
            sourcing.check_substitution_claim(record, part.model_copy(update={"refs": ["R1"]}))
        self.assertEqual(record["pending_materials"][0]["substitution"]["refs"], refs)

    def test_timeout_echo_and_other_new_part_cannot_discharge_required_resistor(self):
        with patch("eda_agent.materials.subprocess.run", side_effect=supplier_export(mpn="CC0603KRX7R9BB103")):
            self.source(reply(candidate("C100042", "CC0603KRX7R9BB103", "https://example.org/c.pdf")))
        record = self.state["block_records"]["buck_5v"]
        record.pop("pending_materials")
        record["materials_findings"] = [MISSING]
        self.source(AgentTimeout("timeout"))
        self.source(reply(reuse=["C100042"]))
        with patch("eda_agent.materials.subprocess.run", side_effect=supplier_export(mpn="OTHER-1234")):
            self.source(reply(candidate("C234567", "OTHER-1234", "https://example.org/other.pdf")))
        record = self.source(reply(reuse=["C100042"]))
        self.assertEqual(self.state["status"], "failed")
        self.assertIn(MPN, self.state["reason"])
        self.assertEqual(record["codes"], ["C100042", "C234567"])
        self.assertEqual([gap["mpn"] for gap in record["pending_materials"]], [MPN])

    def test_failed_claim_of_already_accepted_capacitor_is_not_ignored(self):
        with patch("eda_agent.materials.subprocess.run", side_effect=supplier_export(mpn="CC0603KRX7R9BB103")):
            self.source(reply(candidate("C100042", "CC0603KRX7R9BB103", "https://example.org/c.pdf")))
        self.source(reply(candidate("C100042")))
        self.source(reply(reuse=["C100042"]))
        self.assertEqual(self.state["block_action"], "materials")

    def test_unrelated_error_prose_does_not_add_a_phantom_component(self):
        self.source(reply(missing=[MISSING]))
        self.source(reply(missing=["目录查询仍无结果"]))
        with patch("eda_agent.materials.subprocess.run", side_effect=supplier_export(mpn=MPN)):
            record = self.source(reply(candidate()))
        self.assertEqual(record["pending_materials"], [])
        self.assertEqual(self.state["block_action"], "drawing")

    def test_index_is_exact_checked_and_reused_without_supplier(self):
        model = "TEST-9912/TR+"
        with patch("eda_agent.materials.subprocess.run", side_effect=supplier_export(mpn=model)):
            self.materials.import_part("C9981")
        self.assertEqual(public_parts.catalog(self.public), {"C9981": model})
        for text in [MPN + "-S", MPN + "X", MPN + "/TR", "X" + MPN, MPN + "+", MPN.replace("-", "")]:
            self.assertFalse(sourcing.mentions(text, MPN))
        self.assertTrue(sourcing.mentions("需要" + model.lower() + "，0603", model))
        other = self.root / "project2"
        (other / "reports").mkdir(parents=True)
        self.state["materials"] = MaterialLibrary(other, workflow.Library(self.root, None), include_3d=False)
        with patch("eda_agent.materials.subprocess.run", side_effect=AssertionError("must be local")):
            record = self.source(reply(candidate("", model.lower(), "https://example.org/document.pdf")))
        self.assertEqual(record["codes"], ["C9981"])
        symbol, = self.public.glob("C9981/*/lcsc_C9981.kicad_sym")
        symbol.write_bytes(symbol.read_bytes() + b" ")
        self.assertEqual(public_parts.catalog(self.public), {})

    def test_no_inferred_code_for_ambiguous_or_nearby_models(self):
        with self.assertRaises(DesignError):
            sourcing.with_catalog_number(candidate("", MPN + "-R"), sourcing.CATALOG)
        with self.assertRaises(DesignError):
            sourcing.with_catalog_number(candidate(""), {**sourcing.CATALOG, "C11": {"mpn": MPN}})
        with patch.object(self.materials, "import_part", side_effect=AssertionError("unverified")):
            self.source(reply(candidate("", "UNLISTED-1234")))
        self.assertEqual(self.state["block_action"], "materials")

    def test_wrong_distributor_code_or_product_page_not_manufacturer_evidence(self):
        url = sourcing.CATALOG[CODE]["datasheet"]
        for link in [url.replace(CODE, "C100042"), url + "&productCode=C100042",
                     "https://jlcpcb.com/partdetail/C100042", sourcing.CATALOG[CODE]["catalog"]]:
            with self.subTest(link=link), self.assertRaises(ValidationError):
                PartEvidence.model_validate(candidate(url=link).model_dump())
        with patch.object(self.materials, "import_part", side_effect=AssertionError("unverified")):
            self.source(reply(candidate(url=url.replace(CODE, "C100042"))))
        self.assertEqual(self.state["block_action"], "materials")

    def test_unselected_model_requires_assignment_even_after_partial_progress(self):
        gap = {"mpn": "", "kind": "resistor", "requirement": "feedback resistor"}
        self.source(reply(missing=[gap]))
        with patch("eda_agent.materials.subprocess.run", side_effect=supplier_export(mpn=MPN)):
            self.source(reply(candidate()))
        self.assertEqual(self.state["block_action"], "materials")
        claim = dict(gap=1, lcsc_part=CODE, basis="fixture: correct type, value, package and tolerance")
        record = self.source(reply(reuse=[CODE], resolutions=[claim]))
        self.assertEqual(self.state["block_action"], "drawing")
        self.assertEqual(record["material_resolutions"][0]["lcsc_part"], CODE)

    def test_corrected_typo_from_actual_import_can_be_resubmitted(self):
        with patch("eda_agent.materials.subprocess.run", side_effect=supplier_export(mpn=MPN)):
            self.source(reply(candidate(mpn=MPN + "X")))
            self.assertEqual(self.state["block_action"], "materials")
            self.source(reply(candidate()))
        self.assertEqual(self.state["block_action"], "drawing")

    def test_conflicting_sku_keeps_known_exact_order_code_and_same_designator(self):
        model, short, retired, proven = "EXACT-L-TR", "EXACT-L", "C71001", "C71002"
        url = "https://example.org/manufacturer.pdf"
        catalog = {retired: {"mpn": short}, proven: {"mpn": model}}
        wrong = candidate(retired, model, url)
        with patch.object(sourcing, "catalog", return_value=catalog):
            with patch("eda_agent.materials.subprocess.run", side_effect=supplier_export(mpn=short)):
                record = self.source(reply(wrong))
            self.assertEqual(self.state["block_action"], "materials")
            self.assertEqual(record["pending_materials"][0]["mpn"], model)
            self.assertEqual(record["material_identity_conflicts"][0]["unverified_cad_name"], short)
            with patch.object(self.materials, "import_part", side_effect=AssertionError("already rejected pair")):
                record = self.source(reply(wrong))
            self.assertIn(proven, record["materials_findings"][0])
            with patch("eda_agent.materials.subprocess.run", side_effect=supplier_export(mpn=model)):
                record = self.source(reply(candidate(proven, model, url)))
        self.assertEqual(self.state["block_action"], "drawing")
        self.assertEqual(record["codes"], [proven])
        self.assertEqual(record["pending_materials"], [])
        self.assertIsNone(sourcing.identity_echo(record, wrong, f"must use {retired}"))

    def test_correction_of_previous_evidence_is_not_treated_as_an_echo(self):
        with patch("eda_agent.materials.subprocess.run", side_effect=supplier_export(mpn=MPN)):
            record = self.source(reply(candidate(url="https://example.org/old.pdf")))
        record["requested"] = [CODE + " wrong datasheet"]
        self.source(reply(candidate(url="https://jlcpcb.com/partdetail/C100042")))
        self.assertEqual(self.state["block_action"], "materials")
        self.source(reply(candidate()))
        self.assertEqual(self.state["block_action"], "drawing")

    def test_pinned_unknown_mpn_is_not_an_alternate_even_in_autonomy_three(self):
        self.state["inputs"] = workflow.RunInputs("demo", self.output, task="必须使用 R-UNLISTED", autonomy=3)
        gap = {"mpn": "R-UNLISTED", "kind": "resistor", "requirement": "feedback"}
        self.source(reply(missing=[gap]))
        with patch("eda_agent.materials.subprocess.run", side_effect=supplier_export(mpn=MPN)):
            self.source(reply(candidate(), resolutions=[dict(gap=1, lcsc_part=CODE, basis="same")]))
        self.assertEqual(self.state["block_action"], "materials")
