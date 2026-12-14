import json
import tempfile
import unittest
from collections import Counter
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from pydantic import ValidationError

from eda_agent import sexp, workflow
from eda_agent.ads8588s import ADC_CODE, DIN, repair_serial_plan
from eda_agent.agent_backends import QoderCLI
from eda_agent.board import verify_source_connectivity
from eda_agent.materials import ImportedPart, MaterialLibrary
from eda_agent.schematic import blank_schematic
from eda_agent.schematic_ai import EditResponse, PartCandidate, PartEvidence, SheetTextEdit, draft_schematic, resolve_lcsc_datasheet
from eda_agent.schematic_blocks import BlockPlan, BlockReply, InterfaceRepair, InterfaceRepairReply, MaterialReply, commit_block, concrete_net, plan_blocks
from eda_agent.schematic_drawing import CompactDrawing, render_drawing
from eda_agent.schematic_preview import PreviewFinding, PreviewPage, PreviewResult
from eda_agent.schematic_project import stage_schematic_project
from eda_agent.schematic_review import PageReview, review_project
from eda_agent.spec import AgentTimeout, AgentUnavailable, DesignError


class SchematicFirstTests(unittest.TestCase):
    def test_review_retries_incomplete_checklist_on_the_same_sheet(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder)
            project = stage_schematic_project("demo", output, None)
            materials = MaterialLibrary(output, workflow.Library(output, None))
            calls = []

            def review(_backend, prompt, _response_type, **_options):
                context = json.loads(prompt.rsplit("\n", 1)[1])
                calls.append(context)
                if len(calls) == 1:
                    return PageReview(checks=[])
                return PageReview.model_validate({"checks": [
                    dict(check_id=item["id"], verdict="not_applicable", finding="empty sheet")
                    for item in context["checklist"]
                ]})

            with patch("eda_agent.schematic_review.run_structured", side_effect=review):
                report = review_project(project, project.snapshot(), "demo", design={}, source_sheets={},
                                        materials=materials, backend=QoderCLI(("qoder",), None), max_rounds=2)
            self.assertNotIn("error", report)
            self.assertEqual(calls[0]["page"], calls[1]["page"])
            self.assertIn("逐项且唯一", calls[1]["validation_findings"][0])

    def test_native_review_export_reports_output_and_no_connect_separately(self):
        from xml.etree import ElementTree as ET
        from eda_agent.schematic_review import native_page_endpoints
        xml=ET.fromstring('<export><components><comp ref="U4"><fields><field name="MPN">FIX-A</field>'
            '</fields></comp></components><nets><net name="VDD_3V3">'
            '<node ref="U4" pin="5" pinfunction="VOUT" pintype="power_out"/></net><net name="unused">'
            '<node ref="U4" pin="4" pinfunction="NC" pintype="passive+no_connect"/></net></nets></export>')
        hits=native_page_endpoints(xml,{"U4":"power.kicad_sch"})["power.kicad_sch"][0]
        self.assertEqual(hits["pins"]["5"],[{"net":"VDD_3V3","pinfunction":"VOUT","no_connect":False}])
        self.assertTrue(hits["pins"]["4"][0]["no_connect"])
        self.assertEqual(native_page_endpoints(xml,{}),{})

    def test_review_retries_same_page_on_exact_pin_fact_conflict_only(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder)
            project = stage_schematic_project("demo", output, None)
            materials = MaterialLibrary(output, workflow.Library(output, None))
            fact = {"ref":"D3","lcsc_part":"C19","mpn":"FIXTURE-X",
                    "expected_visible_note":"PAD A=2 K=1","manufacturer_pin_roles":{"A":"2","K":"1"},
                    "native_pad_nets":{"A":["LED_A"],"K":["GND"]},
                    "manufacturer_source":{"pdf":"https://example.org/fixture.pdf","page":2}}
            for persistent in (False, True):
                calls = []
                def review(_backend, prompt, _response_type, **_options):
                    context = json.loads(prompt.rsplit("\n", 1)[1])
                    calls.append(context)
                    checks={i["id"]: dict(check_id=i["id"], verdict="pass", finding="observed")
                            for i in context["checklist"]}
                    checks["power_ground"].update(verdict="unresolved",
                                                   finding="U4 ground wire is genuinely missing.")
                    if len(calls) == 1 or persistent:
                        for key in ("component_values","symbols_footprints"):
                            checks[key].update(verdict="unresolved",finding=
                                          "D3 (C19): the manufacturer claims pad 1 = anode, pad 2 = cathode.")
                    else:
                        checks["symbols_footprints"].update(finding="D3: manufacturer p.2 pad 2 = anode, pad 1 = cathode.")
                    return PageReview.model_validate({"checks":list(checks.values())})

                with patch("eda_agent.schematic_review.run_structured",side_effect=review):
                    report=review_project(project,project.snapshot(),"demo",design={"verified_led_review":
                        {project.primary.as_posix():[fact]}}, source_sheets={},materials=materials,
                        backend=QoderCLI(("qoder",),None),max_rounds=5)
                self.assertEqual(len(calls),2)
                self.assertEqual(calls[0]["page"],calls[1]["page"])
                self.assertEqual(calls[0]["verified_component_pin_facts"],[fact])
                self.assertEqual(set(report["review_evidence_conflicts"][0]["conflicts"][0]["checks"]),
                                 {"component_values","symbols_footprints"})
                self.assertTrue(any(res["check_id"]=="power_ground" and res["verdict"]=="unresolved"
                                    for res in report["results"]))
                if persistent:
                    self.assertEqual(report["error_type"],"ReviewWitnessConflict")
                else:
                    self.assertNotIn("error",report)

    def test_invalid_board_suggestion_preserves_all_checks_and_later_pages(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder)
            material_library = MaterialLibrary(output, workflow.Library(output, None))
            paths = [Path(f"sheet-{i}.kicad_sch") for i in range(1, 4)]
            pages = [SimpleNamespace(number=i, name=p.stem, file=p, instance_path=str(i),
                      context=lambda i=i, p=p: {"number": i, "file": p.as_posix()})
                     for i, p in enumerate(paths, 1)]
            snapshot = SimpleNamespace(pages=pages, files=dict.fromkeys(paths,
                SimpleNamespace(source="fixture", hierarchical_labels=[], global_labels=[])))
            calls = []

            def review(_backend, prompt, _response_type, **_options):
                context = json.loads(prompt.rsplit("\n", 1)[1])
                calls.append(context)
                checks = {item["id"]: dict(check_id=item["id"], verdict="pass", finding="Observed")
                          for item in context["checklist"]}
                number = context["page"]["number"]
                if number in (1, 2):
                    checks["support_circuits"].update(verdict="board_validation_pending", validation_id="thermal",
                                                      finding="Measure temperature at full load.")
                else:
                    checks["connectivity"].update(verdict="unresolved", finding="Missing ground pin.")
                return PageReview.model_validate({"checks": list(checks.values())})

            design = {"board_review_routes": {paths[0].as_posix(): {"support_circuits": "thermal"}},
                      "power_validation": {"validation_items": [{"id": "thermal"}, {"id": "other_test"}]}}
            templates = {p.as_posix(): "shared_fixture" for p in paths[:2]}
            project = SimpleNamespace(name="fixture", output=output, primary=Path("root.kicad_sch"))
            with patch.object(material_library, "audit", return_value=[]), \
                    patch("eda_agent.schematic_review.run_structured", side_effect=review):
                report = review_project(project, snapshot, "demo", design=design, source_sheets={},
                                        materials=material_library, backend=QoderCLI(("qoder",), None),
                                        templates=templates, max_rounds=5)
            self.assertNotIn("error", report)
            self.assertEqual(report["completed"], report["total"])
            self.assertEqual([call["page"]["number"] for call in calls], [1, 2, 3])
            self.assertEqual(calls[0]["pending_board_validation"], [{"id": "thermal"}])
            self.assertEqual(calls[1]["pending_board_validation"], [])
            self.assertEqual(report["counts"]["board_validation_pending"], 1)
            unresolved = [entry for entry in report["results"] if entry["verdict"] == "unresolved"]
            self.assertEqual([entry["number"] for entry in unresolved], [2, 3])
            self.assertEqual(unresolved[0]["rejected_board_disposition"]["validation_id"], "thermal")
            self.assertEqual(unresolved[1]["finding"], "Missing ground pin.")

    def test_ordinary_verdict_stray_id_gets_one_clarification_attempt(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder)
            project = stage_schematic_project("demo", output, None)
            materials = MaterialLibrary(output, workflow.Library(output, None))
            calls = []

            def response(_backend, prompt, _response_type, **_options):
                context = json.loads(prompt.rsplit("\n", 1)[1])
                calls.append(context)
                checks = [dict(check_id=item["id"], verdict="pass", finding="Observed")
                          for item in context["checklist"]]
                checks[0]["validation_id"] = "invented.evidence.tag"
                return PageReview.model_validate({"checks": checks})

            with patch("eda_agent.schematic_review.run_structured", side_effect=response):
                report = review_project(project, project.snapshot(), "demo", design={}, source_sheets={},
                                        materials=materials, backend=QoderCLI(("qoder",), None), max_rounds=5)
            self.assertEqual(len(calls), 2)
            self.assertIn("validation_id is prohibited", calls[1]["validation_findings"][0])
            self.assertEqual(report["counts"]["unresolved"], 1)
            self.assertNotIn("error", report)
            self.assertEqual(report["completed"], report["total"])

    def test_planning_failure_is_returned_to_agent(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder)
            (output / "reports").mkdir()
            plan = BlockPlan.model_validate({"interface": "single sheet", "decisions": [], "blocks": [
                dict(id="led", title="LED", scope="LED", shared=[], copies=1, channels_per_copy=1, first_channel=1)
            ]})
            state = {"inputs": workflow.RunInputs("demo", output, task="LED"), "artifacts": {},
                     "agent_backends": {"schematic_design": QoderCLI(("qoder",), None)}, "max_schematic_rounds": 2}
            with patch.object(workflow, "plan_blocks", side_effect=[DesignError("unmatched shared net"), plan]) as agent:
                retry = workflow.plan_schematic_blocks(state)
                self.assertEqual(retry["block_action"], "plan")
                self.assertNotIn("status", retry)
                result = workflow.plan_schematic_blocks({**state, **retry})
            self.assertEqual(agent.call_args.kwargs["retry_findings"], ["unmatched shared net"])
            self.assertEqual(result["block_queue"], ["led"])

    def test_repeated_interface_failure_repairs_both_blocks_and_keeps_unrelated_page(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder).resolve()
            (output / "reports").mkdir()
            project = stage_schematic_project("demo", output, None)
            library = workflow.Library(output, None)
            materials = MaterialLibrary(output, library)
            part = ImportedPart("C1", "fixture", "lcsc_C1:pin", "lcsc_C1:item", sexp.parse(
                '(symbol "pin" (symbol "pin_0_1" (pin passive line (at 0 0 0) (length 2.54) '
                '(name "A") (number "1"))))'), output / "fixture.kicad_sym", output / "fixture.kicad_mod", Counter())
            materials.parts["C1"] = part
            materials.register(part)
            plan = BlockPlan.model_validate({"interface": "BUS", "decisions": [], "blocks": [
                dict(id=name, title=name, scope=name, shared=["BUS"] if name != "local" else [],
                     copies=1, channels_per_copy=1, first_channel=1) for name in ("source", "local", "load")
            ]})

            def drawing(net, shared=True):
                first = dict(ref="R1", part="C1", value="1k", x=70, y=70, rotation=0)
                placements = [first] if shared else [first, {**first, "ref": "R2", "x": 90}]
                return CompactDrawing.model_validate({"placements": placements, "no_connects": [], "nets": [
                    {"name": net, "shared": shared, "pins": [[item["ref"], "1"] for item in placements]}
                ]})

            records = {}
            snapshot = project.snapshot()
            for key, draft in (("source", drawing("BUS")), ("local", drawing("LOCAL", False))):
                block = next(item for item in plan.blocks if item.id == key)
                snapshot, refs = commit_block(project, snapshot, plan, block, draft, materials)
                records[key] = {"sheets": list(refs), "references": refs, "codes": ["C1"], "drawing_attempt": 1}
            records["source"].update(drawing_attempt=2, drawing_revision_start=0)
            existing = (output / "blocks/local-01.kicad_sch").read_bytes()
            records["load"] = {"codes": ["C1"], "drawing_attempt": 1,
                               "drawing_findings": ["unrelated previous error"]}
            state = {"inputs": workflow.RunInputs("demo", output, task="circuit", autonomy=3),
                     "artifacts": {}, "schematic_project": project, "snapshot": snapshot, "library": library,
                     "materials": materials, "agent_backends": {"schematic_design": QoderCLI(("qoder",), None)},
                     "max_schematic_rounds": 2, "block_plan": plan.model_dump(mode="json"), "block_records": records,
                     "block_queue": ["load"], "schematic_design": {"materials": {"C1": {"mpn": "fixture"}}}}

            def draw(_backend, context, _folder, _destination, attempt):
                if context["block"]["id"] == "source" and attempt == 3:
                    raise DesignError("first draft of the new interface omitted a required endpoint")
                if context["block"]["id"] == "source":
                    self.assertIn("required endpoint", context["findings"][0])
                return BlockReply(drawing=drawing("DATA"), missing_materials=[], summary="drawn")

            def revise(_backend, context, _folder, _destination, attempt):
                self.assertEqual(context["issue"]["networks"], ["BUS", "DATA"])
                self.assertEqual(context["draft_mismatch"]["missing"], ["BUS"])
                self.assertEqual(context["draft_mismatch"]["extra"], ["DATA"])
                self.assertEqual(context["draft_mismatch"]["owners"]["BUS"], ["load", "source"])
                self.assertEqual(context["physical_pins"]["C1"]["pins"][0]["number"], "1")
                if attempt == 2:
                    self.assertIn("unmatched", context["findings"][0])
                keys = ("load",) if attempt == 1 else ("source", "load")
                return InterfaceRepair(kind="change_plan", interface="DATA", decisions=[], blocks=[
                    dict(id=key, scope=f"{key} DATA", shared=["DATA"], missing_materials=[]) for key in keys
                ])

            def review_schematic(state):
                source = state["block_records"]["source"]
                self.assertEqual((source["drawing_attempt"], source["drawing_revision_start"]), (4, 2))
                self.assertEqual(state["block_records"]["local"]["drawing_attempt"], 1)
                self.assertEqual(state["block_records"]["load"]["drawing_attempt"], 3)
                return {"status": "passed"}

            with (patch.object(workflow, "draw_block", side_effect=draw),
                  patch.object(workflow, "revise_interface", side_effect=revise) as repair_agent,
                  patch.object(workflow, "review_schematic", review_schematic)):
                result = workflow.build_workflow("draw_function_block").invoke(state)
            self.assertEqual(result["status"], "passed", result.get("reason"))
            self.assertEqual(repair_agent.call_count, 2)
            self.assertEqual((output / "blocks/local-01.kicad_sch").read_bytes(), existing)
            for name in ("source", "load"):
                self.assertIn("DATA", (output / f"blocks/{name}-01.kicad_sch").read_text(encoding="utf-8"))

    def test_unmatched_feedback_identifies_removed_peer_and_counts_physical_copies(self):
        plan = BlockPlan.model_validate({"interface": "fixture", "decisions": [], "blocks": [
            dict(id="gain", title="gain", scope="gain", shared=["GA1", "COMMON"], copies=1,
                 channels_per_copy=1, first_channel=1),
            dict(id="peer", title="peer", scope="peer", shared=["GA1", "COMMON"], copies=1,
                 channels_per_copy=1, first_channel=1),
            dict(id="repeated", title="repeated", scope="fixture", shared=["DUP"], copies=2,
                 channels_per_copy=1, first_channel=1),
        ]})
        proposed = [plan.blocks[0], plan.blocks[1].model_copy(update={"shared": ["COMMON"]}), plan.blocks[2]]
        self.assertEqual(workflow.unmatched_changes(plan, proposed),
                         {"GA1": {"accepted_owners": [{"block": "gain", "copy": 1}, {"block": "peer", "copy": 1}],
                                  "candidate_owners": [{"block": "gain", "copy": 1}]}})

    def test_eight_unmatched_gain_nets_are_recovered_by_amending_only_the_evidenced_peer(self):
        self._exercise_gain_net_repair(continue_rejected=True)

    def test_incomplete_second_proposal_from_accepted_plan_still_fails_without_writing_sheets(self):
        self._exercise_gain_net_repair(continue_rejected=False)

    def _exercise_gain_net_repair(self, *, continue_rejected):
        # The peer name here is a fixture, not an assumption about the user's wiring.
        nets = [f"G{bank}{i}" for bank in "AB" for i in range(1, 5)]
        plan = BlockPlan.model_validate({"interface": "fixture", "decisions": [], "blocks": [
            dict(id=key, title=key, scope=key, shared=[], copies=1, channels_per_copy=1, first_channel=1)
            for key in ("gain_switch", "fixture_peer", "unrelated")
        ]})
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder)
            (output / "reports").mkdir()
            project = stage_schematic_project("demo", output, None)
            library = workflow.Library(output, None)
            materials = MaterialLibrary(output, library)
            part = ImportedPart("C1", "fixture", "lcsc_C1:pin", "lcsc_C1:item", sexp.parse(
                '(symbol "pin" (symbol "pin_0_1" (pin passive line (at 0 0 0) (length 2.54) '
                '(name "A") (number "1"))))'), output / "fixture.kicad_sym", output / "fixture.kicad_mod", Counter())
            materials.parts["C1"] = part
            materials.register(part)
            state = {"inputs": workflow.RunInputs("demo", output, task="fixture", autonomy=3, schematic_only=True),
                     "artifacts": {}, "schematic_project": project, "snapshot": project.snapshot(), "library": library,
                     "materials": materials, "agent_backends": {"schematic_design": QoderCLI(("fake",), None)},
                     "max_schematic_rounds": 2, "block_plan": plan.model_dump(mode="json"),
                     "block_records": {"gain_switch": {"codes": ["C1"], "interface_issue":
                                      {"reason": "fixture gain control", "networks": nets}},
                                       "fixture_peer": {"codes": ["C1"]}},
                     "block_queue": ["gain_switch"], "schematic_design": {"materials": {"C1": {"mpn": "fixture"}}}}

            def repair(_backend, context, _folder, _dest, attempt):
                key = "gain_switch" if attempt == 1 else "fixture_peer"
                if attempt == 2:
                    self.assertFalse(list(output.rglob("gain_switch-*.kicad_sch")))
                    self.assertEqual(context["plan"], plan.model_dump(mode="json"))
                    candidate = context["rejected_candidate"]
                    self.assertEqual(candidate["proposal"]["blocks"][0]["id"], "gain_switch")
                    self.assertEqual(candidate["unmatched_nets"], {n: {"accepted_owners": [],
                                     "candidate_owners": [{"block": "gain_switch", "copy": 1}]} for n in nets})
                return InterfaceRepair(kind="change_plan", interface="fixture", decisions=[],
                    base="rejected_candidate" if attempt == 2 and continue_rejected else "accepted_plan",
                    blocks=[dict(id=key, scope=key, shared=nets, missing_materials=[])])

            def draw(_backend, context, _folder, _dest, _attempt):
                self.assertEqual(context["block"]["shared"], nets)
                return BlockReply(missing_materials=[], summary="fixture", drawing=CompactDrawing.model_validate({
                    "placements": [dict(ref=f"R{i}", part="C1", value="fixture", x=40+15*i, y=50, rotation=0)
                                   for i in range(1, 9)], "no_connects": [],
                    "nets": [dict(name=net, shared=True, pins=[[f"R{i}", "1"]]) for i, net in enumerate(nets, 1)]}))

            def review_schematic(_):
                return {"status": "passed"}
            with (patch.object(workflow, "revise_interface", side_effect=repair) as repair_agent,
                  patch.object(workflow, "draw_block", side_effect=draw) as drawing_agent,
                  patch.object(workflow, "review_schematic", review_schematic)):
                result = workflow.build_workflow("repair_block_interface").invoke(state)
            self.assertEqual(repair_agent.call_count, 2)
            self.assertFalse(list(output.rglob("unrelated-*.kicad_sch")))
            if not continue_rejected:
                self.assertEqual(result["status"], "failed")
                self.assertEqual(result["failed_stage"], "repair_block_interface")
                self.assertIn("2/2", result["reason"])
                self.assertEqual(result["block_plan"], plan.model_dump(mode="json"))
                drawing_agent.assert_not_called()
                return
            self.assertEqual(result["status"], "passed", result.get("reason"))
            self.assertEqual(drawing_agent.call_count, 2)
            for key in ("gain_switch", "fixture_peer"):
                sheet = (output / "blocks" / f"{key}-01.kicad_sch").read_text()
                for name in nets:
                    self.assertIn(f'"{name}"', sheet)

    def test_repeated_gain_sheet_rejects_empty_stubs_and_accepts_evidenced_template_change(self):
        # Synthetic two-pin fixture; does not assign an ADG1412 pin or establish the user's topology.
        fixed = [f"G{g}{i}" for g in "AB" for i in range(1, 5)]
        missing = sorted(set(fixed) - {"GA1", "GB1"})
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder)
            (output / "reports").mkdir()
            project = stage_schematic_project("demo", output, None)
            library = workflow.Library(output, None)
            materials = MaterialLibrary(output, library)
            part = ImportedPart("C1", "fixture", "lcsc_C1:pair", "lcsc_C1:item", sexp.parse(
                '(symbol "pair" (symbol "pair_0_1" (pin passive line (at -5.08 0 0) (length 2.54) '
                '(name "A") (number "1")) (pin passive line (at 5.08 0 180) (length 2.54) '
                '(name "B") (number "2"))))'), output / "fixture.kicad_sym", output / "fixture.kicad_mod", Counter())
            materials.parts["C1"] = part
            materials.register(part)
            plan = BlockPlan.model_validate({"interface": "fixture", "decisions": [], "blocks": [
                dict(id=key, title=key, scope="fixture", shared=fixed, copies=n, channels_per_copy=1, first_channel=1)
                for key, n in (("fixture_control", 1), ("gain_switch", 4))
            ]})
            def draft(names):
                placements, nets = [], []
                for i in range(len(names)//2):
                    ref = f"U{i+1}"
                    placements.append(dict(ref=ref, part="C1", value="fixture", x=50+25*i, y=65, rotation=0))
                    for j in range(2):
                        nets.append(dict(name=names[2*i+j], shared=True, pins=[[ref, str(j+1)]]))
                return CompactDrawing.model_validate(dict(placements=placements,nets=nets,no_connects=[]))
            snapshot, refs = commit_block(project, project.snapshot(), plan, plan.blocks[0], draft(fixed), materials)
            peer = output / next(iter(refs))
            original = peer.read_bytes()
            state = {"inputs": workflow.RunInputs("demo", output, task="fixture", autonomy=3, schematic_only=True),
                     "block_plan": plan.model_dump(mode="json"), "block_queue": ["gain_switch"],
                     "max_schematic_rounds": 2, "artifacts": {}, "snapshot": snapshot, "schematic_project": project,
                     "block_records": {"gain_switch": {"codes": ["C1"]}, "fixture_control": {"codes": ["C1"],
                         "sheets": list(refs), "references": refs}}, "library": library, "materials": materials,
                     "agent_backends": {"schematic_design": QoderCLI(("fake",), None)},
                     "schematic_design": {"materials": {"C1": {"mpn": "fixture"}}}}
            stubs = "Add pass-through interface global label stubs with nothing else attached."
            def draw(_backend, context, _folder, _dest, attempt):
                if attempt == 2:
                    self.assertNotIn(stubs, str(context))
                    self.assertEqual(context["block"]["shared"], ["GA{copy}", "GB{copy}"])
                return BlockReply(drawing=draft(["GA1", "GB1"] if attempt == 1 else ["GA{copy}", "GB{copy}"]),
                                  missing_materials=[], summary="fixture")
            def repair(_backend, context, _folder, _dest, attempt):
                self.assertEqual(context["endpoint_review"]["required_on_every_copy"], missing)
                self.assertEqual(context["endpoint_review"]["owners"]["GA2"], [
                    {"block": "fixture_control", "copy": 1},
                    *[{"block": "gain_switch", "copy": n} for n in range(1, 5)]])
                self.assertFalse(list(output.rglob("gain_switch-*.kicad_sch")))
                if attempt == 1:
                    return InterfaceRepairReply.model_validate({"repair": {"kind":"redraw","drawing_feedback":stubs}}).repair
                self.assertIn("shared_endpoints", context["findings"][0])
                return InterfaceRepair(kind="change_plan", interface="fixture per copy", decisions=[], blocks=[
                    dict(id="gain_switch", scope="one fixture pair per copy", shared=["GA{copy}", "GB{copy}"],
                         missing_materials=[])])
            def review_schematic(_):
                return {"status": "passed"}
            with (patch.object(workflow, "draw_block", side_effect=draw) as drawer,
                  patch.object(workflow, "revise_interface", side_effect=repair) as fixer,
                  patch.object(workflow, "review_schematic", review_schematic)):
                result = workflow.build_workflow("draw_function_block").invoke(state)
            self.assertEqual(result["status"], "passed", result.get("reason"))
            self.assertEqual((drawer.call_count, fixer.call_count), (2, 2))
            self.assertEqual(peer.read_bytes(), original)
            for n in range(1, 5):
                page = sexp.read(output / f"blocks/gain_switch-{n:02}.kicad_sch")
                self.assertEqual({tag[1] for tag in sexp.children(page, "global_label")}, {f"GA{n}", f"GB{n}"})
                self.assertEqual(len(sexp.children(page, "wire")), 2)

    def test_witnessed_fixed_net_redraw_ignores_freeform_stubs_and_does_not_replay_same_witness(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder)
            (output / "reports").mkdir()
            plan = BlockPlan.model_validate({"interface": "common rail fixture", "decisions": [], "blocks": [
                dict(id="bank", title="bank", scope="common fixed net", shared=["COMMON"], copies=2,
                     channels_per_copy=1, first_channel=1)]}).model_dump(mode="json")
            mismatch = {"missing":["COMMON"], "draft_parts":{"U1":"C1"}, "draft_units":{"U1":[1]},
                        "draft_nets": [], "no_connects":[["U1","1"]]}
            state = {"inputs": workflow.RunInputs("demo", output, task="fixture", autonomy=3), "block_plan": plan,
                     "block_queue":["bank"], "max_schematic_rounds":3, "materials":MagicMock(),
                     "block_records":{"bank":{"codes":["C1"],"draft_mismatch":mismatch, "drawing_attempt":1,
                         "interface_issue":{"reason":"fixture","networks":["COMMON"]}}},
                     "agent_backends":{"schematic_design":QoderCLI(("fake",),None)},
                     "schematic_design":{"materials":{"C1":{"mpn":"fixture"}}}}
            reply = InterfaceRepairReply.model_validate({"repair":{"kind":"redraw","drawing_feedback":"add fake stubs",
                "shared_endpoints":[{"net":"COMMON","ref":"U1","pin":"1"}]}}).repair
            with (patch.object(workflow, "block_library",return_value={"C1":{"pins":[{"number":"1","unit":1}]}}),
                  patch.object(workflow, "revise_interface",return_value=reply)):
                accepted = workflow.repair_block_interface(state)
                record = accepted["block_records"]["bank"]
                self.assertEqual(accepted["block_action"], "drawing")
                self.assertEqual(record["redraw_ports"], [["COMMON","U1","1"]])
                self.assertNotIn("fake stubs", record["drawing_findings"][0])
                self.assertIn("U1.1", record["drawing_findings"][0])
                record["draft_mismatch"] = mismatch
                retried = workflow.repair_block_interface({**state, **accepted})
            self.assertEqual(retried["block_action"], "interface")
            self.assertIn("不能原样重放", retried["block_records"]["bank"]["interface_findings"][0])
            self.assertNotIn("block_plan", retried)

    def test_repeated_shared_controls_require_distinct_real_available_pins(self):
        review = {"required_on_every_copy": ["G1", "G2"]}
        mismatch = {"draft_parts": {"U1":"C1"}, "draft_nets": [{"name":"OTHER","pins":[["U1","3"]]}]}
        library = {"C1":{"pins":[{"number":str(n)} for n in (1,2,3)]}}
        def reply(ports):
            return InterfaceRepairReply.model_validate({"repair":{"kind":"redraw","drawing_feedback":"fix",
                "shared_endpoints":[dict(net=net,ref=ref,pin=pin) for net,ref,pin in ports]}}).repair
        good = [["G1","U1","1"],["G2","U1","2"]]
        self.assertEqual(workflow.checked_redraw_ports(reply(good),review,mismatch,library), good)
        for bad in ([], [good[0]], [good[0], ["G2","U1","1"]], [good[0], ["G2","U1","99"]],
                    [good[0], ["G2","U1","3"]], [good[0], ["G2","U9","2"]]):
            with self.subTest(bad=bad), self.assertRaises(DesignError):
                workflow.checked_redraw_ports(reply(bad),review,mismatch,library)
        with self.assertRaises(ValidationError):
            CompactDrawing.model_validate(dict(placements=[dict(ref="U1",part="C1",value="fixture",x=50,y=65,
                rotation=0)], nets=[dict(name="G1",shared=True,pins=[])], no_connects=[]))

    def test_gain_switch_fifth_round_redraw_keeps_accepted_interface_and_decisions(self):
        feedback = "Redraw only the reported fixture net; verify its physical endpoints."
        canonical = {"repair": {"kind": "redraw", "drawing_feedback": feedback}}
        legacy = {"blocks": [], "base": "accepted_plan", "drawing_feedback": feedback,
                  "interface": "changed echo", "decisions": [{"decision": "changed decision", "basis": "echo",
                                                               "verification": "not authoritative"}]}
        for raw in (canonical, legacy):
            with self.subTest(raw=raw), tempfile.TemporaryDirectory() as folder:
                output = Path(folder)
                (output / "reports").mkdir()
                plan = BlockPlan.model_validate({"interface": "accepted contract", "decisions": [
                    {"decision": "original", "basis": "fixture", "verification": "check original"}], "blocks": [
                    dict(id="gain_switch", title="gain", scope="fixture", shared=[], copies=1,
                         channels_per_copy=1, first_channel=1)]}).model_dump(mode="json")
                state = {"inputs": workflow.RunInputs("demo", output, task="fixture", autonomy=3),
                         "block_plan": plan, "block_queue": ["gain_switch"], "max_schematic_rounds": 5,
                         "block_records": {"gain_switch": {"codes": [], "interface_attempt": 4, "drawing_attempt": 1,
                             "draft_mismatch": {"missing": ["fixture"]},
                             "interface_issue": {"reason": "fixture mismatch", "networks": ["fixture"]}}},
                         "agent_backends": {"schematic_design": QoderCLI(("mock",), None)},
                         "materials": MagicMock(), "schematic_design": {"materials": {}}}

                def respond(_backend, _prompt, response_type, **options):
                    self.assertIs(response_type, InterfaceRepairReply)
                    return response_type.model_validate_json(json.dumps(raw))

                def draw_function_block(state):
                    self.assertEqual(state["block_plan"], plan)
                    findings = state["block_records"]["gain_switch"]["drawing_findings"]
                    self.assertIn(feedback, findings[0])
                    self.assertNotIn("changed echo", findings[0])
                    self.assertNotIn("changed decision", findings[0])
                    return {"status": "failed", "reason": "test stopped at the redraw boundary"}

                with (patch("eda_agent.schematic_blocks.run_structured", side_effect=respond) as agent,
                      patch.object(workflow, "draw_function_block", draw_function_block)):
                    result = workflow.build_workflow("repair_block_interface").invoke(state)
                self.assertEqual(result["reason"], "test stopped at the redraw boundary")
                self.assertEqual(result["block_records"]["gain_switch"]["interface_attempt"], 5)
                self.assertEqual(result["block_plan"], plan)
                self.assertEqual(agent.call_count, 1)

    def test_repair_schema_disallows_mixed_or_ambiguous_authority(self):
        edit = dict(id="gain_switch", scope="fixture", shared=[], missing_materials=[])
        plan = dict(kind="change_plan", interface="contract", decisions=[], blocks=[edit])
        redraw = dict(kind="redraw", drawing_feedback="fix only the drawing")
        self.assertEqual(InterfaceRepairReply.model_validate({"repair": plan}).repair.blocks[0].id, "gain_switch")
        for invalid in ({"repair": {**redraw, "blocks": [edit]}}, {"repair": {**redraw, "decisions": []}},
                        {"repair": {**plan, "drawing_feedback": "also redraw"}}, {"repair": {**plan, "blocks": []}},
                        {"blocks": [edit], "drawing_feedback": "also redraw", "interface": "contract", "decisions": []},
                        {"blocks": [], "drawing_feedback": "redraw", "base": "rejected_candidate"}):
            with self.subTest(invalid=invalid), self.assertRaises(ValidationError):
                InterfaceRepairReply.model_validate(invalid)
        schema = InterfaceRepairReply.model_json_schema()["$defs"]["RedrawOnly"]
        self.assertEqual(set(schema["properties"]), {"kind", "drawing_feedback", "shared_endpoints"})
        self.assertFalse(schema["additionalProperties"])

    def test_missing_adc_template_net_returns_to_agent_and_revalidates_both_copies(self):
        self._run_missing_adc_template(always_wrong=False)

    def test_missing_adc_template_does_not_reset_budget_or_save_invalid_pages(self):
        self._run_missing_adc_template(always_wrong=True)

    def _run_missing_adc_template(self, *, always_wrong):
        # Minimal symptom reproduction, not a claim about a specific ADC pinout.
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder).resolve()
            (output / "reports").mkdir()
            project = stage_schematic_project("demo", output, None)
            library = workflow.Library(output, None)
            materials = MaterialLibrary(output, library)
            part = ImportedPart("C1", "fixture", "lcsc_C1:pin", "lcsc_C1:item", sexp.parse(
                '(symbol "pin" (symbol "pin_0_1" (pin passive line (at 0 0 0) (length 2.54) '
                '(name "A") (number "1"))))'), output / "fixture.kicad_sym", output / "fixture.kicad_mod", Counter())
            materials.parts["C1"] = part
            materials.register(part)
            plan = BlockPlan.model_validate({"interface": "fixture", "decisions": [], "blocks": [
                dict(id="mcu", title="MCU", scope="peer", shared=["ADC1_DIN", "ADC2_DIN"],
                     copies=1, channels_per_copy=1, first_channel=1),
                dict(id="adc_bank", title="ADC bank", scope="repeated sheet", shared=[DIN],
                     copies=2, channels_per_copy=1, first_channel=1),
            ]})
            def draft(names):
                return CompactDrawing.model_validate({
                    "placements": [dict(ref=f"R{i}", part="C1", value="fixture", x=60+20*i, y=65, rotation=0)
                                   for i in range(1, len(names)+1)],
                    "nets": [{"name": name, "shared": True, "pins": [[f"R{i}", "1"]]}
                             for i, name in enumerate(names, 1) if name],
                    "no_connects": [[f"R{i}", "1"] for i, name in enumerate(names, 1) if not name],
                })

            snapshot, refs = commit_block(project, project.snapshot(), plan, plan.blocks[0],
                                          draft(plan.blocks[0].shared), materials)
            peer = output / next(iter(refs))
            original = peer.read_bytes()
            state = {"inputs": workflow.RunInputs("demo", output, task="测试模板", autonomy=3, schematic_only=True),
                     "artifacts": {}, "schematic_project": project, "snapshot": snapshot, "library": library,
                     "materials": materials, "agent_backends": {"schematic_design": QoderCLI(("fake",), None)},
                     "max_schematic_rounds": 2, "block_plan": plan.model_dump(mode="json"),
                     "block_records": {"mcu": {"codes": ["C1"], "sheets": list(refs), "references": refs},
                                       "adc_bank": {"codes": ["C1"]}},
                     "block_queue": ["adc_bank"], "schematic_design": {"materials": {"C1": {"mpn": "fixture"}}}}

            def draw(_backend, context, _folder, _destination, attempt):
                if attempt == 2:
                    self.assertIn("保留", context["findings"][0])
                    self.assertIn("Use verified pin 1", context["findings"][0])
                return BlockReply(drawing=draft([None if attempt == 1 or always_wrong else DIN]),
                                  missing_materials=[], summary="fixture")

            def revise(_backend, context, _folder, _destination, attempt):
                self.assertEqual(context["issue"]["reason"], "adc_bank 跨块网络缺少 ADC{copy}_DIN，多出 无")
                self.assertEqual(context["draft_mismatch"]["attempt"], attempt)
                self.assertEqual(context["draft_mismatch"]["drawn"], [])
                self.assertEqual(context["draft_mismatch"]["draft_parts"], {"R1": "C1"})
                self.assertEqual(context["draft_mismatch"]["no_connects"], [["R1", "1"]])
                self.assertEqual(context["draft_mismatch"]["owners"],
                                 {name: ["adc_bank", "mcu"] for name in ("ADC1_DIN","ADC2_DIN")})
                self.assertEqual(peer.read_bytes(), original)
                return InterfaceRepairReply.model_validate({
                    "blocks": [], "interface": "A rewritten echo which must not change the accepted contract",
                    "decisions": [{"decision": "A non-authoritative design change", "basis": "alternate wording",
                                   "verification": "never apply this echo"}],
                    "drawing_feedback": "Use verified pin 1 on R1 for the declared fixture net.",
                }).repair

            def review_schematic(_state):
                return {"status": "passed"}

            with (patch.object(workflow, "draw_block", side_effect=draw) as drawing_agent,
                  patch.object(workflow, "revise_interface", side_effect=revise) as interface_agent,
                  patch.object(workflow, "review_schematic", review_schematic)):
                result = workflow.build_workflow("draw_function_block").invoke(state)
            self.assertEqual(drawing_agent.call_count, 2)
            self.assertEqual(interface_agent.call_count, 2 if always_wrong else 1)
            self.assertEqual(peer.read_bytes(), original)
            self.assertEqual(result["block_plan"], plan.model_dump(mode="json"))
            if always_wrong:
                self.assertEqual(result["status"], "failed")
                self.assertIn("ADC{copy}_DIN", result["reason"])
                self.assertFalse(list((output / "blocks").glob("adc_bank-*.kicad_sch")))
            else:
                self.assertEqual(result["status"], "passed", result.get("reason"))
                for index in (1, 2):
                    self.assertIn(f"ADC{index}_DIN", (output / f"blocks/adc_bank-{index:02}.kicad_sch").read_text())

    def test_adc_interface_repair_changes_both_unsaved_sides(self):
        digital = [DIN, "ADC{copy}_DOUTB", "ADC{copy}_DOUTA", "ADC{copy}_CS", "SCLK{copy}", "BUSY{copy}", "CONVST_ALL"]
        controller = list(dict.fromkeys(net.replace("{copy}", str(copy)) for copy in (1, 2) for net in digital))
        debug = ["UART_TX", "UART_RX", "SWDIO", "SWCLK"]
        controller.extend(debug)
        plan = BlockPlan.model_validate({"interface": "Digital: legacy ADC interface", "decisions": [], "blocks": [
            dict(id=key, title=title, scope=title, shared=shared, copies=count, channels_per_copy=1, first_channel=1)
            for key, title, shared, count in (
                ("supply", "5 V", [], 1), ("adc", "ADS8588S", digital, 2),
                ("mcu", "STM32F103C8T6 GPIO-sampled inputs", controller, 1), ("debug", "Debug and LED", debug, 1),
            )
        ]})
        self.assertIsNone(repair_serial_plan(plan, plan.blocks[1], [ADC_CODE], {"mcu"}))
        repaired = repair_serial_plan(plan, plan.blocks[1], [ADC_CODE], {"supply"})
        self.assertEqual(repaired.blocks[0], plan.blocks[0])
        self.assertEqual(repaired.blocks[1].shared, [name for name in digital if name != DIN])
        self.assertEqual(repaired.blocks[2].shared, [name for name in controller if not name.endswith("_DIN")])
        self.assertIn("STM32F103C8T6 GPIO-sampled inputs", repaired.blocks[2].scope)
        self.assertEqual(repaired.blocks[3], plan.blocks[3])

    def test_plan_expands_eight_channel_copies_and_fixed_sixteen_channel_connector(self):
        inputs = [f"PD{channel}" for channel in range(1, 17)]
        blocks = [
            dict(id="connector", copies=1, channels_per_copy=16, shared=inputs),
            dict(id="adc", copies=2, channels_per_copy=8,
                 shared=[*[f"PD{{ch{slot}}}" for slot in range(1, 9)], "ADC{copy}_CS"]),
            dict(id="control", copies=1, channels_per_copy=1, shared=["ADC1_CS", "ADC2_CS"]),
        ]
        payload = {"interface": "16 inputs", "decisions": [], "blocks": [
            dict(block, title=block["id"], scope=block["id"], first_channel=1) for block in blocks
        ]}
        plan = BlockPlan.model_validate(payload)
        adc = plan.blocks[1]
        self.assertEqual(concrete_net("PD{ch8}", adc, 1), "PD16")
        self.assertEqual(concrete_net("ADC{copy}_CS", adc, 1), "ADC2_CS")
        payload["blocks"][1]["shared"].append("PD{ch9}")
        with self.assertRaisesRegex(ValidationError, "channel outside the template"):
            BlockPlan.model_validate(payload)

    def test_failed_plan_retry_uses_draft_with_sheet_budget_and_unmatched_nets(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder)
            reports = output / "reports" / "blocks"
            reports.mkdir(parents=True)
            draft = {"interface": "16 inputs", "decisions": [], "blocks": [
                dict(id=name, title=name, scope=name, copies=copies, channels_per_copy=1,
                     first_channel=1, shared=["ORPHAN"] if name == "power" else [])
                for name, copies in (("gain", 16), ("tia", 15), ("power", 1))
            ]}
            (reports / "plan.json").write_text(json.dumps(draft), encoding="utf-8")
            with patch("eda_agent.schematic_blocks.block_call") as call:
                plan_blocks(QoderCLI(("qoder",), None), "16 inputs", output)
            context = call.call_args.args[1]
            self.assertEqual(context["previous_plan"], draft)
            findings = context["validation_findings"][0]
            self.assertIn("planned 32 sheets, limit 24", findings)
            self.assertIn("unmatched: ORPHAN", findings)

    def test_replan_rejects_multiplexed_adc_and_keeps_saved_block(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder)
            reports = output / "reports/blocks"
            reports.mkdir(parents=True)
            task = "16通道各50 kSPS并行采集"
            bad = BlockPlan.model_validate({"interface": "5V", "decisions": [], "blocks": [
                dict(id=key, title=key, scope=scope, copies=1, channels_per_copy=1, shared=[], first_channel=1)
                for key, scope in (("power", "5V powers ADS8688"), ("adc", "ADS8688IDBTR"))
            ]})
            (reports / "plan.json").write_text(bad.model_dump_json(), encoding="utf-8")
            corrected = bad.model_copy(update={"blocks": [bad.blocks[0].model_copy(update={"scope": "5V powers ADC"}), bad.blocks[1].model_copy(
                update={"scope": "ADS8588SIPM"})]})
            state = {"inputs": workflow.RunInputs("demo", output, task=task), "artifacts": {},
                     "agent_backends": {"schematic_design": QoderCLI(("qoder",), None)},
                     "max_schematic_rounds": 2,
                     "block_plan": bad.model_dump(mode="json"),
                     "block_records": {"power": {"sheets": ["blocks/power-01.kicad_sch"], "codes": ["C1"]}},
                     "schematic_design": {"materials": {"C1": {"mpn": "Power"}}}}
            with patch("eda_agent.schematic_blocks.block_call", side_effect=[bad, corrected]) as call:
                retry = workflow.plan_schematic_blocks(state)
                self.assertIn("multiplexed", retry["planning_findings"][0])
                result = workflow.plan_schematic_blocks({**state, **retry})
            self.assertEqual(result["block_queue"], ["adc"])
            self.assertEqual(result["block_records"], state["block_records"])
            self.assertEqual(result["schematic_design"]["materials"], state["schematic_design"]["materials"])
            context = call.call_args.args[1]
            self.assertEqual(context["saved_blocks"], [bad.blocks[0].model_dump(mode="json")])
            self.assertIn("ADS8688", context["validation_findings"][0])

    def test_block_retry_reuses_materials_and_preserves_completed_sheet(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp).resolve() / "project"
            inputs = workflow.RunInputs("demo", output, task="Two functional blocks", schematic_only=True)
            plan = BlockPlan.model_validate({"interface": "BUS", "decisions": [], "blocks": [
                {"id": name, "title": name, "scope": name, "shared": ["BUS"], "copies": 1,
                 "channels_per_copy": 1, "first_channel": 1} for name in ("source", "load")
            ]})
            part = ImportedPart(code="C1", mpn="R", symbol_id="lcsc_C1:R", footprint_id="lcsc_C1:R0603",
                                   symbol_path=output / "libraries/r.kicad_sym",
                                   footprint_path=output / "libraries/r.pretty/r.kicad_mod",
                                   footprint_geometry=Counter(),
                                   symbol=sexp.parse('(symbol "R" (symbol "R_0_1" '
                                                     '(pin passive line (at 0 0 0) (name "~") (number "1"))))'))
            evidence = PartEvidence(refs=["R1"], lcsc_part="C1", mpn="R",
                                    datasheet_url="https://manufacturer.example/spec.pdf", ratings="test",
                                    pin_mapping="test", package_and_pads="test")
            rejected = PartCandidate.model_validate({**evidence.model_dump(), "refs": ["C1"],
                                                     "lcsc_part": "C2", "datasheet_url": "https://lcsc.com/product/C2.html"})
            source_code = MaterialReply(reuse=[], materials=[evidence, rejected], missing=[])
            reused_code = MaterialReply(reuse=["C1 (R1)"], materials=[], missing=[])
            verified_second_part = PartEvidence.model_validate({**rejected.model_dump(),
                                                               "datasheet_url": "https://manufacturer.example/c2.pdf"})
            drawing = CompactDrawing.model_validate({
                "placements": [{"ref": "R1", "part": "C1", "value": "1k", "x": 70, "y": 70, "rotation": 0}],
                "nets": [{"name": "BUS", "pins": [["R1", "1"]], "shared": True}], "no_connects": [],
            })
            sheet = output / "blocks/source-01.kicad_sch"
            first_source = []

            def source_materials(_backend, context, _folder, _output, attempt):
                if context["block"]["id"] == "load":
                    self.assertEqual(attempt, 1)
                    return reused_code
                if attempt == 1:
                    return source_code
                self.assertEqual(context["accepted_for_block"], ["C1"])
                self.assertIn("C2", context["findings"][0])
                self.assertNotIn("C2", context["verified_parts"])
                return MaterialReply(reuse=["C2"], materials=[verified_second_part], missing=[])

            def draw(_backend, context, folder, _output, attempt):
                if context["block"]["id"] == "load":
                    if attempt == 1:
                        first_source.append(sheet.read_bytes())
                        bad_net = drawing.nets[0].model_copy(update={"pins": [("R1", "2")]})
                        draft = drawing.model_copy(update={"nets": [bad_net]})
                        reply = BlockReply(drawing=draft, missing_materials=[], summary="draft")
                        folder.mkdir(parents=True)
                        (folder / "drawing-01.json").write_text(reply.model_dump_json(), encoding="utf-8")
                        return reply
                    self.assertEqual(sheet.read_bytes(), first_source[0])
                    self.assertEqual(context["previous_drawing"]["nets"][0]["pins"], [["R1", "2"]])
                    self.assertIn("未知 R1.2", context["findings"][0])
                return BlockReply(drawing=drawing, missing_materials=[], summary="complete")

            def verify_schematic(state):
                return {}

            with (patch.object(workflow, "find_tools", return_value=(Path("kicad"), Path(tmp))),
                  patch.object(workflow.KiCad, "version", return_value="10.99"),
                  patch.object(workflow, "configured_agents", return_value={
                      "agent_backends": {"schematic_design": SimpleNamespace(name="test", model=None)},
                      "max_schematic_rounds": 2}),
                  patch.object(workflow, "plan_blocks", return_value=plan),
                  patch.object(workflow, "source_block", side_effect=source_materials) as source,
                  patch.object(workflow, "draw_block", side_effect=draw) as draw_calls,
                  patch.object(workflow, "review_project", return_value={"results": []}),
                  patch.object(workflow, "verify_schematic", verify_schematic),
                  patch.object(workflow, "render_and_inspect", side_effect=lambda *_a, **_k: preview_result(output, ()))):
                # A real importer also registers each returned part in the project cache.
                def import_part(materials, code):
                    imported = replace(part, code=code)
                    materials.parts[code] = imported
                    return imported
                with patch.object(workflow.MaterialLibrary, "import_part", autospec=True, side_effect=import_part):
                    state = workflow.build_workflow().invoke({"inputs": inputs})
            self.assertEqual(state["status"], "passed", state.get("reason"))
            self.assertEqual(source.call_count, 3)
            self.assertEqual(draw_calls.call_count, 3)
            self.assertEqual(state["block_records"]["source"]["codes"], ["C1", "C2"])
            self.assertEqual(state["block_records"]["source"]["drawing_attempt"], 1)
            self.assertEqual(state["block_records"]["load"]["drawing_attempt"], 2)

    def test_lcsc_datasheet_viewer_requires_pdf_for_same_code(self):
        viewer = "https://www.lcsc.com/datasheet/C1.pdf"
        document = f"https://datasheet.lcsc.com/datasheet/pdf/{'0' * 32}.pdf?productCode=C1"
        candidate = PartCandidate(refs=["U1"], lcsc_part="C1", mpn="test", datasheet_url=viewer,
                                  ratings="test", pin_mapping="test", package_and_pads="test")
        page, pdf = MagicMock(), MagicMock()
        page.__enter__.return_value = SimpleNamespace(url=viewer, read=lambda _: f'<iframe src="{document}">'.encode())
        for signature, expected in ((b"%PDF-", document), (b"<html", viewer)):
            with self.subTest(signature=signature):
                pdf.__enter__.return_value = SimpleNamespace(url=document, read=lambda _: signature)
                with patch("eda_agent.schematic_ai.urlopen", side_effect=[page, pdf]):
                    self.assertEqual(resolve_lcsc_datasheet(candidate), expected)
        with patch("eda_agent.schematic_ai.urlopen") as fetch:
            wrong = candidate.model_copy(update={"datasheet_url": viewer.replace("C1", "C2")})
            self.assertEqual(resolve_lcsc_datasheet(wrong), wrong.datasheet_url)
            fetch.assert_not_called()

    def test_ready_draft_supplies_geometry_without_web_tools(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp).resolve()
            project = stage_schematic_project("demo", output, None)
            part = SimpleNamespace(
                symbol_id="lcsc_C1:R", footprint_id="lcsc_C1:R0603", mpn="R",
                symbol=sexp.parse('(symbol "R" (symbol "R_0_1" '
                                  '(pin passive line (at -5.08 0 0) (name "~") (number "1"))))'),
            )
            materials = SimpleNamespace(parts={"C1": part})
            backend = QoderCLI(("qoder",), "auto", timeout=900, material_research=True)
            cases = ({}, {"materials": {"C1": {}}},
                     {"materials": {"C1": {}}, "research_requests": ["J1 needs a connector"]})
            for previous, research in zip(cases, (True, False, True), strict=True):
                with self.subTest(previous=previous), patch("eda_agent.schematic_ai.run_structured") as run:
                    draft_schematic(project, project.snapshot(), "Draw a circuit", output, backend,
                                    materials=materials, board_constraints={}, previous_design=previous,
                                    feedback=[], layout_only=False, autonomy=2, attempt=2, max_rounds=5)
                    effective, prompt, _ = run.call_args.args
                    self.assertEqual(effective.material_research, research)
                    self.assertEqual(effective.read_workspace, research)
                    self.assertEqual(effective.thinking_mode, "disabled")
                    self.assertEqual(effective.timeout, 900)
                    self.assertIn('"x": -5.08', prompt)

    def test_compact_drawing_assigns_each_imported_pin_once(self):
        part = SimpleNamespace(
            symbol_id="lcsc_C1:R", footprint_id="lcsc_C1:R0603", mpn="R",
            symbol=sexp.parse('(symbol "R" (symbol "R_0_1" '
                              '(pin passive line (at -5.08 0 0) (name "~") (number "1")) '
                              '(pin passive line (at 5.08 0 180) (name "~") (number "2"))))'),
        )
        placements = [dict(ref=ref, part="C1", value="1k", x=x, y=50.8, rotation=0)
                      for ref, x in (("R1", 50.8), ("R2", 101.6))]
        drawing = CompactDrawing.model_validate({
            "placements": placements, "nets": [{"name": "OUT", "pins": [["R1", "2"], ["R2", "1"]]}],
            "no_connects": [["R1", "1"], ["R2", "2"]],
        })
        source = blank_schematic("demo")
        materials = SimpleNamespace(parts={"C1": part})
        page = render_drawing(source, "demo", drawing, materials)
        tree = sexp.parse(page.source)
        self.assertEqual(len(sexp.children(tree, "symbol")), 2)
        self.assertEqual(len(sexp.children(tree, "no_connect")), 2)
        self.assertEqual([label[1] for label in sexp.children(tree, "label")], ["OUT", "OUT"])
        self.assertEqual(sexp.child(sexp.children(tree, "wire")[0], "pts")[1][1:], [55.88, 50.8])
        with self.assertRaisesRegex(DesignError, "R2\\.2"):
            render_drawing(source, "demo", drawing.model_copy(update={"no_connects": [("R1", "1")]}), materials)
        repeated = drawing.model_copy(update={"no_connects": [*drawing.no_connects, ("R1", "2")]})
        with self.assertRaisesRegex(DesignError, "重复 R1\\.2"):
            render_drawing(source, "demo", repeated, materials)

    def test_connector_fields_stay_clear_of_parallel_vertical_stubs(self):
        part = SimpleNamespace(
            symbol_id="lcsc_C1:J", footprint_id="lcsc_C1:J2", mpn="J",
            symbol=sexp.parse('(symbol "J" (symbol "J_0_1" '
                              '(pin passive line (at -1.27 -5.08 90) (name "~") (number "1")) '
                              '(pin passive line (at 1.27 -5.08 90) (name "~") (number "2"))))'),
        )
        drawing = CompactDrawing.model_validate({
            "placements": [dict(ref=ref, part="C1", value="INPUT", x=x, y=50.8, rotation=0)
                           for ref, x in (("J1", 50.8), ("J2", 101.6))],
            "nets": [{"name": name, "pins": [["J1", pin], ["J2", pin]]}
                     for name, pin in (("VIN", "1"), ("GND", "2"))],
            "no_connects": [],
        })
        page = render_drawing(blank_schematic("demo"), "demo", drawing, SimpleNamespace(parts={"C1": part}))
        tree = sexp.parse(page.source)
        for connector in sexp.children(tree, "symbol"):
            fields = {prop[1]: sexp.child(prop, "at")[2] for prop in sexp.children(connector, "property")}
            self.assertLess(fields["Reference"], 50.8)
            self.assertLess(fields["Value"], 50.8)
        self.assertTrue(all(sexp.child(label, "at")[3] == 90 for label in sexp.children(tree, "label")))

    def test_drawing_is_saved_before_review_and_revised_in_place(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "project"
            stages = []
            source = Path(tmp) / "input.kicad_sch"
            tree = sexp.parse(blank_schematic("demo").source)
            tree.append(sexp.node("text", "Existing sheet note"))
            source.write_text(sexp.dumps(tree), encoding="utf-8")
            inputs = workflow.RunInputs("demo", output, schematic=source, task="Draw a circuit", schematic_only=True,
                                        stage_progress=stages.append)

            def draft(project, snapshot, task, *_args, **options):
                current = snapshot.files[project.primary].source
                self.assertEqual(task, inputs.task)
                if options["attempt"] == 1:
                    self.assertTrue((output / "demo.kicad_pro").is_file())
                    before = "(lib_symbols)"
                    after = '(lib_symbols)\n(symbol (lib_id "test:part"))'
                else:
                    self.assertIn('(lib_id "test:part")', current)
                    self.assertEqual((output / project.primary).read_text(encoding="utf-8"), current)
                    self.assertIn("R1 needs a value", options["feedback"][0])
                    before, after = "test:part", "test:revised"
                return EditResponse(edits=[SheetTextEdit(file=project.primary.as_posix(), before=before, after=after)],
                                    new_sheets=[], materials=[], decisions=[], remaining_work=[], blocked_inputs=[],
                                    summary=f"Draft {options['attempt']}")

            def review(project, snapshot, *_args, **options):
                self.assertIn(f"test:{'part' if options['attempt'] == 1 else 'revised'}",
                              (output / project.primary).read_text(encoding="utf-8"))
                return {"results": [{"number": 1, "check_title": "Value", "verdict": "unresolved",
                                     "finding": "R1 needs a value"}] if options["attempt"] == 1 else []}

            def verify_schematic(state):
                return {}

            with (patch.object(workflow, "find_tools", return_value=(Path("kicad"), Path(tmp))),
                  patch.object(workflow.KiCad, "version", return_value="10.99"),
                  patch.object(workflow, "configured_agents", return_value={
                      "agent_backends": {"schematic_design": SimpleNamespace(name="test", model=None)},
                      "max_schematic_rounds": 2}),
                  patch.object(workflow, "draft_schematic", side_effect=draft),
                  patch.object(workflow, "review_project", side_effect=review),
                  patch.object(workflow, "verify_schematic", verify_schematic),
                  patch.object(workflow, "render_and_inspect", side_effect=lambda *_a, **_k: preview_result(output, ()))):
                state = workflow.build_workflow().invoke({"inputs": inputs})
            self.assertEqual(state["status"], "passed", state.get("reason"))
            self.assertEqual(stages[:6], ["prepare_project", "load_schematic", "edit_schematic_with_ai",
                                         "review_schematic", "edit_schematic_with_ai", "review_schematic"])
            self.assertEqual(state["schematic_draft"], 2)
            self.assertEqual(state["ai_summary"], "Draft 2")

    def test_remaining_issues_handoff_or_fail_at_the_round_limit(self):
        for autonomy, expected in ((1, "needs_human_review"), (2, "needs_human_review"), (3, "failed")):
            with self.subTest(autonomy=autonomy):
                state = {"inputs": workflow.RunInputs("demo", Path("."), task="Draw it", autonomy=autonomy),
                         "schematic_draft": 2, "max_schematic_rounds": 2}
                result = workflow.schematic_feedback(state, "Unresolved", ["R1.1"], stage="review_schematic")
                self.assertEqual(result["status"], expected)
                self.assertFalse(result["revise_schematic"])
                self.assertEqual(result["schematic_feedback"], ["R1.1"])

    def test_layout_check_catches_named_net_or_no_connect_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            source, final = (Path(tmp) / name for name in ("before.xml", "after.xml"))
            text = ('<export><components><comp ref="J1"><value>CONN</value></comp></components>'
                    '<nets><net name="VIN"><node ref="J1" pin="1"/></net><net name="unconnected-(J1-2)">'
                    '<node ref="J1" pin="2" pintype="passive+no_connect"/></net></nets></export>')
            source.write_text(text, encoding="utf-8")
            final.write_text(text.replace("VIN", "OUT").replace("+no_connect", ""), encoding="utf-8")
            with self.assertRaisesRegex(DesignError, r"J1\.1.*J1\.2"):
                verify_source_connectivity(source, final, ["VIN"])
            final.write_text(text.replace("unconnected-(J1-2)", "unconnected-(J1-Pin_2)"), encoding="utf-8")
            verify_source_connectivity(source, final, ["VIN"])


def preview_result(output: Path, findings: tuple[PreviewFinding, ...]) -> PreviewResult:
    attempt = output / "preview" / "attempt-01"
    (attempt / "svg").mkdir(parents=True)
    pdf = attempt / "schematic.pdf"
    pdf.write_bytes(b"%PDF-1.7")
    report = attempt / "visual-review.json"
    report.write_text("{}", encoding="utf-8")
    page = PreviewPage(page={}, svg=attempt / "svg" / "demo.svg", size_mm=(297.0, 210.0))
    return PreviewResult(pdf=pdf, pages=(page,), findings=findings, report=report)


class FailureFeedbackTests(unittest.TestCase):
    def edit_state(self, output: Path) -> dict:
        return {
            "inputs": workflow.RunInputs("demo", output, task="draw", autonomy=2),
            "artifacts": {}, "kicad": SimpleNamespace(reports=output / "reports"),
            "schematic_project": None, "snapshot": None,
            "materials": SimpleNamespace(parts={}), "agent_backends": {"schematic_design": None},
            "max_schematic_rounds": 3,
        }

    def test_edit_backend_failure_is_returned_to_the_agent(self):
        with tempfile.TemporaryDirectory() as folder:
            state = self.edit_state(Path(folder))
            with patch.object(workflow, "draft_schematic", side_effect=AgentTimeout("slow")):
                result = workflow.edit_schematic_with_ai(state)
            self.assertTrue(result["revise_schematic"])
            self.assertNotIn("status", result)
            self.assertIn("AgentTimeout", result["schematic_feedback"][0])
            self.assertEqual(result["edit_attempt"], 1)

    def test_edit_unavailable_backend_still_stops(self):
        with tempfile.TemporaryDirectory() as folder:
            state = self.edit_state(Path(folder))
            with patch.object(workflow, "draft_schematic", side_effect=AgentUnavailable("offline")):
                result = workflow.edit_schematic_with_ai(state)
            self.assertEqual(result["status"], "error")
            self.assertEqual(result["failed_stage"], "edit_schematic_with_ai")

    def test_edit_budget_ignores_completed_block_count(self):
        state = {"inputs": workflow.RunInputs("demo", Path("."), task="draw"),
                 "schematic_draft": 9, "edit_attempt": 0, "max_schematic_rounds": 3}
        result = workflow.schematic_feedback(state, "boom", ["finding"], stage="review_schematic")
        self.assertTrue(result["revise_schematic"])

    def test_review_failure_is_retried_then_handed_off(self):
        state = {
            "inputs": workflow.RunInputs("demo", Path("."), task="draw", autonomy=2),
            "artifacts": {}, "schematic_project": None, "snapshot": SimpleNamespace(pages=[]),
            "materials": None, "agent_backends": {}, "max_schematic_rounds": 2,
        }
        report = {"error": "timeout", "error_type": "AgentTimeout"}
        with patch.object(workflow, "review_project", return_value=report):
            first = workflow.review_schematic(state)
            self.assertTrue(first["review_retry"])
            second = workflow.review_schematic({**state, **first})
        self.assertEqual(second["status"], "needs_human_review")
        self.assertEqual(second["failed_stage"], "review_schematic")

    def test_unattributed_visual_errors_are_sent_to_the_editing_agent(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder)
            finding = PreviewFinding("other.kicad_sch", "text_overlap", "overlap", "error", (10.0, 20.0))
            preview = preview_result(output, (finding,))
            state = {
                "inputs": workflow.RunInputs("demo", output, task="draw", schematic_only=True, autonomy=2),
                "schematic_draft": 0, "edit_attempt": 0, "max_schematic_rounds": 2,
                "artifacts": {}, "kicad": None, "schematic_project": None, "snapshot": None,
                "block_plan": {}, "block_records": {"b": {"sheets": ["demo.kicad_sch"]}},
            }
            with patch.object(workflow, "render_and_inspect", return_value=preview):
                result = workflow.preview_schematic(state)
            self.assertTrue(result["revise_schematic"])
            self.assertNotIn("status", result)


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


class ERCEasyEDATests(unittest.TestCase):
    def test_erc_allows_unspecified_pin_to_pin_warnings_but_blocks_other_warnings(self):
        from eda_agent.kicad import KiCad

        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp)
            kicad = KiCad(Path("kicad-cli"), output, Path("lib"))
            report = {
                "sheets": [{"path": "/", "violations": [
                    {"type": "pin_to_pin", "severity": "warning", "description": "类型为 Unspecified 和 Passive 的引脚已连接"},
                    {"type": "pin_to_pin", "severity": "warning", "description": "类型为 Bidirectional 和 Power output 的引脚已连接",
                     "items": [{"description": "Symbol U3 引脚 16"}, {"description": "Symbol #FLG001 引脚 1"}]},
                ]}],
            }
            (output / "reports/erc.json").write_text(json.dumps(report), encoding="utf-8")
            with patch.object(kicad, "run", return_value=MagicMock(returncode=5)):
                res = kicad.check("erc", output / "demo.kicad_sch")
            self.assertTrue(res.passed)
            self.assertEqual(res.warnings, 2)
            self.assertEqual(res.blocking_warnings, 0)

            report["sheets"][0]["violations"].append(
                {"type": "lib_symbol_mismatch", "severity": "warning", "description": "符号存在差异"}
            )
            (output / "reports/erc.json").write_text(json.dumps(report), encoding="utf-8")
            with patch.object(kicad, "run", return_value=MagicMock(returncode=5)):
                blocked = kicad.check("erc", output / "demo.kicad_sch")
            self.assertFalse(blocked.passed)
            self.assertEqual(blocked.blocking_warnings, 1)


class PreviewInternalOverlapTests(unittest.TestCase):
    def test_internal_symbol_pin_overlap_is_warning_while_label_overlap_is_error(self):
        from shapely.geometry import MultiLineString
        from eda_agent.schematic_preview import RenderedPage, inspect_page
        from eda_agent.schematic_project import SheetPage

        source = """(kicad_sch (version 20250114) (generator "eda")
  (uuid "00000000-0000-0000-0000-000000000001") (paper "A4")
  (lib_symbols
    (symbol "lcsc_C1:D"
      (symbol "D_0_1"
        (pin passive line (at -5.08 0 0) (length 1.27) (name "1" (effects (font (size 1.27 1.27)))) (number "1" (effects (font (size 1.27 1.27)))))
        (pin passive line (at 5.08 0 180) (length 1.27) (name "2" (effects (font (size 1.27 1.27)))) (number "2" (effects (font (size 1.27 1.27)))))
      )
    )
  )
  (symbol (lib_id "lcsc_C1:D") (at 50 50 0) (unit 1)
    (property "Reference" "D1" (at 50 40 0) (effects (font (size 1.27 1.27))))
    (property "Value" "D" (at 50 43 0) (effects (font (size 1.27 1.27))))
    (instances (project "demo" (path "/00000000-0000-0000-0000-000000000001" (reference "D1") (unit 1))))
  )
  (label "SIG" (at 60 50 0) (effects (font (size 1.27 1.27))))
)"""
        pin1 = MultiLineString([[(49.5, 49.5), (50.5, 50.5)]])
        pin2 = MultiLineString([[(49.5, 49.6), (50.5, 50.6)]])
        sig = MultiLineString([[(60.0, 49.5), (62.0, 50.5)]])
        other = MultiLineString([[(60.1, 49.5), (62.1, 50.5)]])
        rendered = RenderedPage(Path("p.svg"), "1", "demo.kicad_sch", "/", (0.0, 0.0, 297.0, 210.0),
                                (("1", pin1), ("2", pin2), ("SIG", sig), ("D1", other)))
        page = SheetPage(Path("demo.kicad_sch"), "demo", "1", "/00000000-0000-0000-0000-000000000001", ())
        findings = inspect_page(page, rendered, source, "demo")
        by_msg = {item.message: item.severity for item in findings}
        self.assertEqual(by_msg["Rendered text '1' overlaps '2'."], "warning")
        self.assertEqual(by_msg["Rendered text 'SIG' overlaps 'D1'."], "error")


if __name__ == "__main__":
    unittest.main()
