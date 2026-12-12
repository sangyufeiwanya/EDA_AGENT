"""Never publish an unchecked bulk re-render of previously saved functional blocks."""

import tempfile
import unittest
from collections import Counter
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from unittest.mock import MagicMock, patch

from eda_agent import schematic_replay as replay, sexp, web, workflow
from eda_agent.kicad import CheckResult, KiCad, find_tools, write_project
from eda_agent.library import Library
from eda_agent.materials import ImportedPart, MaterialLibrary
from eda_agent.net_partition import exported_partition_findings
from eda_agent.schematic_blocks import BlockPlan, BlockReply, commit_block, drawing_digest
from eda_agent.schematic_drawing import CompactDrawing
from eda_agent.schematic_project import stage_schematic_project
from eda_agent.spec import DesignError


def old_stubs(anchors, _drawing, _refs):
    return {pin: (sexp.mm(x+5.08*dx), sexp.mm(y+5.08*dy))
            for pin, ((x, y), (dx, dy)) in anchors.items()}


class GeometryReplayTests(unittest.TestCase):
    def setUp(self):
        try:
            executable, root = find_tools(None, None)
        except DesignError as error:
            self.skipTest(str(error))
        out = self.output = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        kicad = self.kicad = KiCad(executable, out, root)
        project = self.project = stage_schematic_project("fixture", out, None)
        inputs = workflow.RunInputs("fixture", out, task="fixture", autonomy=3, schematic_only=True)
        write_project(out/"fixture.kicad_pro", inputs.rules, project.roots)
        library = Library(root, None, kicad)
        materials = MaterialLibrary(out, library)
        sym = sexp.parse("""(symbol "TwoPin" (in_bom yes) (on_board yes)
            (symbol "TwoPin_1_1"
                (pin passive line (at -5.08 0 0) (length 2.54) (name "~") (number "1"))
                (pin passive line (at 5.08 0 180) (length 2.54) (name "~") (number "2"))))""")
        part = ImportedPart("C1", "fixture", "fixture:TwoPin", "fixture:Test", sym,
                            out/"fixture.kicad_sym", out/"fixture.kicad_mod", Counter())
        materials.parts["C1"] = part
        materials.register(part)
        plan = BlockPlan.model_validate({"interface": "power", "decisions": [], "blocks": [
            dict(id=key, title=key, scope="fixture", shared=["+VA5", "GND"], copies=count,
                 channels_per_copy=1, first_channel=1) for key, count in (("supply", 2), ("peer", 1))]})
        snapshot = project.snapshot()
        records = {}
        for block in plan.blocks:
            close = block.id == "supply"
            d = CompactDrawing.model_validate({
                "placements": [dict(ref=ref, x=x, y=129.54, rotation=0, part="C1", value="1uF")
                               for ref, x in [("C14", 80.01), ("C15", 100.33 if close else 140.97)]],
                "nets": [dict(name="+VA5", shared=True, pins=[["C14", "1"], ["C15", "1"]]),
                         dict(name="GND", shared=True, pins=[["C14", "2"], ["C15", "2"]])],
                "no_connects": [], "power_flags": ["GND"] if close else []})
            with patch("eda_agent.schematic_drawing._stub_ends", side_effect=old_stubs):
                snapshot, refs = commit_block(project, snapshot, plan, block, d, materials)
            records[block.id] = dict(status="saved", sheets=list(refs), references=refs, codes=["C1"],
                                     drawing_attempt=4, drawing_response=3, normalized_pin_edges=3,
                                     drawing_digest=drawing_digest(d), sheet_digests={
                                         f: sha256(snapshot.files[Path(f)].source.encode()).hexdigest() for f in refs})
            path = out/"reports"/"blocks"/block.id/"drawing-03.canonical.json"
            path.parent.mkdir(parents=True)
            path.write_text(BlockReply(drawing=d, summary="fixture", missing_materials=[]).model_dump_json())
        self.state = dict(inputs=inputs, schematic_project=project, snapshot=snapshot,
                          library=library, kicad=kicad, materials=materials,
                          schematic_design={"materials": {"C1": {"mpn": "fixture"}}}, erc={"passed": True},
                          block_queue=[], block_plan=plan.model_dump(), block_records=records,
                          artifacts=dict(project="fixture.kicad_pro", schematic=project.primary.as_posix(),
                                         erc_report="old", schematic_pdf="old", netlist="old", visual_review="old"))
        self.paths = [out / f for f in records["supply"]["sheets"]]
        self.before = self.files()

    def files(self):
        return {p: p.read_bytes() for p in self.output.rglob("*.kicad_sch")}

    def test_real_false_erc_pass_is_blocked_then_only_shorting_pages_change(self):
        cli = self.kicad
        with patch.object(cli, "check", return_value=CheckResult("fixture", 0, 0, {})):
            bad = workflow.verify_schematic(self.state)
            self.assertEqual(bad["status"], "failed")
            self.assertIn("意外合并", (self.output/bad["artifacts"]["net_partition"]).read_text(encoding="utf-8"))
            with patch.object(MaterialLibrary, "audit", return_value=[]), patch.object(workflow, "draw_block") as draw:
                result = workflow.review_schematic(self.state)
            draw.assert_not_called()
            self.assertNotIn("status", result, result.get("reason"))
            self.assertIsNone(result["erc"])
            self.assertFalse({"erc_report", "schematic_pdf", "netlist", "visual_review"} & result["artifacts"].keys())
            self.assertEqual(result["snapshot"].pages, self.state["snapshot"].pages)
            after = self.files()
            self.assertCountEqual([p for p in self.before if self.before[p] != after[p]], self.paths)
            prior, new = self.state["block_records"]["supply"], result["block_records"]["supply"]
            for key in ("drawing_attempt", "drawing_response", "drawing_digest", "references"):
                self.assertEqual(prior[key], new[key])
            self.assertEqual(new["geometry_replay"]["previous_sheet_digests"], prior["sheet_digests"])
            self.assertEqual(new["geometry_replay"]["changed_sheets"], prior["sheets"])
            active = {**self.state, **result}
            self.assertEqual(replay.replay_geometry(active), {})
            checked = workflow.verify_schematic(active)
            self.assertNotIn("status", checked, checked.get("reason"))
            self.assertEqual(exported_partition_findings(active, self.output/checked["artifacts"]["netlist"]), [])

    def test_missing_trust_changed_disk_or_bad_draft_never_overwrites_the_page(self):
        state = self.state
        self.assertFalse(replay.replay_geometry({**state, "block_queue": ["peer"]}))
        self.assertFalse(replay.replay_geometry({**state, "inputs": replace(state["inputs"], schematic=self.paths[0])}))
        row = state["block_records"]["supply"]
        for patching in (patch.dict(row, drawing_digest="stale"), patch.dict(row, sheet_digests={}),
                         patch.object(replay.pin_contracts, "check_drawing", return_value={"U1": {"errors": ["wrong"]}})):
            with patching:
                self.assertNotIn("snapshot", replay.replay_geometry(state))
                self.assertEqual(self.before, self.files())
        self.paths[1].write_bytes(self.before[self.paths[1]] + b"\n")
        changed = self.files()
        with self.assertRaisesRegex(DesignError, "拒绝覆盖"):
            replay.replay_geometry(state)
        self.assertEqual(changed, self.files())

    def test_staged_partition_failure_and_late_io_failure_leave_both_originals_intact(self):
        with patch.object(replay, "exported_partition_findings", return_value=[("", "fixture fault", False)]):
            with self.assertRaisesRegex(DesignError, "fixture fault"):
                replay.replay_geometry(self.state)
        self.assertEqual(self.before, self.files())
        real_replace = Path.replace
        def fail_second(source, target):
            if target == self.paths[1]:
                raise OSError("fixture: target locked")
            return real_replace(source, target)
        with patch.object(Path, "replace", fail_second), self.assertRaisesRegex(OSError, "target locked"):
            replay.replay_geometry(self.state)
        self.assertEqual(self.before, self.files())
        self.assertFalse(any(self.output.glob(".redraw-*")))

    def test_late_web_retry_must_revisit_legacy_render_and_role_checks(self):
        for stage in ("verify_schematic", "preview_schematic", "gate_schematic"):
            job = MagicMock(retry_stage=stage)
            with self.subTest(stage=stage), patch.object(web, "restore_state", return_value=self.state), \
                    patch.object(web, "build_workflow") as build:
                web.run_workflow_job(job, self.state["inputs"])
                build.assert_called_once_with("review_schematic")
