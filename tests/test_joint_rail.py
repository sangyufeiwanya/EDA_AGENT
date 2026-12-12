"""Stage a real input + buck + inverter candidate; never publish on the strength of only one review."""

import json
import unittest
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

import test_design_revision as pair_fixture
import test_erc_reconcile as components
import test_rail_revision as rail_fixture
from eda_agent import design_revision as pair, erc_reconcile as erc, rail_revision as rail, workflow
from eda_agent.library import Library
from eda_agent.materials import MaterialLibrary
from eda_agent.schematic_blocks import Block, BlockPlan, BlockReply, accepted_drawing, commit_block, drawing_digest
from eda_agent.spec import DesignError


def combined_fixture(test):
    """Actual old independent rail + unrelated readout and 16 dual amps, before either repair is accepted."""
    q = rail_fixture.RailTests()
    test.addCleanup(q.doCleanups)
    q.setUp()
    other = pair_fixture.OTHER
    pages = {b.id: accepted_drawing(q.out, b, q.s["block_records"][b.id]) for b in q.plan.blocks
             if b.id in {"quiet", "load", "readout"}}
    pages[other] = components.draw({"U2": erc.LDO},
        {"+5V": "U2.3", "+3V3": "U2.2 U2.4", "GND": "U2.1"}, ["+3V3"])
    pages["readout"] = components.draw({"U39": "C575544", "C130": components.CAP, "C131": components.CAP},
        {"REF25": "U39.42 C130.1", "GND": "U39.2 U39.34 C130.2 C131.2",
         "+VA5": "U39.1 U39.37 U39.38 U39.48", "+3V3": "C131.1"}, [])
    t = pair_fixture.RevisionTests()
    test.addCleanup(t.doCleanups)
    t.setUp()
    t.use_profile()
    s, proposal = t.state, t.proposal
    plan = BlockPlan.model_validate(s["block_plan"])
    plan.blocks[-1].shared = ["+5V", "+3V3", "GND"]
    for k in ("quiet", "load", "readout"):
        plan.blocks.append(Block.model_validate({**plan.blocks[-1].model_dump(), "id": k, "title": k,
                                                "shared": [n.name for n in pages[k].nets if n.shared]}))
    s["block_plan"] = plan.model_dump()
    case = proposal["schematic_assumptions"]
    case["load_budget"][0].update(blocks=list(pages), basis="TPS60403 不足",
                                  sources=["https://www.ti.com/lit/ds/symlink/tps60403.pdf"])
    support = dict(basis="synthetic fixture", sources=["https://example.org/a.pdf"])
    case["prototype"] = dict(vout_min_v=4.8, ambient_max_c=30, clamp_reference=support, branches=[
        dict(kind="linear_regulator", ref="U2", output_rail="+3V3", group=1, input_budget_ma=410, load_ma=391,
             iq_ma=12, theta_ja_c_per_w=90, **support),
        dict(kind="inverting_pump", ref="U3", output_rail="-VA5", group=1, input_budget_ma=90, load_ma=58,
             source_min_v=4.75, source_max_v=5.2, running_light_ma=32, effective_r_ohm=15,
             required_magnitude_v=4.19, **support)])
    proposal["owners"][pair_fixture.SOURCE]["drawing"]["power_flags"] = ["VIN_24V"]
    buck = proposal["owners"][pair_fixture.BUCK]["drawing"]
    next(r for r in buck["placements"] if r["ref"] == "L1")["part"] = erc.COIL
    mat, known = s["materials"], s["schematic_design"]["materials"]
    mat.library.root = s["kicad"].library_root
    seed = t.root / "seed"
    cache = MaterialLibrary(seed, Library(t.root, None), include_3d=False)
    with patch("eda_agent.materials.subprocess.run", side_effect=rail_fixture.supplier):
        for code in {p.part for d in pages.values() for p in d.placements} | {erc.COIL}:
            part = mat.import_part(code)
            mat.register(part)
            known[code] = dict(lcsc_part=code, mpn=part.mpn, refs=["L1" if code == erc.COIL else "U1"],
                               ratings="fixture", pin_mapping="fixture", package_and_pads="fixture",
                               datasheet_url="https://example.org/test.pdf")
        for p in q.proposal["materials"]:
            cache.import_part(p["lcsc_part"])
    for b in plan.blocks[2:]:
        d = pages[b.id]
        name = f"blocks/{b.id}-01.kicad_sch"
        s["snapshot"], refs = commit_block(s["schematic_project"], s["snapshot"], plan, b, d, mat,
                                          previous_refs={name: {p.ref: p.ref for p in d.placements}})
        folder = t.out / "reports/blocks" / b.id
        folder.mkdir(parents=True, exist_ok=True)
        (folder/"drawing-01.json").write_text(BlockReply(drawing=d, missing_materials=[], summary="fixture").model_dump_json(),
                                              encoding="utf-8")
        page = s["snapshot"].files[Path(name)]
        s["block_records"][b.id] = dict(status="saved", codes=[p.part for p in d.placements], references=refs,
            drawing_attempt=1, drawing_response=1, sheets=[name], drawing_digest=drawing_digest(d),
            sheet_digests={name: sha256(page.source.encode()).hexdigest()})
    workflow.write_library_tables(s, s["snapshot"])
    t.snapshot = {p: (t.out/p).read_bytes() for p in s["snapshot"].files}
    return t, plan, rail.RailRevision.model_validate({**q.proposal, "finding_sha256": proposal["finding_sha256"]})


class JointRailTests(unittest.TestCase):
    def test_recompute_and_hold_for_three_page_review(self):
        t, plan, proposal = combined_fixture(self)
        seen = []

        def at_pair_gate(state, item, issue, staged, evidence, audit, folder):
            self.assertNotIn("design_revision", staged["block_records"][pair_fixture.SOURCE])
            saved = deepcopy(audit)
            for bad in (proposal.model_copy(update={"finding_sha256": "0"*64}),
                        proposal.model_copy(update={"block": "load"})):
                with self.assertRaises(DesignError), rail.prepare_regulated(state, staged, item, plan, audit, bad, folder):
                    self.fail("bad authorization accepted")
            bad = deepcopy(audit)
            bad["prototype_review"]["branches"]["U3"]["calculation"]["deficit"] = False
            with self.assertRaises(DesignError), rail.prepare_regulated(state, staged, item, plan, bad, proposal, folder):
                self.fail("tampered deficit accepted")
            with rail.prepare_regulated(state, staged, item, plan, audit, proposal, folder) as (candidate, result):
                self.assertEqual(result["status"], "staged_not_published")
                self.assertEqual(result["release_status"], "blocked")
                self.assertEqual(audit, saved)
                branches = result["prototype_review"]["branches"]
                self.assertEqual(branches["U2"], saved["prototype_review"]["branches"]["U2"])
                self.assertEqual(branches["U3"]["lcsc_part"], "C54792")
                self.assertTrue(result["prior_finding"]["calculation"]["deficit"])
                self.assertFalse(branches["U3"]["calculation"]["deficit"])
                self.assertIn("C54792", result["schematic_budget"]["downstream"]["quiet"]["packages_in_all_copies"])
                self.assertIn("TPS60403", result["original_load_group"]["basis"])
                current = result["schematic_budget"]["assumptions"]["load_budget"][0]
                self.assertIn("TPS63700", current["basis"])
                self.assertEqual(current["blocks"], result["original_load_group"]["blocks"])
                self.assertEqual(current["current_ma"], 670)
                self.assertEqual(result["calculation"]["upstream"]["input_budget_ma"], 90)
                for data in (current, result["calculation"]):
                    self.assertNotIn("tps60403", json.dumps(data).casefold())
                self.assertIn("pending_design_findings", candidate["block_records"][pair_fixture.SOURCE])
                self.assertNotIn("pending_branch_findings", candidate["block_records"]["quiet"])
                self.assertNotIn("rail_revision", staged["block_records"]["quiet"])
                self.assertEqual(candidate["block_queue"], state["block_queue"])
                changed = {f.as_posix() for f in t.snapshot if t.snapshot[f] != (candidate["inputs"].output/f).read_bytes()}
                self.assertEqual(changed, {"blocks/power_in-01.kicad_sch","blocks/buck_5v-01.kicad_sch",rail_fixture.SHEET})
                seen.append((result["report"], candidate["inputs"].output))
                raise DesignError("模拟最终三页复核拒绝")

        with patch.object(pair, "_review", side_effect=at_pair_gate), patch.object(rail, "run_structured", side_effect=rail_fixture.review):
            outcome = t.run_revision()
        self.assertIn("模拟最终三页复核拒绝", outcome["reason"])
        self.assertEqual(len(seen), 1)
        report, directory = seen[0]
        self.assertFalse(directory.exists())
        self.assertEqual(json.loads((t.out/report).read_text(encoding="utf-8"))["status"], "rejected")
        self.assertEqual(t.snapshot, {p: (t.out/p).read_bytes() for p in t.snapshot})
