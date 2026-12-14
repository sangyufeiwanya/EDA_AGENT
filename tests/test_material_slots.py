"""Template reference identity is independent of the number of failed catalog lookups."""
import os
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from eda_agent import sourcing, workflow
from eda_agent.materials import MaterialLibrary
from eda_agent.schematic_blocks import BlockPlan, BlockReply
from eda_agent.schematic_project import stage_schematic_project
from eda_agent.spec import DesignError
from test_native_library import supplier_export
from test_sourcing import candidate, reply


REFS = [f"R{i}" for i in range(1, 9)]
PRIMARY = "RT0603BRD0780K6L"
ALTS = [("RT0603WRD0780K6L", "C1716605"), ("PTFR0603B80K6N9", "C2849087")]
CODES = ["C110074", "C95204", "C14663", "C14858", "C559769", "C861508", "C3656802"]
PART = dict(refs=REFS, mpn=PRIMARY, lcsc_part="C861568", datasheet_url="https://example.org/fixture.pdf",
            ratings="fixture: 80.6 kΩ", pin_mapping="1, 2", package_and_pads="0603")
CONFIRM = dict(block="frontend", part=PART)


def previous():
    prefix = ", ".join(REFS) + " · "
    gaps = [dict(mpn=PRIMARY, kind="other", already_accepted=CODES[:5],
                 requirement=prefix + PRIMARY + " 缺少立创料号，无完整型号对应的本地候选；请核对完整订货型号和封装")]
    for mpn, code in ALTS:
        gaps.append(dict(mpn=mpn, kind="other", already_accepted=CODES,
                         requirement=prefix + f"{code} 导入验证失败（见 reports/easyeda2kicad-{code}.log）：easyeda2kicad 退出码 1"))
    finding = "；".join([f"缺件 {i + 1} 未收到对应的新增或修正物料证据：{gap['mpn']}"
                       for i, gap in enumerate(gaps[:2])] + [gaps[2]["requirement"]])
    return dict(status="failed", failed_stage="resolve_block_materials", block_queue=["frontend"],
                block_records={"frontend": dict(codes=CODES, materials_attempt=5, materials_revision_start=5,
                                                 materials_findings=[finding], pending_materials=gaps)})


class MaterialSlotTests(unittest.TestCase):
    def test_three_legacy_failures_one_exact_reimport_eight_parts_on_each_of_four_copies(self):
        state = previous()
        parent = deepcopy(state)
        sourcing.bind_confirmation(state, dict(block="frontend", part=dict(PART, refs=REFS[::-1])))
        state.pop("status")
        state.pop("failed_stage")
        out = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {"EDA_KICAD_PARTS_DIR": str(out / "shared"), "EDA_LCSC_CACHE": ""}))
        project = stage_schematic_project("demo", out, None)
        (out / "reports").mkdir()
        library = workflow.Library(out, None)
        materials = MaterialLibrary(out, library, include_3d=False)
        for code in CODES:
            with patch("eda_agent.materials.subprocess.run", side_effect=supplier_export(mpn="fixture-" + code)):
                materials.register(materials.import_part(code))
        plan = BlockPlan.model_validate({"interface": "fixture", "decisions": [], "blocks": [
            dict(id="frontend", title="frontend", scope="fixture", shared=[], copies=4, first_channel=1, channels_per_copy=4)]})
        state.update(inputs=workflow.RunInputs("demo", out, task="16 channels", autonomy=3, schematic_only=True),
                     artifacts={}, schematic_project=project, snapshot=project.snapshot(), library=library,
                     materials=materials, block_plan=plan.model_dump(), max_schematic_rounds=5,
                     agent_backends={"schematic_design": object()},
                     schematic_design={"materials": {code: {"mpn": "fixture-" + code} for code in CODES}})
        with (patch.object(workflow, "source_block", side_effect=AssertionError("no AI echo")),
              patch("eda_agent.materials.subprocess.run", side_effect=supplier_export(mpn=PRIMARY)) as supplier):
            state.update(workflow.resolve_block_materials(state))
        supplier.assert_called_once()
        self.assertEqual(state["block_action"], "drawing")
        record = state["block_records"]["frontend"]
        self.assertEqual(record["pending_materials"], [])
        self.assertEqual(record["materials_findings"], [])
        self.assertEqual(record["codes"], CODES + ["C861568"])
        self.assertEqual([(a["mpn"], a["lcsc_part"]) for a in record["material_candidate_observations"]], ALTS)
        self.assertEqual(record["material_confirmations"][0]["minimum_placements"], 8)
        self.assertEqual(parent, previous())

        def drawing(duplicate):
            # Local designators may be renumbered. Units are not additional physical components.
            parts = [dict(ref=f"R{i+10}", part="C861568", value="80.6k", x=40+25*i, y=75, rotation=0) for i in range(8)]
            if duplicate:
                parts[-1] = dict(parts[0], unit=2)
            return BlockReply.model_validate(dict(summary="fixture", missing_materials=[], drawing=dict(
                placements=parts, nets=[], no_connects=[[p["ref"], n] for p in parts for n in ("1", "2")])))

        with patch.object(workflow, "draw_block", side_effect=[drawing(True), drawing(False)]):
            state.update(workflow.draw_function_block(state))
            self.assertIn("实际 7 个", state["block_records"]["frontend"]["drawing_findings"][0])
            self.assertFalse((out / "blocks/frontend-01.kicad_sch").exists())
            state.update(workflow.draw_function_block(state))
        refs = state["block_records"]["frontend"]["references"]
        self.assertEqual([len(mapping) for mapping in refs.values()], [8] * 4)
        self.assertEqual(len({ref for mapping in refs.values() for ref in mapping.values()}), 32)

    def test_live_different_type_failures_track_refs_without_parsing_prose_or_changing_model(self):
        record = {"codes": [], "pending_materials": []}
        for code, mpn, refs in [("", "U-ORIGINAL", ["U1", "U2"]), ("C999", "U-OTHER", ["U2", "U1"])]:
            item = candidate(code, mpn, "https://example.org/fixture.pdf").model_copy(update={"refs": refs})
            failure = sourcing.candidate_failure(item, "fixture: provider rejected candidate")
            context = dict(block={"scope": "fixture"}, task="fixture", findings=[], requested=[], verified_parts={})
            context.update(sourcing.recovery_context(record, context, {}))
            errors = sourcing.reconcile_gaps(record, context, reply(item), {}, None, [failure], set())
            self.assertTrue(errors)
        self.assertEqual([g["mpn"] for g in record["pending_materials"]], ["U-ORIGINAL"])
        self.assertEqual(record["pending_materials"][0]["candidate_refs"], ["U1", "U2"])
        self.assertEqual(record["material_candidate_observations"][0]["mpn"], "U-OTHER")
        # Distinct submissions of the same MPN for another, even overlapping, set stay distinct.
        for refs in (["U2", "U3"], ["U4"]):
            item = item.model_copy(update={"mpn": "U-ORIGINAL", "refs": refs})
            context.update(sourcing.recovery_context(record, context, {}))
            sourcing.reconcile_gaps(record, context, reply(item), {}, None,
                                    [sourcing.candidate_failure(item, "failed")], set())
        self.assertEqual(len(record["pending_materials"]), 3)

    def test_corrected_catalog_identity_keeps_later_document_failure_on_same_slot(self):
        from eda_agent.schematic_blocks import MaterialReply
        for code, refs, expected in (("C222", ["J1"], True),
                                      ("C333", ["J1"], False), ("C222", ["J1", "J2"], False)):
            with self.subTest(code=code, refs=refs):
                part = candidate("C222", "GENERIC-HEADER-04", "https://example.org/first.pdf")
                part = part.model_copy(update={"refs": ["J1"]})
                identity = sourcing.candidate_failure(part, "catalog identity did not match the report")
                record = {"codes": [], "pending_materials": sourcing.material_gaps([identity], {}, [])}
                context = dict(block={"scope": "fixture"}, task="", findings=[], requested=[], verified_parts={})
                context.update(sourcing.recovery_context(record, context, {}))
                corrected = part.model_copy(update={"lcsc_part": code, "refs": refs,
                                                  "datasheet_url": "https://example.org/catalog"})
                failure = sourcing.candidate_failure(corrected, "original document missing", document_failure=True)
                response = MaterialReply.model_validate({"reuse": [], "materials": [corrected.model_dump()],
                                                        "missing": [], "resolutions": []})
                self.assertTrue(sourcing.reconcile_gaps(record, context, response, {}, None, [failure], set()))
                owner = record["pending_materials"][0]
                self.assertEqual(owner["requirement"], identity.requirement)
                self.assertEqual(owner["candidate_code"], "C222")
                self.assertEqual(owner.get("document_failure_candidate") is not None, expected)
                if expected:
                    self.assertEqual(owner["document_failure_candidate"], corrected.model_dump())
                    self.assertEqual(len(record["pending_materials"]), 1)

    def test_failed_cad_can_use_linked_unpinned_compatible_header_only(self):
        from eda_agent.schematic_blocks import MaterialReply
        shape = "1x5P single-row male through-hole header, 2 mm pitch"
        old = candidate("C222", "OLD-HEADER-05", "https://example.org/old.pdf").model_copy(update={
            "refs": ["J4", "J5"], "ratings": "2 A 100 V; " + shape, "package_and_pads": shape})
        new = old.model_copy(update={"lcsc_part": "C333", "mpn": "NEW-HEADER-05",
                                    "ratings": "3 A 150 V; " + shape})
        response = MaterialReply.model_validate({"reuse": ["C333"], "materials": [], "missing": [],
             "resolutions": [{"gap": 1, "lcsc_part": "C333", "basis": "same two unkeyed physical ports"}]})
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        fp = root / "header.kicad_mod"
        def write_fp(pitch):
            fp.write_text("(footprint mock " + "".join(
                f'(pad "{i+1}" thru_hole circle (at 0 {pitch*i}))' for i in range(5)) + ")", encoding="utf-8")
        class Part(SimpleNamespace):
            def matches_mpn(self, mpn):
                return mpn == self.mpn
        part = Part(mpn=new.mpn, footprint_path=fp, symbol=[])
        pins = [dict(number=str(i+1), type="passive", style=0) for i in range(5)]
        self.enterContext(patch.object(sourcing, "symbol_pins", return_value=pins))
        for scenario in ("compatible", "document_failure", "document_locked", "task_mpn", "task_code", "partial_slot", "wrong_geometry",
                         "wrong_gender", "low_rating", "usage_is_not_rating", "already_accepted", "no_cad_failure", "saved"):
            with self.subTest(scenario=scenario):
                write_fp(2.5 if scenario == "wrong_geometry" else 2.0)
                orig = sourcing.candidate_failure(old, "fixture: import validation failed",
                                                  cad_failure=scenario not in {"no_cad_failure", "document_failure", "document_locked"},
                                                  document_failure=scenario in {"document_failure", "document_locked"})
                rec = {"codes": ["C333"], "pending_materials": sourcing.material_gaps(
                       [orig], {}, ["C333"] if scenario == "already_accepted" else [])}
                if scenario == "saved":
                    rec["sheets"] = ["power.kicad_sch"]
                ev = new.model_dump()
                if scenario == "partial_slot":
                    ev["refs"] = ["J4"]
                if scenario == "wrong_gender":
                    for key in ("ratings", "package_and_pads"):
                        ev[key] = ev[key].replace("male", "female")
                if scenario == "low_rating":
                    ev["ratings"] = ev["ratings"].replace("3 A", "1 A")
                if scenario == "usage_is_not_rating":
                    ev["ratings"] = ev["ratings"].replace("150 V", " ; used at 100 V in this application ;")
                ctx = dict(task={"task_mpn": "Use OLD-HEADER-05.", "task_code": "must use C222", "document_locked":"must use C222"}.get(scenario, ""),
                           block={"scope":"same physical connectors"}, findings=[], requested=[],
                           verified_parts={"C333": ev})
                ctx.update(sourcing.recovery_context(rec, ctx, {}))
                errs = sourcing.reconcile_gaps(rec, ctx, response, {}, SimpleNamespace(parts={"C333":part}), [], set())
                accepted = scenario in {"compatible", "document_failure"}
                self.assertEqual(not errs, accepted)
                self.assertEqual(bool(rec.get("cad_candidate_replacements")), accepted)
                if scenario == "usage_is_not_rating":
                    self.assertIn("100 V", errs[0])
                if scenario == "document_failure":
                    self.assertEqual(rec["cad_candidate_replacements"][0]["failed_gate"], "manufacturer_document")

    def test_exact_recovery_retains_original_sku_and_checks_full_slot(self):
        original = candidate("C6186", "AMS1117-3.3", "http://ams.invalid/ds1117.pdf").model_copy(update={"refs": ["U2"]})
        swd = candidate("C999", "SWD-ORIGINAL", "https://manufacturer.invalid/swd.pdf").model_copy(
            update={"refs": ["CN_SWD"]})
        gaps = sourcing.material_gaps([
            sourcing.candidate_failure(original, "insecure document", document_failure=True),
            sourcing.candidate_failure(swd, "CAD unavailable", cad_failure=True),
        ], {}, [])
        direct = sourcing.exact_recovery_candidates(gaps)
        self.assertEqual([p.lcsc_part for p in direct], ["C6186"])
        self.assertIn("productCode=C6186", direct[0].datasheet_url)
        self.assertEqual(direct[0].refs, ["U2"])
        self.assertEqual([p.lcsc_part for p in sourcing.exact_recovery_candidates(gaps, retry_import=True)],
                         ["C6186", "C999"])
        self.assertFalse(sourcing.exact_recovery_candidates([*gaps, gaps[0]]))

        from eda_agent.schematic_blocks import MaterialReply
        response = MaterialReply.model_validate({
            "reuse": ["C999"], "materials": [], "missing": [],
            "resolutions": [{"gap": 1, "lcsc_part": "C999", "basis": "same supplier SKU"}]})
        for refs, code, passes in ((["CN_SWD"], "C999", True), (["CN_BOOT"], "C999", False),
                                   (["CN_SWD", "CN_SWD"], "C999", False), (["CN_SWD"], "C998", False)):
            class Part(SimpleNamespace):
                def matches_mpn(self, mpn):
                    return mpn == self.mpn
            rec = {"codes": [code], "pending_materials": [gaps[1]]}
            ctx = dict(task="", block={"scope":"fixture"}, requested=[], findings=[],
                       verified_parts={code: {**swd.model_dump(), "refs": refs}})
            ctx.update(sourcing.recovery_context(rec, ctx, {}))
            findings = sourcing.reconcile_gaps(rec, ctx, response, {},
                                            SimpleNamespace(parts={code: Part(mpn=swd.mpn)}), [], set())
            self.assertEqual(not findings, passes)
            self.assertEqual(not rec["pending_materials"], passes)
            if passes:
                self.assertEqual(rec["material_resolutions"][0]["resolution_type"], "exact_identity")

    def test_imported_alternative_explains_nonacceptance_instead_of_missing(self):
        old = candidate("C200", "OLD-LDO", "https://manufacturer.invalid/old.pdf").model_copy(update={"refs": ["U2"]})
        new = old.model_copy(update={"lcsc_part": "C201", "mpn": "NEW-LDO"})
        from eda_agent.schematic_blocks import MaterialReply
        response = MaterialReply.model_validate({
            "reuse": ["C201"], "materials": [], "missing": [],
            "resolutions": [{"gap": 1, "lcsc_part": "C201", "basis": "electrical role claim without proof"}]})
        rec = {"codes": ["C201"], "pending_materials": sourcing.material_gaps([
            sourcing.candidate_failure(old, "document", document_failure=True)], {}, [])}
        ctx = dict(task="", block={"scope": "fixture"}, requested=[], findings=[], verified_parts={"C201": new.model_dump()})
        ctx.update(sourcing.recovery_context(rec, ctx, {}))
        class Part(SimpleNamespace):
            def matches_mpn(self, mpn):
                return mpn == self.mpn
        messages = sourcing.reconcile_gaps(rec, ctx, response, {},
            SimpleNamespace(parts={"C201": Part(mpn="NEW-LDO")}), [], set())
        self.assertIn("候选 C201 未验收", messages[0])
        self.assertIn("器件工况", messages[0])
        self.assertTrue(rec["pending_materials"])
        self.assertFalse(rec.get("material_resolutions"))

    def test_ref_or_model_drift_cannot_confirm_or_clear_a_distinct_need(self):
        for patch_data in (dict(refs=REFS[:-1]), dict(refs=REFS + ["R9"]), dict(refs=REFS + ["R1"]),
                           dict(refs=["R1-R8"]), dict(mpn=ALTS[0][0], lcsc_part=ALTS[0][1])):
            with self.subTest(patch_data=patch_data), self.assertRaises(DesignError):
                sourcing.bind_confirmation(previous(), dict(block="frontend", part={**PART, **patch_data}))
        for pinned in (ALTS[0][0].lower(), ALTS[1][1]):
            with self.subTest(task=pinned), self.assertRaises(DesignError):
                sourcing.bind_confirmation(previous(), CONFIRM, task="必须使用 " + pinned)
        for case in ("partial", "disjoint", "duplicate", "unknown", "explicit", "accepted", "different_kind", "substitution"):
            state = previous()
            record = state["block_records"]["frontend"]
            other = record["pending_materials"][1]
            if case in {"partial", "disjoint", "duplicate", "unknown"}:
                prefix = {"partial": "R1, R2", "disjoint": "R9", "duplicate": "R1, R1", "unknown": "R1–R8"}[case]
                other["requirement"] = other["requirement"].replace(", ".join(REFS), prefix)
            elif case == "explicit":
                other["candidate_refs"] = []
            elif case == "accepted":
                record["codes"] = [*CODES, ALTS[0][1]]
            elif case == "different_kind":
                other["kind"] = "capacitor"
            else:
                other["substitution"] = {"mpn": ALTS[0][0]}
            sourcing.bind_confirmation(state, CONFIRM)
            context = dict(task="", findings=[record["materials_findings"][0] + "；独立的未解决问题"], verified_parts={})
            sourcing.complete_confirmation(record, context, record.pop("pending_confirmation"), 6)
            with self.subTest(case=case):
                self.assertEqual(record["pending_materials"], [other])
                self.assertEqual(record["materials_findings"], [f"缺件 2 未收到对应的新增或修正物料证据：{ALTS[0][0]}；独立的未解决问题"])
