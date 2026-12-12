"""Real KiCad ERC on the saved topology with deterministic synthetic supplier files."""

import json
import os
import subprocess
import tempfile
import unittest
from copy import deepcopy
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

from eda_agent import erc_reconcile as erc, workflow
from eda_agent.kicad import KiCad, find_tools, write_project
from eda_agent.library import Library
from eda_agent.materials import MaterialLibrary
from eda_agent.net_partition import exported_partition_findings
from eda_agent.schematic_blocks import (BlockPlan, BlockReply, accepted_drawing, commit_block, drawing_digest,
                                         review_block_drawings)
from eda_agent.schematic_drawing import CompactDrawing, symbol_pins
from eda_agent.schematic_project import stage_schematic_project
from eda_agent.spec import DesignError
from eda_agent.workflow_checkpoints import capture_state, restore_state


CAP, JACK = "C559769", "C700001"
PARTS = {**erc.DEVICES, JACK: ("fixture_jack", 2)}
POWER = {"VIN_24V", "GND", "+5V", "+3V3", "+VA5", "REF25"}


def supplier(args, **kwargs):
    base = Path(args[args.index("--output") + 1])
    code = args[args.index("--lcsc_id") + 1]
    mpn, count = PARTS[code]
    prefix = {CAP: "C", erc.VCAP: "C", erc.COIL: "L", erc.BEAD: "FB", JACK: "J"}.get(code, "U")
    names = {erc.MCU: {49: "VCAP_1", 73: "VCAP_2", 21: "VREF+", 22: "VDDA"},
             erc.PUMP: {2: "IN"}, erc.AMP: {1: "OUTA"}}.get(code, {})
    roles = {erc.MCU: {49: "power_in", 73: "power_in", 21: "power_in", 22: "power_in"},
             erc.PUMP: {2: "power_in"}, erc.AMP: {1: "output"}}.get(code, {})
    pins = "".join(f'(pin {roles.get(i, "passive")} line (at {25.4*((i-1)//25)} {2.54*((i-1)%25):.2f} 0) '
                    f'(length 2.54) (name "{names.get(i, str(i))}") (number "{i}"))' for i in range(1, count+1))
    base.with_suffix(".kicad_sym").write_text(
        f'(kicad_symbol_lib (version 20251024) (symbol "Part" (property "Reference" "{prefix}") (property "MPN" "{mpn}") '
        f'(property "LCSC Part" "{code}") (property "Footprint" "lcsc_{code}:Fixture") '
        f'(symbol "Part_0_1" {pins})))', encoding="utf-8")
    folder = base.with_suffix(".pretty")
    folder.mkdir(exist_ok=True)
    pads = "".join(f'(pad "{i}" smd rect (at 0 {i*2.54}) (size 2 2))' for i in range(1, count+1))
    (folder / "Fixture.kicad_mod").write_text(
        f'(footprint "Fixture" (property "LCSC Part" "{code}") {pads})', encoding="utf-8")
    return subprocess.CompletedProcess(args, 0, b"ok")


def draw(parts, networks, flags):
    nets = [dict(name=name, shared=name in POWER, pins=[tuple(t.split(".")) for t in eps.split()])
            for name, eps in networks.items()]
    used = {e for n in nets for e in n["pins"]}
    placements, nc = [], []
    for i, (ref, code) in enumerate(parts.items()):
        mpn, count = PARTS[code]
        placements.append(dict(ref=ref, part=code, value=mpn, x=35 if i == 0 else 114+i*18, y=105, rotation=0))
        nc.extend((ref, str(p)) for p in range(1, count+1) if (ref, str(p)) not in used)
    return CompactDrawing(placements=placements, nets=nets, no_connects=nc, power_flags=flags)


class ERCReconciliationTests(unittest.TestCase):
    def setUp(self):
        self.out = out = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {"EDA_KICAD_PARTS_DIR": str(out / ".shared"), "EDA_LCSC_CACHE": ""}))
        try:
            exe, libpath = find_tools(None, None)
        except DesignError as error:
            self.skipTest(str(error))
        self.project = project = stage_schematic_project("fixture", out, None)
        tool = KiCad(exe, out, libpath)
        lib = Library(libpath, None, tool)
        self.mat = mat = MaterialLibrary(out, lib, include_3d=False)
        self.drawings = {
            "entry": draw({"J1": JACK}, {"VIN_24V": "J1.1", "GND": "J1.2"}, ["VIN_24V"]),
            "convert": draw({"U1": erc.BUCK, "L1": erc.COIL, "U2": erc.LDO},
                  {"VIN_24V": "U1.3 U1.2", "GND": "U1.1 U1.9 U2.1", "SW": "U1.8 L1.1",
                   "+5V": "L1.2 U2.3", "+3V3": "U2.2 U2.4"}, ["+3V3"]),
            "quiet": draw({"U3": erc.PUMP, "FB1": erc.BEAD, "U4": erc.REF, "U5": erc.AMP,
                           "C14": CAP, "C15": CAP, "C24": CAP},
                  {"+5V": "FB1.1", "+VA5": "FB1.2 U3.2 U4.2 U5.8", "GND": "U3.4 U4.4 U5.4 C15.2 C24.2",
                   "CFLY_P": "U3.5 C14.1", "CFLY_N": "U3.3 C14.2", "-VA5": "U3.1 C15.1",
                   "VREF_RAW": "U4.6 U5.3", "REF25": "U5.1 U5.2 U5.5 C24.1", "B": "U5.6 U5.7"},
                   ["+5V", "GND", "-VA5", "REF25"]),
            "control": draw({"U6": erc.MCU, "FB2": erc.BEAD, "C27": erc.VCAP, "C28": erc.VCAP, "C37": CAP},
                  {"+3V3": "U6.50 FB2.1", "VDDA": "U6.21 U6.22 FB2.2 C37.1", "GND": "U6.20 U6.99 C27.2 C28.2 C37.2",
                   "VCAP_1": "U6.49 C27.1", "VCAP_2": "U6.73 C28.1"}, []),
            "readout": draw({"U39": "C575544", "C130": CAP},
                  {"REF25": "U39.42 C130.1", "GND": "U39.2 U39.34 C130.2", "+VA5": "U39.1 U39.37 U39.38 U39.48"}, []),
        }
        self.plan = plan = BlockPlan.model_validate({"interface": "fixture", "decisions": [], "blocks": [
            dict(id=k, title=k, scope=k, shared=[n.name for n in d.nets if n.shared],
                 copies=1, first_channel=1, channels_per_copy=1) for k, d in self.drawings.items()]})
        records, snapshot = {}, project.snapshot()
        with patch("eda_agent.materials.subprocess.run", side_effect=supplier):
            for d in self.drawings.values():
                for p in d.placements:
                    mat.register(mat.import_part(p.part))
        for b in plan.blocks:
            d = self.drawings[b.id]
            file = f"blocks/{b.id}-01.kicad_sch"
            snapshot, refs = commit_block(project, snapshot, plan, b, d, mat, previous_refs={
                file: {p.ref: p.ref for p in d.placements}})
            folder = out / "reports/blocks" / b.id
            folder.mkdir(parents=True)
            (folder / "drawing-01.json").write_text(BlockReply(drawing=d, missing_materials=[],
                summary="fixture").model_dump_json(), encoding="utf-8")
            records[b.id] = dict(status="saved", drawing_response=1, drawing_attempt=1, renderer_revision=2,
                codes=[p.part for p in d.placements], references=refs, sheets=[file], drawing_digest=drawing_digest(d),
                sheet_digests={file: sha256(snapshot.files[Path(file)].source.encode()).hexdigest()})
        self.state = dict(inputs=workflow.RunInputs("fixture", out, autonomy=3, schematic_only=True), kicad=tool,
                          project_initialized=True, block_plan=plan.model_dump(), block_records=records, materials=mat,
                          library=lib, snapshot=snapshot, schematic_project=project, block_queue=[],
                          schematic_design={"materials": {c: dict(mpn=p.mpn) for c, p in mat.parts.items()}},
                          artifacts={"schematic": project.primary.as_posix(), "netlist": "stale.xml"})
        write_project(out / "fixture.kicad_pro", self.state["inputs"].rules, project.roots)
        workflow.write_library_tables(self.state, snapshot)
        self.pages = review_block_drawings(out, plan, records, snapshot)

    def test_audit_versions_bind_source_and_do_not_overwrite_identical_replays(self):
        action = [{"file": "blocks/control-01.kicad_sch", "action": "filtered_supply"}]
        physical = self.state["snapshot"]
        first, evidence = erc._next_audit(self.out, physical, action)
        old = self.out / first
        old.write_text("archived evidence", encoding="utf-8")
        repeated, same_evidence = erc._next_audit(self.out, physical, action)
        self.assertTrue(repeated.endswith("-02.json"))
        self.assertEqual(evidence, same_evidence)
        changed = replace(physical, files={p: replace(s, source=s.source+"\n") for p, s in physical.files.items()})
        later, new_evidence = erc._next_audit(self.out, changed, action)
        self.assertNotIn(later, {first, repeated})
        self.assertNotEqual(evidence, new_evidence)
        self.assertEqual(old.read_text(encoding="utf-8"), "archived evidence")

    def test_replay_actual_erc_errors_atomic_scope_and_resume(self):
        state = self.state
        originals = {p: p.read_bytes() for p in self.out.glob("reports/blocks/*/drawing-01.json")}
        raw = self.mat.parts[erc.MCU].symbol_path
        originals[raw] = raw.read_bytes()
        originals[self.mat.parts[erc.MCU].footprint_path] = self.mat.parts[erc.MCU].footprint_path.read_bytes()
        before = state["kicad"].check("erc", self.out / self.project.primary)
        self.assertEqual(before.errors, 5, before)
        update = workflow._erc_metadata(state, "review_schematic")
        self.assertIn("snapshot", update, update.get("reason"))
        self.assertNotIn("netlist", update["artifacts"])
        merged = {**state, **update}
        self.assertFalse(erc.reconcile(merged))
        for p, data in originals.items():
            self.assertEqual(p.read_bytes(), data)
        audit = json.loads((self.out/update["artifacts"]["erc_reconciliation"]).read_text(encoding="utf-8"))
        self.assertEqual(audit["reviewed"]["errors"], 0)
        self.assertEqual(set(audit["sheets"]), {"blocks/quiet-01.kicad_sch", "blocks/control-01.kicad_sch"})
        self.assertEqual({(a["ref"], a["pins"][0]) for a in audit["changes"]},
                         {("U6","49"), ("U6","73"), ("U6","21"), ("U3","2"), ("U5","1")})
        restored = restore_state(capture_state(merged), state["inputs"])
        self.assertFalse(erc.reconcile(restored))
        self.assertEqual(state["kicad"].check("erc", self.out / self.project.primary).errors, 0)
        xml = state["kicad"].export_netlist(self.out/self.project.primary)
        self.assertFalse(exported_partition_findings(restored, xml))
        roles = {p["number"]: p["type"] for p in symbol_pins(restored["materials"].parts[erc.MCU])}
        self.assertEqual({p for p in roles if roles[p] == "power_out"}, {"49", "73"})
        for block in self.plan.blocks:
            d = accepted_drawing(self.out, block, restored["block_records"][block.id])
            self.assertEqual(d.nets, self.drawings[block.id].nets)
            self.assertEqual(d.no_connects, self.drawings[block.id].no_connects)
            if block.id == "control":
                self.assertEqual(d.power_flags, ["VDDA"])
            if block.id == "quiet":
                self.assertEqual(set(d.power_flags), {"+5V", "GND", "-VA5", "+VA5"})

    def graph(self, change=None, **replacements):
        pages = deepcopy(self.pages)
        if change:
            change(pages)
        mat = replace_parts(self.mat, replacements) if replacements else self.mat
        return {(a["action"], a["ref"]) for a in erc._Circuit(pages, mat).proposals()}

    def test_real_alternate_orientation_and_mixed_supply_loads(self):
        def edit(pages):
            analog = pages["blocks/quiet-01.kicad_sch"]
            for ref, code, pin in [("U71", "C3656802", "16"), ("U80", "C110074", "8")]:
                analog["placements"].append(dict(ref=ref, part=code))
                next(n for n in analog["nets"] if n["name"] == "+VA5")["pins"].append([ref, pin])
            for page in pages.values():
                for n in page["nets"]:
                    if n["name"] == "VDDA":
                        n["name"] = "SensorBias"
                    for endpoint in n["pins"]:
                        if endpoint[0] in {"FB1", "FB2", "L1", "C28"}:
                            endpoint[1] = "1" if endpoint[1] == "2" else "2"
        with patch("eda_agent.materials.subprocess.run", side_effect=supplier):
            for code in ("C3656802", "C110074"):
                self.mat.register(self.mat.import_part(code))
        self.assertEqual(self.graph(edit), self.graph())
        self.assertIn(("filtered_supply", "U3"), self.graph(edit))

    def test_unknown_driver_reference_mode_weak_or_wrong_supply_rejected(self):
        def move(ep, name):
            def edit(pages):
                page = next(s for s in pages.values() if any(ep in n["pins"] for n in s["nets"]))
                next(n for n in page["nets"] if ep in n["pins"])["pins"].remove(ep)
                if name:
                    next(n for n in page["nets"] if n["name"] == name)["pins"].append(ep)
            return edit
        cases = [
            ("vcap_output", "U6", ["C27", "2"], "+3V3"),
            ("vcap_output", "U6", ["C28", "1"], "VCAP_1"),
            ("vcap_output", "U6", ["U6", "99"], None),
            ("vcap_output", "U6", ["FB2", "2"], "VCAP_2"),
            ("remove_flag", "U5", ["U39", "34"], "+VA5"),
            ("remove_flag", "U5", ["U39", "1"], "REF25"),
            ("remove_flag", "U5", ["U5", "2"], "GND"),
            ("filtered_supply", "U3", ["U5", "1"], "+VA5"),
            ("filtered_supply", "U3", ["U1", "2"], "GND"),
            ("filtered_supply", "U3", ["U1", "8"], None),
            ("filtered_supply", "U6", ["U6", "22"], "+3V3"),
            ("filtered_supply", "U6", ["U2", "4"], "GND"),
            ("filtered_supply", "U6", ["U2", "3"], None),
        ]
        for kind, ref, ep, dest in cases:
            with self.subTest(pin=ep, dest=dest):
                self.assertNotIn((kind, ref), self.graph(move(ep, dest)))
        for code, what in [(erc.BEAD, "filtered_supply"), (erc.VCAP, "vcap_output"),
                           (erc.MCU, "vcap_output"), (erc.AMP, "remove_flag"), (CAP, "remove_flag")]:
            bad = replace(self.mat.parts[code], mpn="DIFFERENT")
            with self.subTest(code=code):
                self.assertNotIn(what, {a for a, _ in self.graph(**{code: bad})})

    def test_bad_receipt_and_late_write_failure_preserve_originals(self):
        state = self.state
        receipt = self.out / "reports/blocks/control/drawing-01.json"
        data = receipt.read_bytes()
        receipt.write_text("{}", encoding="utf-8")
        self.assertFalse(erc.reconcile(state))
        receipt.write_bytes(data)
        files = {p: p.read_bytes() for p in self.out.rglob("*") if p.is_file() and ".kicad-config" not in str(p)}
        with patch.object(erc, "write_block_report", side_effect=OSError("busy")):
            update = workflow._erc_metadata(state, "review_schematic")
        self.assertEqual(update.get("status"), "needs_human_review")
        self.assertIn("busy", update.get("reason", ""))
        for file, content in files.items():
            self.assertEqual(file.read_bytes(), content)
        self.assertFalse(list(self.out.glob("reports/blocks/*/*.erc.json")))
        self.assertFalse(list(self.out.glob("libraries/reviewed/*.kicad_sym")))

    def test_unexpected_erc_change_and_locked_owner_stop_publication(self):
        state = self.state
        issues = erc._issues
        def extra(snapshot, report):
            rows = issues(snapshot, report)
            if not any(h["severity"] == "error" for _, h in rows):
                rows.append(("/", {"severity": "error", "type": "pin_to_pin",
                                   "items": [{"uuid": "not-the-original-pin"}]}))
            return rows
        with patch.object(erc, "_issues", side_effect=extra):
            with self.assertRaisesRegex(DesignError, "ERC 变化"):
                erc.reconcile(state)
        state["block_records"]["quiet"]["design_revision"] = {"status": "reviewed"}
        with self.assertRaisesRegex(DesignError, "封签页"):
            erc.reconcile(state)
        for file, source in state["snapshot"].files.items():
            self.assertEqual((self.out/file).read_text(encoding="utf-8"), source.source)

    def test_repaired_markers_do_not_mask_a_subsequent_upstream_break(self):
        state = self.state
        with patch("eda_agent.workflow._template_repairs", return_value={}):
            update = workflow.verify_schematic(state)
        self.assertTrue(update.get("review_retry"), update.get("reason"))
        merged = {**state, **update}
        with patch.object(erc, "_identity", side_effect=lambda part, code: code not in {erc.COIL, erc.BUCK}):
            with self.assertRaisesRegex(DesignError, "拓扑已改变"):
                erc.reconcile(merged)
        with patch.object(erc._Circuit, "vcap", return_value=False):
            with self.assertRaisesRegex(DesignError, "VCAP"):
                erc.reconcile(merged)


def replace_parts(materials, replacements):
    from copy import copy
    result = copy(materials)
    result.parts = {**materials.parts, **replacements}
    return result
